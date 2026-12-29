"""100% deterministic grounding, freshness, and schema verifier (zero LLM calls)."""

from __future__ import annotations

from agentic_emailer.ingestion.rss import (
    is_valid_http_url,
    normalize_seen_urls,
    normalize_url,
)
from agentic_emailer.models import (
    MAX_KEY_DETAIL_CHARS,
    MAX_KEY_DETAILS,
    Citation,
    DigestDraft,
    DigestHighlight,
    RawArticle,
    VerificationResult,
)
from agentic_emailer.topics.matching import (
    compute_quiet_topics,
    section_domain_matches_quiet_topic,
)

MIN_EXECUTIVE_SUMMARY_CHARS = 30
MAX_EXECUTIVE_SUMMARY_WORDS = 120
WORDS_PER_SUMMARY_SECTION = 28
MAX_DOMAIN_LABEL_CHARS = 50
_is_valid_http_url = is_valid_http_url


def _truncate_detail(text: str, max_chars: int = MAX_KEY_DETAIL_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    budget = max_chars - 3
    if cleaned[budget].isspace():
        return cleaned[:budget].rstrip() + "..."
    candidate = cleaned[:budget]
    last_space = candidate.rfind(" ")
    if last_space > 0:
        return candidate[:last_space].rstrip() + "..."
    return candidate.rstrip() + "..."


def _build_allowed_lookups(
    allowed_articles: list[RawArticle],
) -> tuple[set[str], set[str], dict[str, RawArticle], dict[str, RawArticle]]:
    allowed_raw_urls: set[str] = set()
    allowed_canonical_urls: set[str] = set()
    allowed_by_id: dict[str, RawArticle] = {}
    allowed_by_canonical: dict[str, RawArticle] = {}

    for article in allowed_articles:
        raw = article.url.strip()
        canonical = article.canonical_url.strip() or normalize_url(raw)
        normalized_raw = normalize_url(raw)

        allowed_raw_urls.add(raw)
        allowed_canonical_urls.add(canonical)
        allowed_canonical_urls.add(normalized_raw)
        allowed_by_id[article.article_id] = article
        allowed_by_canonical[canonical] = article
        allowed_by_canonical[normalized_raw] = article

    return allowed_raw_urls, allowed_canonical_urls, allowed_by_id, allowed_by_canonical


def _build_seen_lookup(seen_urls: set[str]) -> set[str]:
    return normalize_seen_urls(seen_urls)


def verify_digest_draft(
    draft: DigestDraft,
    allowed_articles: list[RawArticle],
    seen_urls: set[str],
    topics: list[str],
    *,
    max_highlights: int | None = None,
) -> VerificationResult:
    """Deterministically verify URL grounding, freshness, uniqueness, and basic completeness."""
    errors: list[str] = []
    invalid_urls: list[str] = []
    stale_urls: list[str] = []

    allowed_raw_urls, allowed_canonical_urls, allowed_by_id, _ = _build_allowed_lookups(
        allowed_articles
    )
    normalized_seen = _build_seen_lookup(seen_urls)

    # Check executive summary completeness, conciseness, and domain section bounds
    summary_text = draft.executive_summary.strip()
    if len(summary_text) < MIN_EXECUTIVE_SUMMARY_CHARS:
        errors.append(
            f"executive_summary is too short ({len(summary_text)} chars; "
            f"minimum {MIN_EXECUTIVE_SUMMARY_CHARS})."
        )
    summary_words = (
        sum(len(sec.takeaway.split()) for sec in draft.executive_summary_sections)
        if draft.executive_summary_sections
        else len(summary_text.split())
    )
    max_allowed_words = max(
        MAX_EXECUTIVE_SUMMARY_WORDS,
        WORDS_PER_SUMMARY_SECTION * len(draft.executive_summary_sections),
    )
    if summary_words > max_allowed_words:
        errors.append(
            f"executive_summary is too wordy ({summary_words} takeaway words; "
            f"maximum {max_allowed_words})."
        )

    if draft.executive_summary_sections:
        seen_domains: set[str] = set()
        for sec_idx, sec in enumerate(draft.executive_summary_sections, start=1):
            domain_key = sec.domain.strip().casefold()
            if len(sec.domain.strip()) > MAX_DOMAIN_LABEL_CHARS:
                errors.append(
                    f"executive_summary_sections[{sec_idx}] domain label {sec.domain!r} "
                    f"exceeds {MAX_DOMAIN_LABEL_CHARS} chars."
                )
            if domain_key in seen_domains:
                errors.append(
                    f"Duplicate executive_summary_sections domain label: {sec.domain!r}."
                )
            else:
                seen_domains.add(domain_key)

        if not draft.highlights and len(draft.executive_summary_sections) > 1:
            errors.append(
                "Quiet-day draft (0 highlights) must collapse to at most 1 "
                f"executive_summary_sections item (got {len(draft.executive_summary_sections)})."
            )
        elif draft.highlights:
            distinct_active_topics = max(
                1,
                len({h.topic.strip().casefold() for h in draft.highlights if h.topic.strip()}),
            )
            if len(draft.executive_summary_sections) > distinct_active_topics:
                errors.append(
                    f"executive_summary_sections count ({len(draft.executive_summary_sections)}) "
                    f"exceeds distinct active highlight topics ({distinct_active_topics}); "
                    "merge related stories instead of splitting one topic across multiple bullets."
                )

            active_labels = [
                h.topic.strip() for h in draft.highlights if h.topic and h.topic.strip()
            ]
            effective_quiet = list(
                dict.fromkeys(
                    [*compute_quiet_topics(topics, draft.highlights), *draft.quiet_topics]
                )
            )
            for sec in draft.executive_summary_sections:
                for quiet_topic in effective_quiet:
                    if section_domain_matches_quiet_topic(
                        sec.domain, quiet_topic, active_labels
                    ):
                        errors.append(
                            f"executive_summary_sections domain {sec.domain!r} covers quiet topic "
                            f"{quiet_topic!r} which has zero grounded highlights."
                        )
                        break

    if max_highlights is not None and len(draft.highlights) > max_highlights:
        errors.append(
            f"highlights count ({len(draft.highlights)}) exceeds max_highlights ({max_highlights})."
        )

    # Note: An empty highlights list is permitted by deterministic grounding verification
    # so SynthesisAgent can honestly return a quiet-day draft when no candidate cluster
    # matches the recipient's target topics; CriticAgent audits whether relevant stories
    # were wrongly omitted.

    seen_across_highlights: dict[str, int] = {}

    for idx, highlight in enumerate(draft.highlights, start=1):
        if len(highlight.key_details) > MAX_KEY_DETAILS:
            errors.append(
                f"Highlight #{idx} ({highlight.title!r}) has {len(highlight.key_details)} "
                f"key_details; maximum {MAX_KEY_DETAILS}."
            )
        for detail_idx, detail in enumerate(highlight.key_details, start=1):
            if len(detail) > MAX_KEY_DETAIL_CHARS:
                errors.append(
                    f"Highlight #{idx} ({highlight.title!r}) key_details[{detail_idx}] has "
                    f"{len(detail)} chars; maximum {MAX_KEY_DETAIL_CHARS}."
                )

        if not highlight.citations:
            errors.append(f"Highlight #{idx} ({highlight.title!r}) has no citations.")
            continue

        seen_in_this_highlight: set[str] = set()
        for citation in highlight.citations:
            cited_url = citation.url.strip()

            if not _is_valid_http_url(cited_url):
                if cited_url not in invalid_urls:
                    invalid_urls.append(cited_url)
                errors.append(
                    f"Highlight #{idx} ({highlight.title!r}) cites a malformed or non-HTTP(S) "
                    f"URL: {cited_url}"
                )
                continue

            norm_url = normalize_url(cited_url)

            url_allowed = cited_url in allowed_raw_urls or norm_url in allowed_canonical_urls
            if not url_allowed:
                if cited_url not in invalid_urls:
                    invalid_urls.append(cited_url)
                errors.append(
                    f"Highlight #{idx} ({highlight.title!r}) cites an ungrounded URL not in "
                    f"allowed input articles: {cited_url}"
                )
            else:
                # Verify article_id matches an allowed article if provided
                matched_article = allowed_by_id.get(citation.article_id)
                if matched_article is None:
                    errors.append(
                        f"Highlight #{idx} ({highlight.title!r}) cites unknown article_id "
                        f"{citation.article_id!r} for URL {cited_url}"
                    )
                else:
                    matched_norm = normalize_url(matched_article.url)
                    if norm_url not in (matched_article.canonical_url, matched_norm):
                        errors.append(
                            f"Highlight #{idx} ({highlight.title!r}) pairs article_id "
                            f"{citation.article_id!r} with mismatched URL {cited_url}"
                        )

            if cited_url in normalized_seen or norm_url in normalized_seen:
                if cited_url not in stale_urls:
                    stale_urls.append(cited_url)
                errors.append(
                    f"Highlight #{idx} ({highlight.title!r}) cites an already-seen stale URL: "
                    f"{cited_url}"
                )

            if norm_url in seen_in_this_highlight:
                errors.append(
                    f"Highlight #{idx} ({highlight.title!r}) repeats duplicate citation URL: "
                    f"{cited_url}"
                )
            else:
                seen_in_this_highlight.add(norm_url)

            prev_highlight = seen_across_highlights.get(norm_url)
            if prev_highlight is not None and prev_highlight != idx:
                errors.append(
                    f"Duplicate URL {cited_url} repeated across highlights #{prev_highlight} "
                    f"and #{idx}."
                )
            elif prev_highlight is None:
                seen_across_highlights[norm_url] = idx

    return VerificationResult(
        passed=len(errors) == 0,
        errors=errors,
        invalid_urls=invalid_urls,
        stale_urls=stale_urls,
    )


def sanitize_draft_grounding(
    draft: DigestDraft,
    allowed_articles: list[RawArticle],
    seen_urls: set[str],
    *,
    topics: list[str] | None = None,
    max_highlights: int | None = None,
) -> DigestDraft:
    """Deterministically strip ungrounded, stale, or duplicate citations and orphaned sections.

    Guarantees that any highlight surviving sanitization cites only verified, unseen,
    deduplicated URLs with canonical source/article_id metadata, and drops executive summary
    sections belonging exclusively to topics whose highlights were stripped.
    """
    if max_highlights is not None and max_highlights <= 0:
        return draft.with_sanitized_content(highlights=[], quiet_topics=[])

    _, _, _, allowed_by_canonical = _build_allowed_lookups(allowed_articles)
    normalized_seen = _build_seen_lookup(seen_urls)
    original_active_topics = [
        h.topic.strip() for h in draft.highlights if h.topic and h.topic.strip()
    ]

    used_urls: set[str] = set()
    clean_highlights: list[DigestHighlight] = []

    for highlight in draft.highlights:
        if max_highlights is not None and len(clean_highlights) >= max_highlights:
            break
        valid_citations: list[Citation] = []
        for citation in highlight.citations:
            cited_url = citation.url.strip()
            if not _is_valid_http_url(cited_url):
                continue
            norm_url = normalize_url(cited_url)
            if norm_url in normalized_seen or cited_url in normalized_seen:
                continue
            if norm_url in used_urls:
                continue
            matched = allowed_by_canonical.get(norm_url)
            if matched is None or not _is_valid_http_url(matched.url):
                continue
            used_urls.add(norm_url)
            valid_citations.append(
                Citation(
                    source_name=matched.source,
                    url=matched.url,
                    article_id=matched.article_id,
                )
            )

        if valid_citations:
            clean_key_details = [
                _truncate_detail(detail, MAX_KEY_DETAIL_CHARS)
                for detail in highlight.key_details[:MAX_KEY_DETAILS]
                if detail and detail.strip()
            ]
            clean_highlights.append(
                highlight.model_copy(
                    update={
                        "citations": valid_citations,
                        "key_details": clean_key_details,
                    }
                )
            )

    clean_sections = list(draft.executive_summary_sections)
    if clean_highlights and clean_sections:
        surviving_topics = [
            h.topic.strip() for h in clean_highlights if h.topic and h.topic.strip()
        ]
        stripped_or_quiet = list(
            dict.fromkeys(
                [
                    *compute_quiet_topics(original_active_topics, clean_highlights),
                    *compute_quiet_topics(topics or [], clean_highlights),
                    *draft.quiet_topics,
                ]
            )
        )
        filtered_sections = [
            sec
            for sec in clean_sections
            if not any(
                section_domain_matches_quiet_topic(sec.domain, qt, surviving_topics)
                for qt in stripped_or_quiet
            )
        ]
        if filtered_sections:
            clean_sections = filtered_sections

    next_quiet = (
        compute_quiet_topics(topics, clean_highlights)
        if topics is not None
        else draft.quiet_topics
    )
    return draft.with_sanitized_content(
        highlights=clean_highlights,
        executive_summary_sections=clean_sections,
        quiet_topics=next_quiet,
    )
