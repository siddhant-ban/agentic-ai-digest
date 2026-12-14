"""Thin deterministic invariants for URL normalization and grounding verification (zero mocks)."""

from __future__ import annotations

from agentic_emailer.agents.verifier import sanitize_draft_grounding, verify_digest_draft
from agentic_emailer.delivery.renderer import (
    build_fallback_draft,
    compute_quiet_topics,
    format_quiet_topics_line,
    render_html,
    render_plain_text,
)
from agentic_emailer.ingestion.rss import is_valid_http_url, make_article_id, normalize_url
from agentic_emailer.models import (
    Citation,
    DigestDraft,
    DigestHighlight,
    ExecutiveSummarySection,
    RawArticle,
)


def _make_article(url: str, title: str = "Test Article", source: str = "Test Source") -> RawArticle:
    canonical = normalize_url(url)
    return RawArticle(
        article_id=make_article_id(canonical),
        canonical_url=canonical,
        url=url,
        title=title,
        source=source,
        snippet="Concise factual summary of a verified story.",
    )


def test_url_normalization_strips_tracking_and_dedups_id() -> None:
    url_a = (
        "HTTPS://Example.COM:443/news/launch/?utm_source=newsletter&utm_medium=email"
        "&fbclid=abc123&gclid=xyz&msockid=1b5f5e9f80306d24&ref=homepage&id=42#top"
    )
    url_b = "https://example.com/news/launch?id=42&source=rss"

    canon_a = normalize_url(url_a)
    canon_b = normalize_url(url_b)

    assert canon_a == "https://example.com/news/launch?id=42"
    assert canon_a == canon_b
    assert make_article_id(canon_a) == make_article_id(canon_b)
    assert len(make_article_id(canon_a)) == 16
    # Malformed ports / broken IPv6 must never raise unhandled ValueError
    assert normalize_url("https://example.com:99999/bad") == "https://example.com:99999/bad"
    assert normalize_url("http://[::1/bad") == "http://[::1/bad"
    assert is_valid_http_url(canon_a)
    assert not is_valid_http_url("https://example.com:99999/bad")
    assert not is_valid_http_url("http://example.com:0/bad")
    assert not is_valid_http_url("http://[::1/bad")
    assert not is_valid_http_url("http://bad host/path")
    assert not is_valid_http_url("https://example.com/path with spaces")
    assert not is_valid_http_url("https://openai.com@evil.com/fake")
    assert not is_valid_http_url("http://[2001:4860:4860::8888%25eth0]/")
    assert not is_valid_http_url("http://.")
    assert not is_valid_http_url("http://example.com/a\nb")


def test_verifier_rejects_hallucinated_url() -> None:
    allowed = _make_article("https://blog.example.com/real-release", title="Real Release")
    hallucinated_url = "https://blog.example.com/invented-release"

    draft = DigestDraft(
        title="AI Digest",
        executive_summary="An executive briefing summarizing the real and invented releases.",
        highlights=[
            DigestHighlight(
                title="Invented Story",
                topic="LLM releases",
                summary="Describes a fabricated launch that never appeared in the input corpus.",
                why_it_matters="Hallucinated URLs destroy reader trust.",
                citations=[
                    Citation(
                        source_name="Test Source",
                        url=hallucinated_url,
                        article_id=make_article_id(normalize_url(hallucinated_url)),
                    )
                ],
            )
        ],
    )

    result = verify_digest_draft(draft, [allowed], seen_urls=set(), topics=["LLM releases"])
    assert not result.passed
    assert hallucinated_url in result.invalid_urls
    assert result.errors

    # Malformed port and broken IPv6 citation URLs must be rejected cleanly without raising
    malformed_draft = draft.model_copy(
        update={
            "highlights": [
                draft.highlights[0].model_copy(
                    update={
                        "citations": [
                            Citation(
                                source_name="Bad Port",
                                url="https://blog.example.com:99999/bad",
                                article_id="0000000000000001",
                            ),
                            Citation(
                                source_name="Broken IPv6",
                                url="http://[::1/broken",
                                article_id="0000000000000002",
                            ),
                        ]
                    }
                )
            ]
        }
    )
    malformed_result = verify_digest_draft(
        malformed_draft, [allowed], seen_urls=set(), topics=["LLM releases"]
    )
    assert not malformed_result.passed
    assert "https://blog.example.com:99999/bad" in malformed_result.invalid_urls
    assert "http://[::1/broken" in malformed_result.invalid_urls


