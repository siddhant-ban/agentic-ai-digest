"""End-to-end async digest orchestrator with bounded editorial loop and recipient isolation."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from agentic_emailer.agents.critic_agent import run_critic
from agentic_emailer.agents.research_agent import run_research_stage
from agentic_emailer.agents.synthesis_agent import run_synthesis
from agentic_emailer.agents.verifier import sanitize_draft_grounding, verify_digest_draft
from agentic_emailer.budget import BudgetExceededError, RunBudgetTracker
from agentic_emailer.config import Settings
from agentic_emailer.delivery.protocol import EmailSender
from agentic_emailer.delivery.renderer import (
    build_fallback_draft,
    render_html,
    render_plain_text,
    render_subject,
)
from agentic_emailer.delivery.smtp_sender import SmtpEmailSender
from agentic_emailer.ingestion.extractor import extract_article_text
from agentic_emailer.ingestion.rss import (
    fetch_rss_feeds,
    is_valid_http_url,
    matches_feed_keywords,
    normalize_seen_urls,
    normalize_url,
    within_lookback,
)
from agentic_emailer.ingestion.search import is_google_news_article_url
from agentic_emailer.memory import (
    EmbeddingRatePacer,
    MemoryStore,
    PriorClusterRecord,
    build_article_embedding_text,
    cluster_and_link_stories,
    create_memory_store,
    embed_texts,
)
from agentic_emailer.models import (
    EMAIL_REGEX,
    CadenceType,
    CriticVerdict,
    DeliveryReceipt,
    DigestDraft,
    RawArticle,
    RecipientProfile,
    RssFeedConfig,
    RunMetrics,
    StoryCluster,
    VerificationResult,
)
from agentic_emailer.observability import (
    TelemetryHandle,
    get_current_trace_id,
    get_tracer,
    init_telemetry,
    log_context,
)
from agentic_emailer.topics import (
    compute_quiet_topics,
    is_domain_blocked,
    is_profile_due,
    lookback_hours_for_cadence,
    merge_feed_configs,
    resolve_profile_topics_and_feeds,
    significant_topic_words,
)
from agentic_emailer.web.tokens import create_unsubscribe_token

logger = logging.getLogger(__name__)

MAX_CLUSTERS_PER_RECIPIENT = 30


@dataclass
class EditorialResult:
    """Outcome of the bounded Synthesis -> Verifier -> Critic editorial loop."""

    draft: DigestDraft
    revisions: int
    verification: VerificationResult
    critic_verdict: CriticVerdict | None = None
    used_fallback: bool = False


def safe_print(text: str) -> None:
    """Print text safely even on narrow Windows console code pages (e.g., cp1252)."""
    try:
        print(text)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", "utf-8") or "utf-8"
        encoded = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(encoded)


def load_json_config(config_path: Path | None) -> dict[str, Any]:
    """Load an optional JSON configuration file."""
    if config_path is None or not config_path.exists():
        return {}
    with config_path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {config_path}, got {type(data).__name__}")
    return data


def _parse_rss_feeds(raw_feeds: Any) -> list[RssFeedConfig]:
    feeds: list[RssFeedConfig] = []
    if not isinstance(raw_feeds, list):
        return feeds
    for item in raw_feeds:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        name = str(item.get("name") or url).strip()
        kwargs: dict[str, Any] = {"name": name, "url": url}
        if item.get("include_keywords") is not None:
            kwargs["include_keywords"] = item.get("include_keywords")
        if item.get("max_items") is not None:
            kwargs["max_items"] = item.get("max_items")
        try:
            feeds.append(RssFeedConfig(**kwargs))
        except Exception as exc:
            logger.warning("Skipping invalid RSS feed entry %r: %s", item, exc)
    return feeds


def _parse_recipient_dict(
    raw: dict[str, Any],
    global_config: dict[str, Any],
    default_id: str,
    *,
    include_disabled: bool = False,
) -> RecipientProfile | None:
    is_enabled = raw.get("enabled") is not False
    if not is_enabled and not include_disabled:
        logger.info("Skipping disabled recipient profile: %s", raw.get("id") or default_id)
        return None

    profile_id = str(raw.get("id") or default_id).strip()
    email_field = raw.get("email")
    email_dict = email_field if isinstance(email_field, dict) else {}
    global_email = global_config.get("email")
    global_email_dict = global_email if isinstance(global_email, dict) else {}

    recipient_email = (
        raw.get("email_address")
        or raw.get("recipient_email")
        or (email_field if isinstance(email_field, str) else None)
        or email_dict.get("recipient")
    )
    if not recipient_email:
        logger.warning("Recipient profile %s is missing an email address", profile_id)
        return None

    raw_topics = raw.get("topics") if raw.get("topics") is not None else global_config.get("topics")
    if isinstance(raw_topics, str):
        topics_list = [raw_topics.strip()] if raw_topics.strip() else []
    elif isinstance(raw_topics, list):
        topics_list = [str(t).strip() for t in raw_topics if t is not None and str(t).strip()]
    else:
        topics_list = []

    rss_feeds = _parse_rss_feeds(raw.get("rss_feeds") or global_config.get("rss_feeds") or [])
    subject_prefix = (
        raw.get("subject_prefix")
        or email_dict.get("subject_prefix")
        or global_email_dict.get("subject_prefix")
        or "[Daily Digest]"
    )
    raw_lookback = (
        raw.get("lookback_hours")
        if raw.get("lookback_hours") is not None
        else global_config.get("lookback_hours")
    )
    raw_max_highlights = (
        raw.get("max_highlights")
        if raw.get("max_highlights") is not None
        else global_config.get("max_highlights")
    )

    raw_cadence = str(raw.get("cadence") or "daily").strip().lower()
    cadence: CadenceType = (
        raw_cadence
        if raw_cadence in ("daily", "every_2_days", "weekly")
        else "daily"  # type: ignore[assignment]
    )
    raw_starter = raw.get("starter_topic_ids")
    starter_topic_ids = (
        [str(item).strip() for item in raw_starter if item is not None and str(item).strip()]
        if isinstance(raw_starter, list)
        else []
    )
    raw_custom = raw.get("custom_topics")
    custom_topics = (
        [str(item).strip() for item in raw_custom if item is not None and str(item).strip()]
        if isinstance(raw_custom, list)
        else []
    )
    custom_feeds = _parse_rss_feeds(raw.get("custom_feeds") or [])
    display_name = str(raw.get("display_name") or "").strip()

    try:
        lookback_hours = int(raw_lookback) if raw_lookback is not None else 36
        max_highlights = int(raw_max_highlights) if raw_max_highlights is not None else 8
        return RecipientProfile(
            id=profile_id,
            email_address=str(recipient_email),
            subject_prefix=str(subject_prefix),
            enabled=is_enabled,
            topics=topics_list,
            rss_feeds=rss_feeds,
            lookback_hours=lookback_hours,
            max_highlights=max_highlights,
            display_name=display_name,
            cadence=cadence,
            starter_topic_ids=starter_topic_ids,
            custom_topics=custom_topics,
            custom_feeds=custom_feeds,
        )
    except Exception as exc:
        logger.warning("Invalid recipient profile %s: %s", profile_id, exc)
        return None


def _filter_profiles_by_recipient(
    profiles: list[RecipientProfile],
    recipient_filter: str | None,
) -> list[RecipientProfile]:
    if not recipient_filter:
        return list(profiles)
    target = recipient_filter.strip().lower()
    return [
        p
        for p in profiles
        if p.id.lower() == target or p.email_address.lower() == target
    ]


def load_profiles_from_file(
    profiles_path: Path,
    global_config: dict[str, Any] | None = None,
    *,
    include_disabled: bool = False,
) -> list[RecipientProfile]:
    """Load and validate RecipientProfiles from a JSON file (list or single object)."""
    data = json.loads(profiles_path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = [data]
    else:
        raise ValueError(
            f"Expected JSON list or object in {profiles_path}, got {type(data).__name__}"
        )

    cfg = global_config or {}
    profiles: list[RecipientProfile] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            logger.warning("Skipping non-object profile entry #%d in %s", idx, profiles_path)
            continue
        profile = _parse_recipient_dict(
            item,
            cfg,
            f"profile_{idx}",
            include_disabled=include_disabled,
        )
        if profile is not None:
            profiles.append(profile)
    return profiles


def discover_recipient_profiles(
    config_path: Path | None,
    global_config: dict[str, Any],
    recipient_filter: str | None = None,
) -> list[RecipientProfile]:
    """Load active RecipientProfiles from RECIPIENTS_JSON, recipients.json, or config fallback."""
    profiles: list[RecipientProfile] = []
    source_loaded = False

    # 1. RECIPIENTS_JSON environment variable
    env_recipients = os.environ.get("RECIPIENTS_JSON", "").strip()
    if env_recipients:
        try:
            parsed = json.loads(env_recipients)
            items = parsed if isinstance(parsed, list) else [parsed]
            source_loaded = True
            for idx, item in enumerate(items, start=1):
                if isinstance(item, dict):
                    profile = _parse_recipient_dict(item, global_config, f"env_profile_{idx}")
                    if profile is not None:
                        profiles.append(profile)
        except Exception as exc:
            logger.warning("Failed to parse RECIPIENTS_JSON env var: %s", exc)

    # 2. Local recipients.json file next to config_path (or CWD)
    if not source_loaded:
        raw_candidates: list[Path] = []
        if config_path is not None:
            raw_candidates.append(config_path.resolve().parent / "recipients.json")
        raw_candidates.append(Path.cwd() / "recipients.json")

        candidates: list[Path] = []
        seen_paths: set[Path] = set()
        for candidate in raw_candidates:
            resolved = candidate.resolve()
            if resolved not in seen_paths:
                seen_paths.add(resolved)
                candidates.append(resolved)

        for recipients_file in candidates:
            if recipients_file.exists() and recipients_file.is_file():
                try:
                    data = json.loads(recipients_file.read_text(encoding="utf-8"))
                    items = data if isinstance(data, list) else [data]
                    source_loaded = True
                    for idx, item in enumerate(items, start=1):
                        if isinstance(item, dict):
                            profile = _parse_recipient_dict(item, global_config, f"profile_{idx}")
                            if profile is not None:
                                profiles.append(profile)
                    break
                except Exception as exc:
                    logger.warning("Could not parse %s: %s", recipients_file, exc)

    # 3. Single-recipient fallback in global_config (e.g. config.json / config.example.json)
    if not source_loaded and global_config:
        email_section = global_config.get("email")
        email_dict = email_section if isinstance(email_section, dict) else {}
        fallback_email = email_dict.get("recipient")
        if fallback_email or global_config.get("topics") or global_config.get("rss_feeds"):
            synthetic = {
                "id": "default",
                "email_address": fallback_email or "default@example.com",
                "topics": global_config.get("topics", []),
                "rss_feeds": global_config.get("rss_feeds", []),
                "subject_prefix": email_dict.get("subject_prefix", "[Daily Digest]"),
                "lookback_hours": global_config.get("lookback_hours", 36),
                "max_highlights": global_config.get("max_highlights", 8),
            }
            profile = _parse_recipient_dict(synthetic, global_config, "default")
            if profile is not None:
                profiles.append(profile)

    return _filter_profiles_by_recipient(profiles, recipient_filter)


def build_singleton_clusters(articles: list[RawArticle]) -> list[StoryCluster]:
    """Wrap each unique normalized article into a 1-to-1 StoryCluster (Milestone 1 hook)."""
    clusters: list[StoryCluster] = []
    seen_canonical: set[str] = set()
    for article in articles:
        if article.canonical_url in seen_canonical:
            continue
        seen_canonical.add(article.canonical_url)
        topic = next(
            (hint.strip() for hint in article.topic_hints if hint and hint.strip()),
            "General",
        )
        clusters.append(
            StoryCluster(
                cluster_id=f"cluster-{article.article_id}",
                canonical_title=article.title,
                topic=topic,
                articles=[article],
            )
        )
    return clusters


def _tokenize_text(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


_significant_topic_words = significant_topic_words


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    return float(sum(a * b for a, b in zip(vec_a, vec_b, strict=True)))


def _article_matches_topics(
    article: RawArticle,
    topics: list[str],
    *,
    article_embedding: list[float] | None = None,
    topic_embeddings: dict[str, list[float]] | None = None,
    similarity_threshold: float = 0.62,
) -> bool:
    if not topics:
        return True

    # Match strictly against actual article content (never article.source or topic_hints)
    haystack = " ".join(
        part.lower()
        for part in (
            article.title,
            article.snippet,
            (article.full_text or "")[:600],
        )
        if part
    )
    haystack_tokens = _tokenize_text(haystack)

    for topic in topics:
        topic_lower = topic.strip().lower()
        if not topic_lower:
            continue
        if topic_lower in haystack:
            return True
        sig_words = _significant_topic_words(topic_lower)
        if sig_words:
            hits = sum(1 for word in sig_words if word in haystack_tokens)
            required = 1 if len(sig_words) == 1 else max(2, (len(sig_words) + 1) // 2)
            if hits >= required:
                return True
        if article_embedding and topic_embeddings:
            topic_emb = topic_embeddings.get(topic_lower)
            if (
                topic_emb
                and _cosine_similarity(article_embedding, topic_emb) >= similarity_threshold
            ):
                return True
    return False


def filter_clusters_for_recipient(
    clusters: list[StoryCluster],
    profile: RecipientProfile,
    *,
    feed_url_to_source: dict[str, str] | None = None,
    article_embeddings_by_id: dict[str, list[float]] | None = None,
    topic_embeddings: dict[str, list[float]] | None = None,
    topic_similarity_threshold: float = 0.62,
) -> list[StoryCluster]:
    """Select clusters whose articles match the recipient's lookback window, feeds, or topics."""
    source_rules: dict[str, RssFeedConfig] = {}

    def _register_rule(source_key: str, feed: RssFeedConfig) -> None:
        if not source_key:
            return
        existing_rule = source_rules.get(source_key)
        source_rules[source_key] = (
            feed if existing_rule is None else merge_feed_configs(existing_rule, feed)
        )

    for feed in profile.rss_feeds:
        _register_rule(feed.name.strip().lower(), feed)
        if feed_url_to_source:
            pooled_source = feed_url_to_source.get(normalize_url(feed.url))
            if pooled_source:
                _register_rule(pooled_source.strip().lower(), feed)

    per_source_counts: dict[str, int] = {}
    selected: list[StoryCluster] = []
    for cluster in clusters:
        in_window = [
            article
            for article in cluster.articles
            if within_lookback(article.published_at, profile.lookback_hours)
        ]
        if not in_window:
            continue

        matched = False
        matched_source_key: str | None = None
        for article in in_window:
            source_key = article.source.strip().lower()
            feed_rule = source_rules.get(source_key)
            if feed_rule is not None:
                if (
                    feed_rule.max_items is not None
                    and per_source_counts.get(source_key, 0) >= feed_rule.max_items
                ):
                    continue
                if matches_feed_keywords(
                    article.title, article.snippet, feed_rule.include_keywords
                ):
                    matched = True
                    matched_source_key = source_key
                    break
            art_emb = (
                article_embeddings_by_id.get(article.article_id)
                if article_embeddings_by_id
                else None
            )
            if not art_emb and cluster.embedding:
                art_emb = cluster.embedding
            if _article_matches_topics(
                article,
                profile.topics,
                article_embedding=art_emb,
                topic_embeddings=topic_embeddings,
                similarity_threshold=topic_similarity_threshold,
            ):
                matched = True
                break
        if matched:
            if matched_source_key is not None:
                per_source_counts[matched_source_key] = (
                    per_source_counts.get(matched_source_key, 0) + 1
                )
            if len(in_window) == len(cluster.articles):
                selected.append(cluster)
            else:
                selected.append(cluster.model_copy(update={"articles": in_window}))

    ranked = rank_clusters_for_recipient(
        selected,
        profile,
        article_embeddings_by_id=article_embeddings_by_id,
        topic_embeddings=topic_embeddings,
    )
    return ranked[:MAX_CLUSTERS_PER_RECIPIENT]


