# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""A vector-space mismatch must leave degradation_tier and open one Sentry issue.

The probe already logs embedding_vector_space_mismatch at ERROR, but
LoggingIntegration.event_level is None, so that log never becomes an issue.
The tier is otherwise derived only from breakers and Redis, so it stayed
"full" and the existing degradation_tier alert never fired. Retrieval and
generation stay available: the ceiling is LITE, and a worse breaker or Redis
tier still wins.
"""
from __future__ import annotations

import sys
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.startup.invariants as inv
import utils.degradation as degradation
from utils.degradation import DegradationManager, DegradationTier

_MISMATCH = {
    "status": "mismatch",
    "collections_checked": 2,
    "max_fraction": 1.0,
    "mismatched": [
        {"collection": "domain_finance", "fraction": 1.0},
        {"collection": "domain_notes", "fraction": 0.5},
    ],
}


@pytest.fixture(autouse=True)
def _reset_vector_space_state(monkeypatch: pytest.MonkeyPatch):
    """The snapshot and the alert latch are process globals."""
    monkeypatch.setattr(inv, "_vector_space_snapshot", {"status": "pending"})
    monkeypatch.setattr(inv, "_vector_space_mismatch_alerted", False)


@pytest.fixture
def healthy_plane(monkeypatch: pytest.MonkeyPatch):
    """Breakers closed and Redis up, so the tier reflects the snapshot alone."""
    monkeypatch.setattr(degradation, "_redis_down", lambda: False)
    monkeypatch.setattr(degradation, "_any_open", lambda _names: False)
    monkeypatch.setattr(degradation, "_all_open", lambda _names: False)


@pytest.fixture
def quiet_health(monkeypatch: pytest.MonkeyPatch):
    """Keep degradation_status off live probes and the OpenRouter auth call."""
    import app.routers.health as health

    monkeypatch.setattr(health, "health_check", lambda: {"status": "healthy", "services": {}})
    monkeypatch.setattr(health, "_openrouter_auth_cache", True)
    monkeypatch.setattr(health, "_openrouter_auth_cache_ts", time.monotonic())
    return health


def _install_probe(monkeypatch: pytest.MonkeyPatch) -> dict:
    import app.deps as deps
    import core.utils.embeddings as embeddings

    state = {"result": {"status": "ok"}}

    def probe(_client, _embed):
        return dict(state["result"])

    class _Chroma:
        def list_collections(self) -> list:
            return []

    monkeypatch.setattr(inv, "probe_vector_space", probe)
    monkeypatch.setattr(deps, "get_chroma", lambda: _Chroma())
    monkeypatch.setattr(embeddings, "get_embedding_function", lambda: (lambda texts: []))
    return state


def _tick(state: dict, result: dict) -> dict:
    state["result"] = result
    return inv.run_startup_vector_space_check()


def test_mismatch_caps_the_tier_at_lite_and_names_the_feature(healthy_plane) -> None:
    inv._vector_space_snapshot = dict(_MISMATCH)

    mgr = DegradationManager()
    assert mgr.current_tier() is DegradationTier.LITE
    assert mgr.can_retrieve() is True
    assert mgr.can_verify() is True
    assert mgr.can_generate() is True

    report = mgr.status_report()
    assert report["tier"] == "lite"
    assert report["services"]["embedding_vector_space"] == "mismatch"
    assert report["degraded_features"] == ["embedding_vector_space"]
    assert report["services"]["chromadb"] == "up"
    assert report["services"]["redis"] == "up"


def test_health_status_reports_lite_while_the_snapshot_mismatches(
    healthy_plane, quiet_health,
) -> None:
    inv._vector_space_snapshot = {
        "status": "mismatch",
        "mismatched": [{"collection": "domain_finance"}],
    }
    health = quiet_health
    direct = health.degradation_status()
    assert direct["degradation_tier"] == "lite"
    assert direct["can_retrieve"] is True
    assert direct["can_verify"] is True
    assert direct["can_generate"] is True

    cache = health._health_status_cache
    prior = (cache.value, cache.updated_at, cache._inflight)
    cache.value = {}
    cache.updated_at = 0.0
    cache._inflight = None
    try:
        app = FastAPI()
        app.include_router(health.router)
        response = TestClient(app).get("/health/status")
    finally:
        cache.value, cache.updated_at, cache._inflight = prior

    assert response.status_code == 200
    assert response.json()["degradation_tier"] == "lite"
    assert response.json()["can_retrieve"] is True


def test_ok_snapshot_restores_full(healthy_plane) -> None:
    inv._vector_space_snapshot = dict(_MISMATCH)
    assert DegradationManager().current_tier() is DegradationTier.LITE

    inv._vector_space_snapshot = {"status": "ok"}
    mgr = DegradationManager()
    assert mgr.current_tier() is DegradationTier.FULL
    report = mgr.status_report()
    assert report["tier"] == "full"
    assert report["services"]["embedding_vector_space"] == "ok"
    assert report["degraded_features"] == []

    for status in ("pending", "unverified"):
        inv._vector_space_snapshot = {"status": status}
        assert DegradationManager().current_tier() is DegradationTier.FULL


@pytest.mark.parametrize(
    ("redis_down", "any_open", "all_open", "expected"),
    [
        (False, False, True, DegradationTier.CACHED),
        (True, True, False, DegradationTier.OFFLINE),
        (True, False, False, DegradationTier.DIRECT),
    ],
)
def test_worse_breaker_or_redis_tiers_win(
    monkeypatch: pytest.MonkeyPatch,
    redis_down: bool,
    any_open: bool,
    all_open: bool,
    expected: DegradationTier,
) -> None:
    inv._vector_space_snapshot = dict(_MISMATCH)
    monkeypatch.setattr(degradation, "_redis_down", lambda: redis_down)
    monkeypatch.setattr(degradation, "_any_open", lambda _names: any_open)
    monkeypatch.setattr(degradation, "_all_open", lambda _names: all_open)

    assert DegradationManager().current_tier() is expected


def test_a_broken_snapshot_read_stays_full_and_does_not_raise(healthy_plane, monkeypatch) -> None:
    def boom():
        raise RuntimeError("snapshot unavailable")

    monkeypatch.setattr(inv, "get_vector_space_snapshot", boom)

    mgr = DegradationManager()
    assert mgr.current_tier() is DegradationTier.FULL
    report = mgr.status_report()
    assert report["tier"] == "full"
    assert report["services"]["embedding_vector_space"] == "ok"
    assert "embedding_vector_space" not in report["degraded_features"]


def test_one_sentry_event_per_mismatch_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[dict] = []

    def capture(message, level=None, **kwargs):
        events.append({"message": message, "level": level, **kwargs})

    monkeypatch.setattr("sentry_sdk.capture_message", capture)
    state = _install_probe(monkeypatch)

    first = _tick(state, _MISMATCH)
    second = _tick(state, _MISMATCH)
    assert first["status"] == "mismatch"
    assert second["status"] == "mismatch"
    assert len(events) == 1
    event = events[0]
    assert event["message"] == "embedding_vector_space_mismatch"
    assert event["level"] == "error"
    assert event["tags"]["embedding_vector_space"] == "mismatch"
    assert event["tags"]["mismatched_collections"] == "domain_finance,domain_notes"
    context = event["contexts"]["embedding_vector_space"]
    assert [item["collection"] for item in context["mismatched"]] == [
        "domain_finance",
        "domain_notes",
    ]

    _tick(state, {"status": "ok"})
    assert len(events) == 1
    third = _tick(state, _MISMATCH)
    assert third["status"] == "mismatch"
    assert len(events) == 2


def test_unverified_does_not_rearm_the_sentry_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[int] = []
    monkeypatch.setattr(
        "sentry_sdk.capture_message", lambda *_args, **_kwargs: events.append(1),
    )
    state = _install_probe(monkeypatch)

    _tick(state, _MISMATCH)
    _tick(state, {"status": "unverified", "reason": "embedder down"})
    _tick(state, _MISMATCH)

    assert events == [1]


def test_a_failed_capture_is_retried_on_the_next_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def capture(_message, level=None, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transport down")

    monkeypatch.setattr("sentry_sdk.capture_message", capture)
    state = _install_probe(monkeypatch)

    assert _tick(state, _MISMATCH)["status"] == "mismatch"
    assert _tick(state, _MISMATCH)["status"] == "mismatch"
    assert _tick(state, _MISMATCH)["status"] == "mismatch"
    assert calls["n"] == 2


def test_a_missing_sentry_sdk_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sentry_sdk", None)
    state = _install_probe(monkeypatch)

    assert _tick(state, _MISMATCH)["status"] == "mismatch"
    assert _tick(state, _MISMATCH)["status"] == "mismatch"
    assert inv.get_vector_space_snapshot()["status"] == "mismatch"