def test_verifier_rejects_stale_seen_url() -> None:
    stale_url = "https://news.example.com/yesterday-story"
    allowed = _make_article(f"{stale_url}?utm_source=feed", title="Yesterday Story")

    draft = DigestDraft(
        title="AI Digest",
        executive_summary="An executive briefing attempting to resurface a previously sent story.",
        highlights=[
            DigestHighlight(
                title="Yesterday Story",
                topic="AI agents",
                summary="Rehashes a story that was already delivered in a previous digest run.",
                why_it_matters="Stale repeats degrade daily digest freshness.",
                citations=[
                    Citation(
                        source_name=allowed.source,
                        url=allowed.url,
                        article_id=allowed.article_id,
                    )
                ],
            )
        ],
    )

    result = verify_digest_draft(draft, [allowed], seen_urls={stale_url}, topics=["AI agents"])
    assert not result.passed
    assert allowed.url in result.stale_urls
    assert result.errors


def test_verifier_accepts_valid_verbatim_citations() -> None:
    art_1 = _make_article("https://openai.com/news/agent-sdk", title="Agent SDK", source="OpenAI")
    art_2 = _make_article("https://huggingface.co/blog/evals", title="Open Evals", source="HF")

    draft = DigestDraft(
        title="AI Engineering Digest",
        executive_summary=(
            "Two verified engineering updates covering agent tooling and open evaluation suites."
        ),
        highlights=[
            DigestHighlight(
                title="Agent SDK Update",
                topic="AI agents",
                summary="OpenAI published updates to its agent SDK.",
                why_it_matters="Streamlines tool calling and observability for engineers.",
                citations=[
                    Citation(
                        source_name=art_1.source,
                        url=art_1.url,
                        article_id=art_1.article_id,
                    )
                ],
            ),
            DigestHighlight(
                title="Open Evaluation Benchmarks",
                topic="LLM evaluation",
                summary="Hugging Face detailed reproducible offline evaluation benchmarks.",
                why_it_matters="Enables systematic regression testing across model upgrades.",
                citations=[
                    Citation(
                        source_name=art_2.source,
                        url=art_2.url,
                        article_id=art_2.article_id,
                    )
                ],
            ),
        ],
    )

    result = verify_digest_draft(
        draft,
        [art_1, art_2],
        seen_urls={"https://example.com/unrelated-old-story"},
        topics=["AI agents", "LLM evaluation"],
    )
    assert result.passed
    assert result.errors == []
    assert result.invalid_urls == []
    assert result.stale_urls == []

    capped = verify_digest_draft(
        draft,
        [art_1, art_2],
        seen_urls=set(),
        topics=["AI agents", "LLM evaluation"],
        max_highlights=1,
    )
    assert not capped.passed
    assert any("max_highlights" in err for err in capped.errors)

    sanitized_zero = sanitize_draft_grounding(draft, [art_1, art_2], set(), max_highlights=0)
    assert sanitized_zero.highlights == []
    fallback_zero = build_fallback_draft([art_1, art_2], ["AI agents"], max_highlights=0)
    assert fallback_zero.highlights == []
    assert verify_digest_draft(
        fallback_zero, [art_1, art_2], set(), ["AI agents"], max_highlights=0
    ).passed


