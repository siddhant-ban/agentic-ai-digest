"""Core Pydantic v2 domain contracts for the agentic digest pipeline."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$")
_LEADING_BULLET_RE = re.compile(r"^(?:[-*•]\s+)+")
DEFAULT_PROMPT_MAX_BODY_CHARS = 3000
MAX_KEY_DETAILS = 3
MAX_KEY_DETAIL_CHARS = 240
CadenceType = Literal["daily", "every_2_days", "weekly"]
TopicCategory = Literal[
    "AI/Tech",
    "Startups/Business",
    "Markets/Finance",
    "Science/Health",
    "World/Policy",
]


def _normalize_header_text(value: str) -> str:
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


class RssFeedConfig(BaseModel):
    """Configuration for a single RSS/Atom news feed."""

    name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    include_keywords: list[str] = Field(default_factory=list)
    max_items: int | None = Field(default=None, ge=1, le=50)

    @field_validator("name", "url")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank")
        return cleaned

    @field_validator("include_keywords", mode="before")
    @classmethod
    def _clean_keywords(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("include_keywords must be a list of strings")
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in value:
            kw = " ".join(str(item or "").split()).strip()
            key = kw.lower()
            if kw and key not in seen:
                seen.add(key)
                cleaned.append(kw)
        return cleaned


class RecipientProfile(BaseModel):
    """Configuration profile for a single digest recipient."""

    id: str = Field(min_length=1)
    email_address: str
    subject_prefix: str = "[Daily Digest]"
    enabled: bool = True
    topics: list[str] = Field(default_factory=list)
    rss_feeds: list[RssFeedConfig] = Field(default_factory=list)
    lookback_hours: int = Field(default=36, ge=1, le=720)
    max_highlights: int = Field(default=8, ge=1, le=20)
    display_name: str = ""
    auth_sub: str | None = None
    cadence: CadenceType = "daily"
    starter_topic_ids: list[str] = Field(default_factory=list)
    custom_topics: list[str] = Field(default_factory=list)
    custom_feeds: list[RssFeedConfig] = Field(default_factory=list)
    invited_by: str | None = None
    age_confirmed_at: datetime | None = None
    unsubscribed_at: datetime | None = None
    last_digest_sent_at: datetime | None = None
    last_welcome_triggered_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("id")
    @classmethod
    def _strip_non_empty_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Recipient id must not be blank")
        return cleaned

    @field_validator("subject_prefix")
    @classmethod
    def _strip_subject_prefix(cls, value: str) -> str:
        return _normalize_header_text(value)

    @field_validator("display_name")
    @classmethod
    def _strip_display_name(cls, value: str) -> str:
        return _normalize_header_text(value)

    @field_validator("email_address")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        cleaned = value.strip()
        if not EMAIL_REGEX.match(cleaned):
            raise ValueError(f"Invalid email address: {value!r}")
        return cleaned


class StarterTopic(BaseModel):
    """Curated starter topic entry with default RSS sources."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: TopicCategory
    description: str = Field(min_length=1)
    search_topic: str = Field(min_length=1)
    default_feeds: list[RssFeedConfig] = Field(default_factory=list)

    @field_validator("id", "name", "description", "search_topic")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("StarterTopic field must not be blank")
        return cleaned


class TopicModerationVerdict(BaseModel):
    """Structured verdict from LLM topic moderation (fail-closed)."""

    allowed: bool
    sanitized_topic: str = ""
    reason: str = ""
    category: str = "custom"


class WaitlistEntry(BaseModel):
    """Waitlist signup record when active subscriber capacity is reached."""

    email_address: str
    display_name: str = ""
    auth_sub: str | None = None
    age_confirmed_at: datetime | None = None
    requested_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    status: Literal["waiting", "invited", "admitted"] = "waiting"
    notes: str = ""

    @field_validator("email_address")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not EMAIL_REGEX.match(cleaned):
            raise ValueError(f"Invalid email address: {value!r}")
        return cleaned

    @field_validator("display_name", "notes")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return _normalize_header_text(value)


