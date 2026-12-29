"""Application settings loaded from environment variables, .env, and local secret fallbacks."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _read_secret_file(path: Path, base_dir: Path | None = None) -> str | None:
    """Read a trimmed secret from a local file path if it exists."""
    candidates: list[Path] = []
    if path.is_absolute():
        candidates.append(path)
    else:
        if base_dir is not None:
            candidates.append(base_dir / path)
        candidates.append(Path.cwd() / path)

    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            value = candidate.read_text(encoding="utf-8").strip()
            if value:
                return value
    return None


class Settings(BaseSettings):
    """Typed runtime configuration for Google ADK, budgets, and SMTP delivery."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # GenAI backend toggle (Vertex AI in GCP vs. Gemini API locally)
    google_genai_use_vertexai: bool = Field(
        default=False,
        validation_alias=AliasChoices("GOOGLE_GENAI_USE_VERTEXAI", "google_genai_use_vertexai"),
    )
    gcp_project_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT", "gcp_project_id"),
    )
    gcp_location: str = Field(
        default="global",
        validation_alias=AliasChoices("GCP_LOCATION", "GOOGLE_CLOUD_LOCATION", "gcp_location"),
    )
    gemini_api_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("GEMINI_API_KEY", "GOOGLE_API_KEY", "gemini_api_key"),
    )
    gemini_api_key_file: Path = Path("gemini_api_key.txt")

    # Model selection
    research_model: str = "gemini-3.1-flash-lite"
    synthesis_model: str = "gemini-3.1-flash-lite"
    critic_model: str = "gemini-3.1-flash-lite"
    eval_judge_model: str | None = None
    embedding_model: str = "gemini-embedding-001"

    # Hard per-run budget ceilings
    max_llm_calls_per_run: int = Field(default=60, ge=1)
    max_total_tokens_per_run: int = Field(default=350_000, ge=1_000)
    max_article_scrapes_per_run: int = Field(default=30, ge=0)
    max_search_calls_per_run: int = Field(default=20, ge=0)
    max_critic_revisions: int = Field(default=2, ge=0, le=5)

    # Pre-synthesis article enrichment settings (Stage 4.5)
    pre_synthesis_enrich_enabled: bool = True
    pre_synthesis_enrich_char_threshold: int = Field(default=550, ge=0, le=2000)
    pre_synthesis_max_scrapes_per_recipient: int = Field(default=8, ge=0, le=30)
    pre_synthesis_scrape_concurrency: int = Field(default=4, ge=1, le=10)
    pre_synthesis_enrich_timeout_seconds: float = Field(default=45.0, ge=5.0, le=120.0)
    pre_synthesis_article_timeout_seconds: float = Field(default=8.0, ge=2.0, le=20.0)

    # Cross-day memory & semantic clustering settings
    memory_backend: Literal["local", "firestore"] = "local"
    local_memory_dir: Path = Path(".local_memory")
    firestore_database: str = "(default)"
    seen_url_window_days: int = Field(default=14, ge=1, le=365)
    storyline_window_days: int = Field(default=7, ge=1, le=365)
    memory_retention_days: int = Field(default=30, ge=1, le=3650)
    cluster_merge_threshold: float = Field(default=0.84, ge=0.0, le=1.0)
    storyline_link_threshold: float = Field(default=0.76, ge=0.0, le=1.0)
    semantic_dedup_threshold: float = Field(default=0.94, ge=0.0, le=1.0)
    topic_similarity_threshold: float = Field(default=0.62, ge=0.0, le=1.0)
    embedding_batch_size: int = Field(default=45, ge=1, le=100)
    embedding_max_items_per_minute: int = Field(default=90, ge=0, le=10_000)
    embedding_max_wait_budget_seconds: float = Field(default=150.0, ge=0.0, le=450.0)
    embedding_max_retries: int = Field(default=4, ge=0, le=8)

    # Email / SMTP settings
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_sender: str = ""
    email_password: str | None = None
    smtp_password_file: Path = Path("smtp_password.txt")

    # Self-service web portal, OAuth, capacity & rate-limit settings
    public_web_base_url: str = ""
    web_signing_secret: str | None = None
    web_signing_secret_file: Path = Path("web_signing_secret.txt")
    google_oauth_client_id: str = ""
    local_dev_auth: bool = False
    admin_emails: str = ""
    max_active_profiles: int = Field(default=25, ge=1, le=1000)
    max_starter_topics_per_user: int = Field(default=10, ge=1, le=50)
    max_custom_topics_per_user: int = Field(default=5, ge=0, le=20)
    max_custom_feeds_per_user: int = Field(default=5, ge=0, le=20)
    max_welcome_digests_per_day: int = Field(default=10, ge=0, le=100)
    welcome_cooldown_hours: int = Field(default=24, ge=1, le=168)
    moderation_model: str = "gemini-3.1-flash-lite"

    # Compliance, email disclosure & legal contact settings
    min_age_years: int = Field(default=16, ge=13, le=21)
    sender_postal_address: str = ""
    operator_name: str = "Agentic News Digest"
    dmca_agent_name: str = ""
    dmca_agent_email: str = ""
    blocked_feed_domains: str = ""

    # Multi-topic research batching & Cloud Run Job trigger settings
    enable_google_news_url_decode: bool = False
    research_topics_per_batch: int = Field(default=6, ge=1, le=20)
    research_max_searches_per_batch: int = Field(default=6, ge=1, le=20)
    research_max_scrapes_per_batch: int = Field(default=6, ge=1, le=20)
    cloud_run_job_name: str = "agentic-digest-job"
    gcp_region: str = "us-central1"

    # Observability & structured logging settings
    otel_cloud_trace_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("OTEL_CLOUD_TRACE_ENABLED", "otel_cloud_trace_enabled"),
    )
    log_format: Literal["text", "json"] = Field(
        default="text",
        validation_alias=AliasChoices("LOG_FORMAT", "log_format"),
    )

    @field_validator("log_format", mode="before")
    @classmethod
    def _normalize_log_format(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @model_validator(mode="after")
    def _validate_clustering_thresholds(self) -> Settings:
        if self.storyline_link_threshold > self.semantic_dedup_threshold:
            raise ValueError(
                "storyline_link_threshold must be <= semantic_dedup_threshold "
                f"({self.storyline_link_threshold} > {self.semantic_dedup_threshold})"
            )
        min_retention = max(self.seen_url_window_days, self.storyline_window_days)
        if self.memory_retention_days < min_retention:
            raise ValueError(
                "memory_retention_days must be >= max(seen_url_window_days, "
                f"storyline_window_days) ({self.memory_retention_days} < {min_retention})"
            )
        return self

    def resolve_gemini_api_key(self, base_dir: Path | None = None) -> str | None:
        """Return Gemini API key from env/settings or local fallback file."""
        if self.gemini_api_key and self.gemini_api_key.strip():
            return self.gemini_api_key.strip()
        return _read_secret_file(self.gemini_api_key_file, base_dir=base_dir)

    def resolve_email_password(self, base_dir: Path | None = None) -> str | None:
        """Return SMTP password from env/settings or local fallback file."""
        if self.email_password and self.email_password.strip():
            return self.email_password.strip()
        return _read_secret_file(self.smtp_password_file, base_dir=base_dir)

    def resolve_web_signing_secret(self, base_dir: Path | None = None) -> str | None:
        """Return web HMAC signing secret from env/settings or local fallback file."""
        if self.web_signing_secret and self.web_signing_secret.strip():
            return self.web_signing_secret.strip()
        return _read_secret_file(self.web_signing_secret_file, base_dir=base_dir)

    def parsed_admin_emails(self) -> set[str]:
        """Return normalized lowercase admin email addresses configured via ADMIN_EMAILS."""
        return {
            item.strip().lower()
            for item in self.admin_emails.split(",")
            if item.strip()
        }

    def parsed_blocked_feed_domains(self) -> set[str]:
        """Return normalized lowercase domains blocked from custom RSS ingestion/takedowns."""
        domains: set[str] = set()
        for raw_item in self.blocked_feed_domains.split(","):
            item = raw_item.strip().lower()
            if not item:
                continue
            if "://" in item:
                host = (urlparse(item).hostname or "").strip().lower()
            else:
                host = item.split("/", 1)[0].split(":", 1)[0].strip()
            clean = host.strip(".")
            if clean:
                domains.add(clean)
        return domains

    def resolve_dmca_agent_email(self) -> str:
        """Return configured DMCA contact email, falling back to SMTP_SENDER if set."""
        return self.dmca_agent_email.strip() or self.smtp_sender.strip()

    def apply_genai_env(self, base_dir: Path | None = None) -> None:
        """Configure environment variables expected by google-adk and google-genai."""
        if self.google_genai_use_vertexai:
            os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "TRUE"
            if self.gcp_project_id:
                os.environ["GOOGLE_CLOUD_PROJECT"] = self.gcp_project_id
            os.environ["GOOGLE_CLOUD_LOCATION"] = self.gcp_location
            # Avoid conflicting API key auth when explicitly targeting Vertex AI IAM
            os.environ.pop("GOOGLE_API_KEY", None)
            os.environ.pop("GEMINI_API_KEY", None)
            return

        os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "FALSE"
        api_key = self.resolve_gemini_api_key(base_dir=base_dir)
        if api_key:
            os.environ["GOOGLE_API_KEY"] = api_key
            os.environ.pop("GEMINI_API_KEY", None)