def test_executive_summary_adaptive_rendering_and_echo_cleanup() -> None:
    art_ai = _make_article("https://blog.example.com/agent-eval", title="Agent Eval", source="Lab")
    art_law = _make_article(
        "https://courts.example.ca/2026-fc-1457", title="2026 FC 1457", source="FC"
    )

    hl_ai = DigestHighlight(
        title="Agent Sandbox Harness",
        topic="Agentic AI",
        summary="New deterministic replay harness for tool-using agents.",
        why_it_matters="Cuts flaky eval loops during agent releases.",
        citations=[
            Citation(source_name=art_ai.source, url=art_ai.url, article_id=art_ai.article_id)
        ],
    )
    hl_law = DigestHighlight(
        title="Federal Court Clarifies Patent Obviousness (2026 FC 1457)",
        topic="Canadian IP Law",
        summary="The Federal Court dismissed a PM(NOC) obviousness challenge in 2026 FC 1457.",
        why_it_matters="Raises evidentiary threshold for secondary-factor attacks in pharma IP.",
        citations=[
            Citation(source_name=art_law.source, url=art_law.url, article_id=art_law.article_id)
        ],
    )

    # 1. Single cohesive domain collapses to a clean paragraph (no bullet or redundant domain label)
    single_draft = DigestDraft(
        title="AI Briefing",
        executive_summary_sections=[
            ExecutiveSummarySection(
                domain="Agentic AI:",
                takeaway=(
                    "- Agentic AI: Deterministic replay harnesses tighten agent release gates."
                ),
            )
        ],
        quiet_topics=["Biotech and CRISPR"],
        highlights=[hl_ai],
    )
    assert single_draft.executive_summary_sections[0].domain == "Agentic AI"
    assert (
        single_draft.executive_summary
        == "Deterministic replay harnesses tighten agent release gates."
    )

    single_plain = render_plain_text(single_draft)
    single_html = render_html(single_draft)
    assert "- Agentic AI:" not in single_plain
    assert "Deterministic replay harnesses tighten agent release gates." in single_plain
    assert "Quiet today: Biotech and CRISPR" in single_plain
    assert (
        "<p style='margin:0;font-size:14px;line-height:1.6;color:#1E293B;'>"
        "Deterministic replay harnesses tighten agent release gates.</p>"
    ) in single_html
    assert "<ul " not in single_html
    assert "Quiet today: Biotech and CRISPR" in single_html

    # 2. 2+ orthogonal domains render as escaped labeled bullets
    multi_draft = DigestDraft(
        title="Multi-Domain Briefing",
        executive_summary_sections=[
            ExecutiveSummarySection(
                domain="Agentic AI & <Tools>",
                takeaway="New replay harnesses isolate tool sandboxes.",
            ),
            ExecutiveSummarySection(
                domain="Canadian IP Law",
                takeaway="Federal Court upheld patent validity in 2026 FC 1457.",
            ),
        ],
        quiet_topics=["Biotech"],
        highlights=[hl_ai, hl_law],
    )
    multi_plain = render_plain_text(multi_draft)
    multi_html = render_html(multi_draft)
    assert "- Agentic AI & <Tools>: New replay harnesses isolate tool sandboxes." in multi_plain
    assert "- Canadian IP Law: Federal Court upheld patent validity in 2026 FC 1457." in multi_plain
    assert "Quiet today: Biotech" in multi_plain
    assert "<ul " in multi_html
    assert "<strong style='color:#0F172A;'>Agentic AI &amp; &lt;Tools&gt;:</strong>" in multi_html
    assert "<strong style='color:#0F172A;'>Canadian IP Law:</strong>" in multi_html
    assert "<Tools>" not in multi_html


def test_quiet_topics_ignores_incidental_summary_mentions_and_truncates() -> None:
    art = _make_article("https://blog.example.com/ai-bench", title="AI Bench", source="Lab")
    # Summary mentions "biotech" incidentally, but highlight.topic is strictly "Agentic AI"
    hl = DigestHighlight(
        title="General Agent Benchmark",
        topic="Agentic AI",
        summary="Evaluates coding, math, and biotech literature synthesis tasks.",
        why_it_matters="Broadens agent benchmark coverage.",
        citations=[Citation(source_name=art.source, url=art.url, article_id=art.article_id)],
    )
    configured = [
        "Agentic AI",
        "Biotech and CRISPR",
        "Canadian IP Law",
        "Macroeconomics",
        "Clean Energy",
        "Semiconductors",
    ]
    quiet = compute_quiet_topics(configured, [hl])
    assert quiet == [
        "Biotech and CRISPR",
        "Canadian IP Law",
        "Macroeconomics",
        "Clean Energy",
        "Semiconductors",
    ]
    assert (
        format_quiet_topics_line(quiet)
        == "Quiet today: Biotech and CRISPR, Canadian IP Law, Macroeconomics, Clean Energy + 1 more"
    )
    # Full quiet day (0 highlights) returns [] so footer is never duplicated
    assert compute_quiet_topics(configured, []) == []

    # Short domain tokens ("AI", "IP", "EV") must NOT match substrings inside unrelated words
    hl_supply = hl.model_copy(update={"topic": "Supply chain and chip shipping"})
    assert compute_quiet_topics(["AI", "IP", "Supply chain and chip shipping"], [hl_supply]) == [
        "AI",
        "IP",
    ]
    # Shortened single-word highlight label ("Biotech") still covers 2-word "Biotech and CRISPR"
    hl_bio = hl.model_copy(update={"topic": "Biotech"})
    assert compute_quiet_topics(["Biotech and CRISPR", "Canadian IP Law"], [hl_bio]) == [
        "Canadian IP Law"
    ]


