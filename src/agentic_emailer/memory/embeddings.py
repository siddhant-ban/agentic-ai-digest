"""Batch Gemini embeddings (768-dim, L2-normalized) with retry and budget accounting."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import deque
from collections.abc import Callable
from typing import Any

import numpy as np
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from agentic_emailer.budget import RunBudgetTracker
from agentic_emailer.config import Settings
from agentic_emailer.models import RawArticle

logger = logging.getLogger(__name__)

EMBEDDING_DIMENSIONS = 768
MAX_EMBED_BATCH_SIZE = 45
MAX_EMBED_BATCH_CHARS = 48_000
MAX_EMBED_CHARS = 4000
MAX_VERTEX_EMBED_CONCURRENCY = 8
EMBED_TIMEOUT_SECONDS = 60.0
TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
MAX_TRANSIENT_RETRIES = 4

_DURATION_STR_RE = re.compile(
    r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(ms|s|sec|secs|second|seconds)?\s*$",
    re.IGNORECASE,
)
_RETRY_MESSAGE_PATTERNS = (
    re.compile(
        r"please\s+retry\s+in\s+([0-9]+(?:\.[0-9]+)?)\s*(ms|s|sec|secs|second|seconds)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"['\"]?retry[-_]?delay['\"]?\s*[:=]\s*['\"]?"
        r"([0-9]+(?:\.[0-9]+)?)\s*(ms|s|sec|secs|second|seconds)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"retry\s+after\s+([0-9]+(?:\.[0-9]+)?)\s*(ms|s|sec|secs|second|seconds)?",
        re.IGNORECASE,
    ),
)
_RETRY_DELAY_KEYS = frozenset({"retrydelay", "retry_delay"})


def _parse_duration_value(value: Any) -> float | None:
    """Parse a Google RPC duration string, numeric seconds value, or {seconds, nanos} dict."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) and num >= 0.0 else None
    if isinstance(value, str):
        match = _DURATION_STR_RE.match(value)
        if not match:
            return None
        amount = float(match.group(1))
        unit = (match.group(2) or "s").lower()
        seconds = amount / 1000.0 if unit == "ms" else amount
        return seconds if math.isfinite(seconds) and seconds >= 0.0 else None
    if isinstance(value, dict) and ("seconds" in value or "nanos" in value):
        raw_sec = value.get("seconds", 0)
        raw_nanos = value.get("nanos", 0)
        sec = _parse_duration_value(raw_sec)
        nanos = _parse_duration_value(raw_nanos)
        if sec is None or nanos is None:
            return None
        total = sec + (nanos / 1_000_000_000.0)
        return total if math.isfinite(total) and total >= 0.0 else None
    return None


def _extract_retry_delay_from_obj(obj: Any, _depth: int = 0) -> float | None:
    """Recursively locate RetryInfo/retryDelay inside dict/list error payloads."""
    if _depth > 8 or obj is None:
        return None
    if isinstance(obj, dict):
        for key, val in obj.items():
            if isinstance(key, str) and key.lower() in _RETRY_DELAY_KEYS:
                parsed = _parse_duration_value(val)
                if parsed is not None:
                    return parsed
        details_val = obj.get("details")
        if details_val is not None:
            parsed = _extract_retry_delay_from_obj(details_val, _depth + 1)
            if parsed is not None:
                return parsed
        for key, val in obj.items():
            if key == "details":
                continue
            if isinstance(val, (dict, list, tuple)):
                parsed = _extract_retry_delay_from_obj(val, _depth + 1)
                if parsed is not None:
                    return parsed
        return None
    if isinstance(obj, (list, tuple)):
        for item in obj:
            parsed = _extract_retry_delay_from_obj(item, _depth + 1)
            if parsed is not None:
                return parsed
    return None


def _extract_retry_delay_from_text(text: str) -> float | None:
    """Parse retry delay seconds from API error messages."""
    for pattern in _RETRY_MESSAGE_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        amount = float(match.group(1))
        unit = (match.group(2) or "s").lower()
        seconds = amount / 1000.0 if unit == "ms" else amount
        if math.isfinite(seconds) and seconds >= 0.0:
            return seconds
    return None


