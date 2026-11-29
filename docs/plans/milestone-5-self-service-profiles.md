# Milestone 5: Self-Service User Profiles, Topics & Public Web Portal

> **Antigravity Workflow:** Execute in **3 focused slices (5A -> 5B -> 5C)**, each in a fresh conversation on its own branch (`milestone-5a/multi-user-pipeline`, `milestone-5b/self-service-web`, `milestone-5c/web-infra-cicd`). Commit cleanly at each task checkpoint and cap review to 1 pass per slice (Critical/Important issues only, per `AGENTS.md`).  
> **Master Spec:** `docs/plans/DESIGN_SPEC.md`

> [!IMPORTANT]
> **Verification Policy (Eval-First & Always Free Guardrails)**
> - **DO NOT** write mock-heavy unit tests (`genai.Client`, ADK `Runner`, Firestore SDK internals, or Cloud Run HTTP clients).
> - **DO** add thin deterministic invariants in `tests/test_invariants_self_service.py` (catalog integrity, topic sanitization, HMAC tokens, cadence math, per-recipient isolation).
> - **DO** verify Slice 5A via `ruff`, `mypy`, `pytest`, `agentic-emailer-eval --mode deterministic`, and `--dry-run`; verify Slice 5B interactively in browser with `LOCAL_DEV_AUTH=true`; verify Slice 5C via `terraform fmt -check`, `terraform validate`, and `docker build`.
> - **Strict Always Free Guardrails:**
>   1. Cloud Run Service (`agentic-emailer-web`) in `us-central1`, `min_instance_count = 0`, `max_instance_count = 2`.
>   2. Reuse the single Docker image (`agentic-emailer:latest`) for both `run` (Job) and `web` (Service) — zero extra Artifact Registry storage.
>   3. Secret Manager stays at <= 2 secrets (`agentic-emailer-smtp-password`, `agentic-emailer-web-signing-secret`) = 2/6 Always Free limit (Google Identity Services ID tokens need zero OAuth client secret).
>   4. Cloud Scheduler stays at 1 job (cadence filtering happens in-process).

**Goal:** Move recipient profile and topic management from manual JSON seeding (`seed-profiles`) to a public, self-service Cloud Run web portal backed by Google Sign-In, curated starter topics + LLM-moderated custom topics + live-validated custom RSS feeds, a 25-user capacity cap with waitlist & VIP invite codes, rate-limited async Welcome Digest triggers, RFC 8058 one-click unsubscribe, `/admin` console, and multi-user pipeline hardening.

---

## Architecture Overview

```mermaid
flowchart TD
    USER["Public Visitor / Subscriber"] -->|Google Sign-In ID Token| WEB["Cloud Run Service (agentic-emailer-web)\nFastAPI + Jinja2, scale-to-zero, us-central1"]
    ADMIN["Admin (ADMIN_EMAILS)"] -->|/admin Console| WEB

    WEB -->|Profiles, Waitlist,\nInvite Codes, Rate Limits| FS["Cloud Firestore Native (us-central1)\nrecipients | waitlist | invite_codes | web_rate_limits\nseen_articles | story_clusters | runs"]
    WEB -->|Custom Topic Moderation\nGemini Flash-Lite| VTX["Vertex AI Gemini"]
    WEB -->|Live SSRF-Safe RSS Probe| RSS_EXT["Public RSS/Atom Feeds"]
    WEB -->|"Send Welcome Digest Now"\nPOST :run (args: --recipient id --welcome)| CRJ["Cloud Run Job (agentic-digest-job)"]

    CS["Cloud Scheduler (Daily 12:00 UTC)"] -->|Scheduled Run| CRJ
    CRJ -->|Load Due Profiles & Per-Recipient Memory| FS
    CRJ -->|Fair Multi-Topic Research + Synthesis + Critic| VTX
    CRJ -->|Digest + Signed One-Click Unsubscribe Footer| SMTP["Gmail SMTP"]
    SMTP -->|Email| USER
    USER -->|GET/POST /unsubscribe/token| WEB
```

---

## Slice 5A: Multi-User Pipeline, Storage & Topic Guardrails

> **Recommended Workflow:** Fresh chat with `/goal` on branch `milestone-5a/multi-user-pipeline`.