def test_verifier_enforces_domain_section_bounds_and_post_sanitization_consistency() -> None:
    art_ai = _make_article("https://blog.example.com/ai-1", title="AI 1", source="Lab")
    hl_ai = DigestHighlight(
        title="AI Update",
        topic="Agentic AI",
        summary="Grounded AI engineering update from verified feed.",
        why_it_matters="Improves tool call reliability.",
        citations=[
            Citation(source_name=art_ai.source, url=art_ai.url, article_id=art_ai.article_id)
        ],
    )

    # 1. Splitting 1 active topic across 2 summary bullets is rejected
    over_split = DigestDraft(
        title="Over-Split Digest",
        executive_summary_sections=[
            ExecutiveSummarySection(
                domain="Agentic AI",
                takeaway="First bullet splitting a single active highlight topic.",
            ),
            ExecutiveSummarySection(
                domain="Tool Sandboxes",
                takeaway="Second bullet splitting the exact same single active topic.",
            ),
        ],
        highlights=[hl_ai],
    )
    res_split = verify_digest_draft(over_split, [art_ai], set(), ["Agentic AI"])
    assert not res_split.passed
    assert any("exceeds distinct active highlight topics" in e for e in res_split.errors)

    # 2. Duplicate domain labels (case-insensitive) are rejected
    art_law = _make_article("https://courts.example.ca/ip-1", title="IP 1", source="FC")
    hl_law = DigestHighlight(
        title="IP Ruling",
        topic="Canadian IP Law",
        summary="Grounded Canadian IP ruling.",
        why_it_matters="Clarifies trademark expungement standard.",
        citations=[
            Citation(source_name=art_law.source, url=art_law.url, article_id=art_law.article_id)
        ],
    )
    dup_domains = DigestDraft(
        title="Dup Domain Digest",
        executive_summary_sections=[
            ExecutiveSummarySection(
                domain="Agentic AI",
                takeaway="Grounded AI takeaway sentence for today.",
            ),
            ExecutiveSummarySection(
                domain="agentic ai",
                takeaway="Duplicate domain label with different casing.",
            ),
        ],
        highlights=[hl_ai, hl_law],
    )
    res_dup = verify_digest_draft(
        dup_domains, [art_ai, art_law], set(), ["Agentic AI", "Canadian IP Law"]
    )
    assert not res_dup.passed
    assert any("Duplicate executive_summary_sections domain" in e for e in res_dup.errors)

    # 3. Quiet-day draft with >1 section or overlong >120-word summary is rejected
    quiet_multi = DigestDraft(
        title="Quiet Day",
        executive_summary_sections=[
            ExecutiveSummarySection(domain="Agentic AI", takeaway="No AI updates matched today."),
            ExecutiveSummarySection(domain="IP Law", takeaway="No IP law updates matched today."),
        ],
        highlights=[],
    )
    res_quiet = verify_digest_draft(quiet_multi, [], set(), ["Agentic AI", "IP Law"])
    assert not res_quiet.passed
    assert any("Quiet-day draft" in e for e in res_quiet.errors)

    wordy = DigestDraft(
        title="Wordy Digest",
        executive_summary=" ".join(["word"] * 125),
        highlights=[hl_ai],
    )
    res_wordy = verify_digest_draft(wordy, [art_ai], set(), ["Agentic AI"])
    assert not res_wordy.passed
    assert any("too wordy" in e for e in res_wordy.errors)

    # 4. Umbrella domain labels ("AI Engineering") must NOT false-collide with a short quiet
    # configured topic ("AI") when an active sibling topic ("LLM model releases") has highlights
    hl_llm = hl_ai.model_copy(update={"topic": "LLM model releases"})
    umbrella_draft = DigestDraft(
        title="Umbrella Domain Digest",
        executive_summary_sections=[
            ExecutiveSummarySection(
                domain="AI Engineering",
                takeaway="Grounded LLM release and inference throughput benchmarks.",
            ),
            ExecutiveSummarySection(
                domain="Canadian IP Law",
                takeaway="Federal Court upheld pharmaceutical patent validity in 2026 FC 1457.",
            ),
        ],
        highlights=[hl_llm, hl_law],
    )
    res_umbrella = verify_digest_draft(
        umbrella_draft,
        [art_ai, art_law],
        set(),
        ["AI", "LLM model releases", "Canadian IP Law"],
    )
    assert res_umbrella.passed, res_umbrella.errors

    # Conversely, an unsanitized section explicitly covering a quiet topic ("Macroeconomics") fails
    unsanitized_quiet_sec = DigestDraft(
        title="Unsanitized Quiet Bullet",
        executive_summary_sections=[
            ExecutiveSummarySection(
                domain="AI Engineering",
                takeaway="Grounded LLM release and agent tooling updates.",
            ),
            ExecutiveSummarySection(
                domain="Macroeconomics",
                takeaway="No central bank interest rate updates were published today.",
            ),
        ],
        highlights=[hl_ai, hl_llm],
    )
    res_quiet_sec = verify_digest_draft(
        unsanitized_quiet_sec,
        [art_ai],
        set(),
        ["Agentic AI", "LLM model releases", "Macroeconomics and central banks"],
    )
    assert not res_quiet_sec.passed
    assert any("covers quiet topic" in e for e in res_quiet_sec.errors)

    # 5. sanitize_draft_grounding prunes sections whose highlights were stripped and re-syncs
    # executive_summary so surviving grounded domains pass verification instead of full fallback
    ungrounded_hl = hl_law.model_copy(
        update={
            "citations": [
                Citation(
                    source_name="Fake",
                    url="https://fake.example.com/invented",
                    article_id="0000000000000099",
                )
            ]
        }
    )
    art_ai2 = _make_article("https://blog.example.com/ai-2", title="AI 2", source="Lab")
    hl_ai2 = hl_ai.model_copy(
        update={
            "topic": "Inference optimization",
            "citations": [
                Citation(source_name=art_ai2.source, url=art_ai2.url, article_id=art_ai2.article_id)
            ],
        }
    )
    merged_with_ungrounded_ip = DigestDraft(
        title="Merged AI + Ungrounded IP",
        executive_summary_sections=[
            ExecutiveSummarySection(
                domain="AI Engineering",
                takeaway="Verified updates across agent tooling and inference kernels.",
            ),
            ExecutiveSummarySection(
                domain="Canadian IP Law",
                takeaway="Hallucinated IP ruling whose citation will be stripped.",
            ),
        ],
        highlights=[hl_ai, hl_ai2, ungrounded_hl],
    )
    topics_cfg = ["Agentic AI", "Inference optimization", "Canadian IP Law"]
    sanitized_salvaged = sanitize_draft_grounding(
        merged_with_ungrounded_ip,
        [art_ai, art_ai2],
        set(),
        topics=topics_cfg,
    )
    assert len(sanitized_salvaged.highlights) == 2
    assert [s.domain for s in sanitized_salvaged.executive_summary_sections] == ["AI Engineering"]
    assert (
        sanitized_salvaged.executive_summary
        == "Verified updates across agent tooling and inference kernels."
    )
    assert sanitized_salvaged.quiet_topics == ["Canadian IP Law"]
    salvaged_check = verify_digest_draft(
        sanitized_salvaged, [art_ai, art_ai2], set(), topics_cfg
    )
    assert salvaged_check.passed, salvaged_check.errors
