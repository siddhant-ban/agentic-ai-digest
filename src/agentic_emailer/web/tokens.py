"""Domain-separated HMAC-SHA256 tokens and deterministic profile ID derivation."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Literal

TokenDomain = Literal["session", "csrf", "unsubscribe"]
ALLOWED_TOKEN_DOMAINS: frozenset[str] = frozenset({"session", "csrf", "unsubscribe"})


def derive_profile_id(identifier: str) -> str:
    """Derive a deterministic, PII-free, Firestore-safe profile ID from email or OAuth sub."""
    cleaned = identifier.strip().lower()
    if not cleaned:
        raise ValueError("Identifier must not be blank")
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:20]
    return f"u-{digest}"


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def _compute_signature(secret: str, domain: str, payload_b64: str) -> str:
    signing_input = f"{domain}:{payload_b64}".encode()
    mac = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return _b64url_encode(mac)


def sign_token(
    secret: str,
    domain: TokenDomain,
    subject: str,
    *,
    ttl_seconds: int,
    extra: dict[str, Any] | None = None,
    now: int | None = None,
) -> str:
    """Create a domain-separated, expiring HMAC-SHA256 signed token."""
    if not secret or not secret.strip():
        raise ValueError("Signing secret must not be empty")
    if domain not in ALLOWED_TOKEN_DOMAINS:
        raise ValueError(f"Unsupported token domain: {domain!r}")
    clean_subject = subject.strip()
    if not clean_subject:
        raise ValueError("Token subject must not be blank")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")

    issued_at = int(time.time()) if now is None else int(now)
    payload: dict[str, Any] = {
        "d": domain,
        "sub": clean_subject,
        "iat": issued_at,
        "exp": issued_at + ttl_seconds,
    }
    if extra:
        for key, value in extra.items():
            if key not in {"d", "sub", "iat", "exp"}:
                payload[key] = value

    encoded_payload = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signature = _compute_signature(secret, domain, encoded_payload)
    return f"{encoded_payload}.{signature}"


def verify_token(
    secret: str,
    domain: TokenDomain,
    token: str,
    *,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Verify signature, domain binding, and expiration for a signed token."""
    if not secret or not secret.strip() or not token or "." not in token:
        return None
    if domain not in ALLOWED_TOKEN_DOMAINS:
        return None

    parts = token.strip().split(".")
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts
    if not payload_b64 or not sig_b64:
        return None

    expected_sig = _compute_signature(secret, domain, payload_b64)
    if not hmac.compare_digest(sig_b64, expected_sig):
        return None

    try:
        raw_bytes = _b64url_decode(payload_b64)
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None

    if not isinstance(payload, dict):
        return None
    if payload.get("d") != domain:
        return None

    sub = payload.get("sub")
    exp = payload.get("exp")
    if not isinstance(sub, str) or not sub.strip():
        return None
    if not isinstance(exp, int) or isinstance(exp, bool):
        return None

    current_ts = int(time.time()) if now is None else int(now)
    if current_ts >= exp:
        return None

    return payload


def create_session_token(
    secret: str,
    profile_id: str,
    email_address: str,
    *,
    ttl_seconds: int = 7 * 86400,
    now: int | None = None,
) -> str:
    """Issue a signed session cookie token."""
    return sign_token(
        secret,
        "session",
        profile_id,
        ttl_seconds=ttl_seconds,
        extra={"email": email_address.strip().lower()},
        now=now,
    )


def verify_session_token(
    secret: str,
    token: str,
    *,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Verify a session token and return its payload."""
    return verify_token(secret, "session", token, now=now)


def create_csrf_token(
    secret: str,
    subject: str,
    *,
    ttl_seconds: int = 12 * 3600,
    now: int | None = None,
) -> str:
    """Issue a signed CSRF token bound to a user or anonymous session."""
    return sign_token(secret, "csrf", subject, ttl_seconds=ttl_seconds, now=now)


def verify_csrf_token(
    secret: str,
    token: str,
    expected_subject: str | None = None,
    *,
    now: int | None = None,
) -> bool:
    """Verify a CSRF token and optionally enforce that its subject matches."""
    payload = verify_token(secret, "csrf", token, now=now)
    if payload is None:
        return False
    if expected_subject is not None:
        return payload.get("sub") == expected_subject.strip()
    return True


def create_unsubscribe_token(
    secret: str,
    profile_id: str,
    email_address: str,
    *,
    ttl_seconds: int = 90 * 86400,
    now: int | None = None,
) -> str:
    """Issue a signed one-click RFC 8058 unsubscribe token."""
    return sign_token(
        secret,
        "unsubscribe",
        profile_id,
        ttl_seconds=ttl_seconds,
        extra={"email": email_address.strip().lower()},
        now=now,
    )


def verify_unsubscribe_token(
    secret: str,
    token: str,
    *,
    now: int | None = None,
) -> tuple[str, str] | None:
    """Verify an unsubscribe token and return `(profile_id, email_address)` or None."""
    payload = verify_token(secret, "unsubscribe", token, now=now)
    if payload is None:
        return None
    email = payload.get("email")
    if not isinstance(email, str) or not email.strip():
        return None
    return str(payload["sub"]), email.strip().lower()
