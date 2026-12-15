# src/mcp/tests/test_latency_slo.py
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Latency SLO assertions — CI fails on regression past the budget.

Marked with ``@pytest.mark.benchmark_slo`` so they're excluded from the
default pytest run (they need the running MCP stack to hit real DBs) and
gated to a dedicated CI job that boots the stack first.

Budgets tracked:
  - /agent/query cold (simple query, single domain, top_k=3): p95 < 3 s
  - /agent/query warm (identical query in cache):            max < 0.3 s
  - /chat/stream TTFT (cloud model):                         p95 < 2 s
  - /chat/stream TTFT (served local model, from
    GET /providers/routing; skipped when none is served):    p95 < 2 s

Tier system:
  - STRICT (Tier A): user-visible SLOs — test fails immediately if exceeded.
  - ADVISORY (Tier B): same test records stats via benchmark.extra_info but
    does NOT fail; used to surface trends in CI comment bots.

All tests in this file are STRICT (Tier A) at the R5-1 budgets. R2
(streaming RAG) will tighten them to production targets:
  - cold 2 s / warm 200 ms / TTFT 1 s.

Running locally:
    # With a running MCP stack (scripts/start-cerid.sh):
    make slo
    # or directly:
    cd src/mcp && pytest tests/test_latency_slo.py -m benchmark_slo --benchmark-only -v
