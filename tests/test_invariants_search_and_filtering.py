"""Thin deterministic invariants for news search quality gates, topic matching & quiet days."""

from __future__ import annotations

import json
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from agentic_emailer.agents.research_agent import (
    MAX_SEARCH_QUERY_WORDS,
    ResearchSessionContext,
    build_research_prompt,
    build_research_tools,
    validate_search_tool_args,
)
from agentic_emailer.agents.verifier import verify_digest_draft
from agentic_emailer.budget import RunBudgetTracker
from agentic_emailer.ingestion.rss import make_article_id, normalize_url
from agentic_emailer.ingestion.search import (
    _extract_garturlres_url,
    _parse_search_results_with_stats,
    is_acceptable_search_article_url,
    is_blocked_search_domain,
    is_google_news_article_url,
)
from agentic_emailer.models import DigestDraft, RawArticle, RecipientProfile, StoryCluster
from agentic_emailer.pipeline import _article_matches_topics, filter_clusters_for_recipient

T = TypeVar("T")


def _step_immediate_coro(coro: Coroutine[Any, Any, T]) -> T:
    """Drive a coroutine that returns synchronously without awaiting (no event loop or sockets)."""
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value  # type: ignore[no-any-return]
    finally:
        coro.close()
    raise AssertionError("Coroutine unexpectedly yielded an awaitable in synchronous test")


def _make_article(
    url: str,
    title: str,
    *,
    source: str = "Test Source",
    snippet: str = "Concise verified article snippet.",
    topic_hints: list[str] | None = None,
    published_at: datetime | None = None,
    discovered_via: str = "search",
) -> RawArticle:
    canon = normalize_url(url)
    return RawArticle(
        article_id=make_article_id(canon),
        canonical_url=canon,
        url=url,
        title=title,
        source=source,
        published_at=published_at or datetime.now(UTC) - timedelta(hours=2),
        snippet=snippet,
        discovered_via="search" if discovered_via == "search" else "rss",
        topic_hints=list(topic_hints or []),
    )


def test_search_url_gate_rejects_homepages_hubs_and_blocked_domains() -> None:
    # Exact 2026-12-07 & 2026-12-08 non-article URLs observed in GCP traces
    rejected_urls = [
        ("https://abcnews.com", "ABC News - Breaking News, Latest News and Videos"),
        ("https://www.nbcnews.com", "NBC News - Breaking Headlines and Video Reports"),
        ("https://www.cnn.com", "Breaking News, Latest News and Videos | CNN"),
        (
            "https://news.google.com/topics/CAAqJggKIiBDQkFTRWdvSUwyMHZNRFZxYUdjU0FtVnVHZ0pWVXlnQVAB",
            "Google News - Headlines",
        ),
        ("https://www.huffpost.com/news", "Latest News - HuffPost"),
        (
            "https://www.foxnews.com?msockid=1b5f5e9f80306d24326146b781356c42",
            "Fox News - Breaking News Updates | Latest News Headlines",
        ),
        ("https://cm.usatoday.com", "USA TODAY - Breaking News and Latest News Today"),
        ("https://apnews.com", "Associated Press News: Breaking News, Latest Headlines"),
        ("https://cloud.google.com/gcp", "Cloud Computing, Hosting, AI, and APIs | Google Cloud"),
        ("https://cloud.google.com", "AI and Cloud Computing Services | Google Cloud"),
        ("https://openai.com", "OpenAI | Research & Deployment"),
        ("https://gemini.google/us/about?hl=en", "Gemini - Your AI assistant from Google"),
        ("https://gemini.google.com", "Google Gemini"),
        ("https://fintech.com", "The Business Automation Platform for Retail & Hospitality"),
        (
            "https://www.britannica.com/money/financial-technology-fintech",
            "Fintech | What It Is, How It Works | Britannica",
        ),
        ("https://en.wikipedia.org/wiki/Large_language_model", "Large language model - Wikipedia"),
        ("https://docs.python.org/3/library/asyncio.html", "asyncio documentation"),
        ("https://techcrunch.com/category/artificial-intelligence/", "AI Category"),
    ]
    for url, title in rejected_urls:
        assert not is_acceptable_search_article_url(url, title=title), (
            f"Expected search URL gate to reject {url!r}"
        )

    assert is_blocked_search_domain("en.wikipedia.org")
    assert is_blocked_search_domain("docs.langchain.com")
    assert not is_blocked_search_domain("www.ciodive.com")

    # Valid specific articles & Google News article redirect fallback links MUST pass
    accepted_urls = [
        (
            "https://www.ciodive.com/news/agentic-AI-needs-new-operating-frameworks/876757/",
            "Agentic AI calls for new operating models: Forrester",
        ),
        (
            "https://www.recordedfuture.com/blog/agentic-offensive-framework-risk-lists",
            "Recorded Future Announces Agentic Offensive Framework Risk Lists",
        ),
        (
            "https://www.sophos.com/en-us/blog/agentic-ai-framework-drives-web-application-attack",
            "Agentic AI framework drives web application attack",
        ),
        (
            "https://news.google.com/rss/articles/CBMihAFBVV95cUxORWUxNXlz?oc=5",
            "Agentic AI calls for new operating models",
        ),
    ]
    for url, title in accepted_urls:
        assert is_acceptable_search_article_url(url, title=title), (
            f"Expected search URL gate to accept {url!r}"
        )

    assert is_google_news_article_url("https://news.google.com/rss/articles/CBMi123?oc=5")
    assert not is_google_news_article_url("https://news.google.com/topics/CAAq123")


