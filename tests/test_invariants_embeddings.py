"""Thin deterministic invariants for embedding pacing, retry parsing, and dedup (zero mocks)."""

from __future__ import annotations

import pytest
from google.genai import errors as genai_errors

from agentic_emailer.config import Settings
from agentic_emailer.memory import EmbeddingRatePacer, parse_retry_delay_seconds
from agentic_emailer.memory.embeddings import _chunk_texts_for_embedding, _deduplicate_texts


def test_parse_retry_delay_seconds_handles_retry_info_and_messages() -> None:
    # Google RPC RetryInfo nested dict
    nested = {
        "error": {
            "code": 429,
            "message": "Quota exceeded.",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.RetryInfo",
                    "retryDelay": "41s",
                }
            ],
        }
    }
    assert parse_retry_delay_seconds(nested) == pytest.approx(42.0)

    # Duration object {seconds, nanos}
    duration_obj = {"retryDelay": {"seconds": 12, "nanos": 500_000_000}}
    assert parse_retry_delay_seconds(duration_obj) == pytest.approx(13.5)

    # APIError instance carrying details payload
    api_err = genai_errors.APIError(
        429,
        {
            "error": {
                "code": 429,
                "message": "Rate limit exceeded. Please retry in 12.3s.",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": "24.5s",
                    }
                ],
            }
        },
    )
    assert parse_retry_delay_seconds(api_err) == pytest.approx(25.5)

    # Message string variants
    assert parse_retry_delay_seconds("Please retry in 12.3s.") == pytest.approx(13.3)
    assert parse_retry_delay_seconds("Please retry in 500ms") == pytest.approx(1.5)
    assert parse_retry_delay_seconds("{'retryDelay': '18s'}") == pytest.approx(19.0)
    assert parse_retry_delay_seconds("Retry after 7 seconds") == pytest.approx(8.0)

    # Clamping and defaults
    assert parse_retry_delay_seconds("Please retry in 120s") == pytest.approx(65.0)
    assert parse_retry_delay_seconds("Please retry in 120s", max_seconds=30.0) == pytest.approx(
        30.0
    )
    assert parse_retry_delay_seconds("Please retry in 0s") == pytest.approx(1.0)
    assert parse_retry_delay_seconds("unrelated failure") == pytest.approx(5.0)
    assert parse_retry_delay_seconds(None, default_seconds=8.0) == pytest.approx(8.0)
    assert parse_retry_delay_seconds(None, default_seconds=0.2) == pytest.approx(1.0)


def test_embedding_rate_pacer_sliding_window_sequence() -> None:
    now = [0.0]
    pacer = EmbeddingRatePacer(90, window_seconds=60.0, clock=lambda: now[0])

    # Sequence [45, 45, 45, 13] at 90 items / 60s window
    assert pacer.wait_seconds_for(45) == pytest.approx(0.0)
    pacer.record(45)

    now[0] = 10.0
    assert pacer.wait_seconds_for(45) == pytest.approx(0.0)
    pacer.record(45)

    # Window holds 90 items (45 at t=0, 45 at t=10). Next 45 waits until t=60 (50s wait).
    assert pacer.wait_seconds_for(45) == pytest.approx(50.0)

    # Advance past first batch expiry at t=60.0
    now[0] = 60.0
    assert pacer.wait_seconds_for(45) == pytest.approx(0.0)
    pacer.record(45)

    # Window holds 90 items (45 at t=10, 45 at t=60). Final 13 waits until t=70 (10s wait).
    assert pacer.wait_seconds_for(13) == pytest.approx(10.0)

    # Advance to t=70.0 -> t=10 batch expires, window holds 45 -> 13 fits immediately
    now[0] = 70.0
    assert pacer.wait_seconds_for(13) == pytest.approx(0.0)
    pacer.record(13)


def test_embedding_rate_pacer_disabled_and_oversized_batch_edges() -> None:
    now = [0.0]

    # Disabled when rpm == 0
    disabled = EmbeddingRatePacer(0, window_seconds=60.0, clock=lambda: now[0])
    assert not disabled.enabled
    disabled.record(500)
    assert disabled.wait_seconds_for(500) == 0.0

    # Batch larger than max_items_per_minute never deadlocks / infinite-loops
    small = EmbeddingRatePacer(20, window_seconds=60.0, clock=lambda: now[0])
    assert small.wait_seconds_for(45) == pytest.approx(0.0)
    small.record(45)

    now[0] = 15.0
    # Wait once until window drains at t=60 (45s remaining)
    assert small.wait_seconds_for(45) == pytest.approx(45.0)
    now[0] = 60.0
    assert small.wait_seconds_for(45) == pytest.approx(0.0)


def test_chunk_texts_for_embedding_respects_batch_size_45() -> None:
    texts = [f"item-{i}" for i in range(148)]
    chunks = _chunk_texts_for_embedding(texts, max_batch_size=45)
    assert [len(c) for c in chunks] == [45, 45, 45, 13]
    assert [t for c in chunks for t in c] == texts


def test_deduplicate_texts_preserves_order_and_scatter_indices() -> None:
    raw = ["alpha", "beta", "alpha", "gamma", "beta", "alpha", "delta"]
    unique_texts, index_map = _deduplicate_texts(raw)
    assert unique_texts == ["alpha", "beta", "gamma", "delta"]
    assert index_map == [0, 1, 0, 2, 1, 0, 3]
    reconstructed = [unique_texts[i] for i in index_map]
    assert reconstructed == raw


def test_settings_embedding_defaults() -> None:
    settings = Settings()
    assert settings.embedding_batch_size == 45
    assert settings.embedding_max_items_per_minute == 90
    assert settings.embedding_max_wait_budget_seconds == pytest.approx(150.0)
    assert settings.embedding_max_retries == 4
