# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Boot warm-up must not record an ONNX fallback for a primary that is not ready yet.

A fresh container embeds while the host model server is still loading
nomic-embed-text-v1.5. That server accepts /v1/embeddings and holds the
socket open; the shared client gives up at 30s, and a refused connection
or a 503 with no Retry-After fails at once. Those attempts are not a
served fallback. The warm-up waits, and only the embed after the wait
counts. A request that is not the warm-up still counts its first failure,
and /health keeps the target and the reason after the lane recovers.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import core.utils.inference_health as ih
from core.utils.embeddings import OnnxEmbeddingFunction, warm_primary_embedder


def setup_function(_fn: object) -> None:
    ih.reset()


def _install(monkeypatch: pytest.MonkeyPatch, fake) -> OnnxEmbeddingFunction:
    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "quenchforge")
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", "nomic-embed-text-v1.5")
    monkeypatch.setattr("utils.quenchforge_client.quenchforge_embed", fake)
    monkeypatch.setattr("core.utils.embeddings._same_vector_space", lambda *_a: True)
    monkeypatch.setattr("core.utils.embeddings.time.sleep", lambda _s: None)
    ef = OnnxEmbeddingFunction.__new__(OnnxEmbeddingFunction)
    # Current _refuse_fallback reads the in-process model id before it falls through.
    ef._model_id = "m"
    return ef


def _counting_embed(ef: OnnxEmbeddingFunction, calls: list[str]):
    def embed(texts: list[str]):
        calls.append("embed")
        return ef._maybe_embed_via_quenchforge(texts)

    return embed


def _unavailable() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://localhost:11434/v1/embeddings")
    response = httpx.Response(503, request=request)
    return httpx.HTTPStatusError("503", request=request, response=response)


@pytest.mark.parametrize(
    "first_error",
    [httpx.ReadTimeout(""), httpx.ConnectError("refused"), "503"],
)
def test_boot_warmup_does_not_count_a_primary_that_becomes_ready(
    monkeypatch: pytest.MonkeyPatch, first_error: object,
) -> None:
    """Fresh start: the first probe finds the primary slow or not listening.

    Once it answers, the warm-up's own embed is served by the primary and
    fallback_count stays 0. A read timeout is not retried (the long wait
    already happened). A refused connection and a 503 are.
    """
    probes: list[httpx.Timeout | None] = []

    async def fake(texts, is_query=False, **kwargs):
        probes.append(kwargs.get("timeout"))
        if len(probes) == 1:
            if first_error == "503":
                raise _unavailable()
            raise first_error  # type: ignore[misc]
        return [[0.0]]

    ef = _install(monkeypatch, fake)
    counted: list[str] = []
    warm_primary_embedder(_counting_embed(ef, counted))

    snap = ih.snapshot()["embed"]
    assert snap["fallback_count"] == 0
    assert snap["degraded"] is False
    assert snap["serving"] == "quenchforge"
    assert snap["last_fallback_target"] == ""
    assert counted == ["embed"]
    assert probes[0] is not None and probes[0].read == 90.0
    assert probes[0].connect == 5.0
    # The embed after the wait is an ordinary call: no extended timeout.
    assert probes[-1] is None
    if isinstance(first_error, httpx.ReadTimeout):
        assert len(probes) == 2
    else:
        assert len(probes) == 3