def rank_clusters_for_recipient(
    clusters: list[StoryCluster],
    profile: RecipientProfile,
    *,
    article_embeddings_by_id: dict[str, list[float]] | None = None,
    topic_embeddings: dict[str, list[float]] | None = None,
) -> list[StoryCluster]:
    """Deterministically rank clusters by signal, URL directness, richness, similarity, recency."""
    norm_topics = [t.strip().lower() for t in profile.topics if t.strip()]

    def _cluster_sort_key(cluster: StoryCluster) -> tuple[int, int, int, float, float, str]:
        is_high_signal = 1 if (cluster.is_developing_story or len(cluster.articles) >= 2) else 0
        has_direct = (
            1 if any(not is_google_news_article_url(a.url) for a in cluster.articles) else 0
        )
        has_full_text = any(bool((a.full_text or "").strip()) for a in cluster.articles)
        max_snippet_len = max(
            (len((a.snippet or "").strip()) for a in cluster.articles),
            default=0,
        )
        if has_full_text:
            richness_tier = 3
        elif max_snippet_len >= 180:
            richness_tier = 2
        elif max_snippet_len > 0:
            richness_tier = 1
        else:
            richness_tier = 0

        max_sim = 0.0
        if topic_embeddings and norm_topics:
            for article in cluster.articles:
                art_emb = (
                    article_embeddings_by_id.get(article.article_id)
                    if article_embeddings_by_id
                    else None
                )
                if not art_emb and cluster.embedding:
                    art_emb = cluster.embedding
                if not art_emb:
                    continue
                for topic_key in norm_topics:
                    topic_vec = topic_embeddings.get(topic_key)
                    if topic_vec:
                        sim = _cosine_similarity(art_emb, topic_vec)
                        if sim > max_sim:
                            max_sim = sim

        newest_ts = max(
            (_article_sort_timestamp(a) for a in cluster.articles),
            default=float("-inf"),
        )
        return (
            -is_high_signal,
            -has_direct,
            -richness_tier,
            -max_sim,
            -newest_ts,
            cluster.cluster_id,
        )

    return sorted(clusters, key=_cluster_sort_key)