"""
from __future__ import annotations

import os
import time
import uuid

import httpx
import pytest

# Only runs when the MCP stack is available.
pytestmark = pytest.mark.benchmark_slo

MCP_URL = os.getenv("CERID_MCP_URL", "http://localhost:8888")  # env-capture-allowed: benchmark target URL — set once per CI run
SLO_CLOUD_MODEL = os.getenv("CERID_SLO_CLOUD_MODEL", "openai/gpt-4o-mini")  # env-capture-allowed: benchmark cloud model — set once per CI run


def _auth_headers() -> dict[str, str]:
    """Auth header for the live stack, mirroring ``tests/beta/conftest.py``.

    The MCP enforces ``X-API-Key`` on ``/api/*`` and ``/sdk/*``. These
    benchmarks previously sent only ``X-Client-ID``, so every request 401'd
    against any stack with a key configured — the assertions never measured
    latency at all. An empty key leaves requests unauthenticated, matching the
    beta harness's backward-compatible behaviour.
    """
    key = os.getenv("CERID_API_KEY", "")
    return {"X-API-Key": key} if key else {}


def _cold_query_payload() -> dict:
    """Unique query per call — defeats the Redis query cache."""
    return {
        "query": f"slo-cold-{uuid.uuid4().hex[:12]}",
        "domains": ["general"],
        "top_k": 3,
    }


@pytest.mark.benchmark(group="agent_query_cold", min_rounds=5, disable_gc=True)
def test_agent_query_cold_under_3s(benchmark):
    """R5-1 STRICT: cold /agent/query under 3 s p95 on single populated domain."""
    with httpx.Client(headers=_auth_headers(), base_url=MCP_URL, timeout=10.0) as client:

        def _run():
            response = client.post(
                "/agent/query",
                json=_cold_query_payload(),
                headers={"X-Client-ID": "slo-harness"},
            )
            response.raise_for_status()
            return response

        benchmark.pedantic(_run, rounds=5, iterations=1, warmup_rounds=0)
    # benchmark.stats populated after run; use max as conservative p95 proxy
    assert benchmark.stats.stats.max < 3.0, (
        f"cold /agent/query exceeded 3s SLO: "
        f"max={benchmark.stats.stats.max:.2f}s, "
        f"mean={benchmark.stats.stats.mean:.2f}s"
    )


@pytest.mark.benchmark(group="agent_query_warm", min_rounds=10, disable_gc=True)
def test_agent_query_warm_under_300ms(benchmark):
    """R5-1 STRICT: warm cache /agent/query under 300 ms max."""
    with httpx.Client(headers=_auth_headers(), base_url=MCP_URL, timeout=5.0) as client:
        # Warm the cache once with a stable query
        warm_payload = {"query": "slo-warm-stable", "domains": ["general"], "top_k": 3}
        client.post("/agent/query", json=warm_payload, headers={"X-Client-ID": "slo-harness"})

        def _run():
            response = client.post(
                "/agent/query",
                json=warm_payload,
                headers={"X-Client-ID": "slo-harness"},
            )
            response.raise_for_status()
            return response

        benchmark.pedantic(_run, rounds=10, iterations=1, warmup_rounds=1)
    assert benchmark.stats.stats.max < 0.3, (
        f"warm /agent/query exceeded 300 ms SLO: "
        f"max={benchmark.stats.stats.max*1000:.0f}ms"
    )


_TTFT_BUDGET_S = 2.0


def _chat_stream_ttft(model: str) -> float:
    """Seconds from request send to the first generated token of ``model``.

    The clock starts as the request is sent and stops on the first line
    that carries model text. The ``cerid_meta`` frame that precedes that
    line is not a token. An error frame fails at once and names that
    error; a stream that ends with no model text fails and lists the
    frames it carried. A non-2xx status fails and names the status and body.
    """
    from tests.helpers.chat_ttft import first_generated_token_line

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "say hi"}],
        "stream": True,
        "max_tokens": 10,
    }
    with httpx.Client(headers=_auth_headers(), base_url=MCP_URL, timeout=10.0) as client:
        start = time.perf_counter()
        with client.stream(
            "POST",
            "/chat/stream",
            json=payload,
            headers={"X-Client-ID": "slo-harness", "Content-Type": "application/json"},
        ) as response:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                body = response.read().decode("utf-8", errors="replace")
                raise AssertionError(f"HTTP {response.status_code} from /chat/stream: {body}") from exc
            first_generated_token_line(response.iter_lines())
            return time.perf_counter() - start


@pytest.mark.benchmark(group="chat_stream_ttft", min_rounds=3, disable_gc=True)
def test_chat_stream_ttft_under_2s(benchmark):
    """R5-1 STRICT: /chat/stream Time-To-First-Token under 2 s p95 (cloud model).

    The model is ``CERID_SLO_CLOUD_MODEL`` (default ``openai/gpt-4o-mini``).
    """
    benchmark.pedantic(lambda: _chat_stream_ttft(SLO_CLOUD_MODEL), rounds=3, iterations=1, warmup_rounds=0)
    assert benchmark.stats.stats.max < _TTFT_BUDGET_S, (
        f"chat/stream TTFT exceeded {_TTFT_BUDGET_S:g}s SLO: max={benchmark.stats.stats.max:.2f}s"
    )


@pytest.mark.benchmark(group="chat_stream_ttft_local", min_rounds=3, disable_gc=True)
def test_chat_stream_ttft_local_under_2s(benchmark):
    """R5-1 STRICT: /chat/stream TTFT under 2 s p95 on the served local model.

    The model comes from GET /providers/routing, the snapshot of what the
    local server serves right now; a stack that serves no local chat model
    skips with that reason rather than measuring a 404 or a cloud fallback.
    Same floor as the cloud case.
    """
    from tests.helpers.chat_ttft import served_local_chat_model

    with httpx.Client(headers=_auth_headers(), base_url=MCP_URL, timeout=10.0) as client:
        response = client.get("/providers/routing", headers={"X-Client-ID": "slo-harness"})
        response.raise_for_status()
        routing = response.json()
    model = served_local_chat_model(routing)
    if model is None:
        pytest.skip(
            "no local chat model served: "
            f"ollama_available={routing.get('ollama_available')!r} ollama_models={routing.get('ollama_models')!r}"
        )

    benchmark.pedantic(lambda: _chat_stream_ttft(model), rounds=3, iterations=1, warmup_rounds=0)
    assert benchmark.stats.stats.max < _TTFT_BUDGET_S, (
        f"chat/stream TTFT ({model}) exceeded {_TTFT_BUDGET_S:g}s SLO: max={benchmark.stats.stats.max:.2f}s"
    )


# ---------------------------------------------------------------------------
# Cross-project SLOs (Workstream A — 2026-04-28-cross-project-slo-hardening)
# ---------------------------------------------------------------------------
# These budgets gate the trading-agent SDK paths surfaced in the 2026-04-28
# soak. Both have been promoted to STRICT (Tier A) hard gates:
# ``test_memory_extract_under_10s`` since Phase 1.2's per-stage
# asyncio.wait_for(8s) budgets landed (v0.95.6); the longshot budget
# followed after the Neo4j composite index migration shipped — the
# previous strict-xfail marker started failing as XPASS, which is the
# signal to remove it and promote to a hard gate.
#
# The longshot endpoint is trading-agent-only and is not mounted in the
# public/CI stack. The budget IS a hard gate when the endpoint is
# reachable; gate execution on ``CERID_TRADING_ENABLED`` so CI doesn't
# 404 against a route that the public surface intentionally omits.

_LONGSHOT_BUDGET_S = 0.5  # p50 < 500ms target per workstream §A1
_MEMORY_EXTRACT_BUDGET_S = 10.0  # p99 < 10s target per workstream §A2

_TRADING_AVAILABLE = os.getenv("CERID_TRADING_ENABLED", "").lower() in {"1", "true", "yes"}


@pytest.mark.skipif(
    not _TRADING_AVAILABLE,
    reason=(
        "CERID_TRADING_ENABLED not set — /sdk/v1/trading/longshot-surface is "
        "trading-agent-only and unavailable in the public/CI stack"
    ),
)
@pytest.mark.benchmark(group="longshot_surface", min_rounds=5, disable_gc=True)
def test_longshot_surface_under_500ms(benchmark):
    """Workstream A §A1 STRICT: /sdk/v1/trading/longshot-surface p50 < 500ms.

    Trading-agent observed 25.6s mean cycle time. Target p50 < 500ms;
    the test asserts max < 500ms which is conservative since p95 ~ p50
    for a small fixed result-set.
    """
    payload = {"asset": "*", "date_range": "30d"}
    with httpx.Client(headers=_auth_headers(), base_url=MCP_URL, timeout=30.0) as client:

        def _run():
            response = client.post(
                "/sdk/v1/trading/longshot-surface",
                json=payload,
                headers={"X-Client-ID": "slo-harness"},
            )
            response.raise_for_status()
            return response

        benchmark.pedantic(_run, rounds=5, iterations=1, warmup_rounds=1)
    assert benchmark.stats.stats.max < _LONGSHOT_BUDGET_S, (
        f"longshot-surface exceeded {_LONGSHOT_BUDGET_S*1000:.0f}ms SLO: "
        f"max={benchmark.stats.stats.max*1000:.0f}ms, "
        f"mean={benchmark.stats.stats.mean*1000:.0f}ms"
    )


@pytest.mark.benchmark(group="memory_extract", min_rounds=3, disable_gc=True)
def test_memory_extract_under_10s(benchmark):
    """Workstream A §A2 STRICT: /sdk/v1/memory/extract p99 < 10s.

    Trading-agent soak observed 5.7% ReadTimeout rate at the httpx 20s
    default. Tightened to p99 < 10s after Phase 1.2 landed per-stage
    ``asyncio.wait_for(8s)`` budgets on the three LLM call sites
    (extract / consolidation / conflict-resolution). The bound catches
    the long-tail hangs that the 20s default was absorbing and surfaces
    them via ``log_swallowed_error``.
    """
    payload = {
        "response_text": (
            "The trading agent reduced position sizing by 20 percent "
            "after the 2025-Q4 drawdown. Risk caps now scale with rolling "
            "Sharpe. Polymarket fan-out latency is the next bottleneck."
        ),
        "conversation_id": f"slo-{uuid.uuid4().hex[:12]}",
        "model": "openai/gpt-4o-mini",
    }
    with httpx.Client(headers=_auth_headers(), base_url=MCP_URL, timeout=30.0) as client:

        def _run():
            response = client.post(
                "/sdk/v1/memory/extract",
                json=payload,
                headers={"X-Client-ID": "slo-harness"},
            )
            response.raise_for_status()
            return response

        benchmark.pedantic(_run, rounds=3, iterations=1, warmup_rounds=0)
    assert benchmark.stats.stats.max < _MEMORY_EXTRACT_BUDGET_S, (
        f"memory/extract exceeded {_MEMORY_EXTRACT_BUDGET_S}s SLO: "
        f"max={benchmark.stats.stats.max:.2f}s"
    )
