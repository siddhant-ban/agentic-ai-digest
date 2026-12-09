"""Deterministic topic/subject sanitization, cadence math, and live SSRF-safe RSS validation."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import feedparser
import httpx

from agentic_emailer.ingestion.extractor import fetch_url_safely
from agentic_emailer.ingestion.rss import MAX_RSS_BYTES, is_valid_http_url
from agentic_emailer.memory.protocol import ensure_utc
from agentic_emailer.models import CadenceType, RecipientProfile, RssFeedConfig

logger = logging.getLogger(__name__)

MIN_TOPIC_LENGTH = 2
MAX_TOPIC_LENGTH = 80
MAX_SUBJECT_PREFIX_LENGTH = 40
MAX_FEED_NAME_LENGTH = 60

CADENCE_LOOKBACK_HOURS: dict[CadenceType, int] = {
    "daily": 36,
    "every_2_days": 60,
    "weekly": 180,
}

CADENCE_MIN_INTERVAL_HOURS: dict[CadenceType, int] = {
    "daily": 20,
    "every_2_days": 44,
    "weekly": 164,
}

_PROMPT_INJECTION_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions?"
    r"|disregard\s+(?:all\s+|any\s+)?(?:previous|prior|above)"
    r"|system\s+prompt"
    r"|developer\s+(?:message|instructions?)"
    r"|you\s+are\s+now"
    r"|jailbreak"
    r"|target_topics"
    r"|candidate_topic"
    r"|https?://"
    r"|</|/>"
    r")"
)


def _strip_control_chars(value: str) -> str:
    return "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in value)


def sanitize_topic_for_prompt(raw: str, *, max_length: int = MAX_TOPIC_LENGTH) -> str:
    """Neutralize XML delimiters, backticks, and control characters before prompt embedding."""
    cleaned = _strip_control_chars(raw)
    cleaned = cleaned.replace("<", " ").replace(">", " ").replace("`", " ")
    collapsed = " ".join(cleaned.split()).strip()
    if len(collapsed) > max_length:
        collapsed = collapsed[:max_length].rstrip()
    return collapsed


def validate_and_sanitize_topic(raw: str, *, max_length: int = MAX_TOPIC_LENGTH) -> str:
    """Validate and normalize a user-supplied topic, rejecting unsafe or injection-like input."""
    if not isinstance(raw, str):
        raise ValueError("Topic must be a string")

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("Topic contains invalid control characters")
    if any(ch in raw for ch in ("<", ">", "`", "#")):
        raise ValueError("Topic contains disallowed formatting characters")

    cleaned = " ".join(raw.split()).strip()
    if len(cleaned) < MIN_TOPIC_LENGTH:
        raise ValueError(f"Topic must be at least {MIN_TOPIC_LENGTH} characters")
    if len(cleaned) > max_length:
        raise ValueError(f"Topic must be at most {max_length} characters")
    if _PROMPT_INJECTION_RE.search(cleaned):
        raise ValueError("Topic contains disallowed instruction or URL patterns")
    return cleaned


def sanitize_subject_prefix(
    raw: str,
    *,
    default: str = "[Daily Digest]",
    max_length: int = MAX_SUBJECT_PREFIX_LENGTH,
) -> str:
    """Sanitize a user-configured email subject prefix against header injection."""
    cleaned = _strip_control_chars(raw or "")
    collapsed = " ".join(cleaned.split()).strip()
    if not collapsed:
        return default
    if len(collapsed) > max_length:
        collapsed = collapsed[:max_length].rstrip()
    return collapsed or default


def lookback_hours_for_cadence(cadence: str) -> int:
    """Return the recommended article lookback window (hours) for a delivery cadence."""
    key = cadence.strip().lower()
    if key == "daily":
        return CADENCE_LOOKBACK_HOURS["daily"]
    if key == "every_2_days":
        return CADENCE_LOOKBACK_HOURS["every_2_days"]
    if key == "weekly":
        return CADENCE_LOOKBACK_HOURS["weekly"]
    raise ValueError(f"Unsupported cadence: {cadence!r}")


def is_profile_due(
    profile: RecipientProfile,
    *,
    now: datetime | None = None,
    ignore_cadence: bool = False,
) -> bool:
    """Return True if an enabled, non-unsubscribed profile is due for digest delivery."""
    if not profile.enabled or profile.unsubscribed_at is not None:
        return False
    if ignore_cadence or profile.last_digest_sent_at is None:
        return True

    min_hours = CADENCE_MIN_INTERVAL_HOURS.get(profile.cadence)
    if min_hours is None:
        raise ValueError(f"Unsupported cadence: {profile.cadence!r}")

    current = ensure_utc(now or datetime.now(UTC))
    last_sent = ensure_utc(profile.last_digest_sent_at)
    return (current - last_sent) >= timedelta(hours=min_hours)


def _clean_feed_name(raw_name: str, fallback: str) -> str:
    cleaned = _strip_control_chars(raw_name or "")
    cleaned = cleaned.replace("<", " ").replace(">", " ")
    collapsed = " ".join(cleaned.split()).strip()
    if not collapsed:
        return fallback
    return collapsed[:MAX_FEED_NAME_LENGTH].rstrip()


def is_domain_blocked(
    url: str,
    blocked_domains: set[str] | frozenset[str] | None,
) -> bool:
    """Return True if a URL's hostname matches or is a subdomain of any blocked domain."""
    if not blocked_domains:
        return False
    hostname = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False
    for raw_domain in blocked_domains:
        clean = raw_domain.strip().lower().strip(".")
        if not clean:
            continue
        if hostname == clean or hostname.endswith(f".{clean}"):
            return True
    return False


