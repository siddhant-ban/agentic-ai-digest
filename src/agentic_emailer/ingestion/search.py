"""News search via Bing News RSS (primary), DDGS news fallback, and Google News RSS tertiary."""

from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from collections.abc import Mapping
from datetime import UTC
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlparse

import feedparser
import httpx
from ddgs import DDGS
from pydantic import ValidationError

from agentic_emailer.ingestion.extractor import _is_safe_public_url
from agentic_emailer.ingestion.rss import (
    _first_non_blank,
    clean_snippet,
    is_valid_http_url,
    make_article_id,
    normalize_url,
    parse_published_datetime,
    within_lookback,
)
from agentic_emailer.models import RawArticle
from agentic_emailer.observability import get_tracer

logger = logging.getLogger(__name__)

SEARCH_MIN_INTERVAL_SECONDS = 0.5
_rate_lock = threading.Lock()
_last_search_ts = 0.0

BING_NEWS_RSS_SEARCH_URL = "https://www.bing.com/news/search"
GOOGLE_NEWS_RSS_SEARCH_URL = "https://news.google.com/rss/search"
GOOGLE_NEWS_BATCHEXECUTE_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Non-news reference, dictionary, and cloud/product landing domains blocked in search ingestion.
# Configured RSS feeds in `rss.py` are completely unaffected by this blocklist.
SEARCH_BLOCKED_DOMAINS = frozenset(
    {
        "wikipedia.org",
        "britannica.com",
        "merriam-webster.com",
        "dictionary.com",
        "wiktionary.org",
        "investopedia.com",
        "cloud.google.com",
        "aws.amazon.com",
        "azure.microsoft.com",
        "learn.microsoft.com",
        "developer.mozilla.org",
        "gemini.google.com",
        "gemini.google",
        "fintech.com",
    }
)

# Single-segment generic section/hub path slugs that are never specific news articles.
GENERIC_SECTION_SEGMENTS = frozenset(
    {
        "about",
        "breaking",
        "business",
        "default.aspx",
        "en",
        "en-gb",
        "en-us",
        "entertainment",
        "finance",
        "gcp",
        "headlines",
        "health",
        "home",
        "index",
        "index.html",
        "index.htm",
        "latest",
        "live",
        "news",
        "politics",
        "science",
        "search",
        "sports",
        "tech",
        "technology",
        "top-stories",
        "uk",
        "us",
        "video",
        "videos",
        "world",
    }
)

# Path prefixes that represent topic/category/tag index pages rather than articles.
HUB_PREFIX_SEGMENTS = frozenset(
    {
        "about",
        "author",
        "authors",
        "categories",
        "category",
        "search",
        "section",
        "sections",
        "tag",
        "tags",
        "topic",
        "topics",
    }
)

GENERIC_HOMEPAGE_TITLE_PATTERNS = (
    re.compile(r"\bbreaking news,\s*latest news\b", re.IGNORECASE),
    re.compile(r"\bbreaking headlines and video reports\b", re.IGNORECASE),
    re.compile(r"\blatest news headlines\b", re.IGNORECASE),
    re.compile(r"^google news\s*[-–—]\s*headlines$", re.IGNORECASE),
    re.compile(r"^latest news\s*[-–—|]\s*\w+", re.IGNORECASE),
)

_GNEWS_SG_RE = re.compile(r'data-n-a-sg="([^"]+)"')
_GNEWS_TS_RE = re.compile(r'data-n-a-ts="([^"]+)"')


def _extract_garturlres_url(batchexecute_body: str) -> str | None:
    """Parse Google News `batchexecute` JSON envelope to extract the decoded `garturlres` URL."""
    if not batchexecute_body:
        return None
    for raw_line in batchexecute_body.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(")]}'") or line.isdigit():
            continue
        try:
            outer = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(outer, list):
            continue
        for entry in outer:
            if (
                isinstance(entry, list)
                and len(entry) >= 3
                and entry[0] == "wrb.fr"
                and isinstance(entry[2], str)
            ):
                try:
                    inner = json.loads(entry[2])
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(inner, list)
                    and len(inner) >= 2
                    and inner[0] == "garturlres"
                    and isinstance(inner[1], str)
                ):
                    decoded = inner[1].strip()
                    if decoded:
                        return decoded
    return None