def select_articles_for_enrichment(
    clusters: list[StoryCluster],
    *,
    char_threshold: int,
    max_candidates: int,
    already_cached_urls: set[str] | frozenset[str],
    max_clusters: int | None = None,
) -> tuple[list[RawArticle], int]:
    """Select uncached scrapeable thin-snippet articles across top ranked clusters.

    Walks clusters in ranked order selecting 1 lead candidate per cluster before considering
    secondary articles from the same cluster, deduplicating by canonical_url.
    Returns `(selected_articles, skipped_gnews_count)`.
    """
    if max_candidates <= 0 or not clusters:
        return [], 0

    normalized_cached = {normalize_url(u) for u in already_cached_urls if u and u.strip()}
    scoped_clusters = clusters[:max_clusters] if max_clusters is not None else clusters

    def _candidate_score(article: RawArticle) -> tuple[int, int, float, str]:
        snip_len = len((article.snippet or "").strip())
        return (
            0 if snip_len > 0 else 1,
            -snip_len,
            -_article_sort_timestamp(article),
            article.article_id,
        )

    per_cluster_eligible: list[list[RawArticle]] = []
    skipped_gnews = 0
    for cluster in scoped_clusters:
        eligible: list[RawArticle] = []
        for article in cluster.articles:
            if (article.full_text or "").strip():
                continue
            if len((article.snippet or "").strip()) >= char_threshold:
                continue
            if is_google_news_article_url(article.url):
                skipped_gnews += 1
                continue
            canon = normalize_url(article.canonical_url or article.url)
            if canon in normalized_cached:
                continue
            eligible.append(article)
        if eligible:
            eligible.sort(key=_candidate_score)
            per_cluster_eligible.append(eligible)

    selected: list[RawArticle] = []
    seen_canon: set[str] = set()
    round_idx = 0
    while len(selected) < max_candidates:
        progressed = False
        for eligible in per_cluster_eligible:
            if round_idx >= len(eligible):
                continue
            article = eligible[round_idx]
            canon = normalize_url(article.canonical_url or article.url)
            if canon in seen_canon:
                progressed = True
                continue
            seen_canon.add(canon)
            selected.append(article)
            progressed = True
            if len(selected) >= max_candidates:
                break
        if not progressed:
            break
        round_idx += 1

    return selected, skipped_gnews


def _apply_full_text_map(
    clusters: list[StoryCluster],
    text_by_canon: dict[str, str | None],
) -> tuple[list[StoryCluster], int]:
    """Return updated StoryCluster copies applying any non-empty cached full_text values."""
    updated_clusters: list[StoryCluster] = []
    hits = 0
    for cluster in clusters:
        changed = False
        new_articles: list[RawArticle] = []
        for article in cluster.articles:
            if (article.full_text or "").strip():
                new_articles.append(article)
                continue
            canon = normalize_url(article.canonical_url or article.url)
            cached = text_by_canon.get(canon)
            if cached and cached.strip():
                new_articles.append(article.model_copy(update={"full_text": cached}))
                hits += 1
                changed = True
            else:
                new_articles.append(article)
        if changed:
            updated_clusters.append(cluster.model_copy(update={"articles": new_articles}))
        else:
            updated_clusters.append(cluster)
    return updated_clusters, hits


async def enrich_recipient_clusters(
    clusters: list[StoryCluster],
    profile: RecipientProfile,
    settings: Settings,
    budget: RunBudgetTracker,
    enriched_text_cache: dict[str, str | None],
    *,
    extract_fn: Callable[..., Awaitable[str | None]] = extract_article_text,
) -> list[StoryCluster]:
    """Stage 4.5: concurrently enrich thin-snippet top clusters under shared budget & cache."""
    if not clusters:
        return clusters

    tracer = get_tracer()
    with tracer.start_as_current_span("recipient.enrich") as enrich_span:
        enrich_span.set_attribute("recipient_id", profile.id)

        # 1. Apply any positive cache hits without spending scrape budget
        working_clusters, cache_hits = _apply_full_text_map(clusters, enriched_text_cache)

        # 2. Select uncached scrapeable candidates across top ranked clusters
        remaining_scrape_budget = max(0, budget.max_scrapes - budget.scrape_calls)
        max_candidates = min(
            settings.pre_synthesis_max_scrapes_per_recipient,
            remaining_scrape_budget,
        )
        max_clusters = max(profile.max_highlights * 2, 12)
        candidates, skipped_gnews = select_articles_for_enrichment(
            working_clusters,
            char_threshold=settings.pre_synthesis_enrich_char_threshold,
            max_candidates=max_candidates,
            already_cached_urls=set(enriched_text_cache.keys()),
            max_clusters=max_clusters,
        )

        attempted = 0
        succeeded = 0
        new_texts: dict[str, str | None] = {}

        if candidates:
            sig = inspect.signature(extract_fn)
            accepts_var_kw = any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
            )
            supports_client = accepts_var_kw or "client" in sig.parameters
            supports_timeout = accepts_var_kw or "timeout" in sig.parameters

            semaphore = asyncio.Semaphore(max(1, settings.pre_synthesis_scrape_concurrency))

            async with httpx.AsyncClient(
                timeout=settings.pre_synthesis_article_timeout_seconds,
                follow_redirects=False,
            ) as shared_client:

                async def _fetch_one(article: RawArticle) -> tuple[str, str | None, bool]:
                    canon = normalize_url(article.canonical_url or article.url)
                    async with semaphore:
                        if not budget.can_scrape():
                            return canon, None, False
                        try:
                            budget.consume_scrape()
                        except BudgetExceededError:
                            return canon, None, False

                        kwargs: dict[str, Any] = {}
                        if supports_client:
                            kwargs["client"] = shared_client
                        if supports_timeout:
                            kwargs["timeout"] = settings.pre_synthesis_article_timeout_seconds
                        try:
                            extracted = await extract_fn(article.url, 4000, **kwargs)
                        except Exception as exc:
                            logger.debug(
                                "Stage 4.5 extraction failed for %s: %s", article.url, exc
                            )
                            return canon, None, True
                        cleaned = extracted.strip() if isinstance(extracted, str) else ""
                        return canon, (cleaned or None), True

                tasks = [asyncio.create_task(_fetch_one(art)) for art in candidates]
                done, pending = await asyncio.wait(
                    tasks,
                    timeout=settings.pre_synthesis_enrich_timeout_seconds,
                )
                if pending:
                    logger.warning(
                        "Stage 4.5 enrichment timeout (%.1fs) for %s: cancelling %d pending "
                        "fetch(es) and keeping %d completed result(s)",
                        settings.pre_synthesis_enrich_timeout_seconds,
                        profile.id,
                        len(pending),
                        len(done),
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)

                for task in done:
                    try:
                        canon, text, did_attempt = task.result()
                    except BaseException as exc:
                        logger.debug("Stage 4.5 task raised unexpected error: %s", exc)
                        continue
                    if not did_attempt:
                        continue
                    attempted += 1
                    enriched_text_cache[canon] = text
                    if text:
                        succeeded += 1
                        new_texts[canon] = text

            if new_texts:
                working_clusters, _ = _apply_full_text_map(working_clusters, new_texts)

        remaining_after = max(0, budget.max_scrapes - budget.scrape_calls)
        enrich_span.set_attribute("cache_hits", cache_hits)
        enrich_span.set_attribute("attempted", attempted)
        enrich_span.set_attribute("succeeded", succeeded)
        enrich_span.set_attribute("skipped_gnews", skipped_gnews)
        enrich_span.set_attribute("remaining_scrape_budget", remaining_after)

        logger.info(
            "Stage 4.5 enrichment complete for %s: cache_hits=%d, attempted=%d, "
            "succeeded=%d, skipped_gnews=%d, remaining_scrape_budget=%d",
            profile.id,
            cache_hits,
            attempted,
            succeeded,
            skipped_gnews,
            remaining_after,
        )
        return working_clusters


def _format_articles_for_console(articles: list[RawArticle]) -> str:
    lines = [f"Found {len(articles)} normalized article(s):\n"]
    for idx, article in enumerate(articles, start=1):
        date_str = (
            article.published_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
            if article.published_at
            else "unknown date"
        )
        preview = article.snippet[:200] + ("..." if len(article.snippet) > 200 else "")
        lines.extend(
            [
                f"{idx}. [{article.article_id}] {article.title}",
                f"   Source: {article.source} ({article.discovered_via})",
                f"   Date:   {date_str}",
                f"   URL:    {article.url}",
                f"   Snippet: {preview}",
                "",
            ]
        )
    return "\n".join(lines)