async def validate_rss_feed_url(
    url: str,
    *,
    feed_name: str | None = None,
    timeout: float = 10.0,
    blocked_domains: set[str] | frozenset[str] | None = None,
) -> RssFeedConfig:
    """Live-probe a candidate RSS/Atom feed URL with SSRF protection and schema verification."""
    cleaned_url = (url or "").strip()
    if not is_valid_http_url(cleaned_url):
        raise ValueError("Feed URL must be a valid http:// or https:// URL.")
    if is_domain_blocked(cleaned_url, blocked_domains):
        raise ValueError(
            "This feed domain has been excluded by publisher opt-out or takedown policy."
        )

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        fetched = await fetch_url_safely(
            client,
            cleaned_url,
            max_bytes=MAX_RSS_BYTES,
            allowed_content_types=None,
        )

    if fetched is None:
        raise ValueError(
            "Feed URL could not be reached, returned an error, or was blocked by security policy."
        )

    final_url, raw_bytes, encoding = fetched
    if is_domain_blocked(final_url, blocked_domains):
        raise ValueError(
            "This feed domain has been excluded by publisher opt-out or takedown policy."
        )
    try:
        xml_text = raw_bytes.decode(encoding, errors="replace")
    except LookupError:
        xml_text = raw_bytes.decode("utf-8", errors="replace")

    parsed = await asyncio.to_thread(feedparser.parse, xml_text)
    entries = list(getattr(parsed, "entries", []) or [])
    feed_meta = getattr(parsed, "feed", {}) or {}
    version = str(getattr(parsed, "version", "") or "").strip()

    if not version and not entries:
        raise ValueError("URL did not return a valid RSS or Atom feed.")
    if getattr(parsed, "bozo", False) and not entries and not feed_meta.get("title"):
        raise ValueError("RSS/Atom feed XML could not be parsed.")

    fallback_host = urlparse(final_url).hostname or "Custom Feed"
    meta_title = str(feed_meta.get("title") or "") if hasattr(feed_meta, "get") else ""
    resolved_name = _clean_feed_name(feed_name or meta_title, fallback_host)
    return RssFeedConfig(name=resolved_name, url=final_url)
