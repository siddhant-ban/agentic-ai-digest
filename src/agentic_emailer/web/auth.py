"""Authentication, session cookies, CSRF helpers, and Google Identity Services verification."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request, Response
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from agentic_emailer.config import Settings
from agentic_emailer.web.tokens import (
    create_csrf_token,
    create_session_token,
    derive_profile_id,
    verify_csrf_token,
    verify_session_token,
)

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "ae_session"
SESSION_MAX_AGE_SECONDS = 7 * 86400
LOCAL_DEV_FALLBACK_SECRET = "local-dev-only-signing-secret-do-not-use-in-production"
LOCAL_DEV_DEFAULT_ADMIN_EMAIL = "admin@example.com"


@dataclass(frozen=True)
class AuthenticatedUser:
    """Verified signed-in portal user derived from a signed session cookie."""

    profile_id: str
    email: str
    display_name: str
    auth_sub: str | None
    is_admin: bool


def is_cloud_run_environment() -> bool:
    """Return True when running inside Google Cloud Run (K_SERVICE env var set)."""
    return bool(os.environ.get("K_SERVICE", "").strip())


def is_local_dev_auth_enabled(settings: Settings) -> bool:
    """Return True only when LOCAL_DEV_AUTH is enabled and NOT running on Cloud Run."""
    if not settings.local_dev_auth:
        return False
    if is_cloud_run_environment():
        logger.error(
            "LOCAL_DEV_AUTH=true is forbidden when K_SERVICE is set; disabling local dev auth."
        )
        return False
    return True


def resolve_signing_secret(settings: Settings) -> str:
    """Return the HMAC signing secret, allowing an insecure fallback only in local dev auth."""
    secret = settings.resolve_web_signing_secret()
    if secret:
        return secret
    if is_local_dev_auth_enabled(settings):
        logger.warning(
            "WEB_SIGNING_SECRET is unset; using ephemeral local-dev fallback signing secret."
        )
        return LOCAL_DEV_FALLBACK_SECRET
    raise RuntimeError(
        "WEB_SIGNING_SECRET must be configured when LOCAL_DEV_AUTH is disabled."
    )


def is_admin_email(email: str, settings: Settings) -> bool:
    """Check whether an email address has /admin console privileges."""
    normalized = email.strip().lower()
    if not normalized:
        return False
    configured = settings.parsed_admin_emails()
    if configured:
        return normalized in configured
    if is_local_dev_auth_enabled(settings):
        return normalized == LOCAL_DEV_DEFAULT_ADMIN_EMAIL
    return False


def should_use_secure_cookies(request: Request, settings: Settings) -> bool:
    """Use Secure cookies on HTTPS, Cloud Run, or HTTPS public_web_base_url."""
    if is_cloud_run_environment():
        return True
    if settings.public_web_base_url.strip().lower().startswith("https://"):
        return True
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").strip().lower()
    if forwarded_proto == "https":
        return True
    return request.url.scheme == "https"


def set_session_cookie(
    response: Response,
    request: Request,
    settings: Settings,
    *,
    profile_id: str,
    email: str,
    display_name: str = "",
    auth_sub: str | None = None,
) -> None:
    """Sign and attach the HttpOnly session cookie."""
    secret = resolve_signing_secret(settings)
    extra: dict[str, Any] = {"email": email.strip().lower()}
    if display_name.strip():
        extra["name"] = display_name.strip()[:80]
    if auth_sub and auth_sub.strip():
        extra["auth_sub"] = auth_sub.strip()[:128]

    # create_session_token signs with domain="session" and embeds email; we extend via sign_token
    # when name/auth_sub are present by using create_session_token for base compatibility.
    token = create_session_token(
        secret,
        profile_id,
        email,
        ttl_seconds=SESSION_MAX_AGE_SECONDS,
    )
    if display_name.strip() or (auth_sub and auth_sub.strip()):
        from agentic_emailer.web.tokens import sign_token

        token = sign_token(
            secret,
            "session",
            profile_id,
            ttl_seconds=SESSION_MAX_AGE_SECONDS,
            extra=extra,
        )

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=should_use_secure_cookies(request, settings),
        path="/",
    )


def clear_session_cookie(response: Response, request: Request, settings: Settings) -> None:
    """Expire the session cookie."""
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=should_use_secure_cookies(request, settings),
    )


def get_current_user(request: Request, settings: Settings) -> AuthenticatedUser | None:
    """Read and verify the signed session cookie, returning AuthenticatedUser or None."""
    raw_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_cookie:
        return None
    try:
        secret = resolve_signing_secret(settings)
    except RuntimeError:
        return None

    payload = verify_session_token(secret, raw_cookie)
    if payload is None:
        return None

    profile_id = str(payload.get("sub") or "").strip()
    email = str(payload.get("email") or "").strip().lower()
    if not profile_id or not email:
        return None

    display_name = str(payload.get("name") or "").strip()
    auth_sub_raw = payload.get("auth_sub")
    auth_sub = str(auth_sub_raw).strip() if isinstance(auth_sub_raw, str) and auth_sub_raw else None

    return AuthenticatedUser(
        profile_id=profile_id,
        email=email,
        display_name=display_name,
        auth_sub=auth_sub,
        is_admin=is_admin_email(email, settings),
    )


def require_user(request: Request, settings: Settings) -> AuthenticatedUser:
    """Return the authenticated user or raise 401."""
    user = get_current_user(request, settings)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return user


def require_admin(request: Request, settings: Settings) -> AuthenticatedUser:
    """Return the authenticated admin user or raise 401/403."""
    user = require_user(request, settings)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user


def issue_csrf_token_for_user(
    settings: Settings,
    user: AuthenticatedUser | None,
) -> str:
    """Create a domain-separated CSRF token bound to the current user or anonymous visitor."""
    secret = resolve_signing_secret(settings)
    subject = user.profile_id if user is not None else "anon"
    return create_csrf_token(secret, subject)


def validate_csrf_for_user(
    settings: Settings,
    token: str,
    user: AuthenticatedUser | None,
) -> bool:
    """Verify a submitted form CSRF token against the current user or anonymous subject."""
    if not token:
        return False
    try:
        secret = resolve_signing_secret(settings)
    except RuntimeError:
        return False
    subject = user.profile_id if user is not None else "anon"
    return verify_csrf_token(secret, token, expected_subject=subject)


def verify_google_gis_csrf(cookie_token: str | None, form_token: str | None) -> bool:
    """Verify Google Identity Services double-submit g_csrf_token cookie vs form field."""
    if not cookie_token or not form_token:
        return False
    return hmac.compare_digest(cookie_token.strip(), form_token.strip())


def _verify_google_id_token_sync(credential: str, client_id: str) -> dict[str, Any]:
    request_adapter = google_requests.Request()
    payload = google_id_token.verify_oauth2_token(
        credential,
        request_adapter,
        audience=client_id,
    )
    if not isinstance(payload, dict):
        raise ValueError("Invalid Google ID token payload.")
    return payload


async def verify_google_credential(
    credential: str,
    settings: Settings,
) -> AuthenticatedUser:
    """Verify a Google Identity Services JWT ID token and map it to an AuthenticatedUser."""
    client_id = settings.google_oauth_client_id.strip()
    if not client_id:
        raise ValueError("Google Sign-In is not configured on this server.")
    if not credential or not credential.strip():
        raise ValueError("Missing Google Sign-In credential.")

    idinfo = await asyncio.to_thread(_verify_google_id_token_sync, credential.strip(), client_id)

    issuer = str(idinfo.get("iss") or "")
    if issuer not in {"accounts.google.com", "https://accounts.google.com"}:
        raise ValueError("Untrusted Google ID token issuer.")

    if not idinfo.get("email_verified"):
        raise ValueError("Google account email must be verified.")

    email = str(idinfo.get("email") or "").strip().lower()
    sub = str(idinfo.get("sub") or "").strip()
    if not email or not sub:
        raise ValueError("Google ID token missing required email or subject.")

    display_name = str(idinfo.get("name") or "").strip()
    profile_id = derive_profile_id(email)

    return AuthenticatedUser(
        profile_id=profile_id,
        email=email,
        display_name=display_name,
        auth_sub=sub,
        is_admin=is_admin_email(email, settings),
    )
