"""Async Cloud Run Jobs v2 `:run` trigger with local subprocess fallback."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from dataclasses import dataclass
from typing import Literal

import google.auth
import httpx
from google.auth.transport import requests as google_requests

from agentic_emailer.config import Settings
from agentic_emailer.web.auth import is_cloud_run_environment

logger = logging.getLogger(__name__)

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


@dataclass(frozen=True)
class WelcomeTriggerResult:
    """Outcome of triggering an async welcome digest execution."""

    triggered: bool
    mode: Literal["cloud_run_job", "local_subprocess", "error"]
    execution_id: str | None = None
    message: str = ""


def _get_adc_access_token_sync() -> str:
    credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
    credentials.refresh(google_requests.Request())
    token = getattr(credentials, "token", None)
    if not isinstance(token, str) or not token.strip():
        raise RuntimeError("Failed to obtain Google Application Default Credentials access token.")
    return token


async def _trigger_cloud_run_job(
    profile_id: str,
    settings: Settings,
) -> WelcomeTriggerResult:
    project_id = (settings.gcp_project_id or "").strip()
    region = settings.gcp_region.strip()
    job_name = settings.cloud_run_job_name.strip()

    if not project_id or not region or not job_name:
        return WelcomeTriggerResult(
            triggered=False,
            mode="error",
            message=(
                "Cloud Run Job configuration is incomplete (GCP_PROJECT_ID / GCP_REGION / JOB)."
            ),
        )

    url = (
        f"https://{region}-run.googleapis.com/v2/projects/{project_id}"
        f"/locations/{region}/jobs/{job_name}:run"
    )
    payload = {
        "overrides": {
            "containerOverrides": [
                {
                    "args": ["run", "--recipient", profile_id, "--welcome"],
                }
            ]
        }
    }

    try:
        access_token = await asyncio.to_thread(_get_adc_access_token_sync)
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            response.raise_for_status()
            body = response.json()
    except Exception as exc:
        logger.exception("Failed to trigger Cloud Run Job %s for %s: %s", job_name, profile_id, exc)
        return WelcomeTriggerResult(
            triggered=False,
            mode="error",
            message="Could not trigger welcome digest job right now. Please try again later.",
        )

    metadata = body.get("metadata") if isinstance(body, dict) else None
    exec_name = ""
    if isinstance(metadata, dict) and isinstance(metadata.get("name"), str):
        exec_name = metadata["name"]
    elif isinstance(body, dict) and isinstance(body.get("name"), str):
        exec_name = body["name"]

    execution_id = exec_name.rsplit("/", 1)[-1] if exec_name else None
    return WelcomeTriggerResult(
        triggered=True,
        mode="cloud_run_job",
        execution_id=execution_id,
        message="Welcome digest queued! Expect it in your inbox within a few minutes.",
    )


def _trigger_local_subprocess(
    profile_id: str,
    settings: Settings,
) -> WelcomeTriggerResult:
    cmd = [
        sys.executable,
        "-m",
        "agentic_emailer.cli",
        "run",
        "--recipient",
        profile_id,
        "--welcome",
    ]
    has_smtp = bool(settings.smtp_sender.strip() and settings.resolve_email_password())
    if not has_smtp:
        cmd.append("--dry-run")

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as exc:
        logger.exception("Failed to spawn local welcome digest subprocess: %s", exc)
        return WelcomeTriggerResult(
            triggered=False,
            mode="error",
            message="Could not start local welcome digest run.",
        )

    mode_note = "live SMTP" if has_smtp else "dry-run (SMTP not configured)"
    return WelcomeTriggerResult(
        triggered=True,
        mode="local_subprocess",
        execution_id=f"local-pid-{proc.pid}",
        message=f"Local welcome digest started ({mode_note}, PID {proc.pid}).",
    )


async def trigger_welcome_digest(
    profile_id: str,
    settings: Settings,
) -> WelcomeTriggerResult:
    """Trigger an async welcome digest via Cloud Run Jobs v2 or local subprocess fallback."""
    if is_cloud_run_environment():
        return await _trigger_cloud_run_job(profile_id, settings)
    return _trigger_local_subprocess(profile_id, settings)
