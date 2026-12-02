variable "project_id" {
  description = "GCP project ID where Agentic Emailer resources will be provisioned."
  type        = string

  validation {
    condition     = length(trimspace(var.project_id)) > 0
    error_message = "project_id must be a non-empty GCP project ID."
  }
}

variable "billing_account_id" {
  description = "Optional GCP Billing Account ID (format: XXXXXX-XXXXXX-XXXXXX). When set, provisions monthly budget alerts."
  type        = string
  default     = ""
}

variable "region" {
  description = "GCP region for Cloud Run Job, Firestore, Artifact Registry, and Cloud Scheduler. Defaults to us-central1 (Tier-1 Always Free)."
  type        = string
  default     = "us-central1"

  validation {
    condition     = contains(["us-central1", "us-east1", "us-west1"], var.region)
    error_message = "region must be a Tier-1 Always Free region (us-central1, us-east1, or us-west1) to preserve GCP Always Free eligibility."
  }
}

variable "use_vertex_ai" {
  description = "When true, authenticate Gemini calls via Vertex AI IAM (requires an eligible paid Cloud Billing account). When false, mount GEMINI_API_KEY from Secret Manager."
  type        = bool
  default     = false
}

variable "vertex_ai_location" {
  description = "Vertex AI endpoint location for Gemini and embedding models (Gemini 3.x publisher models are served on 'global')."
  type        = string
  default     = "global"

  validation {
    condition     = length(trimspace(var.vertex_ai_location)) > 0
    error_message = "vertex_ai_location must be a non-empty Vertex AI location (e.g., 'global')."
  }
}

variable "github_repo" {
  description = "GitHub repository in 'owner/repo' format allowed to deploy via keyless OIDC Workload Identity Federation."
  type        = string
  default     = "siddhant-ban/agentic-ai-digest"

  validation {
    condition     = can(regex("^[^/\\s]+/[^/\\s]+$", var.github_repo))
    error_message = "github_repo must be in 'owner/repo' format."
  }
}

variable "smtp_sender" {
  description = "Sender email address for SMTP delivery (e.g., your Gmail address)."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.smtp_sender))
    error_message = "smtp_sender must be a valid email address."
  }
}

variable "schedule_cron" {
  description = "Cron schedule for the daily Cloud Scheduler trigger (default: 12:00 UTC daily)."
  type        = string
  default     = "0 12 * * *"
}

variable "schedule_timezone" {
  description = "IANA timezone for Cloud Scheduler cron evaluation."
  type        = string
  default     = "Etc/UTC"
}

variable "research_model" {
  description = "Vertex AI Gemini model used by the ADK ResearchAgent."
  type        = string
  default     = "gemini-3.1-flash-lite"
}

variable "synthesis_model" {
  description = "Vertex AI Gemini model used by the ADK SynthesisAgent."
  type        = string
  default     = "gemini-3.1-flash-lite"
}

variable "critic_model" {
  description = "Vertex AI Gemini model used by the ADK CriticAgent."
  type        = string
  default     = "gemini-3.1-flash-lite"
}

variable "monthly_budget_usd" {
  description = "Monthly GCP billing budget cap in your billing account's currency for alert notifications (default: 10)."
  type        = number
  default     = 10

  validation {
    condition     = var.monthly_budget_usd >= 1 && floor(var.monthly_budget_usd) == var.monthly_budget_usd
    error_message = "monthly_budget_usd must be a whole number of at least 1."
  }
}

variable "budget_currency_code" {
  description = "Optional ISO 4217 currency code (e.g., USD, CAD, EUR). Leave empty to automatically match your GCP billing account currency."
  type        = string
  default     = ""
}

variable "google_oauth_client_id" {
  description = "Google Identity Services Web OAuth 2.0 Client ID for the self-service portal."
  type        = string
  default     = ""
}

variable "admin_emails" {
  description = "Comma-separated list of admin Google account email addresses authorized for /admin."
  type        = string
  default     = ""
}

variable "max_active_profiles" {
  description = "Maximum number of active self-service subscriber profiles before waitlist gating activates."
  type        = number
  default     = 25

  validation {
    condition     = var.max_active_profiles >= 1 && floor(var.max_active_profiles) == var.max_active_profiles
    error_message = "max_active_profiles must be a whole number of at least 1."
  }
}

variable "max_welcome_digests_per_day" {
  description = "Global daily cap on immediate Welcome Digest Cloud Run Job triggers from the web portal."
  type        = number
  default     = 10

  validation {
    condition     = var.max_welcome_digests_per_day >= 0 && floor(var.max_welcome_digests_per_day) == var.max_welcome_digests_per_day
    error_message = "max_welcome_digests_per_day must be a whole number of at least 0."
  }
}

variable "min_age_years" {
  description = "Minimum user age required to activate a subscriber profile or join the waitlist."
  type        = number
  default     = 16

  validation {
    condition     = var.min_age_years >= 13 && var.min_age_years <= 21 && floor(var.min_age_years) == var.min_age_years
    error_message = "min_age_years must be a whole number between 13 and 21."
  }
}

variable "sender_postal_address" {
  description = "Optional physical mailing address (e.g., PO Box or CMRA) displayed in email footers and /legal#dmca."
  type        = string
  default     = ""
}

variable "operator_name" {
  description = "Display name of the operator shown on the /legal privacy, terms, and DMCA policy page."
  type        = string
  default     = "Agentic News Digest"
}

variable "dmca_agent_name" {
  description = "Optional Designated Copyright Agent name displayed on /legal#dmca (defaults to operator_name)."
  type        = string
  default     = ""
}

variable "dmca_agent_email" {
  description = "Optional Designated Copyright Agent email displayed on /legal#dmca (falls back to smtp_sender)."
  type        = string
  default     = ""
}

variable "blocked_feed_domains" {
  description = "Comma-separated list of publisher domains excluded from RSS ingestion and custom feed additions."
  type        = string
  default     = ""
}