def _wait_for_rate_limit() -> None:
    global _last_search_ts
    with _rate_lock:
        now = time.monotonic()
        elapsed = now - _last_search_ts
        if elapsed < SEARCH_MIN_INTERVAL_SECONDS:
            time.sleep(SEARCH_MIN_INTERVAL_SECONDS - elapsed)
        _last_search_ts = time.monotonic()


def _timelimit_for_hours(lookback_hours: int) -> str:
    if lookback_hours <= 24:
        return "d"
    if lookback_hours <= 168:
        return "w"
    return "m"


def _gnews_when_for_hours(lookback_hours: int) -> str:
    if lookback_hours <= 24:
        return "1d"
    if lookback_hours <= 48:
        return "2d"
    if lookback_hours <= 168:
        return "7d"
    return "30d"


def extract_bing_news_target_url(raw_link: str) -> str:
    """Unwrap Bing News `apiclick.aspx?...&url=<encoded>` redirect links to direct URLs.

    Returns `raw_link` unchanged when it is not a Bing News `apiclick.aspx` wrapper.
    Returns `""` when it IS a Bing wrapper with a missing or non-HTTP `url=` parameter.
    """
    cleaned = raw_link.strip()
    if not cleaned:
        return ""
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return cleaned

    hostname = (parsed.hostname or "").lower().rstrip(".")
    is_bing_host = hostname == "bing.com" or hostname.endswith(".bing.com")
    is_apiclick = is_bing_host and "/apiclick.aspx" in parsed.path.lower()
    if not is_apiclick:
        return cleaned

    for key, value in parse_qsl(parsed.query, keep_blank_values=False):
        if key.lower() == "url":
            candidate = value.strip()
            if candidate and is_valid_http_url(candidate):
                return candidate
            return ""
    return ""


def is_google_news_article_url(url: str) -> bool:
    """Return True if url is a Google News article redirect URL (/rss/articles/ or /articles/)."""
    if not is_valid_http_url(url):
        return False
    parsed = urlparse(url.strip())
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if hostname != "news.google.com":
        return False
    segments = [seg for seg in parsed.path.split("/") if seg]
    if len(segments) == 3 and segments[0] == "rss" and segments[1] == "articles" and segments[2]:
        return True
    if len(segments) == 2 and segments[0] == "articles" and segments[1]:
        return True
    return False


def is_blocked_search_domain(hostname: str) -> bool:
    """Return True if hostname belongs to a blocked non-news reference/docs/product domain."""
    clean_host = hostname.strip().lower().rstrip(".")
    if not clean_host:
        return True
    if clean_host.startswith("docs."):
        return True
    for blocked in SEARCH_BLOCKED_DOMAINS:
        if clean_host == blocked or clean_host.endswith(f".{blocked}"):
            return True
    return False


def is_acceptable_search_article_url(url: str, *, title: str = "") -> bool:
    """Deterministically verify that a search-discovered URL looks like a real news article."""
    if not is_valid_http_url(url):
        return False

    clean_title = " ".join(title.split()).strip()
    if clean_title and any(pat.search(clean_title) for pat in GENERIC_HOMEPAGE_TITLE_PATTERNS):
        return False

    # Allow Google News fallback article redirect links when URL decoding fails
    if is_google_news_article_url(url):
        return True

    parsed = urlparse(url.strip())
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if (
        not hostname
        or hostname == "news.google.com"
        or hostname == "bing.com"
        or hostname.endswith(".bing.com")
        or is_blocked_search_domain(hostname)
    ):
        return False

    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        # Reject root homepages (e.g. https://abcnews.com, https://www.cnn.com, https://openai.com)
        return False

    first_lower = segments[0].lower()
    if first_lower in HUB_PREFIX_SEGMENTS:
        return False

    if len(segments) == 1:
        if first_lower in GENERIC_SECTION_SEGMENTS:
            return False
        # Reject short non-slug single segments like /gcp, /ai, /en, /us
        if (
            len(first_lower) < 8
            and "-" not in first_lower
            and not any(ch.isdigit() for ch in first_lower)
        ):
            return False

    # Reject shallow multi-segment locale/section paths where every segment is generic
    if all(
        seg.lower() in GENERIC_SECTION_SEGMENTS or seg.lower() in HUB_PREFIX_SEGMENTS
        for seg in segments
    ):
        return False

    return True


