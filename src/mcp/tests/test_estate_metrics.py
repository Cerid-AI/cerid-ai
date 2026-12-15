# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""GET /metrics is OpenMetrics for the memory server.

A stubbed request records latency, model tokens and calls, and a cache
lookup. Neo4j and Chroma size and latency come from the shared health
probe (the mounts it already knows, and the time that probe already
spends), not from a second live call on the scrape. The body passes the
vendored exposition check. No series name or label is a money unit.
"""
from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers.telemetry_contract import check_exposition

_HOST_ID = "studio"
_MODEL = "fixture-model"
_NEO4J_BYTES = 128
_CHROMA_BYTES = 64
_MONEY = re.compile(
    r"usd|dollar|price|cost_dollars|cost|currency|gbp|eur|cent",
    re.IGNORECASE,
)
_SERIES = (
    "cerid_ai_internal_http_request_duration_seconds",
    "cerid_ai_internal_model_calls_total",
    "cerid_ai_internal_model_tokens_total",
    "cerid_ai_internal_cache_lookups_total",
    "cerid_ai_internal_neo4j_probe_seconds",
    "cerid_ai_internal_neo4j_store_bytes",
    "cerid_ai_internal_chroma_probe_seconds",
    "cerid_ai_internal_chroma_store_bytes",
)


def _driver() -> MagicMock:
    driver = MagicMock()
    session = MagicMock()
    session.run.return_value.consume.return_value = None
    driver.session.return_value.__enter__ = MagicMock(return_value=session)
    driver.session.return_value.__exit__ = MagicMock(return_value=False)
    return driver


def _stub_stores(monkeypatch) -> None:
    monkeypatch.setattr("app.routers.health.get_neo4j", lambda: _driver())

    def chroma():
        client = MagicMock()
        client.heartbeat.return_value = 1
        return client

    monkeypatch.setattr("app.routers.health.get_chroma", chroma)
    redis = MagicMock()
    redis.ping.return_value = True
    monkeypatch.setattr("app.routers.health.get_redis", lambda: redis)


def _mounts(tmp_path, monkeypatch) -> None:
    neo = tmp_path / "neo4j" / "databases"
    chroma = tmp_path / "chroma"
    neo.mkdir(parents=True)
    chroma.mkdir()
    (neo / "store.dat").write_bytes(b"n" * _NEO4J_BYTES)
    (chroma / "chroma.sqlite").write_bytes(b"c" * _CHROMA_BYTES)
    monkeypatch.setenv("NEO4J_DATA_DIR", str(tmp_path / "neo4j"))
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(chroma))


def _sample_value(text: str, name: str) -> float:
    for line in text.splitlines():
        if not line.startswith(name):
            continue
        rest = line[len(name):]
        if rest.startswith("_"):
            continue
        tail = rest.split("}", 1)[-1] if rest.startswith("{") else rest
        return float(tail.split()[0])
    raise AssertionError(f"{name} is absent\n{text}")


def _names_and_label_keys(text: str) -> list[str]:
    found: list[str] = []
    for line in text.splitlines():
        if line.startswith("# HELP ") or line.startswith("# TYPE "):
            parts = line.split(" ")
            if len(parts) >= 3:
                found.append(parts[2])
            continue
        if not line or line.startswith("#"):
            continue
        head = line.split("{", 1)[0].split(" ", 1)[0]
        found.append(head)
        if "{" in line and "}" in line:
            inner = line.split("{", 1)[1].split("}", 1)[0]
            found.extend(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=", inner))
    return found


@pytest.fixture
def exposition(tmp_path, monkeypatch):
    home = tmp_path / "home"
    host = home / ".config" / "estate" / "host"
    host.parent.mkdir(parents=True)
    host.write_text(_HOST_ID + "\n")
    monkeypatch.setenv("HOME", str(home))
    _mounts(tmp_path, monkeypatch)
    _stub_stores(monkeypatch)

    import app.routers.health as health
    from app.middleware.metrics import MetricsMiddleware
    from app.observability.dependency_health import evaluate_health
    from app.observability.estate_metrics import observe_model_usage, reset_state, router

    reset_state()
    app = FastAPI()

    @app.post("/query")
    def stubbed_query():
        observe_model_usage(_MODEL, 12, 5)
        evaluate_health(probes=health._store_probes())
        return {"cached": True}

    app.include_router(router)
    app.add_middleware(MetricsMiddleware)
    client = TestClient(app)
    stubbed = client.post("/query")
    assert stubbed.status_code == 200
    assert stubbed.headers.get("x-cache") == "HIT"
    scraped = client.get("/metrics")
    assert scraped.status_code == 200
    assert scraped.headers["content-type"].startswith("application/openmetrics-text")
    yield scraped.text
    reset_state()


@pytest.mark.unit
def test_metrics_exposition_after_stubbed_request(exposition):
    problems = check_exposition(exposition)
    assert problems == [], problems
    for name in _SERIES:
        assert name in exposition, name
    assert f'model="{_MODEL}"' in exposition
    assert 'kind="prompt"' in exposition
    assert 'kind="completion"' in exposition
    assert 'result="hit"' in exposition
    assert f'host_name="{_HOST_ID}"' in exposition
    assert 'owner="cerid-ai-internal"' in exposition
    assert 'service_name="memory"' in exposition
    assert _sample_value(exposition, "cerid_ai_internal_neo4j_store_bytes") == _NEO4J_BYTES
    assert _sample_value(exposition, "cerid_ai_internal_chroma_store_bytes") == _CHROMA_BYTES
    assert _sample_value(exposition, "cerid_ai_internal_model_calls_total") == 1
    assert _sample_value(exposition, "cerid_ai_internal_model_tokens_total") > 0
    assert _sample_value(exposition, "cerid_ai_internal_neo4j_probe_seconds") >= 0
    assert _sample_value(exposition, "cerid_ai_internal_chroma_probe_seconds") >= 0


@pytest.mark.unit
def test_metrics_have_no_money_units(exposition):
    bad = [item for item in _names_and_label_keys(exposition) if _MONEY.search(item)]
    assert bad == [], bad


@pytest.mark.unit
def test_metrics_needs_no_api_key():
    from app.middleware.auth import EXEMPT_PATHS
    from app.middleware.jwt_auth import EXEMPT_PATHS as JWT_EXEMPT

    assert "/metrics" in EXEMPT_PATHS
    assert "/metrics" in JWT_EXEMPT


@pytest.mark.unit
def test_llm_client_reports_usage_through_an_injected_observer():
    """core/ cannot import app/. The memory server injects the counter."""
    from core.utils import llm_client

    seen: list[tuple] = []
    previous = llm_client.set_model_usage_observer(
        lambda model, prompt, completion: seen.append((model, prompt, completion))
    )
    try:
        llm_client._note_model_usage("fixture-model", 3, 4)
    finally:
        llm_client.set_model_usage_observer(previous)
    assert seen == [("fixture-model", 3, 4)]
