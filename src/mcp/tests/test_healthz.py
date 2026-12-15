# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""GET /healthz is the one dependency verdict, shared with /health and /health/status.

Each store is failed on its own (the stub raises, or it does not return before
the probe timeout). Neo4j unreachable is down and HTTP 503. Chroma and Redis
unreachable are degraded and HTTP 200. Every body passes the kit's check_healthz.
/health and /health/status keep their response shapes and status codes; the
status string is this same verdict in the words they already use.
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers.telemetry_contract import check_healthz

_SECRET = "changeme-should-not-leak"  # FAKE  # pragma: allowlist secret


def _driver() -> MagicMock:
    driver = MagicMock()
    session = MagicMock()
    session.run.return_value.consume.return_value = None
    session.run.return_value.single.return_value = {"orphans": 0}
    driver.session.return_value.__enter__ = MagicMock(return_value=session)
    driver.session.return_value.__exit__ = MagicMock(return_value=False)
    return driver


def _hang(*_args, **_kwargs):
    time.sleep(2)


@pytest.fixture(autouse=True)
def _quiet_quality(monkeypatch):
    """Store failures must be the only signal. A leftover lane or mismatch
    from another test would change the verdict."""
    from core.utils import inference_health

    inference_health.reset()
    monkeypatch.setattr(
        "app.startup.invariants.get_vector_space_snapshot",
        lambda: {"status": "pending"},
    )
    monkeypatch.setattr(
        "app.startup.invariants.get_invariants_snapshot",
        lambda: {"status": "pending", "fact_orphans": 0},
    )
    monkeypatch.setattr(
        "app.observability.dependency_health.PROBE_TIMEOUT_S",
        0.05,
    )
    yield
    inference_health.reset()


@pytest.fixture
def health_app(monkeypatch):
    import app.routers.health as health

    health._health_payload_cache.value = {}
    health._health_payload_cache.updated_at = 0.0
    health._health_status_cache.value = {}
    health._health_status_cache.updated_at = 0.0
    health._health_status_cache._inflight = None
    health._openrouter_auth_cache = True
    health._openrouter_auth_cache_ts = time.monotonic()
    monkeypatch.setenv("OLLAMA_ENABLED", "false")

    app = FastAPI()
    app.include_router(health.router)
    return app


def _stub_stores(monkeypatch, *, neo4j="ok", chromadb="ok", redis="ok"):
    def neo4j_fn():
        if neo4j == "raise":
            raise ConnectionError(_SECRET)
        if neo4j == "hang":
            _hang()
        if neo4j == "none":
            return None
        return _driver()

    def chroma_fn():
        if chromadb == "raise":
            raise ConnectionError(_SECRET)
        if chromadb == "hang":
            _hang()
        client = MagicMock()
        client.heartbeat.return_value = 1
        return client

    def redis_fn():
        if redis == "raise":
            raise ConnectionError(_SECRET)
        if redis == "hang":
            _hang()
        client = MagicMock()
        client.ping.return_value = True
        return client

    monkeypatch.setattr("app.routers.health.get_neo4j", neo4j_fn)
    monkeypatch.setattr("app.routers.health.get_chroma", chroma_fn)
    monkeypatch.setattr("app.routers.health.get_redis", redis_fn)


def _check_names(body: dict) -> dict[str, dict]:
    return {item["name"]: item for item in body["checks"]}


def _assert_contract(response):
    body = response.json()
    problems = check_healthz(response.status_code, body)
    assert problems == [], problems
    assert _SECRET not in response.text
    return body


@pytest.mark.unit
def test_healthz_ok_when_every_dependency_answers(health_app, monkeypatch):
    _stub_stores(monkeypatch)
    response = TestClient(health_app).get("/healthz")

    body = _assert_contract(response)
    assert response.status_code == 200
    assert body["status"] == "ok"
    assert body["service"] == "memory"
    checks = _check_names(body)
    assert set(checks) >= {"neo4j", "chromadb", "redis"}
    assert [checks[name]["status"] for name in ("neo4j", "chromadb", "redis")] == [
        "ok",
        "ok",
        "ok",
    ]


