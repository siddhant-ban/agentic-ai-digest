"""Production Cloud Firestore MemoryStore optimized for GCP Always Free quotas."""

from __future__ import annotations

import hashlib
import inspect
import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypeVar

from google.cloud import firestore
from google.cloud.firestore_v1 import FieldFilter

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

COLLECTION_RECIPIENTS = "recipients"
COLLECTION_SEEN_ARTICLES = "seen_articles"
COLLECTION_STORY_CLUSTERS = "story_clusters"
COLLECTION_RUNS = "runs"
COLLECTION_WAITLIST = "waitlist"
COLLECTION_INVITE_CODES = "invite_codes"
COLLECTION_RATE_LIMITS = "web_rate_limits"

# Firestore hard write-batch ceiling is 500 operations; 400 leaves safe headroom.
MAX_BATCH_OPS = 400
MAX_DOC_ID_BYTES = 1500

T = TypeVar("T")


def _validate_doc_id(doc_id: str, label: str) -> str:
    cleaned = doc_id.strip()
    if not cleaned:
        raise ValueError(f"{label} document ID must not be blank")
    if "/" in cleaned or cleaned in {".", ".."}:
        raise ValueError(f"Invalid Firestore {label} document ID: {doc_id!r}")
    if cleaned.startswith("__") and cleaned.endswith("__"):
        raise ValueError(f"Reserved Firestore {label} document ID: {doc_id!r}")
    if len(cleaned.encode("utf-8")) > MAX_DOC_ID_BYTES:
        raise ValueError(f"Firestore {label} document ID exceeds {MAX_DOC_ID_BYTES} bytes")
    return cleaned


def _waitlist_doc_id(email_address: str) -> str:
    return hashlib.sha256(email_address.strip().lower().encode("utf-8")).hexdigest()[:24]