def _strip_source_suffix(title: str, source_name: str) -> str:
    """Strip Google News's trailing ' - Publisher' suffix when it matches source_name."""
    if not title or not source_name:
        return title
    for sep in (" - ", " | ", " — ", " – "):
        suffix = f"{sep}{source_name}"
        if title.endswith(suffix) and len(title) > len(suffix) + 10:
            return title[: -len(suffix)].strip()
    return title


def _resolve_google_news_url(
    url: str,
    client: httpx.Client,
    *,
    timeout: float = 5.0,
) -> str | None:
    """Best-effort decode a Google News RSS article URL to its canonical publisher URL."""
    if not is_google_news_article_url(url):
        return None

    parsed = urlparse(url.strip())
    segments = [seg for seg in parsed.path.split("/") if seg]
    token = segments[-1] if segments else ""
    if not token:
        return None

    try:
        page_resp = client.get(
            f"https://news.google.com/articles/{token}",
            follow_redirects=True,
            timeout=timeout,
            headers={"User-Agent": BROWSER_USER_AGENT},
        )
        if page_resp.status_code != 200:
            return None

        sg_match = _GNEWS_SG_RE.search(page_resp.text)
        ts_match = _GNEWS_TS_RE.search(page_resp.text)
        if not sg_match or not ts_match:
            return None

        sg = sg_match.group(1)
        ts = int(ts_match.group(1))
        inner = json.dumps(
            [
                "garturlreq",
                [
                    [
                        "X",
                        "X",
                        ["X", "X"],
                        None,
                        None,
                        1,
                        1,
                        "US:en",
                        None,
                        1,
                        None,
                        None,
                        None,
                        None,
                        None,
                        0,
                        1,
                    ],
                    "X",
                    "X",
                    1,
                    [1, 1, 1],
                    1,
                    1,
                    None,
                    0,
                    0,
                    None,
                    0,
                ],
                token,
                ts,
                sg,
            ]
        )
        payload = json.dumps([[["Fbv4je", inner, None, "generic"]]])
        batch_resp = client.post(
            GOOGLE_NEWS_BATCHEXECUTE_URL,
            data={"f.req": payload},
            timeout=timeout,
            headers={
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "User-Agent": BROWSER_USER_AGENT,
            },
        )
        if batch_resp.status_code != 200:
            return None

        decoded = _extract_garturlres_url(batch_resp.text)
        if not decoded or not is_valid_http_url(decoded):
            return None
        if not _is_safe_public_url(decoded):
            logger.warning("SSRF guard blocked decoded Google News URL: %s", decoded)
            return None
        return decoded
    except Exception as exc:
        logger.debug("Google News URL decode failed for token %s: %s", token[:16], exc)
        return None


def _parse_search_results_with_stats(
    raw_results: list[Any],
    lookback_hours: int,
    *,
    topic: str | None = None,
    require_published_at: bool = True,
) -> tuple[list[RawArticle], int]:
    """Validate, filter, and normalize raw search items into RawArticles + rejected count."""
    cleaned_topic = topic.strip() if topic else ""
    deduped: dict[str, RawArticle] = {}
    rejected = 0

    for item in raw_results:
        if not isinstance(item, Mapping):
            rejected += 1
            continue

        raw_url = _first_non_blank(item.get("url"), item.get("href"), item.get("link"))
        source_name = " ".join(html.unescape(str(item.get("source") or "")).split())
        raw_title = " ".join(html.unescape(str(item.get("title") or "")).split())
        title = _strip_source_suffix(raw_title, source_name)

        if not raw_url or not title or not is_acceptable_search_article_url(raw_url, title=title):
            rejected += 1
            continue

        published_at = parse_published_datetime(item.get("date") or item.get("published"))
        if require_published_at and published_at is None:
            rejected += 1
            continue
        if not within_lookback(published_at, lookback_hours):
            rejected += 1
            continue

        raw_snippet = _first_non_blank(item.get("body"), item.get("excerpt"), item.get("snippet"))
        snippet = clean_snippet(raw_snippet)
        # Google News RSS descriptions often only echo the headline + publisher name.
        if snippet and (
            snippet.lower() == title.lower()
            or (source_name and snippet.lower() == f"{title} {source_name}".lower())
        ):
            snippet = ""

        canonical_url = normalize_url(raw_url)
        article_id = make_article_id(canonical_url)

        if not source_name:
            source_name = f"News Search ({cleaned_topic})" if cleaned_topic else "News Search"

        try:
            article = RawArticle(
                article_id=article_id,
                canonical_url=canonical_url,
                url=raw_url,
                title=title,
                source=source_name,
                published_at=published_at,
                snippet=snippet,
                discovered_via="search",
                topic_hints=[cleaned_topic] if cleaned_topic else [],
            )
        except (ValidationError, ValueError) as exc:
            logger.warning("Skipping invalid search result (%r): %s", raw_url, exc)
            rejected += 1
            continue

        deduped.setdefault(article_id, article)

    return list(deduped.values()), rejected