def test_parse_search_results_requires_publish_date_and_freshness() -> None:
    recent_iso = (datetime.now(UTC) - timedelta(hours=4)).isoformat()
    stale_iso = (datetime.now(UTC) - timedelta(hours=120)).isoformat()

    raw_items = [
        {
            "url": "https://www.ciodive.com/news/agentic-ai-operating-models/876757/",
            "title": "Agentic AI calls for new operating models - CIO Dive",
            "source": "CIO Dive",
            "published": recent_iso,
            "snippet": "Forrester details enterprise governance for agentic AI deployments.",
        },
        {
            # Missing publish date -> MUST be rejected
            "url": "https://www.ciodive.com/news/undated-agentic-overview/999999/",
            "title": "Undated overview page",
            "source": "CIO Dive",
            "snippet": "Evergreen summary without timestamp.",
        },
        {
            # Outside 36h lookback -> MUST be rejected
            "url": "https://www.ciodive.com/news/old-agentic-story/111111/",
            "title": "Old story from five days ago",
            "source": "CIO Dive",
            "published": stale_iso,
            "snippet": "Stale article.",
        },
        {
            # Root homepage even with recent date -> MUST be rejected
            "url": "https://www.cnn.com",
            "title": "CNN Breaking News",
            "source": "CNN",
            "published": recent_iso,
            "snippet": "Top headlines.",
        },
    ]

    accepted, rejected = _parse_search_results_with_stats(
        raw_items,
        lookback_hours=36,
        topic="Agentic AI frameworks",
        require_published_at=True,
    )
    assert len(accepted) == 1
    assert rejected == 3
    assert accepted[0].title == "Agentic AI calls for new operating models"
    assert accepted[0].source == "CIO Dive"
    assert accepted[0].discovered_via == "search"


def test_topic_matching_ignores_source_and_hints_and_supports_embeddings() -> None:
    homepage_like = _make_article(
        "https://news.example.com/2026/12/07/general-headlines",
        title="Morning World Weather and Sports Roundup",
        source="Web Search (AI Guardrail frameworks, Agentic AI frameworks)",
        snippet="National weather alerts, weekend football scores, and travel advisories.",
        topic_hints=["AI Guardrail frameworks", "Agentic AI frameworks"],
    )
    topics = ["AI Guardrail frameworks", "Agentic AI frameworks"]

    # Must NOT pass merely because source or topic_hints contain the target topics
    assert not _article_matches_topics(homepage_like, topics)

    # Synonym-rich article with no exact keyword hit SHOULD pass via cosine similarity
    synonym_article = _make_article(
        "https://security.example.com/2026/12/07/nemo-safety-shield",
        title="NeMo Safety Shield Blocks Prompt Injection in Autonomous Bots",
        source="Security Daily",
        snippet="New runtime policy filter intercepts unsafe tool calls before execution.",
        topic_hints=[],
    )
    assert not _article_matches_topics(synonym_article, ["AI Guardrail frameworks"])

    art_vec = [0.8, 0.6, 0.0]
    topic_vecs = {"ai guardrail frameworks": [0.8, 0.6, 0.0]}
    assert _article_matches_topics(
        synonym_article,
        ["AI Guardrail frameworks"],
        article_embedding=art_vec,
        topic_embeddings=topic_vecs,
        similarity_threshold=0.62,
    )

    # Filter clusters end-to-end: off-topic search result dropped, semantic match retained
    profile = RecipientProfile(
        id="u-test",
        email_address="test@example.com",
        topics=["AI Guardrail frameworks"],
        lookback_hours=36,
    )
    clusters = [
        StoryCluster(
            cluster_id="c-off",
            canonical_title=homepage_like.title,
            topic="AI Guardrail frameworks",
            articles=[homepage_like],
            embedding=[0.0, 0.0, 1.0],
        ),
        StoryCluster(
            cluster_id="c-on",
            canonical_title=synonym_article.title,
            topic="AI Guardrail frameworks",
            articles=[synonym_article],
            embedding=art_vec,
        ),
    ]
    selected = filter_clusters_for_recipient(
        clusters,
        profile,
        article_embeddings_by_id={
            homepage_like.article_id: [0.0, 0.0, 1.0],
            synonym_article.article_id: art_vec,
        },
        topic_embeddings=topic_vecs,
        topic_similarity_threshold=0.62,
    )
    assert [c.cluster_id for c in selected] == ["c-on"]