async def run_editorial_loop(
    profile: RecipientProfile,
    clusters: list[StoryCluster],
    seen_urls: set[str],
    settings: Settings,
    budget: RunBudgetTracker,
    *,
    enable_critic: bool = True,
) -> EditorialResult:
    """Execute the bounded Synthesis -> Deterministic Verifier -> Critic editorial loop."""
    tracer = get_tracer()
    allowed_articles = [article for cluster in clusters for article in cluster.articles]
    normalized_seen = normalize_seen_urls(seen_urls)
    unseen_articles = [
        article
        for article in allowed_articles
        if article.canonical_url not in normalized_seen
        and normalize_url(article.url) not in normalized_seen
        and article.url not in normalized_seen
    ]

    if not unseen_articles:
        empty_draft = build_fallback_draft(
            [], profile.topics, max_highlights=profile.max_highlights
        )
        with tracer.start_as_current_span("verifier.deterministic") as ver_span:
            ver_span.set_attribute("recipient_id", profile.id)
            ver_span.set_attribute("attempt", 0)
            verification = verify_digest_draft(
                empty_draft,
                [],
                seen_urls,
                profile.topics,
                max_highlights=profile.max_highlights,
            )
            ver_span.set_attribute("passed", verification.passed)
            ver_span.set_attribute("error_count", len(verification.errors))
        return EditorialResult(
            draft=empty_draft,
            revisions=0,
            verification=verification,
            critic_verdict=None,
            used_fallback=True,
        )

    max_revisions = settings.max_critic_revisions if enable_critic else 0
    revision_feedback: str | None = None
    best_verified_draft: DigestDraft | None = None
    best_verified_verdict: CriticVerdict | None = None
    best_verified_score: tuple[bool, int, int, int] | None = None
    last_draft: DigestDraft | None = None
    last_verdict: CriticVerdict | None = None
    revisions_used = 0

    for attempt in range(max_revisions + 1):
        if not budget.can_call_llm():
            logger.warning(
                "LLM budget exhausted before synthesis attempt %d for %s", attempt, profile.id
            )
            break

        if attempt > 0:
            revisions_used = attempt

        try:
            with tracer.start_as_current_span("agent.synthesis") as syn_span:
                syn_span.set_attribute("recipient_id", profile.id)
                syn_span.set_attribute("attempt", attempt + 1)
                syn_span.set_attribute("model", settings.synthesis_model)
                draft, _ = await run_synthesis(
                    clusters,
                    profile.topics,
                    settings,
                    budget,
                    max_highlights=profile.max_highlights,
                    seen_urls=seen_urls,
                    revision_feedback=revision_feedback,
                )
                syn_span.set_attribute("highlight_count", len(draft.highlights))
            last_draft = draft
        except BudgetExceededError as exc:
            logger.warning("Synthesis hit budget limit for %s: %s", profile.id, exc)
            break
        except Exception as exc:
            logger.warning(
                "Synthesis attempt %d failed for %s: %s", attempt + 1, profile.id, exc
            )
            revision_feedback = f"Previous synthesis failed with error: {exc}"
            continue

        with tracer.start_as_current_span("verifier.deterministic") as ver_span:
            ver_span.set_attribute("recipient_id", profile.id)
            ver_span.set_attribute("attempt", attempt + 1)
            verification = verify_digest_draft(
                draft,
                allowed_articles,
                seen_urls,
                profile.topics,
                max_highlights=profile.max_highlights,
            )
            ver_span.set_attribute("passed", verification.passed)
            ver_span.set_attribute("error_count", len(verification.errors))

        if not verification.passed:
            logger.info(
                "Deterministic verifier rejected draft (attempt %d) for %s: %s",
                attempt + 1,
                profile.id,
                "; ".join(verification.errors[:3]),
            )
            error_bullets = "\n".join(f"- {err}" for err in verification.errors)
            revision_feedback = (
                "Deterministic grounding verification failed (do NOT repeat these errors):\n"
                f"{error_bullets}"
            )
            continue

        if not enable_critic:
            best_verified_draft = draft
            best_verified_verdict = None
            break

        # Short-circuit Critic when budget is exhausted after deterministic check passes
        if not budget.can_call_llm():
            best_verified_draft = draft
            best_verified_verdict = None
            logger.warning(
                "Skipping Critic for %s because LLM budget is exhausted; using verified draft",
                profile.id,
            )
            break

        try:
            with tracer.start_as_current_span("agent.critic") as crit_span:
                crit_span.set_attribute("recipient_id", profile.id)
                crit_span.set_attribute("attempt", attempt + 1)
                crit_span.set_attribute("model", settings.critic_model)
                verdict, _ = await run_critic(
                    draft, clusters, profile.topics, settings, budget
                )
                crit_span.set_attribute("approved", verdict.approved)
                crit_span.set_attribute("faithfulness_score", verdict.faithfulness_score)
                crit_span.set_attribute("relevance_score", verdict.relevance_score)
                crit_span.set_attribute(
                    "information_density_score", verdict.information_density_score
                )
            last_verdict = verdict
        except BudgetExceededError as exc:
            best_verified_draft = draft
            best_verified_verdict = None
            logger.warning(
                "Critic hit budget limit for %s (%s); proceeding with verified draft",
                profile.id,
                exc,
            )
            break
        except Exception as exc:
            best_verified_draft = draft
            best_verified_verdict = None
            logger.warning(
                "Critic failed for %s (%s); proceeding with deterministically verified draft",
                profile.id,
                exc,
            )
            break

        current_score = (
            verdict.approved,
            verdict.faithfulness_score,
            verdict.relevance_score,
            verdict.information_density_score,
        )
        if best_verified_score is None or current_score >= best_verified_score:
            best_verified_draft = draft
            best_verified_verdict = verdict
            best_verified_score = current_score

        if verdict.approved:
            logger.info(
                "Critic approved draft for %s on attempt %d "
                "(faithfulness=%d, relevance=%d, density=%d)",
                profile.id,
                attempt + 1,
                verdict.faithfulness_score,
                verdict.relevance_score,
                verdict.information_density_score,
            )
            break

        logger.info(
            "Critic requested revision for %s "
            "(attempt %d, faithfulness=%d, relevance=%d, density=%d): %s",
            profile.id,
            attempt + 1,
            verdict.faithfulness_score,
            verdict.relevance_score,
            verdict.information_density_score,
            verdict.revision_instructions[:200],
        )
        issue_lines = "\n".join(f"- {issue}" for issue in verdict.issues)
        revision_feedback = (
            f"Critic audit rejected previous draft "
            f"(faithfulness={verdict.faithfulness_score}/5, "
            f"relevance={verdict.relevance_score}/5, "
            f"information_density={verdict.information_density_score}/5).\n"
            f"Issues:\n{issue_lines}\n"
            f"Revision instructions: {verdict.revision_instructions}"
        )

    # Hard post-loop grounding guarantee: NEVER emit an ungrounded or stale URL
    used_fallback = False
    final_draft = best_verified_draft or last_draft
    if final_draft is None:
        final_draft = build_fallback_draft(
            unseen_articles, profile.topics, max_highlights=profile.max_highlights
        )
        used_fallback = True
    else:
        final_check = verify_digest_draft(
            final_draft,
            allowed_articles,
            seen_urls,
            profile.topics,
            max_highlights=profile.max_highlights,
        )
        if not final_check.passed:
            logger.warning(
                "Final draft for %s failed grounding after max revisions; sanitizing citations",
                profile.id,
            )
            sanitized = sanitize_draft_grounding(
                final_draft,
                allowed_articles,
                seen_urls,
                topics=profile.topics,
                max_highlights=profile.max_highlights,
            )
            sanitized_check = verify_digest_draft(
                sanitized,
                allowed_articles,
                seen_urls,
                profile.topics,
                max_highlights=profile.max_highlights,
            )
            if sanitized_check.passed and (sanitized.highlights or not final_draft.highlights):
                final_draft = sanitized
            else:
                logger.warning(
                    "Sanitized draft empty/invalid for %s; falling back to deterministic draft",
                    profile.id,
                )
                final_draft = build_fallback_draft(
                    unseen_articles, profile.topics, max_highlights=profile.max_highlights
                )
                used_fallback = True

    final_draft = final_draft.with_sanitized_content(
        quiet_topics=compute_quiet_topics(profile.topics, final_draft.highlights)
    )
    final_verification = verify_digest_draft(
        final_draft,
        allowed_articles,
        seen_urls,
        profile.topics,
        max_highlights=profile.max_highlights,
    )
    selected_verdict = best_verified_verdict if best_verified_draft is not None else last_verdict
    if used_fallback:
        selected_verdict = None
    return EditorialResult(
        draft=final_draft,
        revisions=revisions_used,
        verification=final_verification,
        critic_verdict=selected_verdict,
        used_fallback=used_fallback,
    )