def _parse_search_results(
    raw_results: list[Any],
    lookback_hours: int,
    *,
    topic: str | None = None,
    require_published_at: bool = True,
) -> list[RawArticle]:
    """Normalize and filter raw search results into valid, dated RawArticles."""
    articles, _ = _parse_search_results_with_stats(
        raw_results,
        lookback_hours,
        topic=topic,
        require_published_at=require_published_at,
    )
    return articles


def _article_published_ts(article: RawArticle) -> float:
    if article.published_at is None:
        return float("-inf")
    dt = article.published_at
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).timestamp()
    return dt.astimezone(UTC).timestamp()


def merge_and_rank_search_articles(
    articles: list[RawArticle],
    max_results: int,
) -> list[RawArticle]:
    """Deduplicate search articles by `article_id` (keeping longer snippet) and rank by quality.

    Sort priority:
    1. Direct publisher URLs before Google News redirect stubs
    2. Snippets with length >= 60 chars before short/empty snippets
    3. Newer `published_at` timestamps first
    """
    if max_results <= 0 or not articles:
        return []

    by_id: dict[str, RawArticle] = {}
    for article in articles:
        existing = by_id.get(article.article_id)
        if existing is None:
            by_id[article.article_id] = article
            continue
        existing_direct = not is_google_news_article_url(existing.url)
        candidate_direct = not is_google_news_article_url(article.url)
        existing_len = len(existing.snippet.strip())
        candidate_len = len(article.snippet.strip())
        if candidate_len > existing_len or (
            candidate_len == existing_len and candidate_direct and not existing_direct
        ):
            by_id[article.article_id] = article

    ranked = sorted(
        by_id.values(),
        key=lambda a: (
            0 if not is_google_news_article_url(a.url) else 1,
            0 if len(a.snippet.strip()) >= 60 else 1,
            -_article_published_ts(a),
        ),
    )
    return ranked[:max_results]


def _extract_feed_entry_source(entry: Mapping[str, Any]) -> str:
    """Extract publisher name from Bing (`news_source`) or standard RSS (`source`) entry."""
    news_source = entry.get("news_source")
    if isinstance(news_source, Mapping):
        name = str(news_source.get("title") or news_source.get("value") or "").strip()
        if name:
            return name
    elif news_source:
        name = str(news_source).strip()
        if name:
            return name

    source_obj = entry.get("source")
    if isinstance(source_obj, Mapping):
        return str(source_obj.get("title") or source_obj.get("value") or "").strip()
    if source_obj:
        return str(source_obj).strip()
    return ""


def _search_bing_news_rss(
    cleaned_query: str,
    lookback_hours: int,
    max_results: int,
    *,
    timeout: int = 10,
) -> list[dict[str, Any]]:
    """Fetch dated news items with direct publisher URLs and rich snippets from Bing News RSS."""
    search_url = f"{BING_NEWS_RSS_SEARCH_URL}?q={quote_plus(cleaned_query)}&format=rss"
    fetch_cap = max(max_results * 2, 12)
    raw_items: list[dict[str, Any]] = []

    with httpx.Client(timeout=float(timeout), follow_redirects=True) as client:
        response = client.get(search_url, headers={"User-Agent": BROWSER_USER_AGENT})
        response.raise_for_status()
        parsed = feedparser.parse(response.text)

        for entry in parsed.entries or []:
            if not isinstance(entry, Mapping):
                continue
            raw_link = _first_non_blank(entry.get("link"), entry.get("id"))
            target_url = extract_bing_news_target_url(raw_link)
            if not target_url or not is_valid_http_url(target_url):
                continue

            title = " ".join(html.unescape(str(entry.get("title") or "")).split())
            published_str = _first_non_blank(entry.get("published"), entry.get("updated"))
            published_dt = parse_published_datetime(published_str)
            if not title or published_dt is None:
                continue
            if not within_lookback(published_dt, lookback_hours):
                continue
            if not is_acceptable_search_article_url(target_url, title=title):
                continue
            if not _is_safe_public_url(target_url):
                logger.warning("SSRF guard blocked Bing News target URL: %s", target_url)
                continue

            source_title = _extract_feed_entry_source(entry)
            snippet = _first_non_blank(entry.get("description"), entry.get("summary"))
            raw_items.append(
                {
                    "url": target_url,
                    "title": title,
                    "source": source_title,
                    "published": published_str,
                    "snippet": snippet,
                }
            )
            if len(raw_items) >= fetch_cap:
                break

    return raw_items


