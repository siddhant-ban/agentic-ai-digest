"""Local JSON-backed MemoryStore implementation for development and offline evals."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from agentic_emailer.ingestion.rss import normalize_url
from agentic_emailer.memory.protocol import (
    PriorClusterRecord,
    derive_cluster_summary,
    ensure_utc,
)
from agentic_emailer.models import (
    InviteCode,
    RawArticle,
    RecipientProfile,
    RunMetrics,
    StoryCluster,
    WaitlistEntry,
)

logger = logging.getLogger(__name__)


def _parse_iso_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return ensure_utc(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return ensure_utc(datetime.fromisoformat(raw))
    except ValueError:
        return None


def _rate_limit_key_id(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _waitlist_key_id(email_address: str) -> str:
    return hashlib.sha256(email_address.strip().lower().encode("utf-8")).hexdigest()[:24]


class LocalJsonMemoryStore:
    """File-backed JSON MemoryStore requiring zero cloud credentials or network access."""

    def __init__(self, base_dir: Path | str = Path(".local_memory")) -> None:
        self.base_dir = Path(base_dir)
        self._lock = threading.Lock()

    @property
    def profiles_path(self) -> Path:
        return self.base_dir / "profiles.json"

    @property
    def seen_articles_path(self) -> Path:
        return self.base_dir / "seen_articles.json"

    @property
    def story_clusters_path(self) -> Path:
        return self.base_dir / "story_clusters.json"

    @property
    def runs_path(self) -> Path:
        return self.base_dir / "runs.json"

    @property
    def waitlist_path(self) -> Path:
        return self.base_dir / "waitlist.json"

    @property
    def invite_codes_path(self) -> Path:
        return self.base_dir / "invite_codes.json"

    @property
    def rate_limits_path(self) -> Path:
        return self.base_dir / "web_rate_limits.json"

    def close(self) -> None:
        """No-op cleanup matching FirestoreMemoryStore lifecycle."""

    async def aclose(self) -> None:
        """Async no-op cleanup matching FirestoreMemoryStore lifecycle."""
        self.close()

    def _read_mapping(self, path: Path) -> dict[str, dict[str, Any]]:
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to parse local memory file %s: %s", path, exc)
            return {}
        if not isinstance(data, dict):
            logger.warning(
                "Expected JSON object in %s, got %s; ignoring",
                path,
                type(data).__name__,
            )
            return {}
        return {
            str(key): value
            for key, value in data.items()
            if isinstance(value, dict)
        }

    def _write_mapping(self, path: Path, payload: dict[str, dict[str, Any]]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.base_dir),
            prefix=f".{path.stem}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            tmp_path.replace(path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _parse_profiles_locked(self, raw_map: dict[str, dict[str, Any]]) -> list[RecipientProfile]:
        profiles: list[RecipientProfile] = []
        for profile_id in sorted(raw_map):
            try:
                profile = RecipientProfile.model_validate(raw_map[profile_id])
            except Exception as exc:
                logger.warning("Skipping invalid stored profile %r: %s", profile_id, exc)
                continue
            profiles.append(profile)
        profiles.sort(key=lambda p: p.id)
        return profiles

    async def load_active_profiles(self) -> list[RecipientProfile]:
        """Return all enabled, non-unsubscribed RecipientProfiles sorted deterministically by ID."""
        all_profiles = await self.list_all_profiles()
        return [p for p in all_profiles if p.enabled and p.unsubscribed_at is None]

    async def list_all_profiles(self) -> list[RecipientProfile]:
        """Return all stored RecipientProfiles (enabled and disabled) sorted by ID."""
        with self._lock:
            raw_map = self._read_mapping(self.profiles_path)
        return self._parse_profiles_locked(raw_map)

    async def get_profile(self, profile_id: str) -> RecipientProfile | None:
        """Fetch a single RecipientProfile by ID, or None if not found."""
        cleaned = profile_id.strip()
        if not cleaned:
            return None
        with self._lock:
            raw_map = self._read_mapping(self.profiles_path)
            raw = raw_map.get(cleaned)
        if raw is None:
            return None
        try:
            return RecipientProfile.model_validate(raw)
        except Exception as exc:
            logger.warning("Invalid stored profile %r: %s", cleaned, exc)
            return None

    async def get_profile_by_email(self, email_address: str) -> RecipientProfile | None:
        """Fetch a RecipientProfile by email address (case-insensitive), or None."""
        target = email_address.strip().lower()
        if not target:
            return None
        for profile in await self.list_all_profiles():
            if profile.email_address.strip().lower() == target:
                return profile
        return None

    async def count_active_profiles(self) -> int:
        """Count currently active (enabled and non-unsubscribed) RecipientProfiles."""
        active = await self.load_active_profiles()
        return len(active)

    async def upsert_profiles(self, profiles: list[RecipientProfile]) -> int:
        """Idempotently upsert RecipientProfiles (including disabled ones) by ID."""
        if not profiles:
            return 0
        with self._lock:
            raw_map = self._read_mapping(self.profiles_path)
            upserted_ids: set[str] = set()
            for profile in profiles:
                raw_map[profile.id] = profile.model_dump(mode="json")
                upserted_ids.add(profile.id)
            self._write_mapping(self.profiles_path, raw_map)
        return len(upserted_ids)

    async def create_profile_with_capacity_check(
        self,
        profile: RecipientProfile,
        max_active_profiles: int,
    ) -> bool:
        """Atomically create/update a profile while enforcing max_active_profiles."""
        with self._lock:
            raw_map = self._read_mapping(self.profiles_path)
            existing_raw = raw_map.get(profile.id)
            existing_is_active = False
            if existing_raw is not None:
                try:
                    existing = RecipientProfile.model_validate(existing_raw)
                    existing_is_active = existing.enabled and existing.unsubscribed_at is None
                except Exception:
                    existing_is_active = False

            needs_slot = (
                profile.enabled
                and profile.unsubscribed_at is None
                and not existing_is_active
            )
            if needs_slot:
                active_other = 0
                for pid, item in raw_map.items():
                    if pid == profile.id:
                        continue
                    try:
                        parsed = RecipientProfile.model_validate(item)
                    except Exception:
                        continue
                    if parsed.enabled and parsed.unsubscribed_at is None:
                        active_other += 1
                if active_other >= max_active_profiles:
                    return False

            raw_map[profile.id] = profile.model_dump(mode="json")
            self._write_mapping(self.profiles_path, raw_map)
            return True

    async def delete_profile(self, profile_id: str) -> bool:
        """Delete a RecipientProfile by ID. Returns True if a profile was deleted."""
        cleaned = profile_id.strip()
        if not cleaned:
            return False
        with self._lock:
            raw_map = self._read_mapping(self.profiles_path)
            if cleaned not in raw_map:
                return False
            del raw_map[cleaned]
            self._write_mapping(self.profiles_path, raw_map)
        return True

    async def get_seen_urls(self, since_days: int = 14) -> set[str]:
        """Return normalized canonical URLs seen within the trailing `since_days` window."""
        if since_days < 0:
            raise ValueError("since_days must be non-negative")
        cutoff = datetime.now(UTC) - timedelta(days=since_days)

        with self._lock:
            raw_map = self._read_mapping(self.seen_articles_path)

        urls: set[str] = set()
        for record in raw_map.values():
            first_seen = _parse_iso_datetime(record.get("first_seen_at"))
            if first_seen is None or first_seen < cutoff:
                continue
            canonical = str(record.get("canonical_url") or "").strip()
            if canonical:
                urls.add(normalize_url(canonical))
        return urls

    async def get_seen_urls_by_recipient(
        self,
        recipient_ids: list[str] | None = None,
        *,
        since_days: int = 14,
    ) -> dict[str, set[str]]:
        """Return normalized seen canonical URLs isolated per recipient ID."""
        if since_days < 0:
            raise ValueError("since_days must be non-negative")
        cutoff = datetime.now(UTC) - timedelta(days=since_days)

        target_ids: set[str] | None = None
        result: dict[str, set[str]] = {}
        if recipient_ids is not None:
            cleaned_ids = [rid.strip() for rid in recipient_ids if rid and rid.strip()]
            target_ids = set(cleaned_ids)
            result = {rid: set() for rid in cleaned_ids}

        with self._lock:
            raw_map = self._read_mapping(self.seen_articles_path)

        for record in raw_map.values():
            first_seen = _parse_iso_datetime(record.get("first_seen_at"))
            if first_seen is None or first_seen < cutoff:
                continue
            canonical = str(record.get("canonical_url") or "").strip()
            if not canonical:
                continue
            norm_url = normalize_url(canonical)
            sent_to = record.get("recipient_ids_sent")
            if not isinstance(sent_to, list):
                continue
            for raw_rid in sent_to:
                rid = str(raw_rid).strip()
                if not rid:
                    continue
                if target_ids is not None and rid not in target_ids:
                    continue
                result.setdefault(rid, set()).add(norm_url)

        return result

    async def get_recent_clusters(self, since_days: int = 7) -> list[PriorClusterRecord]:
        """Return persisted StoryClusters updated within the trailing `since_days` window."""
        if since_days < 0:
            raise ValueError("since_days must be non-negative")
        cutoff = datetime.now(UTC) - timedelta(days=since_days)

        with self._lock:
            raw_map = self._read_mapping(self.story_clusters_path)

        records: list[PriorClusterRecord] = []
        for cluster_id, raw in raw_map.items():
            updated_at = _parse_iso_datetime(raw.get("last_updated_at"))
            if updated_at is None or updated_at < cutoff:
                continue
            try:
                record = PriorClusterRecord(
                    cluster_id=str(raw.get("cluster_id") or cluster_id),
                    canonical_title=str(raw.get("canonical_title") or ""),
                    topic=str(raw.get("topic") or "General"),
                    summary=str(raw.get("summary") or ""),
                    urls=[str(u) for u in (raw.get("urls") or []) if str(u).strip()],
                    embedding=[float(x) for x in (raw.get("embedding") or [])],
                    recipient_ids_sent=[
                        str(r).strip()
                        for r in (raw.get("recipient_ids_sent") or [])
                        if str(r).strip()
                    ],
                    last_updated_at=updated_at,
                )
            except Exception as exc:
                logger.warning("Skipping invalid stored cluster %r: %s", cluster_id, exc)
                continue
            records.append(record)

        records.sort(key=lambda r: (-r.last_updated_at.timestamp(), r.cluster_id))
        return records

    async def record_sent_articles(
        self,
        articles: list[RawArticle],
        recipient_id: str,
        cluster_ids: dict[str, str],
    ) -> None:
        """Persist sent articles with recipient tracking while preserving earliest first_seen_at."""
        if not articles:
            return
        now = datetime.now(UTC)
        now_iso = now.isoformat()
        clean_recipient = recipient_id.strip()

        with self._lock:
            raw_map = self._read_mapping(self.seen_articles_path)
            for article in articles:
                existing = raw_map.get(article.article_id)
                recipients: list[str] = []
                if existing and isinstance(existing.get("recipient_ids_sent"), list):
                    recipients = [
                        str(r).strip()
                        for r in existing["recipient_ids_sent"]
                        if str(r).strip()
                    ]
                if clean_recipient and clean_recipient not in recipients:
                    recipients.append(clean_recipient)

                existing_first_seen = (
                    _parse_iso_datetime(existing.get("first_seen_at")) if existing else None
                )
                if (
                    existing_first_seen is not None
                    and (now - existing_first_seen) <= timedelta(days=1)
                ):
                    first_seen = existing_first_seen.isoformat()
                else:
                    first_seen = now_iso

                cluster_id = (
                    (cluster_ids.get(article.article_id) or "").strip()
                    or (str(existing.get("cluster_id") or "").strip() if existing else "")
                )
                raw_map[article.article_id] = {
                    "article_id": article.article_id,
                    "canonical_url": normalize_url(article.canonical_url or article.url),
                    "title": article.title,
                    "source": article.source,
                    "first_seen_at": first_seen,
                    "recipient_ids_sent": recipients,
                    "cluster_id": cluster_id,
                }
            self._write_mapping(self.seen_articles_path, raw_map)

    async def save_story_clusters(
        self,
        clusters: list[StoryCluster],
        *,
        recipient_ids_by_cluster: dict[str, list[str]] | None = None,
    ) -> None:
        """Upsert story clusters with embeddings, summaries, and recipient tracking."""
        if not clusters:
            return
        now_iso = datetime.now(UTC).isoformat()

        with self._lock:
            raw_map = self._read_mapping(self.story_clusters_path)
            for cluster in clusters:
                existing = raw_map.get(cluster.cluster_id)
                existing_urls = (
                    [str(u) for u in existing.get("urls", []) if str(u).strip()]
                    if existing and isinstance(existing.get("urls"), list)
                    else []
                )
                merged_urls = list(existing_urls)
                seen_url_set = set(existing_urls)
                for article in cluster.articles:
                    canon = normalize_url(article.canonical_url or article.url)
                    if canon not in seen_url_set:
                        seen_url_set.add(canon)
                        merged_urls.append(canon)

                existing_recipients = (
                    [
                        str(r).strip()
                        for r in existing.get("recipient_ids_sent", [])
                        if str(r).strip()
                    ]
                    if existing and isinstance(existing.get("recipient_ids_sent"), list)
                    else []
                )
                merged_recipients = list(existing_recipients)
                seen_recipient_set = set(existing_recipients)
                if recipient_ids_by_cluster:
                    for rid in recipient_ids_by_cluster.get(cluster.cluster_id, []):
                        clean_rid = rid.strip()
                        if clean_rid and clean_rid not in seen_recipient_set:
                            seen_recipient_set.add(clean_rid)
                            merged_recipients.append(clean_rid)

                embedding: list[float]
                if cluster.embedding:
                    embedding = [float(x) for x in cluster.embedding]
                elif existing and isinstance(existing.get("embedding"), list):
                    embedding = [float(x) for x in existing["embedding"]]
                else:
                    embedding = []

                existing_summary = (
                    str(existing.get("summary") or "").strip() if existing else ""
                )
                if cluster.summary and cluster.summary.strip():
                    summary = derive_cluster_summary(cluster)
                elif existing_summary:
                    summary = existing_summary
                else:
                    summary = derive_cluster_summary(cluster)

                created_at = (
                    existing.get("created_at")
                    if existing and existing.get("created_at")
                    else now_iso
                )
                raw_map[cluster.cluster_id] = {
                    "cluster_id": cluster.cluster_id,
                    "canonical_title": cluster.canonical_title,
                    "topic": cluster.topic,
                    "summary": summary,
                    "urls": merged_urls,
                    "embedding": embedding,
                    "recipient_ids_sent": merged_recipients,
                    "created_at": created_at,
                    "last_updated_at": now_iso,
                }
            self._write_mapping(self.story_clusters_path, raw_map)

    async def add_to_waitlist(self, entry: WaitlistEntry) -> WaitlistEntry:
        """Add or update a waitlist entry keyed by normalized email."""
        key = _waitlist_key_id(entry.email_address)
        with self._lock:
            raw_map = self._read_mapping(self.waitlist_path)
            existing_raw = raw_map.get(key)
            effective = entry
            if existing_raw is not None:
                try:
                    existing = WaitlistEntry.model_validate(existing_raw)
                    effective = entry.model_copy(
                        update={
                            "requested_at": existing.requested_at,
                            "display_name": entry.display_name or existing.display_name,
                            "auth_sub": entry.auth_sub or existing.auth_sub,
                        }
                    )
                except Exception:
                    pass
            raw_map[key] = effective.model_dump(mode="json")
            self._write_mapping(self.waitlist_path, raw_map)
        return effective

    async def list_waitlist(self) -> list[WaitlistEntry]:
        """Return all waitlist entries ordered earliest-first."""
        with self._lock:
            raw_map = self._read_mapping(self.waitlist_path)
        entries: list[WaitlistEntry] = []
        for key, raw in raw_map.items():
            try:
                entries.append(WaitlistEntry.model_validate(raw))
            except Exception as exc:
                logger.warning("Skipping invalid waitlist entry %r: %s", key, exc)
        entries.sort(key=lambda item: (ensure_utc(item.requested_at), item.email_address))
        return entries

    async def update_waitlist_status(
        self,
        email_address: str,
        status: Literal["waiting", "invited", "admitted"],
    ) -> bool:
        """Update status for an existing waitlist entry."""
        key = _waitlist_key_id(email_address)
        with self._lock:
            raw_map = self._read_mapping(self.waitlist_path)
            existing_raw = raw_map.get(key)
            if existing_raw is None:
                return False
            existing = WaitlistEntry.model_validate(existing_raw)
            updated = existing.model_copy(update={"status": status})
            raw_map[key] = updated.model_dump(mode="json")
            self._write_mapping(self.waitlist_path, raw_map)
        return True

    async def upsert_invite_code(self, invite: InviteCode) -> None:
        """Create or update a VIP invite code."""
        with self._lock:
            raw_map = self._read_mapping(self.invite_codes_path)
            raw_map[invite.code] = invite.model_dump(mode="json")
            self._write_mapping(self.invite_codes_path, raw_map)

    async def get_invite_code(self, code: str) -> InviteCode | None:
        """Fetch an invite code by normalized code string."""
        cleaned = code.strip().upper()
        if not cleaned:
            return None
        with self._lock:
            raw_map = self._read_mapping(self.invite_codes_path)
            raw = raw_map.get(cleaned)
        if raw is None:
            return None
        try:
            return InviteCode.model_validate(raw)
        except Exception as exc:
            logger.warning("Invalid invite code record %r: %s", cleaned, exc)
            return None

    async def list_invite_codes(self) -> list[InviteCode]:
        """List all stored invite codes sorted newest-first."""
        with self._lock:
            raw_map = self._read_mapping(self.invite_codes_path)
        invites: list[InviteCode] = []
        for key, raw in raw_map.items():
            try:
                invites.append(InviteCode.model_validate(raw))
            except Exception as exc:
                logger.warning("Skipping invalid invite code %r: %s", key, exc)
        invites.sort(key=lambda item: (-ensure_utc(item.created_at).timestamp(), item.code))
        return invites

    async def redeem_invite_code(
        self,
        code: str,
        *,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        """Atomically validate and consume one use of an invite code."""
        cleaned = code.strip().upper()
        if not cleaned:
            return False, "Invite code is required."
        current = ensure_utc(now or datetime.now(UTC))

        with self._lock:
            raw_map = self._read_mapping(self.invite_codes_path)
            raw = raw_map.get(cleaned)
            if raw is None:
                return False, "Invalid invite code."
            try:
                invite = InviteCode.model_validate(raw)
            except Exception:
                return False, "Invalid invite code."

            if not invite.active:
                return False, "Invite code is inactive."
            if invite.expires_at is not None and ensure_utc(invite.expires_at) <= current:
                return False, "Invite code has expired."
            if invite.uses >= invite.max_uses:
                return False, "Invite code has reached its usage limit."

            updated = invite.model_copy(update={"uses": invite.uses + 1})
            raw_map[cleaned] = updated.model_dump(mode="json")
            self._write_mapping(self.invite_codes_path, raw_map)
        return True, "Invite code redeemed."

    async def check_and_increment_rate_limit(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
        now: datetime | None = None,
    ) -> tuple[bool, int]:
        """Atomically check and increment a windowed rate-limit counter."""
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if limit <= 0:
            return False, 0

        current = ensure_utc(now or datetime.now(UTC))
        doc_key = _rate_limit_key_id(key)

        with self._lock:
            raw_map = self._read_mapping(self.rate_limits_path)
            existing = raw_map.get(doc_key)
            expires_at = _parse_iso_datetime(existing.get("expires_at")) if existing else None
            count = int(existing.get("count") or 0) if existing else 0

            if existing is None or expires_at is None or expires_at <= current:
                new_count = 1
                raw_map[doc_key] = {
                    "key": key,
                    "count": new_count,
                    "window_started_at": current.isoformat(),
                    "expires_at": (current + timedelta(seconds=window_seconds)).isoformat(),
                }
                self._write_mapping(self.rate_limits_path, raw_map)
                return True, new_count

            if count >= limit:
                return False, count

            new_count = count + 1
            raw_map[doc_key] = {
                "key": key,
                "count": new_count,
                "window_started_at": existing.get("window_started_at") or current.isoformat(),
                "expires_at": expires_at.isoformat(),
            }
            self._write_mapping(self.rate_limits_path, raw_map)
            return True, new_count

    async def save_run_metrics(self, metrics: RunMetrics) -> None:
        """Persist RunMetrics keyed by run_id."""
        with self._lock:
            raw_map = self._read_mapping(self.runs_path)
            raw_map[metrics.run_id] = metrics.model_dump(mode="json")
            self._write_mapping(self.runs_path, raw_map)

    async def list_recent_runs(self, limit: int = 10) -> list[RunMetrics]:
        """Return up to `limit` most recent RunMetrics ordered newest-first."""
        if limit <= 0:
            return []
        with self._lock:
            raw_map = self._read_mapping(self.runs_path)

        runs: list[RunMetrics] = []
        for run_id, raw in raw_map.items():
            try:
                runs.append(RunMetrics.model_validate(raw))
            except Exception as exc:
                logger.warning("Skipping invalid stored run %r: %s", run_id, exc)
        runs.sort(key=lambda r: (-ensure_utc(r.started_at).timestamp(), r.run_id))
        return runs[:limit]

    async def prune_expired(self, retention_days: int = 30) -> int:
        """Delete expired seen_articles, story_clusters, and web_rate_limits."""
        if retention_days < 0:
            raise ValueError("retention_days must be non-negative")
        now = datetime.now(UTC)
        cutoff = now - timedelta(days=retention_days)
        total_deleted = 0

        with self._lock:
            seen_map = self._read_mapping(self.seen_articles_path)
            kept_seen: dict[str, dict[str, Any]] = {}
            deleted_seen = 0
            for key, record in seen_map.items():
                first_seen = _parse_iso_datetime(record.get("first_seen_at"))
                if first_seen is not None and first_seen < cutoff:
                    deleted_seen += 1
                else:
                    kept_seen[key] = record
            if deleted_seen:
                self._write_mapping(self.seen_articles_path, kept_seen)
                total_deleted += deleted_seen

            cluster_map = self._read_mapping(self.story_clusters_path)
            kept_clusters: dict[str, dict[str, Any]] = {}
            deleted_clusters = 0
            for key, record in cluster_map.items():
                updated_at = _parse_iso_datetime(record.get("last_updated_at"))
                if updated_at is not None and updated_at < cutoff:
                    deleted_clusters += 1
                else:
                    kept_clusters[key] = record
            if deleted_clusters:
                self._write_mapping(self.story_clusters_path, kept_clusters)
                total_deleted += deleted_clusters

            rate_map = self._read_mapping(self.rate_limits_path)
            kept_rates: dict[str, dict[str, Any]] = {}
            deleted_rates = 0
            for key, record in rate_map.items():
                expires_at = _parse_iso_datetime(record.get("expires_at"))
                if expires_at is not None and expires_at < now:
                    deleted_rates += 1
                else:
                    kept_rates[key] = record
            if deleted_rates:
                self._write_mapping(self.rate_limits_path, kept_rates)
                total_deleted += deleted_rates

        return total_deleted