def parse_retry_delay_seconds(
    exc_or_message: BaseException | str | dict[str, Any] | list[Any] | None,
    *,
    default_seconds: float = 5.0,
    max_seconds: float = 65.0,
) -> float:
    """Extract a server-suggested retry delay from Google RPC RetryInfo or error text.

    Adds a `+1.0s` safety buffer to parsed server delays and clamps the result to
    `[1.0, max_seconds]`. Falls back to clamped `default_seconds` when no delay is found.
    """
    parsed: float | None = None
    if exc_or_message is not None:
        if isinstance(exc_or_message, (dict, list, tuple)):
            parsed = _extract_retry_delay_from_obj(exc_or_message)
            if parsed is None:
                parsed = _extract_retry_delay_from_text(str(exc_or_message))
        elif isinstance(exc_or_message, str):
            parsed = _extract_retry_delay_from_text(exc_or_message)
        else:
            details = getattr(exc_or_message, "details", None)
            if details is not None:
                parsed = _extract_retry_delay_from_obj(details)
                if parsed is None:
                    parsed = _extract_retry_delay_from_text(str(details))
            if parsed is None:
                parsed = _extract_retry_delay_from_text(str(exc_or_message))

    raw = (parsed + 1.0) if parsed is not None else default_seconds
    return min(max_seconds, max(1.0, raw))


