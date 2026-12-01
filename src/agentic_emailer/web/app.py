"""FastAPI self-service web portal, Google Sign-In, RFC 8058 unsubscribe, and /admin console."""

from __future__ import annotations

import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote_plus

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from agentic_emailer.config import Settings
from agentic_emailer.ingestion.rss import normalize_url
from agentic_emailer.memory import MemoryStore, create_memory_store, ensure_utc
from agentic_emailer.models import (
    EMAIL_REGEX,
    CadenceType,
    InviteCode,
    RecipientProfile,
    WaitlistEntry,
)
from agentic_emailer.pipeline import close_memory_store
from agentic_emailer.topics.catalog import (
    STARTER_TOPICS_BY_ID,
    list_starter_topics_by_category,
    resolve_profile_topics_and_feeds,
)
from agentic_emailer.topics.moderator import moderate_custom_topic
from agentic_emailer.topics.validation import (
    lookback_hours_for_cadence,
    sanitize_subject_prefix,
    validate_rss_feed_url,
)
from agentic_emailer.web.auth import (
    LOCAL_DEV_DEFAULT_ADMIN_EMAIL,
    AuthenticatedUser,
    clear_session_cookie,
    get_current_user,
    is_local_dev_auth_enabled,
    issue_csrf_token_for_user,
    resolve_signing_secret,
    set_session_cookie,
    validate_csrf_for_user,
    verify_google_credential,
    verify_google_gis_csrf,
)
from agentic_emailer.web.jobs import trigger_welcome_digest
from agentic_emailer.web.tokens import (
    create_unsubscribe_token,
    derive_profile_id,
    verify_unsubscribe_token,
)

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

ALLOWED_CADENCES: frozenset[str] = frozenset({"daily", "every_2_days", "weekly"})

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' https://accounts.google.com/gsi/client; "
    "style-src 'self' https://accounts.google.com/gsi/style; "
    "font-src 'self'; "
    "frame-src https://accounts.google.com/gsi/; "
    "connect-src 'self' https://accounts.google.com/gsi/; "
    "img-src 'self' data: https:; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def _redirect(path: str, *, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    params: list[str] = []
    if msg:
        params.append(f"msg={quote_plus(msg[:200])}")
    if err:
        params.append(f"err={quote_plus(err[:200])}")
    target = f"{path}?{'&'.join(params)}" if params else path
    return RedirectResponse(url=target, status_code=303)