def test_boot_warmup_records_one_fallback_when_the_primary_never_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long read that still times out is one fallback, not one per probe."""
    calls = {"n": 0}

    async def fake(texts, is_query=False, **kwargs):
        calls["n"] += 1
        raise httpx.ReadTimeout("")

    ef = _install(monkeypatch, fake)
    warm_primary_embedder(_counting_embed(ef, []))

    snap = ih.snapshot()["embed"]
    assert snap["fallback_count"] == 1
    assert snap["last_fallback_target"] == "onnx"
    assert "ReadTimeout" in snap["last_fallback_reason"]
    assert calls["n"] == 2


def test_boot_warmup_retries_a_refused_connection_then_records_one_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    async def fake(texts, is_query=False, **kwargs):
        calls["n"] += 1
        raise httpx.ConnectError("refused")

    ef = _install(monkeypatch, fake)
    warm_primary_embedder(_counting_embed(ef, []))

    assert ih.snapshot()["embed"]["fallback_count"] == 1
    # Four probes, then the one embed that is allowed to count.
    assert calls["n"] == 5


def test_a_real_embed_error_is_not_retried_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    async def fake(texts, is_query=False, **kwargs):
        calls["n"] += 1
        raise ValueError("dimension mismatch")

    ef = _install(monkeypatch, fake)
    warm_primary_embedder(_counting_embed(ef, []))

    snap = ih.snapshot()["embed"]
    assert snap["fallback_count"] == 1
    assert snap["last_fallback_target"] == "onnx"
    assert calls["n"] == 2


def test_warmup_without_quenchforge_is_a_single_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBEDDINGS_PROVIDER", raising=False)
    seen: list[list[str]] = []
    warm_primary_embedder(seen.append)
    assert seen == [["warmup"]]
    assert ih.snapshot() == {}


def test_health_router_exposes_last_fallback_target_and_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user-path fallback is counted, and GET /health still names it after recovery."""
    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "quenchforge")
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", "nomic-embed-text-v1.5")
    monkeypatch.setenv("RETRIEVAL_SPARSE_ENABLED", "0")
    monkeypatch.setattr("core.utils.embeddings._same_vector_space", lambda *_a: True)
    calls = {"n": 0}

    async def fake(texts, is_query=False, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("")
        return [[0.0]]

    monkeypatch.setattr("utils.quenchforge_client.quenchforge_embed", fake)
    ef = OnnxEmbeddingFunction.__new__(OnnxEmbeddingFunction)
    ef._model_id = "m"
    assert ef._maybe_embed_via_quenchforge(["a"]) is None
    assert ef._maybe_embed_via_quenchforge(["a"]) == [[0.0]]
    assert ih.snapshot()["embed"]["fallback_count"] == 1

    import app.routers.health as health

    health._health_payload_cache.value = {}
    health._health_payload_cache.updated_at = 0.0

    def build() -> dict:
        from core.utils.inference_routing import get_routing_snapshot

        return {
            "status": "healthy",
            "services": {
                "chromadb": "connected",
                "redis": "connected",
                "neo4j": "connected",
            },
            "invariants": {"healthy_invariants": True},
            "inference_routing": get_routing_snapshot(),
        }

    monkeypatch.setattr(health._health_payload_cache, "_build", build)
    app = FastAPI()
    app.include_router(health.router)
    try:
        response = TestClient(app).get("/health")
    finally:
        health._health_payload_cache.value = {}
        health._health_payload_cache.updated_at = 0.0

    assert response.status_code == 200
    embed = response.json()["inference_routing"]["embed"]
    assert embed["degraded"] is False
    assert embed["fallback_count"] == 1
    assert embed["last_fallback_target"] == "onnx"
    assert "ReadTimeout" in embed["last_fallback_reason"]
    assert embed["last_fallback_at"]


async def test_readiness_probe_skips_the_embed_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", "nomic-embed-text-v1.5")
    from core.utils.circuit_breaker import get_breaker
    from utils import quenchforge_client as qc

    async def post(url, json, timeout=None):  # noqa: A002
        raise httpx.ConnectError("refused")

    client = MagicMock()
    client.post = post
    monkeypatch.setattr(qc, "_get_client", AsyncMock(return_value=client))
    breaker = get_breaker("quenchforge-embed")
    assert breaker._failure_count == 0

    with pytest.raises(httpx.ConnectError):
        await qc.quenchforge_embed(["warmup"], through_breaker=False)
    assert breaker._failure_count == 0

    with pytest.raises(httpx.ConnectError):
        await qc.quenchforge_embed(["warmup"])
    assert breaker._failure_count == 1


async def test_per_call_timeout_reaches_the_post(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUENCHFORGE_EMBED_MODEL", "nomic-embed-text-v1.5")
    import config.settings as settings_mod
    from utils import quenchforge_client as qc

    dim = settings_mod.EMBEDDING_DIMENSIONS if settings_mod.EMBEDDING_DIMENSIONS > 0 else 768
    seen: dict[str, httpx.Timeout] = {}

    async def post(url, json, timeout=None):  # noqa: A002
        seen["timeout"] = timeout
        request = httpx.Request("POST", url)
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.0] * dim}]},
            request=request,
        )

    client = MagicMock()
    client.post = post
    monkeypatch.setattr(qc, "_get_client", AsyncMock(return_value=client))
    timeout = httpx.Timeout(90.0, connect=5.0)
    await qc.quenchforge_embed(["warmup"], through_breaker=False, timeout=timeout)
    assert seen["timeout"].read == 90.0
    assert seen["timeout"].connect == 5.0


def _lifespan_source_order() -> tuple[list[tuple[int, str]], list[int]]:
    """Name references in ``app.main.lifespan``, in source order, and bare warm-ups.

    Read from the source rather than by entering the lifespan: booting it
    in the unit suite also hydrates the operator's saved settings from the
    sync folder, loads plugins, starts the processor worker, fetches the
    model catalogue over the network, and leaves those process-wide for
    every later test.
    """
    import ast
    from pathlib import Path

    main_py = Path(__file__).resolve().parents[1] / "app" / "main.py"
    tree = ast.parse(main_py.read_text(encoding="utf-8"))
    lifespan = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan"
    )
    wanted = {"warm_primary_embedder", "run_startup_vector_space_check"}
    refs = sorted(
        (n.lineno, n.id) for n in ast.walk(lifespan)
        if isinstance(n, ast.Name) and n.id in wanted
    )
    bare = sorted(
        n.lineno for n in ast.walk(lifespan)
        if isinstance(n, ast.Call)
        and any(
            isinstance(a, ast.List)
            and any(isinstance(e, ast.Constant) and e.value == "warmup" for e in a.elts)
            for a in n.args
        )
    )
    return refs, bare


def test_lifespan_warms_the_primary_before_the_vector_space_probe() -> None:
    """Boot wiring: the lifespan warm-up goes through warm_primary_embedder,
    and it runs before the startup vector-space probe.

    Reverting the lifespan to a bare ``ef(["warmup"])`` makes the warm-up the
    first, non-retried embed against a cold primary, which counts an ONNX
    fallback; the warm-up's own behaviour is covered by the tests above.
    """
    refs, bare = _lifespan_source_order()
    names = [name for _, name in refs]

    assert bare == [], f"lifespan still embeds a bare warm-up at line(s) {bare}"
    assert "warm_primary_embedder" in names
    assert "run_startup_vector_space_check" in names
    first_warm = names.index("warm_primary_embedder")
    first_probe = names.index("run_startup_vector_space_check")
    assert first_warm < first_probe
