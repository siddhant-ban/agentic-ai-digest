"""Thin deterministic invariants for URL normalization and grounding verification (zero mocks)."""

from __future__ import annotations

from pathlib import Path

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
    DEFAULT_PROMPT_MAX_BODY_CHARS,
    MAX_KEY_DETAIL_CHARS,
    MAX_KEY_DETAILS,
    Citation,
    DigestDraft,
    DigestHighlight,
    ExecutiveSummarySection,
    RawArticle,
    StoryCluster,
)
from evals.metrics import EvalReport, compute_information_density_diagnostics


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


def test_key_details_validator_normalizes_and_dedups() -> None:
    art = _make_article("https://blog.example.com/model-v3", title="Model v3", source="Lab")
    base_hl = DigestHighlight(
        title="Model v3 Released",
        topic="LLM releases",
        summary="A lab released Model v3 with longer context support.",
        why_it_matters="Expands local document processing capacity.",
        citations=[Citation(source_name=art.source, url=art.url, article_id=art.article_id)],
    )
    assert base_hl.key_details == []

    normalized_hl = base_hl.model_copy(
        update={
            "key_details": [
                "  - 128K context window  ",
                "* $0.40 per 1M input tokens",
                "• 128k context window",
                "   ",
                "-  ",
                "MIT license\nfor weights",
            ]
        }
    )
    # Trigger Pydantic validation explicitly as done during model construction
    validated = DigestHighlight.model_validate(normalized_hl.model_dump())
    assert validated.key_details == [
        "128K context window",
        "$0.40 per 1M input tokens",
        "MIT license for weights",
    ]


def test_verifier_and_sanitizer_enforce_key_details_bounds() -> None:
    art = _make_article("https://blog.example.com/chip-spec", title="Chip Spec", source="Fab")
    overlong_bullet = " ".join(["benchmark"] * 30)  # 299 chars > 240
    assert len(overlong_bullet) > MAX_KEY_DETAIL_CHARS

    hl_too_many = DigestHighlight(
        title="Chip Specs Announced",
        topic="Semiconductors",
        summary="New accelerator details published.",
        why_it_matters="Raises rack-level inference density.",
        key_details=[
            overlong_bullet,
            "192 GB HBM3e per package",
            "1.2 TB/s peak memory bandwidth",
            "Fourth extra bullet that exceeds the cap",
        ],
        citations=[Citation(source_name=art.source, url=art.url, article_id=art.article_id)],
    )
    draft = DigestDraft(
        title="Chip Briefing",
        executive_summary="Detailed specifications released for the latest accelerator package.",
        highlights=[hl_too_many],
    )

    result = verify_digest_draft(draft, [art], set(), ["Semiconductors"])
    assert not result.passed
    assert any(f"maximum {MAX_KEY_DETAILS}" in err for err in result.errors)
    assert any(f"maximum {MAX_KEY_DETAIL_CHARS}" in err for err in result.errors)

    sanitized = sanitize_draft_grounding(draft, [art], set(), topics=["Semiconductors"])
    assert len(sanitized.highlights) == 1
    clean_details = sanitized.highlights[0].key_details
    assert len(clean_details) == MAX_KEY_DETAILS
    assert len(clean_details[0]) <= MAX_KEY_DETAIL_CHARS
    assert clean_details[0].endswith("...")
    assert clean_details[1:] == [
        "192 GB HBM3e per package",
        "1.2 TB/s peak memory bandwidth",
    ]
    assert verify_digest_draft(sanitized, [art], set(), ["Semiconductors"]).passed