### File Map (Slice 5A)
- **Modify:** `src/agentic_emailer/models.py` (backwards-compatible `RecipientProfile` extensions + `StarterTopic`, `WaitlistEntry`, `InviteCode`, `TopicModerationVerdict`)
- **Modify:** `src/agentic_emailer/config.py` (web/OAuth/capacity/rate-limit/moderation/batch settings)
- **Create:** `src/agentic_emailer/topics/__init__.py`
- **Create:** `src/agentic_emailer/topics/catalog.py` (14 curated starter topics across 5 categories + `resolve_profile_topics_and_feeds`)
- **Create:** `src/agentic_emailer/topics/validation.py` (deterministic topic sanitizer, subject-prefix sanitizer, live SSRF-safe RSS feed validator, cadence & lookback helpers)
- **Create:** `src/agentic_emailer/topics/moderator.py` (Gemini Flash-Lite structured `TopicModerationVerdict` check, fail-closed)
- **Create:** `src/agentic_emailer/web/__init__.py`
- **Create:** `src/agentic_emailer/web/tokens.py` (domain-separated HMAC-SHA256 tokens for `session`, `csrf`, `unsubscribe`, plus `derive_profile_id`)
- **Modify:** `src/agentic_emailer/memory/protocol.py` (per-recipient `get_seen_urls_by_recipient`, `PriorClusterRecord.recipient_ids_sent`, profile CRUD, waitlist, invite codes, atomic rate limits)
- **Modify:** `src/agentic_emailer/memory/firestore_store.py` (implement new `MemoryStore` methods with single-field queries & transactions; prune expired `web_rate_limits`)
- **Modify:** `src/agentic_emailer/memory/local_json.py` (exact local JSON parity for all new `MemoryStore` methods)
- **Modify:** `src/agentic_emailer/pipeline.py` (cadence filtering, `--welcome` / `ignore_cadence`, per-recipient `seen_articles` & `story_clusters` isolation, fair multi-topic `ResearchAgent` batching, email unsubscribe/manage footer wiring)
- **Modify:** `src/agentic_emailer/agents/research_agent.py`, `synthesis_agent.py`, `critic_agent.py` (wrap topics in `<target_topics>` data delimiters; support per-batch search/scrape ceilings)
- **Modify:** `src/agentic_emailer/delivery/protocol.py`, `smtp_sender.py`, `renderer.py` (sanitized `extra_headers` for RFC 8058 `List-Unsubscribe`, footer `manage_url` & `unsubscribe_url`)
- **Modify:** `src/agentic_emailer/cli.py` (add `--welcome` flag to `run`)
- **Create:** `tests/test_invariants_self_service.py` (thin synchronous zero-mock invariants)

### Tasks (Slice 5A)
1. **Domain Models, Settings & Topic Catalog:** Extend `models.py` and `config.py`; create `topics/catalog.py` with 14 starter topics across AI/Tech, Startups/Business, Markets/Finance, Science/Health, and World/Policy.
2. **Deterministic Validation, LLM Moderator & HMAC Tokens:** Implement `topics/validation.py`, `topics/moderator.py`, and `web/tokens.py`.
3. **MemoryStore Extensions (Local + Firestore):** Update `memory/protocol.py`, `local_json.py`, and `firestore_store.py` for per-recipient memory isolation, profile CRUD, waitlist, invite codes, and atomic rate limits.
4. **Multi-User Pipeline, Agent Hardening & Unsubscribe Footers:** Update `pipeline.py`, `research_agent.py`, `synthesis_agent.py`, `critic_agent.py`, `delivery/*`, and `cli.py` (`--welcome`).
5. **Thin Deterministic Invariants & Exit Gate:** Add `tests/test_invariants_self_service.py` and pass all 5A checks.

### Slice 5A Exit Gate
```powershell
uv run --no-sync ruff check src tests evals
uv run --no-sync mypy src evals
uv run --no-sync pytest -v
uv run --no-sync agentic-emailer-eval --mode deterministic
uv run --no-sync agentic-emailer run --dry-run
```

---

## Slice 5B: FastAPI Self-Service Web App, Google Sign-In & `/admin`

> **Recommended Workflow:** Fresh chat in **standard interactive mode** (no `/goal` or `/boost`) on branch `milestone-5b/self-service-web` so you can preview `localhost:8080` in your browser and steer layout/copy mid-flight. Use `/compact` if iterations get long.

### File Map (Slice 5B)
- **Modify:** `pyproject.toml` (add `fastapi>=0.115.0`, `uvicorn>=0.34.0`, `jinja2>=3.1.0`, `python-multipart>=0.0.20`, `google-auth>=2.38.0`; include `web/templates/*` and `web/static/*` in wheel package data)
- **Create:** `src/agentic_emailer/web/jobs.py` (async Cloud Run Jobs v2 `:run` trigger via `httpx` + ADC, plus local subprocess/dry-run fallback)
- **Create:** `src/agentic_emailer/web/auth.py` (Google Identity Services ID token verification + `g_csrf_token` check, session cookies, `require_user`, `require_admin`, `LOCAL_DEV_AUTH` guarded against `K_SERVICE`)
- **Create:** `src/agentic_emailer/web/app.py` (FastAPI app, security headers middleware, `/healthz`, `/`, `/auth/*`, `/dashboard`, `/profile*`, `/waitlist`, `/unsubscribe/{token}`, `/admin*`)
- **Create:** `src/agentic_emailer/web/templates/base.html`, `landing.html`, `dashboard.html`, `unsubscribe.html`, `admin.html`
- **Create:** `src/agentic_emailer/web/static/app.css`
- **Modify:** `src/agentic_emailer/cli.py` (add `agentic-emailer web --host --port` subcommand)