@pytest.mark.unit
def test_healthz_neo4j_lightweight_is_ok(health_app, monkeypatch):
    """A None driver is lightweight mode, intentional, not an outage."""
    _stub_stores(monkeypatch, neo4j="none")
    response = TestClient(health_app).get("/healthz")

    body = _assert_contract(response)
    assert response.status_code == 200
    assert body["status"] == "ok"
    assert _check_names(body)["neo4j"]["status"] == "ok"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("dep", "how", "estate", "http_status"),
    [
        ("neo4j", "raise", "down", 503),
        ("neo4j", "hang", "down", 503),
        ("chromadb", "raise", "degraded", 200),
        ("chromadb", "hang", "degraded", 200),
        ("redis", "raise", "degraded", 200),
        ("redis", "hang", "degraded", 200),
    ],
)
def test_one_dependency_failure_sets_the_verdict(
    health_app, monkeypatch, dep, how, estate, http_status,
):
    kwargs = {"neo4j": "ok", "chromadb": "ok", "redis": "ok"}
    kwargs[dep] = how
    _stub_stores(monkeypatch, **kwargs)

    response = TestClient(health_app).get("/healthz")

    body = _assert_contract(response)
    assert response.status_code == http_status
    assert body["status"] == estate
    failed = _check_names(body)[dep]
    assert failed["status"] == estate
    assert failed["detail"] in ("unreachable", "timed out")
    for name in ("neo4j", "chromadb", "redis"):
        if name != dep:
            assert _check_names(body)[name]["status"] == "ok"


@pytest.mark.unit
def test_health_and_status_share_the_neo4j_verdict(health_app, monkeypatch):
    """Neo4j unreachable is down on /healthz. The older routes keep 503 and
    the word degraded, and they no longer disagree with each other."""
    from core.utils import nli

    _stub_stores(monkeypatch, neo4j="raise")
    prior = getattr(nli, "_MODEL_LOADED", False)
    nli._MODEL_LOADED = True
    client = TestClient(health_app)
    try:
        healthz = client.get("/healthz")
        health = client.get("/health")
        status = client.get("/health/status")
    finally:
        nli._MODEL_LOADED = prior

    healthz_body = _assert_contract(healthz)
    assert healthz.status_code == 503
    assert healthz_body["status"] == "down"

    assert health.status_code == 503
    assert health.json()["status"] == "degraded"
    assert "error" in health.json()["services"]["neo4j"]
    assert set(health.json()["services"]) == {"chromadb", "redis", "neo4j"}

    assert status.status_code == 200
    assert status.json()["status"] == "degraded"
    assert "degradation_tier" in status.json()
    assert "pipeline_providers" in status.json()


@pytest.mark.unit
def test_health_and_status_share_a_degraded_lane(health_app, monkeypatch):
    """Stores are up. A fallback lane used to degrade only /health."""
    from core.utils import inference_health, nli

    _stub_stores(monkeypatch)
    inference_health.record_fallback(
        "rerank", configured="quenchforge", served_by="onnx", detail="503",
    )
    prior = getattr(nli, "_MODEL_LOADED", False)
    nli._MODEL_LOADED = True
    client = TestClient(health_app)
    try:
        health = client.get("/health")
        status = client.get("/health/status")
        healthz = client.get("/healthz")
    finally:
        nli._MODEL_LOADED = prior
        inference_health.reset()

    assert health.status_code == 200
    assert health.json()["status"] == "degraded"
    assert health.json()["degraded_lanes"] == ["rerank"]
    assert status.status_code == 200
    assert status.json()["status"] == "degraded"

    body = _assert_contract(healthz)
    assert healthz.status_code == 200
    assert body["status"] == "degraded"
    assert _check_names(body)["inference.rerank"]["status"] == "degraded"
    assert _check_names(body)["inference.rerank"]["detail"] == "serving fallback"


@pytest.mark.unit
def test_already_degraded_payload_is_not_healed():
    """An unrelated degraded verdict stays. The embed-mismatch flag is not it."""
    from app.routers.health import apply_shared_verdict

    payload = {
        "status": "degraded",
        "services": {"chromadb": "connected", "redis": "connected", "neo4j": "connected"},
        "invariants": {"healthy_invariants": True, "fact_orphans": 0},
        "inference_routing": {"rerank": {"degraded": False}},
    }
    apply_shared_verdict(payload)
    assert payload["status"] == "degraded"


@pytest.mark.unit
def test_healthz_needs_no_api_key_off_loopback(monkeypatch):
    monkeypatch.setenv("CERID_BIND_ADDR", "0.0.0.0")
    monkeypatch.setenv("CERID_API_KEY", "changeme-not-a-key")  # FAKE
    monkeypatch.delenv("CERID_IN_CONTAINER", raising=False)
    monkeypatch.setattr("app.middleware.auth._CONTAINER_MARKERS", ())
    _stub_stores(monkeypatch)

    from app.middleware.auth import EXEMPT_PATHS, APIKeyMiddleware
    from app.middleware.jwt_auth import EXEMPT_PATHS as JWT_EXEMPT
    from app.routers.health import router

    assert "/healthz" in EXEMPT_PATHS
    assert "/healthz" in JWT_EXEMPT

    app = FastAPI()
    app.include_router(router)
    app.add_middleware(APIKeyMiddleware, api_key="changeme-not-a-key")  # FAKE  # pragma: allowlist secret
    response = TestClient(app).get("/healthz")
    assert response.status_code == 200
    assert check_healthz(response.status_code, response.json()) == []