def test_renderer_key_details_escaping_and_omission() -> None:
    art = _make_article("https://blog.example.com/sec-note", title="Security Note", source="CERT")
    hl_with_details = DigestHighlight(
        title="Runtime Advisory",
        topic="Security",
        summary="Patch addresses parser edge cases.",
        why_it_matters="Prevents remote crash on crafted payloads.",
        key_details=[
            "Patched in v2.4.1 & v2.5.0",
            "Blocks <script>alert(1)</script> injection vector",
        ],
        citations=[Citation(source_name=art.source, url=art.url, article_id=art.article_id)],
    )
    hl_empty = DigestHighlight(
        title="Thin Update",
        topic="Security",
        summary="Brief vendor notice with no extra figures.",
        why_it_matters="Tracks maintenance schedule.",
        citations=[Citation(source_name=art.source, url=art.url, article_id=art.article_id)],
    )

    draft_with = DigestDraft(
        title="Security Digest",
        executive_summary="Two security advisories covering runtime patches and notices.",
        highlights=[hl_with_details],
    )
    plain_with = render_plain_text(draft_with)
    html_with = render_html(draft_with)
    assert "  * Patched in v2.4.1 & v2.5.0" in plain_with
    assert "  * Blocks <script>alert(1)</script> injection vector" in plain_with
    assert plain_with.index("Patch addresses parser edge cases.") < plain_with.index(
        "  * Patched in v2.4.1 & v2.5.0"
    ) < plain_with.index("Why it matters:")
    assert "<ul style='margin:0 0 10px 0;padding-left:18px;'>" in html_with
    assert "Patched in v2.4.1 &amp; v2.5.0" in html_with
    assert "Blocks &lt;script&gt;alert(1)&lt;/script&gt; injection vector" in html_with
    assert "<script>alert(1)</script>" not in html_with
    assert html_with.index("Patch addresses parser edge cases.") < html_with.index(
        "<ul style='margin:0 0 10px 0;padding-left:18px;'>"
    ) < html_with.index("Why it matters:")

    draft_empty = DigestDraft(
        title="Security Digest",
        executive_summary="One brief security notice with no extra quantitative details.",
        highlights=[hl_empty],
    )
    plain_empty = render_plain_text(draft_empty)
    html_empty = render_html(draft_empty)
    assert "  * " not in plain_empty
    assert "<ul style='margin:0 0 10px 0;padding-left:18px;'>" not in html_empty


def test_story_cluster_prompt_block_body_budget_is_3000() -> None:
    assert DEFAULT_PROMPT_MAX_BODY_CHARS == 3000
    marker_past_1800 = "MARKER_AT_2200"
    marker_past_3000 = "MARKER_AT_3400"
    body = (
        ("a" * 2200)
        + marker_past_1800
        + ("b" * (3400 - 2200 - len(marker_past_1800)))
        + marker_past_3000
        + ("c" * 200)
    )
    art = _make_article("https://blog.example.com/long-post", title="Long Post").model_copy(
        update={"full_text": body}
    )
    cluster = StoryCluster(
        cluster_id="cluster-1",
        canonical_title="Long Post",
        topic="AI",
        articles=[art],
    )
    rendered = cluster.to_prompt_block()
    assert marker_past_1800 in rendered
    assert marker_past_3000 not in rendered
    assert rendered.endswith("...")


def test_verifier_multi_section_summary_word_budget_scales_by_28() -> None:
    topics = ["AI", "Biotech", "Semiconductors", "Energy", "IP Law"]
    articles = [
        _make_article(f"https://example.com/{i}", title=f"Story {i}") for i in range(len(topics))
    ]
    highlights = [
        DigestHighlight(
            title=f"Story {i}",
            topic=topic,
            summary=f"Grounded summary for {topic}.",
            why_it_matters=f"Relevant update for {topic}.",
            citations=[
                Citation(
                    source_name=articles[i].source,
                    url=articles[i].url,
                    article_id=articles[i].article_id,
                )
            ],
        )
        for i, topic in enumerate(topics)
    ]

    # 5 sections * 28 words = 140 words allowed
    sections_140 = [
        ExecutiveSummarySection(domain=topic, takeaway=" ".join(["word"] * 28))
        for topic in topics
    ]
    draft_140 = DigestDraft(
        title="Five Domain Briefing",
        executive_summary_sections=sections_140,
        highlights=highlights,
    )
    res_140 = verify_digest_draft(draft_140, articles, set(), topics)
    assert res_140.passed, res_140.errors

    # 141 words on 5 sections exceeds 140-word scaled cap
    sections_141 = [
        ExecutiveSummarySection(
            domain=topic, takeaway=" ".join(["word"] * (29 if i == 0 else 28))
        )
        for i, topic in enumerate(topics)
    ]
    draft_141 = DigestDraft(
        title="Five Domain Briefing Too Wordy",
        executive_summary_sections=sections_141,
        highlights=highlights,
    )
    res_141 = verify_digest_draft(draft_141, articles, set(), topics)
    assert not res_141.passed
    assert any("maximum 140" in err for err in res_141.errors)