def _merge_config_into_settings(settings: Settings, global_config: dict[str, Any]) -> Settings:
    """Apply non-secret defaults from legacy JSON config only for fields not explicitly set."""
    explicit_fields = settings.model_fields_set
    updates: dict[str, Any] = {}
    email_cfg = global_config.get("email")
    if isinstance(email_cfg, dict):
        if (
            "smtp_sender" not in explicit_fields
            and not settings.smtp_sender
            and email_cfg.get("sender")
        ):
            updates["smtp_sender"] = str(email_cfg["sender"]).strip()
        if "smtp_host" not in explicit_fields and email_cfg.get("smtp_host"):
            updates["smtp_host"] = str(email_cfg["smtp_host"]).strip()
        if "smtp_port" not in explicit_fields and email_cfg.get("smtp_port") is not None:
            try:
                parsed_port = int(email_cfg["smtp_port"])
                if 1 <= parsed_port <= 65535:
                    updates["smtp_port"] = parsed_port
                else:
                    logger.warning(
                        "Ignoring out-of-range smtp_port in config: %r",
                        email_cfg["smtp_port"],
                    )
            except (TypeError, ValueError):
                logger.warning(
                    "Ignoring invalid smtp_port in config: %r",
                    email_cfg["smtp_port"],
                )

    cfg_model = global_config.get("gemini_model")
    if isinstance(cfg_model, str) and cfg_model.strip():
        model_name = cfg_model.strip()
        if "research_model" not in explicit_fields:
            updates["research_model"] = model_name
        if "synthesis_model" not in explicit_fields:
            updates["synthesis_model"] = model_name
        if "critic_model" not in explicit_fields:
            updates["critic_model"] = model_name

    return settings.model_copy(update=updates) if updates else settings


def _collect_sent_articles_and_clusters(
    draft: DigestDraft,
    recipient_clusters: list[StoryCluster],
    clusters_by_id: dict[str, StoryCluster],
) -> tuple[list[RawArticle], dict[str, str], dict[str, StoryCluster]]:
    """Map delivered digest citations back to source articles and clusters for persistence."""
    article_to_cluster_id: dict[str, str] = {}
    url_to_article: dict[str, RawArticle] = {}
    id_to_article: dict[str, RawArticle] = {}

    for cluster in recipient_clusters:
        full_cluster = clusters_by_id.get(cluster.cluster_id, cluster)
        for article in full_cluster.articles:
            article_to_cluster_id[article.article_id] = full_cluster.cluster_id
            id_to_article[article.article_id] = article
            url_to_article[normalize_url(article.canonical_url or article.url)] = article
            url_to_article[normalize_url(article.url)] = article

    sent_articles_by_id: dict[str, RawArticle] = {}
    cluster_ids_for_articles: dict[str, str] = {}
    saved_clusters: dict[str, StoryCluster] = {}

    for highlight in draft.highlights:
        matched_cluster_ids: set[str] = set()
        for citation in highlight.citations:
            matched_article = id_to_article.get(citation.article_id)
            if matched_article is None:
                matched_article = url_to_article.get(normalize_url(citation.url))
            if matched_article is None:
                continue

            sent_articles_by_id[matched_article.article_id] = matched_article
            cid = article_to_cluster_id.get(matched_article.article_id, "")
            if cid:
                cluster_ids_for_articles[matched_article.article_id] = cid
                matched_cluster_ids.add(cid)

        for cid in matched_cluster_ids:
            matched_cluster = clusters_by_id.get(cid)
            if matched_cluster is None:
                continue
            for sibling in matched_cluster.articles:
                sent_articles_by_id[sibling.article_id] = sibling
                cluster_ids_for_articles[sibling.article_id] = cid
            if cid not in saved_clusters:
                saved_clusters[cid] = matched_cluster.model_copy(
                    update={"summary": highlight.summary.strip()}
                )

    return list(sent_articles_by_id.values()), cluster_ids_for_articles, saved_clusters


async def close_memory_store(store: MemoryStore) -> None:
    """Close a MemoryStore asynchronously if it defines `aclose()`, else synchronously."""
    aclose_fn = getattr(store, "aclose", None)
    if callable(aclose_fn):
        result = aclose_fn()
        if inspect.isawaitable(result):
            await result
        return
    close_fn = getattr(store, "close", None)
    if callable(close_fn):
        close_fn()


def _article_sort_timestamp(article: RawArticle) -> float:
    if article.published_at is None:
        return float("-inf")
    dt = (
        article.published_at.replace(tzinfo=UTC)
        if article.published_at.tzinfo is None
        else article.published_at.astimezone(UTC)
    )
    return dt.timestamp()


def _effective_lookback_hours(profile: RecipientProfile) -> int:
    if profile.cadence == "daily":
        return profile.lookback_hours
    return max(profile.lookback_hours, lookback_hours_for_cadence(profile.cadence))


def _merge_research_corpus(
    corpus: dict[str, RawArticle],
    updated_articles: list[RawArticle],
) -> None:
    for article in updated_articles:
        existing = corpus.get(article.article_id)
        if existing is None:
            corpus[article.article_id] = article
            continue
        merged_hints = list(existing.topic_hints)
        seen_hints = {h.strip().lower() for h in merged_hints if h.strip()}
        for hint in article.topic_hints:
            cleaned = hint.strip()
            if cleaned and cleaned.lower() not in seen_hints:
                seen_hints.add(cleaned.lower())
                merged_hints.append(cleaned)
        best_full_text = existing.full_text or article.full_text
        best_snippet = (
            article.snippet if len(article.snippet) > len(existing.snippet) else existing.snippet
        )
        corpus[article.article_id] = existing.model_copy(
            update={
                "full_text": best_full_text,
                "snippet": best_snippet,
                "topic_hints": merged_hints,
            }
        )


