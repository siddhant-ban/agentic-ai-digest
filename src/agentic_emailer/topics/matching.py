"""Deterministic topic tokenization, highlight-label matching, and quiet-domain detection."""

from __future__ import annotations

import re

from agentic_emailer.models import DigestHighlight

TOPIC_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "how",
        "in",
        "into",
        "is",
        "it",
        "its",
        "latest",
        "new",
        "news",
        "of",
        "on",
        "or",
        "the",
        "to",
        "updates",
        "use",
        "with",
    }
)
SHORT_DOMAIN_TOKENS = frozenset(
    {"ai", "ml", "vr", "ar", "ev", "5g", "ui", "ux", "ip", "uk", "us"}
)
MAX_DISPLAYED_QUIET_TOPICS = 4


def significant_topic_words(text: str) -> list[str]:
    """Extract ordered non-stopword topic tokens."""
    words: list[str] = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word in TOPIC_STOPWORDS:
            continue
        if len(word) >= 3 or word in SHORT_DOMAIN_TOKENS:
            words.append(word)
    return words


def significant_topic_tokens(text: str) -> set[str]:
    """Extract unique non-stopword topic tokens."""
    return set(significant_topic_words(text))


def topic_matches_highlight_label(configured_topic: str, highlight_topic: str) -> bool:
    """Return True when an active `highlight.topic` section label covers `configured_topic`."""
    cfg = " ".join(configured_topic.split()).strip().lower()
    hlt = " ".join(highlight_topic.split()).strip().lower()
    if not cfg or not hlt:
        return False
    if cfg == hlt:
        return True
    if re.search(rf"(?<![a-z0-9]){re.escape(cfg)}(?![a-z0-9])", hlt):
        return True
    cfg_tokens = significant_topic_tokens(cfg)
    if not cfg_tokens:
        return False
    hlt_tokens = significant_topic_tokens(hlt)
    if not hlt_tokens:
        return False
    if cfg_tokens <= hlt_tokens:
        return True
    if len(cfg_tokens) <= 2 and hlt_tokens <= cfg_tokens and all(len(t) >= 5 for t in hlt_tokens):
        return True
    hits = len(cfg_tokens & hlt_tokens)
    required = 1 if len(cfg_tokens) == 1 else max(2, (len(cfg_tokens) + 1) // 2)
    return hits >= required


def section_domain_matches_quiet_topic(
    section_domain: str,
    quiet_topic: str,
    active_highlight_topics: list[str] | set[str],
) -> bool:
    """Return True only when an executive summary domain label refers to a quiet/removed topic.

    Prevents umbrella domain labels (e.g. `domain="AI Engineering"` covering active `"LLM model
    releases"`) from colliding with a short uncovered topic like `"AI"` or `"AI safety"`.
    """
    dom = " ".join(section_domain.split()).strip().lower()
    qt = " ".join(quiet_topic.split()).strip().lower()
    if not dom or not qt:
        return False
    if dom == qt:
        return True
    dom_tokens = significant_topic_tokens(dom)
    qt_tokens = significant_topic_tokens(qt)
    if not dom_tokens or not qt_tokens:
        return False
    if dom_tokens == qt_tokens:
        return True
    if dom_tokens < qt_tokens and (
        len(dom_tokens) >= 2 or all(len(tok) >= 5 for tok in dom_tokens)
    ):
        active_tokens: set[str] = set()
        for active_label in active_highlight_topics:
            active_tokens |= significant_topic_tokens(active_label)
        if not (dom_tokens & active_tokens):
            return True
    return False


def compute_quiet_topics(
    configured_topics: list[str],
    highlights: list[DigestHighlight],
) -> list[str]:
    """Return configured topics that have zero matching highlight sections on non-empty days."""
    if not highlights or not configured_topics:
        return []

    active_labels = [h.topic.strip() for h in highlights if h.topic and h.topic.strip()]
    quiet: list[str] = []
    seen_lower: set[str] = set()
    for raw_topic in configured_topics:
        cleaned = " ".join(raw_topic.split()).strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        if not any(topic_matches_highlight_label(cleaned, label) for label in active_labels):
            quiet.append(cleaned)
    return quiet


def format_quiet_topics_line(
    quiet_topics: list[str],
    *,
    max_displayed: int = MAX_DISPLAYED_QUIET_TOPICS,
) -> str | None:
    """Format quiet topics into a compact 1-line label, truncating beyond `max_displayed`."""
    cleaned = [" ".join(t.split()).strip() for t in quiet_topics if t and t.strip()]
    if not cleaned:
        return None
    limit = max(1, max_displayed)
    if len(cleaned) <= limit:
        return f"Quiet today: {', '.join(cleaned)}"
    shown = ", ".join(cleaned[:limit])
    remaining = len(cleaned) - limit
    return f"Quiet today: {shown} + {remaining} more"