def _rate_limit_doc_id(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _chunked(items: list[T], size: int) -> Iterable[list[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _parse_firestore_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return ensure_utc(value)
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            return ensure_utc(datetime.fromisoformat(raw))
        except ValueError:
            return None
    return None


async def _close_async_stream(stream: Any) -> None:
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        await aclose()


class FirestoreMemoryStore:
    """Async Cloud Firestore MemoryStore engineered for GCP Always Free tier quotas.

    Quota discipline:
    - Single-field filters only (zero composite indexes required).
    - Server-side field masks (`select(...)`) to minimize egress.
    - Chunked `AsyncWriteBatch` commits (<= 400 operations/batch) and atomic transactions.
    - Programmatic retention pruning instead of managed TTL policies.
    """

    def __init__(
        self,
        project_id: str | None = None,
        database: str = "(default)",
    ) -> None:
        self.project_id = project_id
        self.database = database
        self._client: firestore.AsyncClient | None = None

    def _get_client(self) -> firestore.AsyncClient:
        if self._client is None:
            self._client = firestore.AsyncClient(
                project=self.project_id,
                database=self.database,
            )
        return self._client

    def close(self) -> None:
        """Synchronously release the underlying Firestore client reference if initialized."""
        if self._client is not None:
            self._client.close()
            self._client = None

    async def aclose(self) -> None:
        """Asynchronously close the Firestore AsyncClient gRPC asyncio channel if initialized."""
        client = self._client
        self._client = None
        if client is None:
            return
        transport = getattr(client, "_transport", None)
        try:
            if transport is not None:
                close_fn = getattr(transport, "close", None)
                if callable(close_fn):
                    close_result = close_fn()
                    if inspect.isawaitable(close_result):
                        await close_result
        finally:
            client.close()

    async def load_active_profiles(self) -> list[RecipientProfile]:
        """Load enabled, non-unsubscribed RecipientProfiles using a single-field filter."""
        client = self._get_client()
        query = client.collection(COLLECTION_RECIPIENTS).where(
            filter=FieldFilter("enabled", "==", True)
        )

        profiles: list[RecipientProfile] = []
        stream = query.stream()
        try:
            async for snap in stream:
                data = snap.to_dict() or {}
                if not data.get("id"):
                    data["id"] = snap.id
                try:
                    profile = RecipientProfile.model_validate(data)
                except Exception as exc:
                    logger.warning(
                        "Skipping invalid Firestore recipient doc %r: %s", snap.id, exc
                    )
                    continue
                if profile.enabled and profile.unsubscribed_at is None:
                    profiles.append(profile)
        finally:
            await _close_async_stream(stream)

        profiles.sort(key=lambda p: p.id)
        return profiles

    async def list_all_profiles(self) -> list[RecipientProfile]:
        """Load all RecipientProfiles (enabled and disabled) sorted by ID."""
        client = self._get_client()
        profiles: list[RecipientProfile] = []
        stream = client.collection(COLLECTION_RECIPIENTS).stream()
        try:
            async for snap in stream:
                data = snap.to_dict() or {}
                if not data.get("id"):
                    data["id"] = snap.id
                try:
                    profiles.append(RecipientProfile.model_validate(data))
                except Exception as exc:
                    logger.warning(
                        "Skipping invalid Firestore recipient doc %r: %s", snap.id, exc
                    )
        finally:
            await _close_async_stream(stream)

        profiles.sort(key=lambda p: p.id)
        return profiles

    async def get_profile(self, profile_id: str) -> RecipientProfile | None:
        """Fetch a single RecipientProfile document by ID."""
        cleaned = profile_id.strip()
        if not cleaned:
            return None
        doc_id = _validate_doc_id(cleaned, "recipient")
        client = self._get_client()
        snap = await client.collection(COLLECTION_RECIPIENTS).document(doc_id).get()
        if not snap.exists:
            return None
        data = snap.to_dict() or {}
        if not data.get("id"):
            data["id"] = snap.id
        try:
            return RecipientProfile.model_validate(data)
        except Exception as exc:
            logger.warning("Invalid Firestore recipient doc %r: %s", snap.id, exc)
            return None

    async def get_profile_by_email(self, email_address: str) -> RecipientProfile | None:
        """Fetch a RecipientProfile matching email_address (single-field query + fallback scan)."""
        cleaned = email_address.strip()
        if not cleaned:
            return None
        target = cleaned.lower()
        client = self._get_client()

        for candidate_email in dict.fromkeys((cleaned, target)):
            query = (
                client.collection(COLLECTION_RECIPIENTS)
                .where(filter=FieldFilter("email_address", "==", candidate_email))
                .limit(1)
            )
            stream = query.stream()
            try:
                async for snap in stream:
                    data = snap.to_dict() or {}
                    if not data.get("id"):
                        data["id"] = snap.id
                    try:
                        return RecipientProfile.model_validate(data)
                    except Exception as exc:
                        logger.warning(
                            "Invalid Firestore recipient doc %r: %s", snap.id, exc
                        )
            finally:
                await _close_async_stream(stream)

        for profile in await self.list_all_profiles():
            if profile.email_address.strip().lower() == target:
                return profile
        return None

    async def count_active_profiles(self) -> int:
        """Count active (enabled and non-unsubscribed) RecipientProfiles."""
        client = self._get_client()
        query = (
            client.collection(COLLECTION_RECIPIENTS)
            .where(filter=FieldFilter("enabled", "==", True))
            .select(["unsubscribed_at"])
        )
        count = 0
        stream = query.stream()
        try:
            async for snap in stream:
                data = snap.to_dict() or {}
                if data.get("unsubscribed_at") is None:
                    count += 1
        finally:
            await _close_async_stream(stream)
        return count

    async def upsert_profiles(self, profiles: list[RecipientProfile]) -> int:
        """Upsert RecipientProfiles in chunked AsyncWriteBatches (<= 400 writes/batch)."""
        if not profiles:
            return 0
        deduped: dict[str, RecipientProfile] = {}
        for profile in profiles:
            doc_id = _validate_doc_id(profile.id, "recipient")
            deduped[doc_id] = profile

        client = self._get_client()
        collection = client.collection(COLLECTION_RECIPIENTS)
        items = list(deduped.items())

        for chunk in _chunked(items, MAX_BATCH_OPS):
            batch = client.batch()
            for doc_id, profile in chunk:
                batch.set(collection.document(doc_id), profile.model_dump(mode="python"))
            await batch.commit()

        return len(deduped)

    async def delete_profile(self, profile_id: str) -> bool:
        """Delete a RecipientProfile document by ID. Returns True if it existed."""
        cleaned = profile_id.strip()
        if not cleaned:
            return False
        doc_id = _validate_doc_id(cleaned, "recipient")
        client = self._get_client()
        doc_ref = client.collection(COLLECTION_RECIPIENTS).document(doc_id)
        snap = await doc_ref.get()
        if not snap.exists:
            return False
        await doc_ref.delete()
        return True

    async def create_profile_with_capacity_check(
        self,
        profile: RecipientProfile,
        max_active_profiles: int,
    ) -> bool:
        """Transactionally create or update a profile while enforcing max_active_profiles."""
        doc_id = _validate_doc_id(profile.id, "recipient")
        client = self._get_client()
        collection = client.collection(COLLECTION_RECIPIENTS)
        doc_ref = collection.document(doc_id)
        active_query = collection.where(filter=FieldFilter("enabled", "==", True)).select(
            ["unsubscribed_at"]
        )
        transaction = client.transaction()

        @firestore.async_transactional
        async def _txn(txn: firestore.AsyncTransaction) -> bool:
            existing_snap = await doc_ref.get(transaction=txn)
            existing_is_active = False
            if existing_snap.exists:
                existing_data = existing_snap.to_dict() or {}
                existing_is_active = bool(
                    existing_data.get("enabled") is True
                    and existing_data.get("unsubscribed_at") is None
                )

            needs_slot = (
                profile.enabled
                and profile.unsubscribed_at is None
                and not existing_is_active
            )
            if needs_slot:
                active_snaps = await active_query.get(transaction=txn)
                active_other = sum(
                    1
                    for snap in active_snaps
                    if snap.id != doc_id and (snap.to_dict() or {}).get("unsubscribed_at") is None
                )
                if active_other >= max_active_profiles:
                    return False

            txn.set(doc_ref, profile.model_dump(mode="python"))
            return True

        return bool(await _txn(transaction))

    async def get_seen_urls(self, since_days: int = 14) -> set[str]:
        """Fetch canonical URLs seen within `since_days` via a single range filter + projection."""
        if since_days < 0:
            raise ValueError("since_days must be non-negative")
        cutoff = datetime.now(UTC) - timedelta(days=since_days)
        client = self._get_client()
        query = (
            client.collection(COLLECTION_SEEN_ARTICLES)
            .where(filter=FieldFilter("first_seen_at", ">=", cutoff))
            .select(["canonical_url"])
        )

        urls: set[str] = set()
        stream = query.stream()
        try:
            async for snap in stream:
                data = snap.to_dict() or {}
                canonical = str(data.get("canonical_url") or "").strip()
                if canonical:
                    urls.add(normalize_url(canonical))
        finally:
            await _close_async_stream(stream)
        return urls

    async def get_seen_urls_by_recipient(
        self,
        recipient_ids: list[str] | None = None,
        *,
        since_days: int = 14,
    ) -> dict[str, set[str]]:
        """Fetch seen canonical URLs grouped per recipient using a single range query."""
        if since_days < 0:
            raise ValueError("since_days must be non-negative")
        cutoff = datetime.now(UTC) - timedelta(days=since_days)

        target_ids: set[str] | None = None
        result: dict[str, set[str]] = {}
        if recipient_ids is not None:
            cleaned_ids = [rid.strip() for rid in recipient_ids if rid and rid.strip()]
            target_ids = set(cleaned_ids)
            result = {rid: set() for rid in cleaned_ids}

        client = self._get_client()
        query = (
            client.collection(COLLECTION_SEEN_ARTICLES)
            .where(filter=FieldFilter("first_seen_at", ">=", cutoff))
            .select(["canonical_url", "recipient_ids_sent"])
        )

        stream = query.stream()
        try:
            async for snap in stream:
                data = snap.to_dict() or {}
                canonical = str(data.get("canonical_url") or "").strip()
                if not canonical:
                    continue
                norm_url = normalize_url(canonical)
                sent_to = data.get("recipient_ids_sent")
                if not isinstance(sent_to, list):
                    continue
                for raw_rid in sent_to:
                    rid = str(raw_rid).strip()
                    if not rid:
                        continue
                    if target_ids is not None and rid not in target_ids:
                        continue
                    result.setdefault(rid, set()).add(norm_url)
        finally:
            await _close_async_stream(stream)

        return result

    async def get_recent_clusters(self, since_days: int = 7) -> list[PriorClusterRecord]:
        """Fetch recent StoryClusters updated within `since_days` via a single range filter."""
        if since_days < 0:
            raise ValueError("since_days must be non-negative")
        cutoff = datetime.now(UTC) - timedelta(days=since_days)
        client = self._get_client()
        query = client.collection(COLLECTION_STORY_CLUSTERS).where(
            filter=FieldFilter("last_updated_at", ">=", cutoff)
        )

        records: list[PriorClusterRecord] = []
        stream = query.stream()
        try:
            async for snap in stream:
                data = snap.to_dict() or {}
                updated_at = _parse_firestore_timestamp(data.get("last_updated_at"))
                if updated_at is None:
                    logger.warning("Skipping Firestore cluster %r with missing timestamp", snap.id)
                    continue
                try:
                    record = PriorClusterRecord(
                        cluster_id=str(data.get("cluster_id") or snap.id),
                        canonical_title=str(data.get("canonical_title") or ""),
                        topic=str(data.get("topic") or "General"),
                        summary=str(data.get("summary") or ""),
                        urls=[str(u) for u in (data.get("urls") or []) if str(u).strip()],
                        embedding=[float(x) for x in (data.get("embedding") or [])],
                        recipient_ids_sent=[
                            str(r).strip()
                            for r in (data.get("recipient_ids_sent") or [])
                            if str(r).strip()
                        ],
                        last_updated_at=updated_at,
                    )
                except Exception as exc:
                    logger.warning("Skipping invalid Firestore cluster %r: %s", snap.id, exc)
                    continue
                records.append(record)
        finally:
            await _close_async_stream(stream)

        records.sort(key=lambda r: (-r.last_updated_at.timestamp(), r.cluster_id))
        return records

    async def record_sent_articles(
        self,
        articles: list[RawArticle],
        recipient_id: str,
        cluster_ids: dict[str, str],
    ) -> None:
        """Record sent articles in chunked AsyncWriteBatches using zero extra reads."""
        if not articles:
            return
        deduped: dict[str, RawArticle] = {}
        for article in articles:
            doc_id = _validate_doc_id(article.article_id, "seen_article")
            deduped[doc_id] = article

        now = datetime.now(UTC)
        clean_recipient = recipient_id.strip()
        client = self._get_client()
        collection = client.collection(COLLECTION_SEEN_ARTICLES)

        for chunk in _chunked(list(deduped.items()), MAX_BATCH_OPS):
            batch = client.batch()
            for doc_id, article in chunk:
                payload: dict[str, Any] = {
                    "article_id": doc_id,
                    "canonical_url": normalize_url(article.canonical_url or article.url),
                    "title": article.title,
                    "source": article.source,
                    "first_seen_at": now,
                }
                cluster_id = (cluster_ids.get(doc_id) or "").strip()
                if cluster_id:
                    payload["cluster_id"] = cluster_id
                if clean_recipient:
                    payload["recipient_ids_sent"] = firestore.ArrayUnion([clean_recipient])
                batch.set(collection.document(doc_id), payload, merge=True)
            await batch.commit()

    async def save_story_clusters(
        self,
        clusters: list[StoryCluster],
        *,
        recipient_ids_by_cluster: dict[str, list[str]] | None = None,
    ) -> None:
        """Persist story clusters with embeddings and recipient tracking."""
        if not clusters:
            return
        deduped: dict[str, StoryCluster] = {}
        for cluster in clusters:
            doc_id = _validate_doc_id(cluster.cluster_id, "story_cluster")
            deduped[doc_id] = cluster

        now = datetime.now(UTC)
        client = self._get_client()
        collection = client.collection(COLLECTION_STORY_CLUSTERS)

        for chunk in _chunked(list(deduped.items()), MAX_BATCH_OPS):
            batch = client.batch()
            for doc_id, cluster in chunk:
                urls: list[str] = []
                seen_urls: set[str] = set()
                for article in cluster.articles:
                    canon = normalize_url(article.canonical_url or article.url)
                    if canon not in seen_urls:
                        seen_urls.add(canon)
                        urls.append(canon)

                payload: dict[str, Any] = {
                    "cluster_id": doc_id,
                    "canonical_title": cluster.canonical_title,
                    "topic": cluster.topic,
                    "summary": derive_cluster_summary(cluster),
                    "created_at": now,
                    "last_updated_at": now,
                }
                if urls:
                    payload["urls"] = firestore.ArrayUnion(urls)
                if recipient_ids_by_cluster:
                    rids = [
                        r.strip()
                        for r in recipient_ids_by_cluster.get(cluster.cluster_id, [])
                        if r.strip()
                    ]
                    if rids:
                        payload["recipient_ids_sent"] = firestore.ArrayUnion(rids)
                if cluster.embedding:
                    payload["embedding"] = [float(x) for x in cluster.embedding]
                batch.set(collection.document(doc_id), payload, merge=True)
            await batch.commit()

    async def add_to_waitlist(self, entry: WaitlistEntry) -> WaitlistEntry:
        """Add or update a waitlist entry transactionally, preserving requested_at."""
        doc_id = _waitlist_doc_id(entry.email_address)
        client = self._get_client()
        doc_ref = client.collection(COLLECTION_WAITLIST).document(doc_id)
        transaction = client.transaction()

        @firestore.async_transactional
        async def _txn(txn: firestore.AsyncTransaction) -> WaitlistEntry:
            snap = await doc_ref.get(transaction=txn)
            effective = entry
            if snap.exists:
                data = snap.to_dict() or {}
                try:
                    existing = WaitlistEntry.model_validate(data)
                    effective = entry.model_copy(
                        update={
                            "requested_at": existing.requested_at,
                            "display_name": entry.display_name or existing.display_name,
                            "auth_sub": entry.auth_sub or existing.auth_sub,
                        }
                    )
                except Exception:
                    pass
            txn.set(doc_ref, effective.model_dump(mode="python"))
            return effective

        return await _txn(transaction)

    async def list_waitlist(self) -> list[WaitlistEntry]:
        """List all waitlist entries sorted earliest-first."""
        client = self._get_client()
        entries: list[WaitlistEntry] = []
        stream = client.collection(COLLECTION_WAITLIST).stream()
        try:
            async for snap in stream:
                data = snap.to_dict() or {}
                try:
                    entries.append(WaitlistEntry.model_validate(data))
                except Exception as exc:
                    logger.warning("Skipping invalid Firestore waitlist doc %r: %s", snap.id, exc)
        finally:
            await _close_async_stream(stream)
        entries.sort(key=lambda item: (ensure_utc(item.requested_at), item.email_address))
        return entries

    async def update_waitlist_status(
        self,
        email_address: str,
        status: Literal["waiting", "invited", "admitted"],
    ) -> bool:
        """Update status for an existing waitlist entry."""
        doc_id = _waitlist_doc_id(email_address)
        client = self._get_client()
        doc_ref = client.collection(COLLECTION_WAITLIST).document(doc_id)
        snap = await doc_ref.get()
        if not snap.exists:
            return False
        await doc_ref.update({"status": status})
        return True

    async def upsert_invite_code(self, invite: InviteCode) -> None:
        """Create or update a VIP invite code."""
        doc_id = _validate_doc_id(invite.code, "invite_code")
        client = self._get_client()
        await client.collection(COLLECTION_INVITE_CODES).document(doc_id).set(
            invite.model_dump(mode="python")
        )

    async def get_invite_code(self, code: str) -> InviteCode | None:
        """Fetch an invite code by normalized code string."""
        cleaned = code.strip().upper()
        if not cleaned:
            return None
        doc_id = _validate_doc_id(cleaned, "invite_code")
        client = self._get_client()
        snap = await client.collection(COLLECTION_INVITE_CODES).document(doc_id).get()
        if not snap.exists:
            return None
        try:
            return InviteCode.model_validate(snap.to_dict() or {})
        except Exception as exc:
            logger.warning("Invalid Firestore invite code %r: %s", doc_id, exc)
            return None

    async def list_invite_codes(self) -> list[InviteCode]:
        """List all invite codes sorted newest-first."""
        client = self._get_client()
        invites: list[InviteCode] = []
        stream = client.collection(COLLECTION_INVITE_CODES).stream()
        try:
            async for snap in stream:
                try:
                    invites.append(InviteCode.model_validate(snap.to_dict() or {}))
                except Exception as exc:
                    logger.warning("Skipping invalid Firestore invite %r: %s", snap.id, exc)
        finally:
            await _close_async_stream(stream)
        invites.sort(key=lambda item: (-ensure_utc(item.created_at).timestamp(), item.code))
        return invites

    async def redeem_invite_code(
        self,
        code: str,
        *,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        """Transactionally validate and redeem one use of an invite code."""
        cleaned = code.strip().upper()
        if not cleaned:
            return False, "Invite code is required."
        try:
            doc_id = _validate_doc_id(cleaned, "invite_code")
        except ValueError:
            return False, "Invalid invite code."

        current = ensure_utc(now or datetime.now(UTC))
        client = self._get_client()
        doc_ref = client.collection(COLLECTION_INVITE_CODES).document(doc_id)
        transaction = client.transaction()

        @firestore.async_transactional
        async def _txn(txn: firestore.AsyncTransaction) -> tuple[bool, str]:
            snap = await doc_ref.get(transaction=txn)
            if not snap.exists:
                return False, "Invalid invite code."
            try:
                invite = InviteCode.model_validate(snap.to_dict() or {})
            except Exception:
                return False, "Invalid invite code."

            if not invite.active:
                return False, "Invite code is inactive."
            if invite.expires_at is not None and ensure_utc(invite.expires_at) <= current:
                return False, "Invite code has expired."
            if invite.uses >= invite.max_uses:
                return False, "Invite code has reached its usage limit."

            txn.update(doc_ref, {"uses": invite.uses + 1})
            return True, "Invite code redeemed."

        return await _txn(transaction)

    async def check_and_increment_rate_limit(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
        now: datetime | None = None,
    ) -> tuple[bool, int]:
        """Transactionally check and increment a windowed rate-limit counter."""
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if limit <= 0:
            return False, 0

        current = ensure_utc(now or datetime.now(UTC))
        doc_id = _rate_limit_doc_id(key)
        client = self._get_client()
        doc_ref = client.collection(COLLECTION_RATE_LIMITS).document(doc_id)
        transaction = client.transaction()

        @firestore.async_transactional
        async def _txn(txn: firestore.AsyncTransaction) -> tuple[bool, int]:
            snap = await doc_ref.get(transaction=txn)
            if not snap.exists:
                txn.set(
                    doc_ref,
                    {
                        "key": key,
                        "count": 1,
                        "window_started_at": current,
                        "expires_at": current + timedelta(seconds=window_seconds),
                    },
                )
                return True, 1

            data = snap.to_dict() or {}
            expires_at = _parse_firestore_timestamp(data.get("expires_at"))
            count = int(data.get("count") or 0)
            if expires_at is None or expires_at <= current:
                txn.set(
                    doc_ref,
                    {
                        "key": key,
                        "count": 1,
                        "window_started_at": current,
                        "expires_at": current + timedelta(seconds=window_seconds),
                    },
                )
                return True, 1

            if count >= limit:
                return False, count

            new_count = count + 1
            txn.update(doc_ref, {"count": new_count})
            return True, new_count

        return await _txn(transaction)

    async def save_run_metrics(self, metrics: RunMetrics) -> None:
        """Persist RunMetrics into runs/{run_id} with native Firestore Timestamps."""
        doc_id = _validate_doc_id(metrics.run_id, "run")
        client = self._get_client()
        await client.collection(COLLECTION_RUNS).document(doc_id).set(
            metrics.model_dump(mode="python")
        )

    async def list_recent_runs(self, limit: int = 10) -> list[RunMetrics]:
        """Fetch up to `limit` most recent RunMetrics using a single-field descending sort."""
        if limit <= 0:
            return []
        client = self._get_client()
        query = (
            client.collection(COLLECTION_RUNS)
            .order_by("started_at", direction=firestore.Query.DESCENDING)
            .limit(limit)
        )

        runs: list[RunMetrics] = []
        stream = query.stream()
        try:
            async for snap in stream:
                data = snap.to_dict() or {}
                if not data.get("run_id"):
                    data["run_id"] = snap.id
                started = _parse_firestore_timestamp(data.get("started_at"))
                finished = _parse_firestore_timestamp(data.get("finished_at"))
                if started is not None:
                    data["started_at"] = started
                if finished is not None:
                    data["finished_at"] = finished
                try:
                    runs.append(RunMetrics.model_validate(data))
                except Exception as exc:
                    logger.warning("Skipping invalid Firestore run doc %r: %s", snap.id, exc)
        finally:
            await _close_async_stream(stream)

        runs.sort(key=lambda r: (-ensure_utc(r.started_at).timestamp(), r.run_id))
        return runs[:limit]

    async def _prune_collection(
        self,
        collection_name: str,
        timestamp_field: str,
        cutoff: datetime,
    ) -> int:
        client = self._get_client()
        query = (
            client.collection(collection_name)
            .where(filter=FieldFilter(timestamp_field, "<", cutoff))
            .select([])
        )

        deleted = 0
        batch = client.batch()
        ops_in_batch = 0

        stream = query.stream()
        try:
            async for snap in stream:
                batch.delete(snap.reference)
                ops_in_batch += 1
                deleted += 1
                if ops_in_batch >= MAX_BATCH_OPS:
                    await batch.commit()
                    batch = client.batch()
                    ops_in_batch = 0
        finally:
            await _close_async_stream(stream)

        if ops_in_batch > 0:
            await batch.commit()

        return deleted

    async def prune_expired(self, retention_days: int = 30) -> int:
        """Programmatically delete expired seen_articles, story_clusters, and web_rate_limits."""
        if retention_days < 0:
            raise ValueError("retention_days must be non-negative")
        now = datetime.now(UTC)
        cutoff = now - timedelta(days=retention_days)
        seen_deleted = await self._prune_collection(
            COLLECTION_SEEN_ARTICLES, "first_seen_at", cutoff
        )
        clusters_deleted = await self._prune_collection(
            COLLECTION_STORY_CLUSTERS, "last_updated_at", cutoff
        )
        rate_limits_deleted = await self._prune_collection(
            COLLECTION_RATE_LIMITS, "expires_at", now
        )
        return seen_deleted + clusters_deleted + rate_limits_deleted