class InviteCode(BaseModel):
    """VIP invite code allowing priority registration or capacity bypass."""

    code: str = Field(min_length=4, max_length=64)
    created_by: str = "admin"
    max_uses: int = Field(default=1, ge=1, le=1000)
    uses: int = Field(default=0, ge=0)
    active: bool = True
    expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    note: str = ""

    @field_validator("code")
    @classmethod
    def _normalize_code(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if len(cleaned) < 4 or any(ch.isspace() for ch in cleaned):
            raise ValueError("Invite code must be at least 4 non-whitespace characters")
        return cleaned


class RawArticle(BaseModel):
    """Normalized news article gathered from RSS or targeted search."""

    article_id: str = Field(min_length=1)
    canonical_url: str = Field(min_length=1)
    url: str = Field(min_length=1)
    title: str = Field(min_length=1)
    source: str = Field(min_length=1)
    published_at: datetime | None = None
    snippet: str = ""
    full_text: str | None = None
    discovered_via: Literal["rss", "search"] = "rss"
    topic_hints: list[str] = Field(default_factory=list)

    @field_validator("article_id", "canonical_url", "url", "title", "source")
    @classmethod
    def _strip_non_empty_fields(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank")
        return cleaned

    def to_prompt_block(self, max_body_chars: int = DEFAULT_PROMPT_MAX_BODY_CHARS) -> str:
        """Render a compact, citation-ready prompt block for LLM agents."""
        if self.published_at:
            dt = (
                self.published_at.replace(tzinfo=UTC)
                if self.published_at.tzinfo is None
                else self.published_at.astimezone(UTC)
            )
            date_str = dt.strftime("%Y-%m-%d %H:%M UTC")
        else:
            date_str = "unknown date"
        body_source = "Full Text" if self.full_text else "Snippet"
        raw_body = (self.full_text or self.snippet or "(no content)").strip()
        if max_body_chars > 0 and len(raw_body) > max_body_chars:
            if max_body_chars > 3:
                raw_body = raw_body[: max_body_chars - 3].rstrip() + "..."
            else:
                raw_body = raw_body[:max_body_chars]
        hints = ", ".join(self.topic_hints) if self.topic_hints else "general"
        return (
            f"[Article ID: {self.article_id}]\n"
            f"Title: {self.title}\n"
            f"Source: {self.source}\n"
            f"Discovery: {self.discovered_via}\n"
            f"Published: {date_str}\n"
            f"URL: {self.url}\n"
            f"Topic Hints: {hints}\n"
            f"{body_source}: {raw_body}"
        )


class StoryCluster(BaseModel):
    """Grouped multi-outlet coverage of a single story, with optional prior context."""

    cluster_id: str = Field(min_length=1)
    canonical_title: str = Field(min_length=1)
    topic: str = "General"
    articles: list[RawArticle] = Field(default_factory=list)
    summary: str | None = None
    embedding: list[float] | None = None
    is_developing_story: bool = False
    prior_story_summary: str | None = None
    prior_digest_date: str | None = None

    @field_validator("cluster_id", "canonical_title")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank")
        return cleaned

    def to_prompt_block(self, max_body_chars: int = DEFAULT_PROMPT_MAX_BODY_CHARS) -> str:
        """Render the cluster and its source articles for Synthesis/Critic prompts."""
        lines = [
            f"=== Story Cluster: {self.cluster_id} ===",
            f"Canonical Title: {self.canonical_title}",
            f"Topic Hint: {self.topic}",
            f"Developing Story: {'YES' if self.is_developing_story else 'NO'}",
        ]
        if self.is_developing_story and self.prior_story_summary:
            prior_date = self.prior_digest_date or "a recent digest"
            lines.append(f"Prior Coverage ({prior_date}): {self.prior_story_summary}")
        for article in self.articles:
            lines.append(article.to_prompt_block(max_body_chars=max_body_chars))
        return "\n".join(lines)


class Citation(BaseModel):
    """Verbatim source attribution linking a highlight back to an allowed article."""

    source_name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    article_id: str = Field(min_length=1)

    @field_validator("source_name", "url", "article_id")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Citation field must not be blank")
        return cleaned


class DigestHighlight(BaseModel):
    """Single synthesized news highlight within a digest."""

    title: str = Field(min_length=1)
    topic: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    why_it_matters: str = Field(min_length=1)
    key_details: list[str] = Field(
        default_factory=list,
        description=(
            "0 to 3 crisp, standalone factual bullets for concrete numbers, specs, versions, "
            "named products/entities, dates, pricing, or caveats strictly grounded in the "
            "source text and non-redundant with summary; use [] when the source is thin or "
            "has no extra concrete specifics."
        ),
    )
    story_status: Literal["new", "developing_update"] = "new"
    citations: list[Citation] = Field(default_factory=list)

    @field_validator("title", "topic", "summary", "why_it_matters")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("DigestHighlight field must not be blank")
        return cleaned

    @field_validator("key_details")
    @classmethod
    def _clean_key_details(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in value:
            stripped = _LEADING_BULLET_RE.sub("", raw.lstrip())
            text = " ".join(stripped.split()).strip()
            if not text:
                continue
            key = text.casefold()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(text)
        return cleaned


class ExecutiveSummarySection(BaseModel):
    """Single cohesive domain takeaway in a digest executive summary."""

    domain: str = Field(
        min_length=1,
        description=(
            "Concise 2-4 word umbrella label when consolidating sibling topics that share the "
            "same technical stack or practitioner workflow, or the active topic name when a "
            "discipline stands alone."
        ),
    )
    takeaway: str = Field(
        min_length=1,
        description="Grounded takeaway for this field only (never blend unrelated disciplines).",
    )

    @model_validator(mode="after")
    def _clean_fields(self) -> ExecutiveSummarySection:
        clean_domain = " ".join(self.domain.split()).strip().rstrip(":").strip()
        clean_takeaway = _LEADING_BULLET_RE.sub("", " ".join(self.takeaway.split()).strip())
        if clean_domain:
            echo_match = re.match(
                rf"^{re.escape(clean_domain)}\s*:\s*",
                clean_takeaway,
                flags=re.IGNORECASE,
            )
            if echo_match:
                clean_takeaway = clean_takeaway[echo_match.end() :].strip()
        if not clean_domain or not clean_takeaway:
            raise ValueError("ExecutiveSummarySection domain and takeaway must not be blank")
        self.domain = clean_domain
        self.takeaway = clean_takeaway
        return self


def format_executive_summary_sections(sections: list[ExecutiveSummarySection]) -> str:
    """Format structured summary sections into canonical plain text (1 -> prose, 2+ -> bullets)."""
    if not sections:
        return ""
    if len(sections) == 1:
        return sections[0].takeaway
    return "\n".join(f"- {sec.domain}: {sec.takeaway}" for sec in sections)


class DigestDraft(BaseModel):
    """Structured output contract produced by SynthesisAgent."""

    title: str = Field(min_length=1)
    executive_summary: str = ""
    executive_summary_sections: list[ExecutiveSummarySection] = Field(default_factory=list)
    quiet_topics: list[str] = Field(default_factory=list)
    highlights: list[DigestHighlight] = Field(default_factory=list)
    notable_trends: list[str] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("DigestDraft field must not be blank")
        return cleaned

    @model_validator(mode="after")
    def _sync_executive_summary(self) -> DigestDraft:
        if self.executive_summary_sections:
            self.executive_summary = format_executive_summary_sections(
                self.executive_summary_sections
            )
        else:
            cleaned = self.executive_summary.strip()
            if not cleaned:
                raise ValueError("DigestDraft field must not be blank")
            self.executive_summary = cleaned
        self.quiet_topics = [t.strip() for t in self.quiet_topics if t and t.strip()]
        return self

    def with_sanitized_content(
        self,
        *,
        highlights: list[DigestHighlight] | None = None,
        executive_summary_sections: list[ExecutiveSummarySection] | None = None,
        quiet_topics: list[str] | None = None,
    ) -> DigestDraft:
        """Return an updated DigestDraft with `executive_summary` re-synced to sections."""
        next_sections = (
            list(executive_summary_sections)
            if executive_summary_sections is not None
            else list(self.executive_summary_sections)
        )
        next_exec = (
            format_executive_summary_sections(next_sections)
            if next_sections
            else self.executive_summary
        )
        next_quiet = (
            [t.strip() for t in quiet_topics if t and t.strip()]
            if quiet_topics is not None
            else list(self.quiet_topics)
        )
        next_highlights = (
            list(highlights) if highlights is not None else list(self.highlights)
        )
        return self.model_copy(
            update={
                "highlights": next_highlights,
                "executive_summary_sections": next_sections,
                "executive_summary": next_exec,
                "quiet_topics": next_quiet,
            }
        )


class SynthesisDraftOutput(BaseModel):
    """Lean LLM structured output schema for SynthesisAgent (no redundant derived fields)."""

    title: str = Field(min_length=1)
    executive_summary_sections: list[ExecutiveSummarySection] = Field(
        min_length=1,
        description=(
            "One item per distinct discipline/profession with highlights today. Consolidate all "
            "sibling subtopics sharing the same software/technical stack and daily practitioner "
            "workflow into a SINGLE item (emit exactly 1 item when all active topics share one "
            "technical stack); keep distinct scientific, industrial, or professional fields in "
            "separate items."
        ),
    )
    highlights: list[DigestHighlight] = Field(default_factory=list)
    notable_trends: list[str] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _strip_non_empty_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("SynthesisDraftOutput title must not be blank")
        return cleaned


class VerificationResult(BaseModel):
    """Result of 100% deterministic grounding, freshness, and schema verification."""

    passed: bool
    errors: list[str] = Field(default_factory=list)
    invalid_urls: list[str] = Field(default_factory=list)
    stale_urls: list[str] = Field(default_factory=list)


class CriticVerdict(BaseModel):
    """Structured editorial & faithfulness audit produced by CriticAgent."""

    approved: bool
    faithfulness_score: int = Field(ge=1, le=5)
    relevance_score: int = Field(ge=1, le=5)
    information_density_score: int = Field(
        ge=1,
        le=5,
        description=(
            "1-5 score for concrete information density: 5 = extracts concrete "
            "facts/specs/names present in source text (or honestly concise on thin "
            "sources/quiet days); <=3 = headline paraphrase or generic filler when "
            "concrete body facts were available."
        ),
    )
    issues: list[str] = Field(default_factory=list)
    revision_instructions: str = ""


class DeliveryReceipt(BaseModel):
    """Outcome record for attempting email delivery to one recipient."""

    recipient_id: str
    recipient_email: str
    status: Literal["sent", "dry_run", "failed"]
    provider: str
    error: str | None = None
    sent_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class RunMetrics(BaseModel):
    """Operational and quality telemetry for a single digest pipeline execution."""

    run_id: str
    started_at: datetime
    finished_at: datetime
    recipients_processed: int = 0
    recipients_failed: int = 0
    articles_gathered: int = 0
    articles_deduped_cross_day: int = 0
    clusters_formed: int = 0
    developing_stories_linked: int = 0
    scrapes_performed: int = 0
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    avg_revisions_per_recipient: float = 0.0
    deterministic_grounding_pass_rate: float = 1.0
    trace_id: str | None = None