def test_research_tool_guardrails_reject_stuffed_queries_and_multi_topics_without_budget_loss() -> (
    None
):
    budget = RunBudgetTracker(max_searches=5, max_scrapes=5)
    search_invocations: list[tuple[str, str | None]] = []

    def _stub_search(
        query: str,
        lookback_hours: int,
        max_results: int,
        topic: str | None,
    ) -> list[RawArticle]:
        del lookback_hours, max_results
        search_invocations.append((query, topic))
        return [
            _make_article(
                "https://www.ciodive.com/news/agentic-ai-operating-models/876757/",
                "Agentic AI calls for new operating models",
                source="CIO Dive",
                topic_hints=[topic] if topic else [],
            )
        ]

    ctx = ResearchSessionContext(
        articles={},
        lookback_hours=36,
        budget=budget,
        allowed_topics=["AI Guardrail frameworks", "Agentic AI frameworks"],
        search_fn=_stub_search,
    )
    tools = build_research_tools(ctx)
    search_tool = tools[0]

    # 1. Stuffed >10-word query rejected synchronously before consuming budget
    long_query = " ".join(f"word{i}" for i in range(MAX_SEARCH_QUERY_WORDS + 2))
    res_long = json.loads(_step_immediate_coro(search_tool(long_query, "Agentic AI frameworks")))
    assert res_long["status"] == "invalid_query"
    assert budget.search_calls == 0
    assert ctx.batch_searches == 0
    assert search_invocations == []

    # 2. Concatenated multi-topic argument rejected synchronously before consuming budget
    res_multi = json.loads(
        _step_immediate_coro(
            search_tool(
                "agentic AI frameworks",
                "AI Guardrail frameworks, Agentic AI frameworks",
            )
        )
    )
    assert res_multi["status"] == "invalid_topic"
    assert budget.search_calls == 0
    assert search_invocations == []

    # 3. Valid single-topic concise query passes validation and canonicalizes topic case
    clean_q, clean_t, err = validate_search_tool_args(
        "  agentic   AI frameworks ",
        "agentic ai frameworks",
        ctx.allowed_topics,
    )
    assert err is None
    assert clean_q == "agentic AI frameworks"
    assert clean_t == "Agentic AI frameworks"

    # 4. Research prompt propagates explicit UTC date
    prompt = build_research_prompt(
        [],
        ["Agentic AI frameworks"],
        36,
        budget,
        now=datetime(2026, 12, 9, 15, 0, tzinfo=UTC),
    )
    assert "2026-12-09" in prompt


def test_batchexecute_url_extractor_preserves_escaped_query_strings() -> None:
    expected_url = "https://www.example.com/news/2026/12/09/agentic-ai?id=42&section=tech"
    inner = json.dumps(["garturlres", expected_url, 1])
    # Simulate Google News XSSI prefix + JSON-escaped unicode query characters (\u003d, \u0026)
    escaped_inner = inner.replace("=", "\\u003d").replace("&", "\\u0026")
    envelope = json.dumps([["wrb.fr", "Fbv4je", escaped_inner, None, None, None, "generic"]])
    body = f")]}}'\n\n123\n{envelope}\n"
    assert _extract_garturlres_url(body) == expected_url
    assert _extract_garturlres_url(")]}'\n\nnot-json") is None


def test_verifier_accepts_honest_empty_quiet_day_draft() -> None:
    unseen_candidate = _make_article(
        "https://news.example.com/2026/12/07/off-topic-story",
        "Off-topic story",
        source="Example News",
    )
    quiet_draft = DigestDraft(
        title="AI Engineering Digest",
        executive_summary=(
            "No newly published articles matched your configured AI topics during this window."
        ),
        highlights=[],
        notable_trends=[],
    )
    result = verify_digest_draft(
        quiet_draft,
        [unseen_candidate],
        seen_urls=set(),
        topics=["AI Guardrail frameworks"],
        max_highlights=8,
    )
    assert result.passed
    assert result.errors == []
