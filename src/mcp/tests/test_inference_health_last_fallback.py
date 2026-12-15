# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The last fallback (target, reason, time) outlives the recovery that clears ``degraded``."""

from __future__ import annotations

from datetime import datetime

import httpx
import pytest

import core.utils.inference_health as ih
from core.utils.embeddings import OnnxEmbeddingFunction


def setup_function(_fn: object) -> None:
    ih.reset()


def test_last_fallback_persists_after_recovery() -> None:
    ih.record_fallback("embed", configured="quenchforge", served_by="onnx", detail="ReadTimeout")
    ih.record_success("embed", provider="quenchforge")
    block = ih.annotate_block("embed", {"provider": "quenchforge"})
    assert block["degraded"] is False
    assert block["serving"] == "quenchforge"
    assert block["fallback_count"] == 1
    assert block["last_fallback_target"] == "onnx"
    assert block["last_fallback_reason"] == "ReadTimeout"
    assert datetime.fromisoformat(block["last_fallback_at"]).utcoffset().total_seconds() == 0


def test_no_fallback_fields_when_none_happened() -> None:
    ih.record_success("embed", provider="quenchforge")
    block = ih.annotate_block("embed", {})
    assert "last_fallback_at" not in block


def test_embed_path_records_fallback_then_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "quenchforge")
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", "m")
    import utils.quenchforge_client as qc

    calls = {"n": 0}

    async def fake(texts, is_query=False):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("")  # str() is empty: the type must still be named
        return [[0.0]]

    monkeypatch.setattr(qc, "quenchforge_embed", fake)
    monkeypatch.setattr("core.utils.embeddings._same_vector_space", lambda *a: True)
    ef = OnnxEmbeddingFunction.__new__(OnnxEmbeddingFunction)
    # Current _refuse_fallback reads the in-process model id before it falls through.
    ef._model_id = "m"
    assert ef._maybe_embed_via_quenchforge(["a"]) is None
    assert ef._maybe_embed_via_quenchforge(["a"]) == [[0.0]]
    block = ih.annotate_block("embed", {})
    assert block["degraded"] is False
    assert block["last_fallback_target"] == "onnx"
    assert "ReadTimeout" in block["last_fallback_reason"]
    assert block["last_fallback_at"]