def test_information_density_diagnostics_and_legacy_baseline_compat() -> None:
    rich_article = _make_article(
        "https://blog.example.com/engine-3-2",
        title="PrismVec 3.2 launches with disk-backed vector indexing",
        source="PrismDB",
    ).model_copy(
        update={
            "full_text": (
                "PrismVec 3.2 cuts peak RAM from 64GB to 16GB per shard, lowers P95 latency "
                "by 42% to 18ms, delivers 1.8x throughput vs v3.1, and prices SSD storage "
                "at $0.08 per million vectors."
            )
        }
    )

    headline_paraphrase_draft = DigestDraft(
        title="Dev Tools Digest",
        executive_summary="PrismVec launched disk-backed vector indexing today.",
        highlights=[
            DigestHighlight(
                title="PrismVec 3.2 launches with disk-backed vector indexing",
                topic="AI developer tools",
                summary="PrismVec 3.2 launched with disk-backed vector indexing.",
                why_it_matters="Helps engineering teams index vectors.",
                citations=[
                    Citation(
                        source_name=rich_article.source,
                        url=rich_article.url,
                        article_id=rich_article.article_id,
                    )
                ],
            )
        ],
    )
    body_grounded_draft = DigestDraft(
        title="Dev Tools Digest",
        executive_summary="PrismVec 3.2 cuts RAM to 16GB and P95 latency by 42%.",
        highlights=[
            DigestHighlight(
                title="PrismVec 3.2 cuts memory and latency",
                topic="AI developer tools",
                summary=(
                    "PrismVec 3.2 drops shard RAM from 64GB to 16GB and reduces P95 latency "
                    "by 42% down to 18ms."
                ),
                why_it_matters="Shrinks memory-heavy vector infrastructure costs.",
                key_details=[
                    "Delivers 1.8x throughput versus v3.1",
                    "SSD storage tier priced at $0.08 per million vectors",
                ],
                citations=[
                    Citation(
                        source_name=rich_article.source,
                        url=rich_article.url,
                        article_id=rich_article.article_id,
                    )
                ],
            )
        ],
    )

    para_ratio, para_facts = compute_information_density_diagnostics(
        headline_paraphrase_draft, [rich_article]
    )
    rich_ratio, rich_facts = compute_information_density_diagnostics(
        body_grounded_draft, [rich_article]
    )
    assert para_ratio is not None and rich_ratio is not None
    assert para_facts is not None and rich_facts is not None
    assert para_ratio < rich_ratio
    assert para_facts < rich_facts
    assert para_facts == 0.0
    assert rich_facts >= 5.0

    # Thin title-echo-only article yields (None, None)
    echo_article = _make_article(
        "https://status.example.com/notice",
        title="Brief registry maintenance scheduled",
        source="Status",
    ).model_copy(update={"snippet": "Brief registry maintenance scheduled.", "full_text": None})
    echo_draft = DigestDraft(
        title="Status Digest",
        executive_summary="Brief registry maintenance is scheduled.",
        highlights=[
            DigestHighlight(
                title="Brief registry maintenance scheduled",
                topic="Ops",
                summary="Brief registry maintenance scheduled.",
                why_it_matters="Plan deploys around the window.",
                citations=[
                    Citation(
                        source_name=echo_article.source,
                        url=echo_article.url,
                        article_id=echo_article.article_id,
                    )
                ],
            )
        ],
    )
    assert compute_information_density_diagnostics(echo_draft, [echo_article]) == (None, None)

    # Legacy baseline.json without information_density deserializes cleanly
    baseline_path = Path(__file__).resolve().parent.parent / "evals" / "reports" / "baseline.json"
    baseline = EvalReport.model_validate_json(baseline_path.read_text(encoding="utf-8"))
    assert baseline.summary.mean_information_density is None