class EmbeddingRatePacer:
    """Sliding-window item-per-minute rate pacer for embedding API quotas."""

    def __init__(
        self,
        max_items_per_minute: int,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_items_per_minute = max_items_per_minute
        self.window_seconds = window_seconds
        self._clock = clock
        self._events: deque[tuple[float, int]] = deque()

    @property
    def enabled(self) -> bool:
        """Return True when item-per-minute rate pacing is active."""
        return self.max_items_per_minute > 0 and self.window_seconds > 0.0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._events and self._events[0][0] <= cutoff:
            self._events.popleft()

    def wait_seconds_for(self, batch_size: int) -> float:
        """Return seconds to wait before sending `batch_size` items within the window."""
        if not self.enabled or batch_size <= 0:
            return 0.0
        now = self._clock()
        self._prune(now)

        used = sum(count for _, count in self._events)
        if used + batch_size <= self.max_items_per_minute:
            return 0.0

        # Edge case: a single batch exceeds the entire window limit. Never infinite-loop:
        # proceed immediately when empty, or wait once for the current window to drain.
        if batch_size > self.max_items_per_minute:
            if not self._events:
                return 0.0
            newest_ts = self._events[-1][0]
            return max(0.0, (newest_ts + self.window_seconds) - now)

        needed = used + batch_size - self.max_items_per_minute
        freed = 0
        for ts, count in self._events:
            freed += count
            if freed >= needed:
                return max(0.0, (ts + self.window_seconds) - now)
        return 0.0

    def record(self, batch_size: int) -> None:
        """Record `batch_size` items dispatched at the current clock timestamp."""
        if not self.enabled or batch_size <= 0:
            return
        now = self._clock()
        self._prune(now)
        self._events.append((now, batch_size))


def _deduplicate_texts(texts: list[str]) -> tuple[list[str], list[int]]:
    """Deduplicate exact sanitized strings while keeping index map to scatter vectors back."""
    unique_texts: list[str] = []
    text_to_unique_idx: dict[str, int] = {}
    index_map: list[int] = []
    for text in texts:
        idx = text_to_unique_idx.get(text)
        if idx is None:
            idx = len(unique_texts)
            text_to_unique_idx[text] = idx
            unique_texts.append(text)
        index_map.append(idx)
    return unique_texts, index_map


def _is_rate_limit_error(exc: BaseException) -> bool:
    if isinstance(exc, genai_errors.APIError) and getattr(exc, "code", None) == 429:
        return True
    return False


def _is_transient_genai_error(exc: BaseException) -> bool:
    if isinstance(exc, (genai_errors.ServerError, TimeoutError)):
        return True
    if isinstance(exc, genai_errors.APIError):
        return getattr(exc, "code", None) in TRANSIENT_HTTP_CODES
    return False


def _is_single_item_batch_error(exc: BaseException) -> bool:
    """Detect Vertex AI rejections caused by sending >1 text in a single embed request."""
    if isinstance(exc, ValueError) and "one content at a time" in str(exc).lower():
        return True
    if isinstance(exc, genai_errors.APIError) and getattr(exc, "code", None) == 400:
        msg = str(exc).lower()
        return any(
            marker in msg
            for marker in (
                "at most 1",
                "single input",
                "one content",
                "instances",
                "batch",
            )
        )
    return False


def _uses_vertex_single_item_embeddings(settings: Settings) -> bool:
    """Return True when the configured Vertex AI embedding model requires 1 text per request."""
    if not settings.google_genai_use_vertexai:
        return False
    model_lower = settings.embedding_model.strip().lower()
    return "gemini-embedding" in model_lower or "maas" in model_lower


def _chunk_texts_for_embedding(
    texts: list[str],
    *,
    max_batch_size: int = MAX_EMBED_BATCH_SIZE,
    max_batch_chars: int = MAX_EMBED_BATCH_CHARS,
) -> list[list[str]]:
    """Split sanitized texts into chunks bounded by both item count and total characters."""
    chunks: list[list[str]] = []
    current: list[str] = []
    current_chars = 0

    for text in texts:
        text_len = len(text)
        if current and (
            len(current) >= max_batch_size or current_chars + text_len > max_batch_chars
        ):
            chunks.append(current)
            current = []
            current_chars = 0
        current.append(text)
        current_chars += text_len

    if current:
        chunks.append(current)
    return chunks


def build_article_embedding_text(article: RawArticle, max_chars: int = MAX_EMBED_CHARS) -> str:
    """Build a concise, outlet-agnostic text representation of an article for clustering."""
    title = article.title.strip()
    snippet = article.snippet.strip()
    full_text = (article.full_text or "").strip()

    parts = [title] if title else []
    if snippet:
        parts.append(snippet)
    if full_text and len(snippet) < 160:
        excerpt = full_text[:800].strip()
        if excerpt and excerpt not in snippet:
            parts.append(excerpt)

    combined = "\n".join(parts).strip() or "untitled"
    if len(combined) > max_chars:
        return combined[:max_chars].rstrip()
    return combined


def _l2_normalize_vector(values: list[float] | None, expected_dim: int) -> list[float]:
    if not values:
        return [0.0] * expected_dim
    vec = np.asarray(values, dtype=np.float64)
    if vec.ndim != 1 or vec.size == 0 or not np.all(np.isfinite(vec)):
        return [0.0] * expected_dim
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-12:
        return [0.0] * int(vec.size)
    return (vec / norm).tolist()


def _extract_batch_tokens(response: Any, batch_texts: list[str]) -> int:
    """Extract input token count from embedding response metadata, or estimate conservatively."""
    embeddings = getattr(response, "embeddings", None) or []
    token_sum = 0
    for item in embeddings:
        stats = getattr(item, "statistics", None)
        tok = getattr(stats, "token_count", None) if stats is not None else None
        if tok is not None and tok > 0:
            token_sum += int(tok)
    if token_sum > 0:
        return token_sum

    metadata = getattr(response, "metadata", None)
    billable_chars = (
        getattr(metadata, "billable_character_count", None) if metadata is not None else None
    )
    if billable_chars is not None and billable_chars > 0:
        return max(1, int(billable_chars) // 4)

    return max(1, sum(len(text) for text in batch_texts) // 4)


def _create_genai_client(settings: Settings) -> genai.Client:
    """Construct a google-genai Client honoring Settings Vertex AI vs. Gemini API config."""
    if settings.google_genai_use_vertexai:
        return genai.Client(
            vertexai=True,
            project=settings.gcp_project_id,
            location=settings.gcp_location,
        )
    api_key = settings.resolve_gemini_api_key()
    if api_key:
        return genai.Client(vertexai=False, api_key=api_key)
    return genai.Client(vertexai=False)


async def _call_embed_with_retry(
    client: genai.Client,
    model: str,
    contents: str | list[str],
    embed_config: types.EmbedContentConfig,
    *,
    max_retries: int = MAX_TRANSIENT_RETRIES,
    remaining_wait_budget: list[float] | None = None,
    wait_accumulator: list[float] | None = None,
) -> Any:
    """Invoke `client.aio.models.embed_content` with RetryInfo-aware backoff on 429/5xx."""
    for attempt in range(max_retries + 1):
        try:
            return await asyncio.wait_for(
                client.aio.models.embed_content(
                    model=model,
                    contents=contents,
                    config=embed_config,
                ),
                timeout=EMBED_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            if not _is_transient_genai_error(exc) or attempt >= max_retries:
                raise
            if _is_rate_limit_error(exc):
                delay = parse_retry_delay_seconds(
                    exc,
                    default_seconds=min(60.0, 5.0 * (2**attempt)),
                )
            else:
                delay = 2.0 * (2**attempt)

            if remaining_wait_budget is not None:
                if delay > remaining_wait_budget[0]:
                    raise RuntimeError(
                        f"Embedding wait budget exhausted during retry: "
                        f"need {delay:.1f}s, remaining {remaining_wait_budget[0]:.1f}s"
                    ) from exc
                remaining_wait_budget[0] -= delay
            if wait_accumulator is not None:
                wait_accumulator[0] += delay

            logger.warning(
                "Transient GenAI embedding error (attempt %d/%d): %s; retrying in %.1fs",
                attempt + 1,
                max_retries + 1,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
    raise RuntimeError("Unreachable retry exhaustion in _call_embed_with_retry")


async def _embed_chunk_single_items(
    client: genai.Client,
    model: str,
    chunk: list[str],
    embed_config: types.EmbedContentConfig,
    output_dimensionality: int,
    *,
    max_retries: int = MAX_TRANSIENT_RETRIES,
    remaining_wait_budget: list[float] | None = None,
    wait_accumulator: list[float] | None = None,
) -> tuple[list[list[float]], int]:
    """Embed a chunk via bounded-concurrency single-text requests (Vertex AI gemini-embedding)."""
    semaphore = asyncio.Semaphore(MAX_VERTEX_EMBED_CONCURRENCY)

    async def _embed_one(text: str) -> tuple[list[float], int]:
        async with semaphore:
            response = await _call_embed_with_retry(
                client,
                model,
                text,
                embed_config,
                max_retries=max_retries,
                remaining_wait_budget=remaining_wait_budget,
                wait_accumulator=wait_accumulator,
            )
        raw_embeddings = response.embeddings or []
        if len(raw_embeddings) != 1:
            raise RuntimeError(
                f"Embedding count mismatch: sent 1 text, received {len(raw_embeddings)} embeddings"
            )
        emb = raw_embeddings[0]
        values = list(emb.values) if emb.values is not None else None
        tokens = _extract_batch_tokens(response, [text])
        return _l2_normalize_vector(values, output_dimensionality), tokens

    results = await asyncio.gather(*(_embed_one(text) for text in chunk))
    vectors = [vec for vec, _ in results]
    total_tokens = sum(tok for _, tok in results)
    return vectors, total_tokens


async def embed_texts(
    texts: list[str],
    settings: Settings,
    budget: RunBudgetTracker,
    *,
    output_dimensionality: int = EMBEDDING_DIMENSIONS,
    task_type: str | None = None,
    rate_pacer: EmbeddingRatePacer | None = None,
    batch_size: int | None = None,
    max_wait_budget_seconds: float | None = None,
    max_retries: int | None = None,
) -> list[list[float]]:
    """Embed texts via `gemini-embedding-001` and return L2-normalized vectors.

    Deduplicates exact sanitized strings prior to chunking and scatters normalized vectors back
    to original indices, preserving input length and order.

    Uses unprompted `gemini-embedding-001` vectors (`task_type=None`) by default because
    `task_type="CLUSTERING"` compresses distinct stories within the same topic into ~0.80-0.88
    cosine similarity, whereas unprompted embeddings cleanly separate distinct same-topic stories
    (<=0.72) from developing follow-ups (~0.82-0.90), same-day multi-outlet coverage (>=0.84),
    and cross-day near-duplicate re-hashes (>=0.94).

    Respects `GOOGLE_GENAI_USE_VERTEXAI` automatically via `Settings`: Free-Tier pacing is
    bypassed on Vertex AI unless the caller passes an explicit `rate_pacer`. Uses
    `:batchEmbedContents` on Gemini Developer API and bounded-concurrency single-text calls on
    Vertex AI models that enforce 1 input text per request (e.g., `gemini-embedding-001`), while
    accounting every logical chunk and summed token count in `budget`.
    """
    if not texts:
        return []
    if output_dimensionality <= 0:
        raise ValueError("output_dimensionality must be positive")

    sanitized: list[str] = []
    for raw in texts:
        cleaned = raw.strip()
        if not cleaned:
            cleaned = "untitled"
        elif len(cleaned) > MAX_EMBED_CHARS:
            cleaned = cleaned[:MAX_EMBED_CHARS].rstrip()
        sanitized.append(cleaned)

    unique_texts, index_map = _deduplicate_texts(sanitized)

    resolved_batch_size = max(
        1, settings.embedding_batch_size if batch_size is None else batch_size
    )
    resolved_max_retries = max(
        0, settings.embedding_max_retries if max_retries is None else max_retries
    )
    resolved_wait_budget = max(
        0.0,
        settings.embedding_max_wait_budget_seconds
        if max_wait_budget_seconds is None
        else max_wait_budget_seconds,
    )
    remaining_wait_budget = [resolved_wait_budget]
    wait_accumulator = [0.0]

    if rate_pacer is not None:
        effective_pacer: EmbeddingRatePacer | None = rate_pacer
    elif not settings.google_genai_use_vertexai and settings.embedding_max_items_per_minute > 0:
        effective_pacer = EmbeddingRatePacer(
            settings.embedding_max_items_per_minute,
            window_seconds=61.0,
        )
    else:
        effective_pacer = None

    embed_config = (
        types.EmbedContentConfig(
            output_dimensionality=output_dimensionality,
            task_type=task_type,
        )
        if task_type is not None
        else types.EmbedContentConfig(output_dimensionality=output_dimensionality)
    )

    single_item_mode = _uses_vertex_single_item_embeddings(settings)
    chunks = _chunk_texts_for_embedding(unique_texts, max_batch_size=resolved_batch_size)
    unique_vectors: list[list[float]] = []

    client = _create_genai_client(settings)
    try:
        for batch in chunks:
            budget.assert_can_call_llm()

            if effective_pacer is not None:
                for _ in range(3):
                    wait_needed = effective_pacer.wait_seconds_for(len(batch))
                    if wait_needed <= 0.0:
                        break
                    if wait_needed > remaining_wait_budget[0]:
                        raise RuntimeError(
                            f"Embedding wait budget exhausted before pacing sleep: "
                            f"need {wait_needed:.1f}s, remaining {remaining_wait_budget[0]:.1f}s"
                        )
                    logger.info(
                        "Rate-pacing embedding batch of %d item(s): sleeping %.1fs "
                        "(remaining wait budget %.1fs)",
                        len(batch),
                        wait_needed,
                        remaining_wait_budget[0] - wait_needed,
                    )
                    remaining_wait_budget[0] -= wait_needed
                    wait_accumulator[0] += wait_needed
                    await asyncio.sleep(wait_needed)

            if single_item_mode and len(batch) > 1:
                chunk_vectors, batch_tokens = await _embed_chunk_single_items(
                    client,
                    settings.embedding_model,
                    batch,
                    embed_config,
                    output_dimensionality,
                    max_retries=resolved_max_retries,
                    remaining_wait_budget=remaining_wait_budget,
                    wait_accumulator=wait_accumulator,
                )
            else:
                try:
                    response = await _call_embed_with_retry(
                        client,
                        settings.embedding_model,
                        batch if len(batch) > 1 else batch[0],
                        embed_config,
                        max_retries=resolved_max_retries,
                        remaining_wait_budget=remaining_wait_budget,
                        wait_accumulator=wait_accumulator,
                    )
                    raw_embeddings = response.embeddings or []
                    if len(raw_embeddings) != len(batch):
                        raise RuntimeError(
                            f"Embedding count mismatch: sent {len(batch)} texts, "
                            f"received {len(raw_embeddings)} embeddings"
                        )
                    batch_tokens = _extract_batch_tokens(response, batch)
                    chunk_vectors = [
                        _l2_normalize_vector(
                            list(emb.values) if emb.values is not None else None,
                            output_dimensionality,
                        )
                        for emb in raw_embeddings
                    ]
                except Exception as exc:
                    if (
                        settings.google_genai_use_vertexai
                        and len(batch) > 1
                        and _is_single_item_batch_error(exc)
                    ):
                        logger.info(
                            "Vertex AI model %s rejected multi-text batch (%s); "
                            "falling back to bounded single-text embedding requests",
                            settings.embedding_model,
                            exc,
                        )
                        single_item_mode = True
                        chunk_vectors, batch_tokens = await _embed_chunk_single_items(
                            client,
                            settings.embedding_model,
                            batch,
                            embed_config,
                            output_dimensionality,
                            max_retries=resolved_max_retries,
                            remaining_wait_budget=remaining_wait_budget,
                            wait_accumulator=wait_accumulator,
                        )
                    else:
                        raise

            if effective_pacer is not None:
                effective_pacer.record(len(batch))

            budget.consume_llm_call(
                input_tokens=batch_tokens,
                output_tokens=0,
                model=settings.embedding_model,
            )
            unique_vectors.extend(chunk_vectors)
    finally:
        try:
            await client.aio.aclose()
        finally:
            client.close()

    deduped_saved = len(sanitized) - len(unique_texts)
    logger.info(
        "Embedded %d unique text(s) (%d input, %d deduped) in %d chunk(s), "
        "wait_seconds=%.1fs, remaining_wait_budget=%.1fs",
        len(unique_texts),
        len(sanitized),
        deduped_saved,
        len(chunks),
        wait_accumulator[0],
        remaining_wait_budget[0],
    )
    return [unique_vectors[idx].copy() for idx in index_map]