async def _run_batched_research(
    rss_articles: list[RawArticle],
    pooled_topics: list[str],
    max_lookback: int,
    settings: Settings,
    budget: RunBudgetTracker,
    *,
    globally_seen_urls: set[str],
) -> list[RawArticle]:
    """Run ResearchAgent in fair topic batches so large multi-user topic pools do not starve."""
    batch_size = max(1, settings.research_topics_per_batch)
    if len(pooled_topics) <= batch_size:
        articles, _ = await run_research_stage(
            rss_articles,
            pooled_topics,
            max_lookback,
            settings,
            budget,
            seen_urls=globally_seen_urls,
        )
        return articles

    batches = [
        pooled_topics[idx : idx + batch_size]
        for idx in range(0, len(pooled_topics), batch_size)
    ]
    corpus: dict[str, RawArticle] = {
        article.article_id: article.model_copy(deep=True)
        for article in rss_articles
    }

    for batch_idx, batch_topics in enumerate(batches):
        if not budget.can_call_llm():
            logger.warning(
                "LLM budget exhausted before research batch %d/%d",
                batch_idx + 1,
                len(batches),
            )
            break

        remaining_batches = len(batches) - batch_idx
        rem_searches = max(0, budget.max_searches - budget.search_calls)
        rem_scrapes = max(0, budget.max_scrapes - budget.scrape_calls)
        batch_search_cap = (
            min(
                settings.research_max_searches_per_batch,
                max(1, rem_searches // remaining_batches),
            )
            if rem_searches > 0
            else 0
        )
        batch_scrape_cap = (
            min(
                settings.research_max_scrapes_per_batch,
                max(1, rem_scrapes // remaining_batches),
            )
            if rem_scrapes > 0
            else 0
        )

        logger.info(
            "Stage 3 research batch %d/%d (%d topic(s), max_searches=%d, max_scrapes=%d)",
            batch_idx + 1,
            len(batches),
            len(batch_topics),
            batch_search_cap,
            batch_scrape_cap,
        )
        batch_articles, _ = await run_research_stage(
            list(corpus.values()),
            batch_topics,
            max_lookback,
            settings,
            budget,
            seen_urls=globally_seen_urls,
            max_searches_for_batch=batch_search_cap,
            max_scrapes_for_batch=batch_scrape_cap,
        )
        _merge_research_corpus(corpus, batch_articles)

    return list(corpus.values())


def _build_footer_links_and_headers(
    profile: RecipientProfile,
    settings: Settings,
    base_dir: Path,
) -> tuple[str | None, str | None, str | None, dict[str, str] | None]:
    base_url = settings.public_web_base_url.strip().rstrip("/")
    signing_secret = settings.resolve_web_signing_secret(base_dir=base_dir)
    if base_url and signing_secret and is_valid_http_url(base_url):
        manage_url = f"{base_url}/dashboard"
        unsub_token = create_unsubscribe_token(signing_secret, profile.id, profile.email_address)
        unsubscribe_url = f"{base_url}/unsubscribe/{unsub_token}"
        extra_headers = {
            "List-Unsubscribe": f"<{unsubscribe_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
        return manage_url, unsubscribe_url, None, extra_headers

    clean_sender = settings.smtp_sender.strip()
    if clean_sender and EMAIL_REGEX.match(clean_sender):
        return (
            None,
            None,
            clean_sender,
            {"List-Unsubscribe": f"<mailto:{clean_sender}?subject=Unsubscribe>"},
        )
    return None, None, None, None


def _send_email_compat(
    sender_instance: EmailSender,
    profile: RecipientProfile,
    subject: str,
    plain_text: str,
    html_body: str,
    extra_headers: dict[str, str] | None,
) -> DeliveryReceipt:
    if extra_headers:
        sig = inspect.signature(sender_instance.send)
        if "extra_headers" in sig.parameters or any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in sig.parameters.values()
        ):
            return sender_instance.send(
                profile,
                subject,
                plain_text,
                html_body,
                extra_headers=extra_headers,
            )
    return sender_instance.send(profile, subject, plain_text, html_body)


def _filter_unseen_articles(
    articles: list[RawArticle],
    seen_urls: set[str],
) -> tuple[list[RawArticle], int]:
    normalized_seen = normalize_seen_urls(seen_urls)
    unseen: list[RawArticle] = []
    deduped = 0
    seen_canon: set[str] = set()
    for article in articles:
        canon = normalize_url(article.canonical_url or article.url)
        raw_norm = normalize_url(article.url)
        if (
            canon in normalized_seen
            or raw_norm in normalized_seen
            or article.url in normalized_seen
        ):
            if canon not in seen_canon:
                seen_canon.add(canon)
                deduped += 1
            continue
        unseen.append(article)
    return unseen, deduped


async def run_digest_pipeline(
    *,
    settings: Settings | None = None,
    config_path: Path | None = None,
    dry_run: bool = False,
    gather_only: bool = False,
    recipient_filter: str | None = None,
    ignore_cadence: bool = False,
    profiles: list[RecipientProfile] | None = None,
    email_sender: EmailSender | None = None,
    seen_urls: set[str] | None = None,
    memory_store: MemoryStore | None = None,
) -> tuple[list[tuple[RecipientProfile, DigestDraft, DeliveryReceipt]], RunMetrics]:
    """Execute the end-to-end async multi-agent digest pipeline."""
    run_id = uuid.uuid4().hex[:12]
    started_at = datetime.now(UTC)

    base_settings = settings or Settings()
    global_config = load_json_config(config_path)
    effective_settings = _merge_config_into_settings(base_settings, global_config)
    base_dir = config_path.resolve().parent if config_path is not None else Path.cwd()

    if not gather_only:
        effective_settings.apply_genai_env(base_dir=base_dir)

    store = memory_store if memory_store is not None else create_memory_store(effective_settings)
    owns_store = memory_store is None

    owned_telemetry: TelemetryHandle | None = None
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        owned_telemetry = init_telemetry(effective_settings)

    tracer = get_tracer()

    try:
        with (
            log_context(run_id=run_id),
            tracer.start_as_current_span("digest.run") as root_span,
        ):
            root_span.set_attribute("run_id", run_id)
            root_span.set_attribute("dry_run", dry_run)
            root_span.set_attribute("gather_only", gather_only)
            root_span.set_attribute("ignore_cadence", ignore_cadence)
            current_trace_id = get_current_trace_id()

            # Stage 1: Load active recipient profiles and cross-day memory upfront
            loaded_from_store = False
            if profiles is not None:
                candidate_profiles = _filter_profiles_by_recipient(profiles, recipient_filter)
            else:
                store_profiles = await store.load_active_profiles()
                if store_profiles:
                    loaded_from_store = True
                    candidate_profiles = _filter_profiles_by_recipient(
                        store_profiles, recipient_filter
                    )
                    logger.info(
                        "Stage 1: Loaded %d active profile(s) from %s",
                        len(candidate_profiles),
                        type(store).__name__,
                    )
                else:
                    candidate_profiles = discover_recipient_profiles(
                        config_path, global_config, recipient_filter
                    )
                    logger.info(
                        "Stage 1: Memory store has 0 active profiles; loaded %d from local config",
                        len(candidate_profiles),
                    )

            active_profiles = [
                profile
                for profile in candidate_profiles
                if is_profile_due(profile, now=started_at, ignore_cadence=ignore_cadence)
            ]
            skipped_cadence = len(candidate_profiles) - len(active_profiles)
            if skipped_cadence:
                logger.info(
                    "Stage 1: Skipped %d profile(s) not due under cadence/subscription status",
                    skipped_cadence,
                )

            root_span.set_attribute("recipient_count", len(active_profiles))

            budget = RunBudgetTracker(
                max_llm_calls=effective_settings.max_llm_calls_per_run,
                max_total_tokens=effective_settings.max_total_tokens_per_run,
                max_scrapes=effective_settings.max_article_scrapes_per_run,
                max_searches=effective_settings.max_search_calls_per_run,
            )

            if not active_profiles:
                logger.warning("No due active recipient profiles found to process.")
                metrics = RunMetrics(
                    run_id=run_id,
                    started_at=started_at,
                    finished_at=datetime.now(UTC),
                    trace_id=current_trace_id,
                )
                return [], metrics

            seen_urls_by_recipient = await store.get_seen_urls_by_recipient(
                [p.id for p in active_profiles],
                since_days=effective_settings.seen_url_window_days,
            )
            prior_clusters: list[PriorClusterRecord] = await store.get_recent_clusters(
                since_days=effective_settings.storyline_window_days
            )
            caller_seen_urls = normalize_seen_urls(seen_urls or set())
            effective_seen_by_recipient: dict[str, set[str]] = {
                profile.id: normalize_seen_urls(
                    seen_urls_by_recipient.get(profile.id, set()) | caller_seen_urls
                )
                for profile in active_profiles
            }
            globally_seen_urls = (
                set.intersection(*effective_seen_by_recipient.values())
                if effective_seen_by_recipient
                else set()
            )
            logger.info(
                "Stage 1 memory loaded: %d globally-seen URL(s) (%dd), %d prior cluster(s) (%dd)",
                len(globally_seen_urls),
                effective_settings.seen_url_window_days,
                len(prior_clusters),
                effective_settings.storyline_window_days,
            )

            # Stage 2: Resolve & pool unique RSS feeds and target topics across due recipients
            resolved_by_profile: dict[str, tuple[list[str], list[RssFeedConfig]]] = {}
            pooled_feeds: list[RssFeedConfig] = []
            pooled_index_by_url: dict[str, int] = {}
            feed_url_to_source: dict[str, str] = {}
            pooled_topics: list[str] = []
            seen_topics_lower: set[str] = set()

            blocked_feed_domains = effective_settings.parsed_blocked_feed_domains()
            for profile in active_profiles:
                prof_topics, raw_prof_feeds = resolve_profile_topics_and_feeds(profile)
                prof_feeds: list[RssFeedConfig] = []
                for feed in raw_prof_feeds:
                    if is_domain_blocked(feed.url, blocked_feed_domains):
                        logger.warning(
                            "Skipping blocked RSS feed domain for %s: %s",
                            profile.id,
                            feed.url,
                        )
                        continue
                    prof_feeds.append(feed)
                resolved_by_profile[profile.id] = (prof_topics, prof_feeds)
                for topic in prof_topics:
                    key = topic.strip().lower()
                    if key and key not in seen_topics_lower:
                        seen_topics_lower.add(key)
                        pooled_topics.append(topic.strip())
                for feed in prof_feeds:
                    norm_feed_url = normalize_url(feed.url)
                    existing_idx = pooled_index_by_url.get(norm_feed_url)
                    if existing_idx is None:
                        pooled_index_by_url[norm_feed_url] = len(pooled_feeds)
                        feed_url_to_source[norm_feed_url] = feed.name
                        pooled_feeds.append(feed)
                    else:
                        pooled_feeds[existing_idx] = merge_feed_configs(
                            pooled_feeds[existing_idx], feed
                        )

            max_lookback = max((_effective_lookback_hours(p) for p in active_profiles), default=36)
            max_per_feed = int(global_config.get("max_articles_per_source") or 15)

            with tracer.start_as_current_span("ingestion.rss") as rss_span:
                rss_span.set_attribute("feed_count", len(pooled_feeds))
                rss_span.set_attribute("lookback_hours", max_lookback)
                logger.info(
                    "Stage 2: Fetching %d unique RSS feed(s) for %d due recipient(s)",
                    len(pooled_feeds),
                    len(active_profiles),
                )
                rss_articles = await fetch_rss_feeds(
                    pooled_feeds,
                    lookback_hours=max_lookback,
                    max_per_feed=max_per_feed,
                )
                rss_span.set_attribute("articles_gathered", len(rss_articles))
                logger.info(
                    "Stage 2 complete: %d unique RSS article(s) gathered", len(rss_articles)
                )

            # Stage 3: Adaptive ADK ResearchAgent (batched across topics; skipped on --gather-only)
            if gather_only:
                all_articles = rss_articles
            else:
                with tracer.start_as_current_span("agent.research") as research_span:
                    research_span.set_attribute("topic_count", len(pooled_topics))
                    research_span.set_attribute("model", effective_settings.research_model)
                    logger.info(
                        "Stage 3: Running ADK ResearchAgent across %d topic(s)", len(pooled_topics)
                    )
                    all_articles = await _run_batched_research(
                        rss_articles,
                        pooled_topics,
                        max_lookback,
                        effective_settings,
                        budget,
                        globally_seen_urls=globally_seen_urls,
                    )
                    research_span.set_attribute("articles_total", len(all_articles))
                    research_span.set_attribute("scrapes_performed", budget.scrape_calls)
                    research_span.set_attribute("search_calls", budget.search_calls)

            # Stage 4: Pre-filter globally-seen URLs, coalesce same-day duplicates, and embed once
            with tracer.start_as_current_span("memory.embed_and_cluster") as cluster_span:
                unseen_candidates, exact_seen_deduped = _filter_unseen_articles(
                    all_articles, globally_seen_urls
                )
                grouped_unseen: dict[str, list[RawArticle]] = {}
                for article in unseen_candidates:
                    canon = normalize_url(article.canonical_url or article.url)
                    grouped_unseen.setdefault(canon, []).append(article)

                coalesced_candidates: list[RawArticle] = []
                for copies in grouped_unseen.values():
                    if len(copies) == 1:
                        coalesced_candidates.append(copies[0])
                        continue
                    copies.sort(
                        key=lambda a: (
                            0 if a.full_text else 1,
                            -_article_sort_timestamp(a),
                            a.article_id,
                        )
                    )
                    winner = copies[0]
                    merged_hints: list[str] = []
                    seen_hints: set[str] = set()
                    for copy_art in copies:
                        for hint in copy_art.topic_hints:
                            cleaned = hint.strip()
                            key = cleaned.lower()
                            if cleaned and key not in seen_hints:
                                seen_hints.add(key)
                                merged_hints.append(cleaned)
                    if merged_hints != winner.topic_hints:
                        winner = winner.model_copy(update={"topic_hints": merged_hints})
                    coalesced_candidates.append(winner)

                coalesced_candidates.sort(
                    key=lambda a: (-_article_sort_timestamp(a), a.article_id, a.canonical_url)
                )

                candidate_embeddings: list[list[float]] | None = None
                article_embeddings_by_id: dict[str, list[float]] = {}
                topic_embeddings: dict[str, list[float]] = {}
                if not gather_only and coalesced_candidates:
                    shared_pacer = (
                        EmbeddingRatePacer(
                            effective_settings.embedding_max_items_per_minute,
                            window_seconds=61.0,
                        )
                        if (
                            not effective_settings.google_genai_use_vertexai
                            and effective_settings.embedding_max_items_per_minute > 0
                        )
                        else None
                    )
                    remaining_wait_budget = effective_settings.embedding_max_wait_budget_seconds
                    unique_topic_texts = [t.strip() for t in pooled_topics if t.strip()]
                    article_embed_inputs = [
                        build_article_embedding_text(article)
                        for article in coalesced_candidates
                    ]
                    topic_elapsed = 0.0
                    article_elapsed = 0.0

                    # 4a. Embed topic texts first so topic_embeddings survive article failures
                    if unique_topic_texts:
                        t_topic_start = time.monotonic()
                        try:
                            topic_vectors = await embed_texts(
                                unique_topic_texts,
                                effective_settings,
                                budget,
                                rate_pacer=shared_pacer,
                                batch_size=effective_settings.embedding_batch_size,
                                max_wait_budget_seconds=remaining_wait_budget,
                                max_retries=effective_settings.embedding_max_retries,
                            )
                            topic_elapsed = time.monotonic() - t_topic_start
                            remaining_wait_budget = max(
                                0.0, remaining_wait_budget - topic_elapsed
                            )
                            topic_embeddings = {
                                topic_text.lower(): vec
                                for topic_text, vec in zip(
                                    unique_topic_texts, topic_vectors, strict=True
                                )
                            }
                        except Exception as exc:
                            topic_elapsed = time.monotonic() - t_topic_start
                            remaining_wait_budget = max(
                                0.0, remaining_wait_budget - topic_elapsed
                            )
                            logger.warning(
                                "Stage 4 topic embeddings failed after %.1fs (%s); "
                                "continuing without topic embeddings",
                                topic_elapsed,
                                exc,
                            )
                            topic_embeddings = {}

                    # 4b. Embed candidate articles second sharing the pacer and wait budget
                    t_art_start = time.monotonic()
                    try:
                        candidate_embeddings = await embed_texts(
                            article_embed_inputs,
                            effective_settings,
                            budget,
                            rate_pacer=shared_pacer,
                            batch_size=effective_settings.embedding_batch_size,
                            max_wait_budget_seconds=remaining_wait_budget,
                            max_retries=effective_settings.embedding_max_retries,
                        )
                        article_elapsed = time.monotonic() - t_art_start
                        article_embeddings_by_id = {
                            article.article_id: vec
                            for article, vec in zip(
                                coalesced_candidates, candidate_embeddings, strict=True
                            )
                        }
                    except Exception as exc:
                        article_elapsed = time.monotonic() - t_art_start
                        logger.warning(
                            "Stage 4 article embeddings failed after %.1fs (%s); "
                            "falling back to singleton clusters (topic_embeddings_ok=%s)",
                            article_elapsed,
                            exc,
                            bool(topic_embeddings),
                        )
                        candidate_embeddings = None
                        article_embeddings_by_id = {}

                    logger.info(
                        "Stage 4 embeddings complete: topic_texts=%d, article_texts=%d, "
                        "topics_ok=%s, articles_ok=%s, elapsed=%.1fs "
                        "(topics=%.1fs, articles=%.1fs), pacing_enabled=%s",
                        len(set(unique_topic_texts)),
                        len(set(article_embed_inputs)),
                        bool(topic_embeddings) if unique_topic_texts else True,
                        candidate_embeddings is not None,
                        topic_elapsed + article_elapsed,
                        topic_elapsed,
                        article_elapsed,
                        shared_pacer is not None,
                    )

                cluster_span.set_attribute("candidate_count", len(coalesced_candidates))
                cluster_span.set_attribute(
                    "embeddings_computed", candidate_embeddings is not None
                )

            # Prepare EmailSender lazily only when real delivery is required
            postal_address = effective_settings.sender_postal_address.strip() or None
            if not dry_run and not gather_only and not postal_address:
                logger.warning(
                    "SENDER_POSTAL_ADDRESS is not configured; live emails will omit a physical "
                    "mailing address footer."
                )
            sender_instance: EmailSender | None = email_sender
            if sender_instance is None and not dry_run and not gather_only:
                smtp_password = effective_settings.resolve_email_password(base_dir=base_dir) or ""
                sender_instance = SmtpEmailSender(
                    host=effective_settings.smtp_host,
                    port=effective_settings.smtp_port,
                    sender=effective_settings.smtp_sender,
                    password=smtp_password,
                )

            # Stage 5: Per-recipient isolated clustering, enrichment, editorial loop & delivery
            results: list[tuple[RecipientProfile, DigestDraft, DeliveryReceipt]] = []
            clusters_to_save: dict[str, StoryCluster] = {}
            cluster_recipients: dict[str, list[str]] = {}
            updated_profiles: list[RecipientProfile] = []
            all_cluster_ids_formed: set[str] = set()
            developing_cluster_ids: set[str] = set()
            enriched_text_cache: dict[str, str | None] = {
                normalize_url(article.canonical_url or article.url): article.full_text
                for article in all_articles
                if article.full_text and article.full_text.strip()
            }
            per_recipient_deduped_total = 0
            recipients_failed = 0
            total_revisions = 0
            grounding_passes = 0

            for profile in active_profiles:
                with log_context(recipient_id=profile.id):
                    try:
                        prof_topics, prof_feeds = resolved_by_profile[profile.id]
                        effective_profile = profile.model_copy(
                            update={
                                "topics": prof_topics,
                                "rss_feeds": prof_feeds,
                                "lookback_hours": _effective_lookback_hours(profile),
                            }
                        )
                        recipient_seen = effective_seen_by_recipient[profile.id]
                        recipient_priors = [
                            pc for pc in prior_clusters if profile.id in pc.recipient_ids_sent
                        ]

                        if candidate_embeddings is not None and coalesced_candidates:
                            recipient_all_clusters, recipient_deduped = cluster_and_link_stories(
                                coalesced_candidates,
                                candidate_embeddings,
                                recipient_seen,
                                recipient_priors,
                                merge_threshold=effective_settings.cluster_merge_threshold,
                                storyline_threshold=effective_settings.storyline_link_threshold,
                                semantic_dedup_threshold=effective_settings.semantic_dedup_threshold,
                            )
                        else:
                            unseen_for_recipient, recipient_deduped = _filter_unseen_articles(
                                coalesced_candidates, recipient_seen
                            )
                            recipient_all_clusters = build_singleton_clusters(unseen_for_recipient)

                        per_recipient_deduped_total += recipient_deduped
                        for cluster in recipient_all_clusters:
                            all_cluster_ids_formed.add(cluster.cluster_id)
                            if cluster.is_developing_story:
                                developing_cluster_ids.add(cluster.cluster_id)

                        recipient_clusters_by_id = {
                            cluster.cluster_id: cluster for cluster in recipient_all_clusters
                        }
                        recipient_clusters = filter_clusters_for_recipient(
                            recipient_all_clusters,
                            effective_profile,
                            feed_url_to_source=feed_url_to_source,
                            article_embeddings_by_id=article_embeddings_by_id,
                            topic_embeddings=topic_embeddings,
                            topic_similarity_threshold=effective_settings.topic_similarity_threshold,
                        )
                        if not gather_only and effective_settings.pre_synthesis_enrich_enabled:
                            recipient_clusters = await enrich_recipient_clusters(
                                recipient_clusters,
                                effective_profile,
                                effective_settings,
                                budget,
                                enriched_text_cache,
                            )
                        recipient_articles = [a for c in recipient_clusters for a in c.articles]

                        if gather_only:
                            header = f"=== Recipient: {profile.email_address} ({profile.id}) ==="
                            safe_print(
                                f"{header}\n{_format_articles_for_console(recipient_articles)}"
                            )
                            draft = build_fallback_draft(
                                recipient_articles,
                                effective_profile.topics,
                                max_highlights=effective_profile.max_highlights,
                            )
                            receipt = DeliveryReceipt(
                                recipient_id=profile.id,
                                recipient_email=profile.email_address,
                                status="dry_run",
                                provider="gather_only",
                            )
                            results.append((profile, draft, receipt))
                            grounding_passes += 1
                            continue

                        with tracer.start_as_current_span(
                            "recipient.editorial_loop"
                        ) as editorial_span:
                            editorial_span.set_attribute("recipient_id", profile.id)
                            editorial_span.set_attribute(
                                "candidate_clusters", len(recipient_clusters)
                            )
                            editorial = await run_editorial_loop(
                                effective_profile,
                                recipient_clusters,
                                recipient_seen,
                                effective_settings,
                                budget,
                            )
                            editorial_span.set_attribute("revision_count", editorial.revisions)
                            editorial_span.set_attribute(
                                "grounding_passed", editorial.verification.passed
                            )
                            editorial_span.set_attribute("used_fallback", editorial.used_fallback)

                        total_revisions += editorial.revisions
                        if editorial.verification.passed:
                            grounding_passes += 1

                        manage_url, unsubscribe_url, unsubscribe_mailto, extra_headers = (
                            _build_footer_links_and_headers(
                                profile, effective_settings, base_dir
                            )
                        )
                        subject = render_subject(effective_profile, editorial.draft)
                        plain_text = render_plain_text(
                            editorial.draft,
                            manage_url=manage_url,
                            unsubscribe_url=unsubscribe_url,
                            postal_address=postal_address,
                            unsubscribe_mailto=unsubscribe_mailto,
                        )
                        html_body = render_html(
                            editorial.draft,
                            manage_url=manage_url,
                            unsubscribe_url=unsubscribe_url,
                            postal_address=postal_address,
                            unsubscribe_mailto=unsubscribe_mailto,
                        )

                        with tracer.start_as_current_span("delivery.send") as delivery_span:
                            delivery_span.set_attribute("recipient_id", profile.id)
                            delivery_span.set_attribute("dry_run", dry_run)
                            if dry_run:
                                header = (
                                    f"=== Recipient: {profile.email_address} ({profile.id}) ==="
                                )
                                safe_print(f"{header}\nSubject: {subject}\n\n{plain_text}")
                                receipt = DeliveryReceipt(
                                    recipient_id=profile.id,
                                    recipient_email=profile.email_address,
                                    status="dry_run",
                                    provider="dry_run",
                                )
                            else:
                                assert sender_instance is not None
                                receipt = await asyncio.to_thread(
                                    _send_email_compat,
                                    sender_instance,
                                    profile,
                                    subject,
                                    plain_text,
                                    html_body,
                                    extra_headers,
                                )
                                if receipt.status == "failed":
                                    recipients_failed += 1
                                elif receipt.status == "sent":
                                    sent_articles, cluster_id_map, matched_clusters = (
                                        _collect_sent_articles_and_clusters(
                                            editorial.draft,
                                            recipient_clusters,
                                            recipient_clusters_by_id,
                                        )
                                    )
                                    if sent_articles:
                                        try:
                                            await store.record_sent_articles(
                                                sent_articles, profile.id, cluster_id_map
                                            )
                                        except Exception as exc:
                                            logger.exception(
                                                "Failed to record sent articles for %s: %s",
                                                profile.id,
                                                exc,
                                            )
                                    for cid, saved_cluster in matched_clusters.items():
                                        if cid not in clusters_to_save:
                                            clusters_to_save[cid] = saved_cluster
                                        rec_list = cluster_recipients.setdefault(cid, [])
                                        if profile.id not in rec_list:
                                            rec_list.append(profile.id)

                                    if loaded_from_store:
                                        sent_now = datetime.now(UTC)
                                        updated_profiles.append(
                                            profile.model_copy(
                                                update={
                                                    "last_digest_sent_at": sent_now,
                                                    "updated_at": sent_now,
                                                }
                                            )
                                        )
                            delivery_span.set_attribute("status", receipt.status)
                            delivery_span.set_attribute("provider", receipt.provider)

                        results.append((profile, editorial.draft, receipt))
                    except Exception as exc:
                        recipients_failed += 1
                        logger.exception(
                            "Recipient %s (%s) failed: %s",
                            profile.id,
                            profile.email_address,
                            exc,
                        )
                        failed_draft = build_fallback_draft([], profile.topics)
                        failed_receipt = DeliveryReceipt(
                            recipient_id=profile.id,
                            recipient_email=profile.email_address,
                            status="failed",
                            provider="pipeline_error",
                            error=str(exc),
                        )
                        results.append((profile, failed_draft, failed_receipt))

            processed = len(active_profiles)
            articles_deduped_cross_day = exact_seen_deduped + per_recipient_deduped_total
            clusters_formed = len(all_cluster_ids_formed)
            developing_stories_linked = len(developing_cluster_ids)
            logger.info(
                "Stage 4/5 clustering summary: %d candidate(s) -> %d unique cluster(s), "
                "%d cross-day deduped, %d developing story link(s)",
                len(coalesced_candidates),
                clusters_formed,
                articles_deduped_cross_day,
                developing_stories_linked,
            )

            metrics = RunMetrics(
                run_id=run_id,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                recipients_processed=processed,
                recipients_failed=recipients_failed,
                articles_gathered=len(all_articles),
                articles_deduped_cross_day=articles_deduped_cross_day,
                clusters_formed=clusters_formed,
                developing_stories_linked=developing_stories_linked,
                scrapes_performed=budget.scrape_calls,
                llm_calls=budget.llm_calls,
                input_tokens=budget.input_tokens,
                output_tokens=budget.output_tokens,
                estimated_cost_usd=budget.estimated_cost_usd(effective_settings.synthesis_model),
                avg_revisions_per_recipient=(
                    round(total_revisions / processed, 2) if processed else 0.0
                ),
                deterministic_grounding_pass_rate=(
                    round(grounding_passes / processed, 4) if processed else 1.0
                ),
                trace_id=current_trace_id,
            )

            root_span.set_attribute("llm_calls", metrics.llm_calls)
            root_span.set_attribute("estimated_cost_usd", metrics.estimated_cost_usd)
            root_span.set_attribute("recipients_failed", metrics.recipients_failed)

            # Stage 7: Persist story clusters, cadence timestamps, RunMetrics, and prune
            if not gather_only:
                with tracer.start_as_current_span("memory.persist_and_prune") as persist_span:
                    persist_span.set_attribute("dry_run", dry_run)
                    clusters_saved_count = 0
                    pruned_count = 0
                    if not dry_run and clusters_to_save:
                        try:
                            await store.save_story_clusters(
                                list(clusters_to_save.values()),
                                recipient_ids_by_cluster=cluster_recipients,
                            )
                            clusters_saved_count = len(clusters_to_save)
                        except Exception as exc:
                            logger.exception("Failed to save story clusters: %s", exc)
                    if not dry_run and updated_profiles:
                        try:
                            await store.upsert_profiles(updated_profiles)
                        except Exception as exc:
                            logger.exception(
                                "Failed to update profile delivery timestamps: %s", exc
                            )
                    try:
                        await store.save_run_metrics(metrics)
                    except Exception as exc:
                        logger.exception("Failed to save run metrics: %s", exc)
                    if not dry_run:
                        try:
                            pruned_count = await store.prune_expired(
                                retention_days=effective_settings.memory_retention_days
                            )
                            if pruned_count:
                                logger.info(
                                    "Stage 7: Pruned %d expired memory record(s) older than %d "
                                    "days",
                                    pruned_count,
                                    effective_settings.memory_retention_days,
                                )
                        except Exception as exc:
                            logger.exception("Failed to prune expired memory records: %s", exc)
                    persist_span.set_attribute("clusters_saved", clusters_saved_count)
                    persist_span.set_attribute("pruned_count", pruned_count)

            return results, metrics
    finally:
        try:
            if owns_store:
                await close_memory_store(store)
        finally:
            if owned_telemetry is not None:
                owned_telemetry.shutdown()