def _client_key(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def _compute_welcome_cooldown(
    profile: RecipientProfile | None,
    settings: Settings,
    now: datetime | None = None,
) -> tuple[bool, int]:
    """Return `(can_trigger, minutes_remaining)` for the welcome digest cooldown."""
    if profile is None or profile.last_welcome_triggered_at is None:
        return True, 0
    current = ensure_utc(now or datetime.now(UTC))
    next_allowed = ensure_utc(profile.last_welcome_triggered_at) + timedelta(
        hours=settings.welcome_cooldown_hours
    )
    if current >= next_allowed:
        return True, 0
    remaining_seconds = int((next_allowed - current).total_seconds())
    return False, max(1, (remaining_seconds + 59) // 60)


def _format_utc(dt: datetime | None) -> str:
    if dt is None:
        return "Never"
    return ensure_utc(dt).strftime("%Y-%m-%d %H:%M UTC")


def create_app(
    settings: Settings | None = None,
    store: MemoryStore | None = None,
) -> FastAPI:
    """Build and wire the FastAPI self-service web portal."""
    app_settings = settings or Settings()
    owns_store = store is None
    active_store: MemoryStore = store or create_memory_store(app_settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if not is_local_dev_auth_enabled(app_settings):
            # Fail fast at startup in production if signing secret is missing.
            resolve_signing_secret(app_settings)
        yield
        if owns_store:
            await close_memory_store(active_store)

    app = FastAPI(
        title="Agentic News Digest Portal",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = app_settings
    app.state.store = active_store

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.globals["format_utc"] = _format_utc

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        return response

    def _base_context(request: Request, user: AuthenticatedUser | None) -> dict[str, Any]:
        operator_name = app_settings.operator_name.strip() or "Agentic News Digest"
        dmca_agent_name = app_settings.dmca_agent_name.strip() or operator_name
        return {
            "request": request,
            "user": user,
            "csrf_token": issue_csrf_token_for_user(app_settings, user),
            "local_dev_auth": is_local_dev_auth_enabled(app_settings),
            "local_dev_default_admin": LOCAL_DEV_DEFAULT_ADMIN_EMAIL,
            "google_oauth_client_id": app_settings.google_oauth_client_id.strip(),
            "public_web_base_url": app_settings.public_web_base_url.strip().rstrip("/"),
            "min_age_years": app_settings.min_age_years,
            "operator_name": operator_name,
            "sender_postal_address": app_settings.sender_postal_address.strip(),
            "dmca_agent_name": dmca_agent_name,
            "dmca_agent_email": app_settings.resolve_dmca_agent_email(),
            "msg": (request.query_params.get("msg") or "").strip(),
            "err": (request.query_params.get("err") or "").strip(),
        }

    async def _load_user_profile(user: AuthenticatedUser) -> RecipientProfile | None:
        profile = await active_store.get_profile(user.profile_id)
        if profile is None:
            profile = await active_store.get_profile_by_email(user.email)
        return profile

    def _require_csrf(csrf_token: str, user: AuthenticatedUser | None) -> None:
        if not validate_csrf_for_user(app_settings, csrf_token, user):
            raise HTTPException(status_code=403, detail="Invalid or expired CSRF token.")

    def _require_admin_user(request: Request) -> AuthenticatedUser | RedirectResponse:
        user = get_current_user(request, app_settings)
        if user is None:
            return _redirect("/", err="Please sign in to access the admin console.")
        if not user.is_admin:
            raise HTTPException(status_code=403, detail="Admin access required.")
        return user

    # ------------------------------------------------------------------
    # Health & Landing
    # ------------------------------------------------------------------
    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.get("/", response_class=HTMLResponse)
    async def landing(request: Request) -> Response:
        user = get_current_user(request, app_settings)
        active_count = await active_store.count_active_profiles()
        max_active = app_settings.max_active_profiles
        spots_remaining = max(0, max_active - active_count)
        ctx = _base_context(request, user)
        ctx.update(
            {
                "active_count": active_count,
                "max_active_profiles": max_active,
                "spots_remaining": spots_remaining,
                "is_full": spots_remaining == 0,
                "grouped_topics": list_starter_topics_by_category(),
                "login_uri": (
                    f"{ctx['public_web_base_url']}/auth/google"
                    if ctx["public_web_base_url"]
                    else str(request.url_for("auth_google"))
                ),
            }
        )
        return templates.TemplateResponse(request, "landing.html", ctx)

    @app.get("/legal", response_class=HTMLResponse)
    async def legal_page(request: Request) -> Response:
        user = get_current_user(request, app_settings)
        ctx = _base_context(request, user)
        return templates.TemplateResponse(request, "legal.html", ctx)

    @app.get("/privacy")
    async def privacy_redirect() -> Response:
        return RedirectResponse(url="/legal#privacy", status_code=302)

    @app.get("/dmca")
    async def dmca_redirect() -> Response:
        return RedirectResponse(url="/legal#dmca", status_code=302)

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------
    @app.post("/auth/google", name="auth_google")
    async def auth_google(
        request: Request,
        credential: str = Form(default=""),
        g_csrf_token: str = Form(default=""),
    ) -> Response:
        cookie_csrf = request.cookies.get("g_csrf_token")
        if not verify_google_gis_csrf(cookie_csrf, g_csrf_token):
            return _redirect("/", err="Google Sign-In CSRF check failed. Please try again.")

        try:
            user = await verify_google_credential(credential, app_settings)
        except Exception as exc:
            logger.warning("Google Sign-In failed: %s", exc)
            return _redirect("/", err="Google Sign-In verification failed. Please try again.")

        existing = await _load_user_profile(user)
        effective_profile_id = existing.id if existing is not None else user.profile_id

        response = _redirect("/dashboard", msg=f"Signed in as {user.email}.")
        set_session_cookie(
            response,
            request,
            app_settings,
            profile_id=effective_profile_id,
            email=user.email,
            display_name=user.display_name,
            auth_sub=user.auth_sub,
        )
        return response

    @app.post("/auth/dev-login")
    async def auth_dev_login(
        request: Request,
        email: str = Form(default=""),
        display_name: str = Form(default=""),
        csrf_token: str = Form(default=""),
    ) -> Response:
        if not is_local_dev_auth_enabled(app_settings):
            raise HTTPException(status_code=404, detail="Not found.")

        current_user = get_current_user(request, app_settings)
        _require_csrf(csrf_token, current_user)

        cleaned_email = email.strip().lower()
        if not EMAIL_REGEX.match(cleaned_email):
            return _redirect("/", err="Enter a valid email address for local dev sign-in.")

        existing = await active_store.get_profile_by_email(cleaned_email)
        profile_id = existing.id if existing is not None else derive_profile_id(cleaned_email)
        clean_name = " ".join(display_name.split()).strip()[:80] or cleaned_email.split("@")[0]

        response = _redirect("/dashboard", msg=f"Signed in (local dev) as {cleaned_email}.")
        set_session_cookie(
            response,
            request,
            app_settings,
            profile_id=profile_id,
            email=cleaned_email,
            display_name=clean_name,
            auth_sub=f"dev:{profile_id}",
        )
        return response

    @app.post("/auth/logout")
    async def auth_logout(
        request: Request,
        csrf_token: str = Form(default=""),
    ) -> Response:
        user = get_current_user(request, app_settings)
        _require_csrf(csrf_token, user)
        response = _redirect("/", msg="You have been signed out.")
        clear_session_cookie(response, request, app_settings)
        return response

    # ------------------------------------------------------------------
    # Subscriber Dashboard & Profile Management
    # ------------------------------------------------------------------
    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard(request: Request) -> Response:
        user = get_current_user(request, app_settings)
        if user is None:
            return _redirect("/", err="Please sign in to manage your digest profile.")

        profile = await _load_user_profile(user)
        active_count = await active_store.count_active_profiles()
        max_active = app_settings.max_active_profiles
        is_full = active_count >= max_active

        existing_active = bool(
            profile is not None and profile.enabled and profile.unsubscribed_at is None
        )
        needs_slot = not existing_active

        waitlist_entries = await active_store.list_waitlist()
        waitlist_entry = next(
            (w for w in waitlist_entries if w.email_address.lower() == user.email),
            None,
        )

        can_welcome, welcome_wait_mins = _compute_welcome_cooldown(profile, app_settings)
        resolved_topics: list[str] = []
        resolved_feeds_count = 0
        if profile is not None:
            resolved_topics, resolved_feeds = resolve_profile_topics_and_feeds(profile)
            resolved_feeds_count = len(resolved_feeds)

        dev_unsubscribe_url = ""
        if profile is not None and is_local_dev_auth_enabled(app_settings):
            secret = resolve_signing_secret(app_settings)
            unsub_token = create_unsubscribe_token(secret, profile.id, profile.email_address)
            dev_unsubscribe_url = f"/unsubscribe/{unsub_token}"

        ctx = _base_context(request, user)
        ctx.update(
            {
                "profile": profile,
                "grouped_topics": list_starter_topics_by_category(),
                "selected_starter_ids": set(profile.starter_topic_ids) if profile else set(),
                "active_count": active_count,
                "max_active_profiles": max_active,
                "spots_remaining": max(0, max_active - active_count),
                "is_full": is_full,
                "needs_slot": needs_slot,
                "waitlist_entry": waitlist_entry,
                "can_welcome": can_welcome,
                "welcome_wait_mins": welcome_wait_mins,
                "welcome_cooldown_hours": app_settings.welcome_cooldown_hours,
                "max_starter_topics": app_settings.max_starter_topics_per_user,
                "max_custom_topics": app_settings.max_custom_topics_per_user,
                "max_custom_feeds": app_settings.max_custom_feeds_per_user,
                "resolved_topics_count": len(resolved_topics),
                "resolved_feeds_count": resolved_feeds_count,
                "dev_unsubscribe_url": dev_unsubscribe_url,
            }
        )
        return templates.TemplateResponse(request, "dashboard.html", ctx)

    @app.post("/profile")
    async def save_profile(
        request: Request,
        csrf_token: str = Form(default=""),
        display_name: str = Form(default=""),
        subject_prefix: str = Form(default="[Daily Digest]"),
        cadence: str = Form(default="daily"),
        max_highlights: int = Form(default=8),
        enabled: str | None = Form(default=None),
        age_confirmed: str | None = Form(default=None),
        starter_topic_ids: list[str] = Form(default=[]),  # noqa: B008
        invite_code: str = Form(default=""),
    ) -> Response:
        user = get_current_user(request, app_settings)
        if user is None:
            return _redirect("/", err="Please sign in first.")
        _require_csrf(csrf_token, user)

        clean_cadence = cadence.strip().lower()
        if clean_cadence not in ALLOWED_CADENCES:
            return _redirect("/dashboard", err="Unsupported delivery cadence selected.")
        typed_cadence: CadenceType = clean_cadence  # type: ignore[assignment]

        bounded_highlights = max(1, min(20, max_highlights))
        clean_starter_ids = [
            tid for tid in dict.fromkeys(t.strip() for t in starter_topic_ids)
            if tid in STARTER_TOPICS_BY_ID
        ]
        if len(clean_starter_ids) > app_settings.max_starter_topics_per_user:
            return _redirect(
                "/dashboard",
                err=(
                    f"Select at most {app_settings.max_starter_topics_per_user} starter topics."
                ),
            )

        existing = await _load_user_profile(user)
        now = datetime.now(UTC)
        is_enabled = enabled is not None or existing is None
        requires_age_confirm = existing is None or (
            is_enabled and existing.age_confirmed_at is None
        )
        if requires_age_confirm and age_confirmed is None:
            return _redirect(
                "/dashboard",
                err=(
                    f"Please confirm that you are at least {app_settings.min_age_years} years old "
                    "to activate your profile."
                ),
            )
        confirmed_at = (
            existing.age_confirmed_at
            if existing is not None and existing.age_confirmed_at is not None
            else (now if age_confirmed is not None else None)
        )
        clean_prefix = sanitize_subject_prefix(subject_prefix)
        clean_name = " ".join(display_name.split()).strip()[:80] or user.display_name
        lookback = lookback_hours_for_cadence(typed_cadence)

        if existing is not None:
            updated = existing.model_copy(
                update={
                    "display_name": clean_name,
                    "subject_prefix": clean_prefix,
                    "cadence": typed_cadence,
                    "lookback_hours": lookback,
                    "max_highlights": bounded_highlights,
                    "enabled": is_enabled,
                    "age_confirmed_at": confirmed_at,
                    "unsubscribed_at": None if is_enabled else (existing.unsubscribed_at or now),
                    "starter_topic_ids": clean_starter_ids,
                    "auth_sub": existing.auth_sub or user.auth_sub,
                    "updated_at": now,
                }
            )
            existing_is_active = existing.enabled and existing.unsubscribed_at is None
        else:
            updated = RecipientProfile(
                id=user.profile_id,
                email_address=user.email,
                display_name=clean_name,
                auth_sub=user.auth_sub,
                subject_prefix=clean_prefix,
                enabled=is_enabled,
                cadence=typed_cadence,
                lookback_hours=lookback,
                max_highlights=bounded_highlights,
                starter_topic_ids=clean_starter_ids,
                age_confirmed_at=confirmed_at,
                created_at=now,
                updated_at=now,
            )
            existing_is_active = False

        needs_slot = updated.enabled and updated.unsubscribed_at is None and not existing_is_active
        clean_invite = invite_code.strip().upper()

        if needs_slot and clean_invite:
            redeemed, redeem_msg = await active_store.redeem_invite_code(clean_invite, now=now)
            if not redeemed:
                return _redirect("/dashboard", err=redeem_msg)
            updated = updated.model_copy(update={"invited_by": clean_invite})
            await active_store.upsert_profiles([updated])
            await active_store.update_waitlist_status(user.email, "admitted")
            return _redirect(
                "/dashboard",
                msg="VIP invite code redeemed and your digest profile is now active!",
            )

        saved = await active_store.create_profile_with_capacity_check(
            updated,
            app_settings.max_active_profiles,
        )
        if not saved:
            return _redirect(
                "/dashboard",
                err=(
                    f"All {app_settings.max_active_profiles} active subscriber spots are currently "
                    "full. Join the waitlist below or enter a VIP invite code."
                ),
            )

        return _redirect("/dashboard", msg="Profile preferences saved.")

    @app.post("/profile/custom-topics")
    async def add_custom_topic(
        request: Request,
        csrf_token: str = Form(default=""),
        topic: str = Form(default=""),
    ) -> Response:
        user = get_current_user(request, app_settings)
        if user is None:
            return _redirect("/", err="Please sign in first.")
        _require_csrf(csrf_token, user)

        profile = await _load_user_profile(user)
        if profile is None:
            return _redirect(
                "/dashboard",
                err="Save your profile first before adding custom topics.",
            )

        if len(profile.custom_topics) >= app_settings.max_custom_topics_per_user:
            return _redirect(
                "/dashboard",
                err=f"Maximum of {app_settings.max_custom_topics_per_user} custom topics reached.",
            )

        allowed_rate, _ = await active_store.check_and_increment_rate_limit(
            f"moderate:{profile.id}",
            limit=15,
            window_seconds=3600,
        )
        if not allowed_rate:
            return _redirect(
                "/dashboard",
                err="Too many custom topic checks this hour. Please try again later.",
            )

        verdict = await moderate_custom_topic(topic, app_settings)
        if not verdict.allowed:
            return _redirect("/dashboard", err=verdict.reason or "Custom topic was not approved.")

        existing_lower = {t.lower() for t in profile.custom_topics}
        if verdict.sanitized_topic.lower() in existing_lower:
            return _redirect("/dashboard", msg="That custom topic is already in your profile.")

        updated = profile.model_copy(
            update={
                "custom_topics": [*profile.custom_topics, verdict.sanitized_topic],
                "updated_at": datetime.now(UTC),
            }
        )
        await active_store.upsert_profiles([updated])
        return _redirect("/dashboard", msg=f"Added custom topic: {verdict.sanitized_topic}")

    @app.post("/profile/custom-topics/remove")
    async def remove_custom_topic(
        request: Request,
        csrf_token: str = Form(default=""),
        topic: str = Form(default=""),
    ) -> Response:
        user = get_current_user(request, app_settings)
        if user is None:
            return _redirect("/", err="Please sign in first.")
        _require_csrf(csrf_token, user)

        profile = await _load_user_profile(user)
        if profile is None:
            return _redirect("/dashboard")

        target = topic.strip().lower()
        remaining = [t for t in profile.custom_topics if t.strip().lower() != target]
        updated = profile.model_copy(
            update={"custom_topics": remaining, "updated_at": datetime.now(UTC)}
        )
        await active_store.upsert_profiles([updated])
        return _redirect("/dashboard", msg="Custom topic removed.")

    @app.post("/profile/custom-feeds")
    async def add_custom_feed(
        request: Request,
        csrf_token: str = Form(default=""),
        feed_url: str = Form(default=""),
        feed_name: str = Form(default=""),
    ) -> Response:
        user = get_current_user(request, app_settings)
        if user is None:
            return _redirect("/", err="Please sign in first.")
        _require_csrf(csrf_token, user)

        profile = await _load_user_profile(user)
        if profile is None:
            return _redirect(
                "/dashboard",
                err="Save your profile first before adding custom RSS feeds.",
            )

        if len(profile.custom_feeds) >= app_settings.max_custom_feeds_per_user:
            return _redirect(
                "/dashboard",
                err=f"Maximum of {app_settings.max_custom_feeds_per_user} custom feeds reached.",
            )

        allowed_rate, _ = await active_store.check_and_increment_rate_limit(
            f"rss_probe:{profile.id}",
            limit=15,
            window_seconds=3600,
        )
        if not allowed_rate:
            return _redirect(
                "/dashboard",
                err="Too many RSS feed probes this hour. Please try again later.",
            )

        try:
            validated_feed = await validate_rss_feed_url(
                feed_url,
                feed_name=feed_name.strip() or None,
                blocked_domains=app_settings.parsed_blocked_feed_domains(),
            )
        except ValueError as exc:
            return _redirect("/dashboard", err=str(exc))

        existing_norm = {normalize_url(f.url) for f in profile.custom_feeds}
        if normalize_url(validated_feed.url) in existing_norm:
            return _redirect("/dashboard", msg="That RSS feed is already in your profile.")

        updated = profile.model_copy(
            update={
                "custom_feeds": [*profile.custom_feeds, validated_feed],
                "updated_at": datetime.now(UTC),
            }
        )
        await active_store.upsert_profiles([updated])
        return _redirect("/dashboard", msg=f"Validated and added feed: {validated_feed.name}")

    @app.post("/profile/custom-feeds/remove")
    async def remove_custom_feed(
        request: Request,
        csrf_token: str = Form(default=""),
        feed_url: str = Form(default=""),
    ) -> Response:
        user = get_current_user(request, app_settings)
        if user is None:
            return _redirect("/", err="Please sign in first.")
        _require_csrf(csrf_token, user)

        profile = await _load_user_profile(user)
        if profile is None:
            return _redirect("/dashboard")

        target = normalize_url(feed_url)
        remaining = [f for f in profile.custom_feeds if normalize_url(f.url) != target]
        updated = profile.model_copy(
            update={"custom_feeds": remaining, "updated_at": datetime.now(UTC)}
        )
        await active_store.upsert_profiles([updated])
        return _redirect("/dashboard", msg="Custom RSS feed removed.")

    @app.post("/profile/welcome")
    async def send_welcome_digest(
        request: Request,
        csrf_token: str = Form(default=""),
    ) -> Response:
        user = get_current_user(request, app_settings)
        if user is None:
            return _redirect("/", err="Please sign in first.")
        _require_csrf(csrf_token, user)

        profile = await _load_user_profile(user)
        if profile is None or not profile.enabled or profile.unsubscribed_at is not None:
            return _redirect(
                "/dashboard",
                err="Activate and save your profile before sending a Welcome Digest.",
            )

        resolved_topics, resolved_feeds = resolve_profile_topics_and_feeds(profile)
        if not resolved_topics and not resolved_feeds:
            return _redirect(
                "/dashboard",
                err="Select at least one starter topic, custom topic, or RSS feed first.",
            )

        now = datetime.now(UTC)
        can_trigger, wait_mins = _compute_welcome_cooldown(profile, app_settings, now=now)
        if not can_trigger:
            return _redirect(
                "/dashboard",
                err=(
                    f"Welcome digest cooldown active. You can trigger another one in ~{wait_mins} "
                    "minute(s)."
                ),
            )

        allowed_daily, _ = await active_store.check_and_increment_rate_limit(
            "welcome:global:daily",
            limit=app_settings.max_welcome_digests_per_day,
            window_seconds=86400,
            now=now,
        )
        if not allowed_daily:
            return _redirect(
                "/dashboard",
                err=(
                    "Daily welcome digest capacity reached for today. Your next digest will "
                    "arrive on your regular schedule."
                ),
            )

        result = await trigger_welcome_digest(profile.id, app_settings)
        if not result.triggered:
            return _redirect("/dashboard", err=result.message)

        updated = profile.model_copy(
            update={"last_welcome_triggered_at": now, "updated_at": now}
        )
        await active_store.upsert_profiles([updated])
        return _redirect("/dashboard", msg=result.message)

    @app.post("/profile/delete")
    async def delete_own_profile(
        request: Request,
        csrf_token: str = Form(default=""),
    ) -> Response:
        user = get_current_user(request, app_settings)
        if user is None:
            return _redirect("/", err="Please sign in first.")
        _require_csrf(csrf_token, user)

        profile = await _load_user_profile(user)
        if profile is not None:
            await active_store.delete_profile(profile.id)

        response = _redirect("/", msg="Your profile has been deleted.")
        clear_session_cookie(response, request, app_settings)
        return response

    # ------------------------------------------------------------------
    # Waitlist
    # ------------------------------------------------------------------
    @app.post("/waitlist")
    async def join_waitlist(
        request: Request,
        csrf_token: str = Form(default=""),
        email_address: str = Form(default=""),
        display_name: str = Form(default=""),
        notes: str = Form(default=""),
        age_confirmed: str | None = Form(default=None),
    ) -> Response:
        user = get_current_user(request, app_settings)
        _require_csrf(csrf_token, user)

        target_email = (user.email if user is not None else email_address).strip().lower()
        redirect_target = "/dashboard" if user is not None else "/"

        if not EMAIL_REGEX.match(target_email):
            return _redirect(redirect_target, err="Enter a valid email address to join waitlist.")

        existing_profile = await _load_user_profile(user) if user is not None else None
        existing_age_confirmed = (
            existing_profile.age_confirmed_at if existing_profile is not None else None
        )
        if existing_age_confirmed is None and age_confirmed is None:
            return _redirect(
                redirect_target,
                err=(
                    f"Please confirm that you are at least {app_settings.min_age_years} years old "
                    "to join the waitlist."
                ),
            )

        allowed, _ = await active_store.check_and_increment_rate_limit(
            f"waitlist:{_client_key(request)}",
            limit=5,
            window_seconds=3600,
        )
        if not allowed:
            return _redirect(
                redirect_target,
                err="Too many waitlist requests from your network. Please try again later.",
            )

        entry = WaitlistEntry(
            email_address=target_email,
            display_name=(display_name.strip() or (user.display_name if user else ""))[:80],
            auth_sub=user.auth_sub if user else None,
            age_confirmed_at=existing_age_confirmed or datetime.now(UTC),
            notes=notes.strip()[:200],
        )
        await active_store.add_to_waitlist(entry)
        return _redirect(
            redirect_target,
            msg=f"{target_email} has been added to the waitlist.",
        )

    # ------------------------------------------------------------------
    # RFC 8058 One-Click Unsubscribe
    # ------------------------------------------------------------------
    @app.get("/unsubscribe/{token}", response_class=HTMLResponse)
    async def unsubscribe_page(request: Request, token: str) -> Response:
        user = get_current_user(request, app_settings)
        secret = resolve_signing_secret(app_settings)
        verified = verify_unsubscribe_token(secret, token)

        ctx = _base_context(request, user)
        if verified is None:
            ctx.update({"valid": False, "unsubscribed_now": False})
            return templates.TemplateResponse(request, "unsubscribe.html", ctx, status_code=400)

        profile_id, email_address = verified
        profile = await active_store.get_profile(profile_id)
        if profile is None:
            profile = await active_store.get_profile_by_email(email_address)

        already_unsubscribed = bool(
            profile is None or not profile.enabled or profile.unsubscribed_at is not None
        )
        ctx.update(
            {
                "valid": True,
                "token": token,
                "email_address": email_address,
                "already_unsubscribed": already_unsubscribed,
                "unsubscribed_now": False,
            }
        )
        return templates.TemplateResponse(request, "unsubscribe.html", ctx)

    @app.post("/unsubscribe/{token}")
    async def unsubscribe_action(request: Request, token: str) -> Response:
        secret = resolve_signing_secret(app_settings)
        verified = verify_unsubscribe_token(secret, token)
        if verified is None:
            accept = (request.headers.get("accept") or "").lower()
            if "text/html" in accept:
                user = get_current_user(request, app_settings)
                ctx = _base_context(request, user)
                ctx.update({"valid": False, "unsubscribed_now": False})
                return templates.TemplateResponse(
                    request, "unsubscribe.html", ctx, status_code=400
                )
            return JSONResponse({"error": "Invalid or expired unsubscribe token."}, status_code=400)

        profile_id, email_address = verified
        profile = await active_store.get_profile(profile_id)
        if profile is None:
            profile = await active_store.get_profile_by_email(email_address)

        if profile is not None:
            now = datetime.now(UTC)
            updated = profile.model_copy(
                update={
                    "enabled": False,
                    "unsubscribed_at": profile.unsubscribed_at or now,
                    "updated_at": now,
                }
            )
            await active_store.upsert_profiles([updated])

        # RFC 8058 mail clients send `List-Unsubscribe=One-Click` and expect 200 OK.
        body_bytes = await request.body()
        is_rfc8058_client = b"List-Unsubscribe=One-Click" in body_bytes
        accept = (request.headers.get("accept") or "").lower()
        if is_rfc8058_client or "text/html" not in accept:
            return JSONResponse({"status": "unsubscribed", "email": email_address})

        user = get_current_user(request, app_settings)
        ctx = _base_context(request, user)
        ctx.update(
            {
                "valid": True,
                "token": token,
                "email_address": email_address,
                "already_unsubscribed": True,
                "unsubscribed_now": True,
            }
        )
        return templates.TemplateResponse(request, "unsubscribe.html", ctx)

    # ------------------------------------------------------------------
    # Admin Console
    # ------------------------------------------------------------------
    @app.get("/admin", response_class=HTMLResponse)
    async def admin_console(request: Request) -> Response:
        admin_or_redirect = _require_admin_user(request)
        if isinstance(admin_or_redirect, RedirectResponse):
            return admin_or_redirect
        admin = admin_or_redirect

        profiles = await active_store.list_all_profiles()
        active_count = sum(1 for p in profiles if p.enabled and p.unsubscribed_at is None)
        waitlist = await active_store.list_waitlist()
        invites = await active_store.list_invite_codes()
        recent_runs = await active_store.list_recent_runs(limit=10)

        ctx = _base_context(request, admin)
        ctx.update(
            {
                "profiles": profiles,
                "active_count": active_count,
                "max_active_profiles": app_settings.max_active_profiles,
                "waitlist": waitlist,
                "invites": invites,
                "recent_runs": recent_runs,
            }
        )
        return templates.TemplateResponse(request, "admin.html", ctx)

    @app.post("/admin/profiles/{profile_id}/toggle")
    async def admin_toggle_profile(
        request: Request,
        profile_id: str,
        csrf_token: str = Form(default=""),
    ) -> Response:
        admin_or_redirect = _require_admin_user(request)
        if isinstance(admin_or_redirect, RedirectResponse):
            return admin_or_redirect
        _require_csrf(csrf_token, admin_or_redirect)

        profile = await active_store.get_profile(profile_id)
        if profile is None:
            return _redirect("/admin", err=f"Profile {profile_id} not found.")

        now = datetime.now(UTC)
        new_enabled = not (profile.enabled and profile.unsubscribed_at is None)
        updated = profile.model_copy(
            update={
                "enabled": new_enabled,
                "unsubscribed_at": None if new_enabled else now,
                "updated_at": now,
            }
        )
        await active_store.upsert_profiles([updated])
        state_label = "enabled" if new_enabled else "paused"
        return _redirect("/admin", msg=f"Profile {profile.email_address} {state_label}.")

    @app.post("/admin/profiles/{profile_id}/delete")
    async def admin_delete_profile(
        request: Request,
        profile_id: str,
        csrf_token: str = Form(default=""),
    ) -> Response:
        admin_or_redirect = _require_admin_user(request)
        if isinstance(admin_or_redirect, RedirectResponse):
            return admin_or_redirect
        _require_csrf(csrf_token, admin_or_redirect)

        deleted = await active_store.delete_profile(profile_id)
        if not deleted:
            return _redirect("/admin", err=f"Profile {profile_id} not found.")
        return _redirect("/admin", msg=f"Deleted profile {profile_id}.")

    @app.post("/admin/waitlist/status")
    async def admin_waitlist_status(
        request: Request,
        csrf_token: str = Form(default=""),
        email_address: str = Form(default=""),
        status: str = Form(default="waiting"),
    ) -> Response:
        admin_or_redirect = _require_admin_user(request)
        if isinstance(admin_or_redirect, RedirectResponse):
            return admin_or_redirect
        _require_csrf(csrf_token, admin_or_redirect)

        clean_status = status.strip().lower()
        if clean_status not in {"waiting", "invited", "admitted"}:
            return _redirect("/admin", err="Invalid waitlist status.")
        typed_status: Literal["waiting", "invited", "admitted"] = clean_status  # type: ignore[assignment]

        ok = await active_store.update_waitlist_status(email_address, typed_status)
        if not ok:
            return _redirect("/admin", err=f"Waitlist entry not found for {email_address}.")
        return _redirect("/admin", msg=f"Updated {email_address} to {typed_status}.")

    @app.post("/admin/invites")
    async def admin_create_invite(
        request: Request,
        csrf_token: str = Form(default=""),
        code: str = Form(default=""),
        max_uses: int = Form(default=1),
        note: str = Form(default=""),
    ) -> Response:
        admin_or_redirect = _require_admin_user(request)
        if isinstance(admin_or_redirect, RedirectResponse):
            return admin_or_redirect
        _require_csrf(csrf_token, admin_or_redirect)

        raw_code = code.strip().upper() or f"VIP-{secrets.token_hex(4).upper()}"
        try:
            invite = InviteCode(
                code=raw_code,
                created_by=admin_or_redirect.email,
                max_uses=max(1, min(1000, max_uses)),
                note=note.strip()[:120],
            )
        except Exception as exc:
            return _redirect("/admin", err=f"Invalid invite code: {exc}")

        await active_store.upsert_invite_code(invite)
        return _redirect("/admin", msg=f"Created invite code: {invite.code}")

    @app.post("/admin/invites/{code}/toggle")
    async def admin_toggle_invite(
        request: Request,
        code: str,
        csrf_token: str = Form(default=""),
    ) -> Response:
        admin_or_redirect = _require_admin_user(request)
        if isinstance(admin_or_redirect, RedirectResponse):
            return admin_or_redirect
        _require_csrf(csrf_token, admin_or_redirect)

        invite = await active_store.get_invite_code(code)
        if invite is None:
            return _redirect("/admin", err=f"Invite code {code} not found.")

        updated = invite.model_copy(update={"active": not invite.active})
        await active_store.upsert_invite_code(updated)
        state = "activated" if updated.active else "deactivated"
        return _redirect("/admin", msg=f"Invite code {updated.code} {state}.")

    return app