### Tasks (Slice 5B)
1. **Dependencies, Auth & Cloud Run Job Trigger:** Update `pyproject.toml`, create `web/auth.py` and `web/jobs.py`.
2. **FastAPI Routes & Security Middleware:** Implement `web/app.py` with CSRF checks, security headers, capacity enforcement, rate-limited welcome trigger, RFC 8058 one-click unsubscribe, and `/admin` routes.
3. **Templates, Styling & CLI Subcommand:** Build Jinja2 templates + `static/app.css` and wire `agentic-emailer web` in `cli.py`.
4. **Interactive Local Browser Verification:** Start `uv run agentic-emailer web --port 8080` with `LOCAL_DEV_AUTH=true` and verify onboarding, starter + custom topic moderation, live RSS probe, welcome cooldown, waitlist/invite cap, `/admin`, and `/unsubscribe/{token}`.

### Slice 5B Exit Gate
```powershell
uv run --no-sync ruff check src tests evals
uv run --no-sync mypy src evals
uv run --no-sync pytest -v
```
Plus manual browser walkthrough on `http://localhost:8080`.

---

## Slice 5C: Container, Terraform Infrastructure, CI/CD & Docs

> **Recommended Workflow:** Fresh chat with `/goal` on branch `milestone-5c/web-infra-cicd`.

### File Map (Slice 5C)
- **Modify:** `Dockerfile` (`ENTRYPOINT ["agentic-emailer"]`, `CMD ["run"]`, `EXPOSE 8080`)
- **Modify:** `infra/terraform/main.tf` (add `google_secret_manager_secret.web_signing_secret`)
- **Modify:** `infra/terraform/variables.tf` & `terraform.tfvars.example` (`google_oauth_client_id`, `admin_emails`, `max_active_profiles`, `max_welcome_digests_per_day`)
- **Modify:** `infra/terraform/iam.tf` (`web-app-sa` with `datastore.user`, `aiplatform.user`, `logging.logWriter`, scoped `web_signing_secret` accessor, scoped `run.developer` on `agentic-digest-job`; grant `digest_runner` scoped access to `web_signing_secret`; grant `github_deploy` `actAs` on `web_app`)
- **Modify:** `infra/terraform/cloud_run.tf` (`google_cloud_run_v2_service.web` scale-to-zero + public invoker; wire `PUBLIC_WEB_BASE_URL` and `WEB_SIGNING_SECRET` into `agentic-digest-job` + explicit `args = ["run"]`)
- **Modify:** `infra/terraform/outputs.tf` (`web_service_name`, `web_service_url`)
- **Modify:** `.github/workflows/ci.yml` (add `docker run --rm agentic-emailer:ci web --help` smoke check)
- **Modify:** `.github/workflows/deploy.yml` (update both `agentic-digest-job` and `agentic-emailer-web` on push to `main`)
- **Modify:** `docs/GCP_BOOTSTRAP.md`, `README.md` (OAuth Consent Screen + Web OAuth Client setup, `web-signing-secret` creation, local `LOCAL_DEV_AUTH` instructions)

### Tasks (Slice 5C)
1. **Dockerfile Dual Entrypoint & CI Smoke Check:** Update `Dockerfile` and `.github/workflows/ci.yml`.
2. **Terraform Web Service, IAM & Secret Wiring:** Update `main.tf`, `variables.tf`, `terraform.tfvars.example`, `iam.tf`, `cloud_run.tf`, and `outputs.tf`.
3. **Keyless Deploy Workflow & Bootstrap Docs:** Update `.github/workflows/deploy.yml`, `docs/GCP_BOOTSTRAP.md`, and `README.md`.

### Slice 5C Exit Gate
```powershell
terraform -chdir=infra/terraform fmt -check -recursive
terraform -chdir=infra/terraform init -backend=false
terraform -chdir=infra/terraform validate
docker build -t agentic-emailer:local .
docker run --rm agentic-emailer:local --help
docker run --rm agentic-emailer:local web --help
uv run --no-sync ruff check src tests evals
uv run --no-sync mypy src evals
uv run --no-sync pytest -v
```
