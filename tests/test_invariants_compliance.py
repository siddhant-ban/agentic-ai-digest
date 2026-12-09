"""Thin deterministic invariants for web/email compliance controls."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import parse_qs, urlparse

import httpx

from agentic_emailer.config import Settings
from agentic_emailer.delivery.renderer import render_html, render_plain_text
from agentic_emailer.memory.local_json import LocalJsonMemoryStore
from agentic_emailer.models import DigestDraft, RecipientProfile
from agentic_emailer.pipeline import _build_footer_links_and_headers
from agentic_emailer.topics.validation import is_domain_blocked
from agentic_emailer.web.app import CONTENT_SECURITY_POLICY, STATIC_DIR, TEMPLATES_DIR, create_app
from agentic_emailer.web.auth import issue_csrf_token_for_user

T = TypeVar("T")


def _run_sync(coro: Coroutine[Any, Any, T]) -> T:
    """Run an async coroutine using SelectorEventLoop (sandbox-safe on Windows)."""
    loop = asyncio.SelectorEventLoop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_no_external_fonts_or_session_replay_in_web_and_email() -> None:
    banned_markers = (
        "fonts.googleapis.com",
        "fonts.gstatic.com",
        "@font-face",
        "use.typekit.net",
        "hotjar",
        "fullstory",
        "logrocket",
        "posthog",
        "clarity.ms",
        "rrweb",
        "googletagmanager",
        "google-analytics",
    )

    assert "font-src 'self'" in CONTENT_SECURITY_POLICY

    asset_files = [*TEMPLATES_DIR.glob("*.html"), *STATIC_DIR.glob("*")]
    assert asset_files, "Expected web templates and static assets to exist"
    for path in asset_files:
        if not path.is_file():
            continue
        content = path.read_text(encoding="utf-8").lower()
        for marker in banned_markers:
            assert marker not in content, (
                f"Disallowed external font/replay marker {marker!r} in {path}"
            )

    draft = DigestDraft(
        title="Compliance Check Digest",
        executive_summary="Zero external web fonts or tracking scripts in rendered email HTML.",
        highlights=[],
    )
    rendered = render_html(draft).lower()
    for marker in banned_markers:
        assert marker not in rendered


def test_email_postal_address_and_unsubscribe_fallbacks(tmp_path: Path) -> None:
    draft = DigestDraft(
        title="Daily Briefing",
        executive_summary="Concise executive summary.",
        highlights=[],
    )

    # 1. Postal address + fallback unsubscribe when web URL is not configured
    plain_fallback = render_plain_text(
        draft,
        postal_address="PO Box 42, Example City, NY 10001",
        unsubscribe_mailto="sender@example.com",
    )
    html_fallback = render_html(
        draft,
        postal_address='PO Box 42, <script>alert("x")</script> NY 10001',
        unsubscribe_mailto="sender@example.com",
    )
    assert "PO Box 42, Example City, NY 10001" in plain_fallback
    assert "sender@example.com" in plain_fallback
    assert "UNSUBSCRIBE" in plain_fallback
    assert "mailto:sender@example.com?subject=Unsubscribe" in html_fallback
    assert "<script>" not in html_fallback
    assert "&lt;script&gt;" in html_fallback

    # 2. Even with zero URLs and zero mailto, unsubscribe instructions still render
    plain_minimal = render_plain_text(draft)
    html_minimal = render_html(draft)
    assert "UNSUBSCRIBE" in plain_minimal
    assert "UNSUBSCRIBE" in html_minimal

    # 3. _build_footer_links_and_headers emits RFC 8058 when configured, mailto fallback otherwise
    profile = RecipientProfile(id="u-1", email_address="reader@example.com")
    web_settings = Settings(
        public_web_base_url="https://digest.example.com",
        web_signing_secret="test-secret-0123456789abcdef",
        smtp_sender="sender@example.com",
    )
    manage_url, unsub_url, unsub_mailto, headers = _build_footer_links_and_headers(
        profile, web_settings, tmp_path
    )
    assert manage_url == "https://digest.example.com/dashboard"
    assert unsub_url is not None and unsub_url.startswith("https://digest.example.com/unsubscribe/")
    assert unsub_mailto is None
    assert headers is not None
    assert headers["List-Unsubscribe"] == f"<{unsub_url}>"
    assert headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"

    cli_settings = Settings(
        public_web_base_url="",
        web_signing_secret=None,
        web_signing_secret_file=tmp_path / "missing_secret.txt",
        smtp_sender="sender@example.com",
    )
    manage_2, unsub_2, mailto_2, headers_2 = _build_footer_links_and_headers(
        profile, cli_settings, tmp_path
    )
    assert manage_2 is None
    assert unsub_2 is None
    assert mailto_2 == "sender@example.com"
    assert headers_2 == {"List-Unsubscribe": "<mailto:sender@example.com?subject=Unsubscribe>"}


def test_blocked_feed_domains_and_dmca_settings() -> None:
    settings = Settings(
        blocked_feed_domains=" Example.COM , https://Sub.Blocked.org/feed.xml , .news.test:8080 ",
        smtp_sender="ops@example.com",
        dmca_agent_email="",
    )
    blocked = settings.parsed_blocked_feed_domains()
    assert blocked == {"example.com", "sub.blocked.org", "news.test"}
    assert settings.resolve_dmca_agent_email() == "ops@example.com"

    explicit_settings = Settings(
        smtp_sender="ops@example.com",
        dmca_agent_email="dmca@example.com",
    )
    assert explicit_settings.resolve_dmca_agent_email() == "dmca@example.com"

    assert is_domain_blocked("https://example.com/rss.xml", blocked)
    assert is_domain_blocked("https://blog.example.com/feed", blocked)
    assert is_domain_blocked("https://sub.blocked.org/atom.xml", blocked)
    assert not is_domain_blocked("https://notexample.com/rss.xml", blocked)
    assert not is_domain_blocked("https://allowed.org/feed.xml", blocked)


def test_web_age_gate_disclosures_and_legal_routes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("K_SERVICE", raising=False)
    settings = Settings(
        local_dev_auth=True,
        min_age_years=16,
        operator_name="Acme Digest <Co>",
        dmca_agent_name="Copyright Desk",
        dmca_agent_email="dmca@example.com",
        sender_postal_address="PO Box 99, Testville, CA 94000",
        max_active_profiles=5,
    )
    store = LocalJsonMemoryStore(tmp_path / "mem")
    app = create_app(settings=settings, store=store)

    async def _exercise() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", follow_redirects=False
        ) as client:
            # 1. Legal routes, redirects, escaping, and strict CSP
            legal_resp = await client.get("/legal")
            assert legal_resp.status_code == 200
            assert "font-src 'self'" in legal_resp.headers.get("content-security-policy", "")
            assert 'id="privacy"' in legal_resp.text
            assert 'id="terms"' in legal_resp.text
            assert 'id="dmca"' in legal_resp.text
            assert "Acme Digest &lt;Co&gt;" in legal_resp.text
            assert "Copyright Desk" in legal_resp.text
            assert "dmca@example.com" in legal_resp.text
            assert "PO Box 99, Testville, CA 94000" in legal_resp.text

            priv_resp = await client.get("/privacy")
            assert priv_resp.status_code == 302
            assert priv_resp.headers["location"] == "/legal#privacy"

            dmca_resp = await client.get("/dmca")
            assert dmca_resp.status_code == 302
            assert dmca_resp.headers["location"] == "/legal#dmca"

            # 2. Landing page exposes legal footer links & free-service disclosure
            landing_resp = await client.get("/")
            assert landing_resp.status_code == 200
            assert "/legal#privacy" in landing_resp.text
            assert "/legal#terms" in landing_resp.text
            assert "/legal#dmca" in landing_resp.text
            assert "no payment or auto-renewing charges" in landing_resp.text

            # 3. Waitlist enforces age confirmation server-side
            anon_csrf = issue_csrf_token_for_user(settings, None)
            wl_fail = await client.post(
                "/waitlist",
                data={"csrf_token": anon_csrf, "email_address": "waiter@example.com"},
            )
            assert wl_fail.status_code == 303
            err_msg = parse_qs(urlparse(wl_fail.headers["location"]).query).get("err", [""])[0]
            assert "16 years old" in err_msg
            assert await store.list_waitlist() == []

            wl_ok = await client.post(
                "/waitlist",
                data={
                    "csrf_token": anon_csrf,
                    "email_address": "waiter@example.com",
                    "age_confirmed": "1",
                },
            )
            assert wl_ok.status_code == 303
            waitlist = await store.list_waitlist()
            assert len(waitlist) == 1
            assert waitlist[0].age_confirmed_at is not None

            # 4. Sign in via local dev auth & test profile age gate + dashboard disclosures
            login_resp = await client.post(
                "/auth/dev-login",
                data={"csrf_token": anon_csrf, "email": "alice@example.com"},
            )
            assert login_resp.status_code == 303

            dash_resp = await client.get("/dashboard")
            assert dash_resp.status_code == 200
            assert 'name="age_confirmed"' in dash_resp.text
            assert "no payment or auto-renewing charges" in dash_resp.text

            # Extract user CSRF token from dashboard form
            marker = 'name="csrf_token" value="'
            idx = dash_resp.text.index(marker) + len(marker)
            user_csrf = dash_resp.text[idx : dash_resp.text.index('"', idx)]

            # Submitting profile without age_confirmed is rejected
            prof_fail = await client.post(
                "/profile",
                data={
                    "csrf_token": user_csrf,
                    "display_name": "Alice",
                    "cadence": "daily",
                    "max_highlights": "5",
                    "enabled": "1",
                },
            )
            assert prof_fail.status_code == 303
            prof_err = parse_qs(urlparse(prof_fail.headers["location"]).query).get("err", [""])[0]
            assert "16 years old" in prof_err
            assert await store.get_profile_by_email("alice@example.com") is None

            # Submitting profile WITH age_confirmed succeeds and stores timestamp
            prof_ok = await client.post(
                "/profile",
                data={
                    "csrf_token": user_csrf,
                    "display_name": "Alice",
                    "cadence": "daily",
                    "max_highlights": "5",
                    "enabled": "1",
                    "age_confirmed": "1",
                },
            )
            assert prof_ok.status_code == 303
            saved = await store.get_profile_by_email("alice@example.com")
            assert saved is not None
            assert saved.age_confirmed_at is not None

            # Subsequent update does not require re-submitting age_confirmed
            prof_update = await client.post(
                "/profile",
                data={
                    "csrf_token": user_csrf,
                    "display_name": "Alice Updated",
                    "cadence": "weekly",
                    "max_highlights": "6",
                    "enabled": "1",
                },
            )
            assert prof_update.status_code == 303
            updated = await store.get_profile_by_email("alice@example.com")
            assert updated is not None
            assert updated.display_name == "Alice Updated"
            assert updated.cadence == "weekly"
            assert updated.age_confirmed_at == saved.age_confirmed_at

        await store.aclose()

    _run_sync(_exercise())