def _search_google_news_rss(
    cleaned_query: str,
    lookback_hours: int,
    max_results: int,
    *,
    timeout: int = 10,
    decode_urls: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Fetch dated news items from Google News RSS search (optional publisher URL decoding)."""
    when_filter = _gnews_when_for_hours(lookback_hours)
    rss_query = quote_plus(f"{cleaned_query} when:{when_filter}")
    search_url = f"{GOOGLE_NEWS_RSS_SEARCH_URL}?q={rss_query}&hl=en-US&gl=US&ceid=US:en"

    decode_cap = max(max_results + 4, 8)
    raw_items: list[dict[str, Any]] = []
    decoded_count = 0

    with httpx.Client(timeout=float(timeout), follow_redirects=True) as client:
        response = client.get(search_url, headers={"User-Agent": BROWSER_USER_AGENT})
        response.raise_for_status()
        parsed = feedparser.parse(response.text)

        entries = list(parsed.entries or [])
        in_window_candidates: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            raw_link = _first_non_blank(entry.get("link"), entry.get("id"))
            title = " ".join(html.unescape(str(entry.get("title") or "")).split())
            published_str = _first_non_blank(entry.get("published"), entry.get("updated"))
            published_dt = parse_published_datetime(published_str)
            if not raw_link or not title or published_dt is None:
                continue
            if not within_lookback(published_dt, lookback_hours):
                continue

            source_obj = entry.get("source")
            source_title = ""
            if isinstance(source_obj, Mapping):
                source_title = str(source_obj.get("title") or "").strip()

            in_window_candidates.append(
                {
                    "url": raw_link,
                    "title": title,
                    "source": source_title,
                    "published": published_str,
                    "snippet": _first_non_blank(entry.get("summary"), entry.get("description")),
                }
            )
            if len(in_window_candidates) >= decode_cap:
                break

        consecutive_decode_failures = 0
        for item in in_window_candidates:
            if decode_urls and consecutive_decode_failures < 2:
                resolved_url = _resolve_google_news_url(
                    item["url"], client, timeout=min(5.0, float(timeout))
                )
                if resolved_url:
                    item["url"] = resolved_url
                    decoded_count += 1
                    consecutive_decode_failures = 0
                else:
                    consecutive_decode_failures += 1
            raw_items.append(item)

    return raw_items, decoded_count


def _search_ddgs_news(
    cleaned_query: str,
    lookback_hours: int,
    max_results: int,
    *,
    timeout: int = 10,
) -> list[dict[str, Any]]:
    """Secondary news-only search using `ddgs` (never falls back to general web text search)."""
    timelimit = _timelimit_for_hours(lookback_hours)
    ddgs = DDGS(timeout=timeout)
    return list(ddgs.news(cleaned_query, max_results=max_results, timelimit=timelimit) or [])


def _count_direct_with_snippet(articles: list[RawArticle]) -> int:
    return sum(
        1
        for a in articles
        if not is_google_news_article_url(a.url) and bool(a.snippet.strip())
    )


def _count_direct_urls(articles: list[RawArticle]) -> int:
    return sum(1 for a in articles if not is_google_news_article_url(a.url))


def search_news(
    query: str,
    lookback_hours: int = 48,
    max_results: int = 8,
    *,
    topic: str | None = None,
    timeout: int = 10,
    decode_google_news_urls: bool = False,
) -> list[RawArticle]:
    """Search Bing News RSS (primary), DDGS news (secondary), and Google News RSS (tertiary)."""
    cleaned_query = " ".join(query.split()).strip()
    if not cleaned_query or max_results <= 0:
        return []

    cleaned_topic = topic.strip() if topic else ""
    target_direct = min(max_results, max(2, max_results // 2))
    tracer = get_tracer()

    with tracer.start_as_current_span("search.execute") as span:
        span.set_attribute("search.query", cleaned_query)
        span.set_attribute("search.topic", cleaned_topic)

        _wait_for_rate_limit()

        providers_used: list[str] = []
        raw_count = 0
        rejected_count = 0
        decoded_count = 0
        combined: list[RawArticle] = []

        # 1. Primary: Bing News RSS (direct publisher URLs + real multi-sentence snippets)
        bing_failed = False
        try:
            bing_raw = _search_bing_news_rss(
                cleaned_query,
                lookback_hours,
                max_results,
                timeout=timeout,
            )
            raw_count += len(bing_raw)
            bing_accepted, bing_rejected = _parse_search_results_with_stats(
                bing_raw,
                lookback_hours,
                topic=cleaned_topic or None,
                require_published_at=True,
            )
            rejected_count += bing_rejected
            if bing_accepted:
                combined.extend(bing_accepted)
                providers_used.append("bing_news_rss")
        except Exception as bing_exc:
            bing_failed = True
            logger.warning("Bing News RSS search failed for %r: %s", cleaned_query, bing_exc)

        # 2. Secondary: DDGS news-only when Bing fails or yields too few direct+snippet results
        merged_so_far = merge_and_rank_search_articles(combined, max(max_results, target_direct))
        if bing_failed or _count_direct_with_snippet(merged_so_far) < target_direct:
            _wait_for_rate_limit()
            try:
                ddgs_raw = _search_ddgs_news(
                    cleaned_query,
                    lookback_hours,
                    max_results,
                    timeout=timeout,
                )
                raw_count += len(ddgs_raw)
                ddgs_accepted, ddgs_rejected = _parse_search_results_with_stats(
                    ddgs_raw,
                    lookback_hours,
                    topic=cleaned_topic or None,
                    require_published_at=True,
                )
                rejected_count += ddgs_rejected
                if ddgs_accepted:
                    combined.extend(ddgs_accepted)
                    providers_used.append("ddgs_news")
            except Exception as ddgs_exc:
                logger.warning(
                    "DDGS news secondary search failed for %r: %s",
                    cleaned_query,
                    ddgs_exc,
                )

        # 3. Tertiary: Google News RSS when Bing + DDGS yield < target_direct direct URLs (or 0)
        merged_so_far = merge_and_rank_search_articles(combined, max(max_results, target_direct))
        if not merged_so_far or _count_direct_urls(merged_so_far) < target_direct:
            _wait_for_rate_limit()
            try:
                gnews_raw, decoded_count = _search_google_news_rss(
                    cleaned_query,
                    lookback_hours,
                    max_results,
                    timeout=timeout,
                    decode_urls=decode_google_news_urls,
                )
                raw_count += len(gnews_raw)
                gnews_accepted, gnews_rejected = _parse_search_results_with_stats(
                    gnews_raw,
                    lookback_hours,
                    topic=cleaned_topic or None,
                    require_published_at=True,
                )
                rejected_count += gnews_rejected
                if gnews_accepted:
                    combined.extend(gnews_accepted)
                    providers_used.append("google_news_rss")
            except Exception as gnews_exc:
                logger.warning(
                    "Google News RSS tertiary search failed for %r: %s",
                    cleaned_query,
                    gnews_exc,
                )

        accepted = merge_and_rank_search_articles(combined, max_results)
        provider = "+".join(providers_used) if providers_used else "none"
        direct_url_count = _count_direct_urls(accepted)
        gnews_stub_count = len(accepted) - direct_url_count
        with_snippet_count = sum(1 for a in accepted if bool(a.snippet.strip()))

        span.set_attribute("search.provider", provider)
        span.set_attribute("search.raw_count", raw_count)
        span.set_attribute("search.accepted_count", len(accepted))
        span.set_attribute("search.rejected_count", rejected_count)
        span.set_attribute("search.decoded_urls_count", decoded_count)
        span.set_attribute("search.direct_url_count", direct_url_count)
        span.set_attribute("search.gnews_stub_count", gnews_stub_count)
        span.set_attribute("search.with_snippet_count", with_snippet_count)

        logger.info(
            "News search completed (provider=%s, topic=%r, query=%r): "
            "raw=%d, accepted=%d, rejected=%d, decoded=%d, direct=%d, gnews_stubs=%d, "
            "with_snippet=%d",
            provider,
            cleaned_topic,
            cleaned_query,
            raw_count,
            len(accepted),
            rejected_count,
            decoded_count,
            direct_url_count,
            gnews_stub_count,
            with_snippet_count,
        )
        return accepted
