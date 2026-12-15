# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""One dependency verdict for /healthz, /health and /health/status.

The estate body is what GET /healthz returns. /health and /health/status keep
their bodies and HTTP codes; their status string is this verdict in the words
they already use (ok → healthy, degraded or down → degraded).

Stores the memory server probes on every health build:

| dependency | unreachable (raises or times out) |
|---|---|
| neo4j | down, HTTP 503. A None driver is lightweight mode and reads ok. |
| chromadb | degraded, HTTP 200 |
| redis | degraded, HTTP 200 |

A degraded inference lane, a vector-space mismatch, or fact orphans also read
degraded at 200. Those are the signals that used to make /health say degraded
while /health/status still said healthy. Detail phrases are fixed. Exception
text never enters the body.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from app.observability.estate_log import SERVICE
from core.utils.swallowed import log_swallowed_error
from core.utils.version import get_version

# Same bound the vendored kit uses for a check.
PROBE_TIMEOUT_S = 2.0

# failure status when the probe raises or does not return in time.
_FAILURE = {
    "neo4j": "down",
    "chromadb": "degraded",
    "redis": "degraded",
}
_ORDER = ("neo4j", "chromadb", "redis")
_RANK = {"ok": 0, "degraded": 1, "down": 2}

_UNREACHABLE = "unreachable"
_TIMED_OUT = "timed out"
_UNMEASURED = "unmeasured"
_FALLBACK = "serving fallback"
_SPACE = "vector space mismatch"
_ORPHANS = "fact orphans"


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _check(name: str, status: str, at: str, detail: str | None = None) -> dict[str, str]:
    item = {"name": name, "status": status, "at": at}
    if detail:
        item["detail"] = detail
    return item


def _classify(name: str, value: str, at: str) -> dict[str, str]:
    failure = _FAILURE.get(name, "degraded")
    if value == "connected" or value.startswith("disabled"):
        return _check(name, "ok", at)
    return _check(name, failure, at, _UNREACHABLE)


def _run_probe(fn: Callable[[], str], timeout_s: float) -> tuple[str, str | None]:
    """Return the probe's state string, or a timeout marker.

    The second item is the fixed detail when the probe did not finish.
    Exception text from the probe stays inside the state string the caller
    already uses for /health.services; it is not returned here as detail.
    """
    box: dict[str, str] = {}

    def target() -> None:
        try:
            value = fn()
        except Exception as exc:
            log_swallowed_error("app.observability.dependency_health.run_probe", exc)
            box["value"] = "error: failed"
            return
        box["value"] = value if isinstance(value, str) else "error: failed"

    thread = threading.Thread(target=target, name="healthz-probe", daemon=True)
    thread.start()
    thread.join(timeout_s)
    if thread.is_alive():
        return "error: timed out", _TIMED_OUT
    return box.get("value", "error: failed"), None


def _load_routing() -> tuple[Mapping[str, Any] | None, bool]:
    try:
        from core.utils.inference_routing import get_routing_snapshot

        snap = get_routing_snapshot()
    except Exception as exc:
        log_swallowed_error("app.observability.dependency_health.load_routing", exc)
        return None, False
    if not isinstance(snap, dict):
        return None, False
    return snap, True


def _load_invariants() -> tuple[Mapping[str, Any] | None, bool]:
    try:
        from app.startup.invariants import get_invariants_snapshot, get_vector_space_snapshot

        snap = dict(get_invariants_snapshot() or {})
        snap["embedding_vector_space"] = get_vector_space_snapshot()
    except Exception as exc:
        log_swallowed_error("app.observability.dependency_health.load_invariants", exc)
        return None, False
    return snap, True


def _quality(
    routing: Mapping[str, Any] | None,
    invariants: Mapping[str, Any] | None,
    at: str,
    *,
    routing_ok: bool,
    invariants_ok: bool,
) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if not routing_ok:
        items.append(_check("inference", "degraded", at, _UNMEASURED))
    elif isinstance(routing, Mapping):
        for name in sorted(routing):
            lane = routing[name]
            if isinstance(lane, Mapping) and lane.get("degraded") is True:
                items.append(_check(f"inference.{name}", "degraded", at, _FALLBACK))
    if not invariants_ok:
        items.append(_check("invariants", "degraded", at, _UNMEASURED))
    elif isinstance(invariants, Mapping):
        space = invariants.get("embedding_vector_space") or {}
        if isinstance(space, Mapping) and space.get("status") == "mismatch":
            items.append(_check("embedding_vector_space", "degraded", at, _SPACE))
        from app.startup.invariants import fact_orphan_count

        if fact_orphan_count(invariants.get("fact_orphans")) > 0:
            items.append(_check("fact_orphans", "degraded", at, _ORPHANS))
    return items


def _note_store_probe(name: str, seconds: float) -> None:
    """Record the probe that just returned. A metrics failure cannot change the verdict."""
    try:
        from app.observability.estate_metrics import observe_store_latency

        observe_store_latency(name, seconds)
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error

        log_swallowed_error("app.observability.dependency_health.store_probe", exc)


def _note_mounted_store_sizes() -> None:
    """Read the mounts after the probes have returned, so a walk cannot time one out."""
    try:
        from app.observability.estate_metrics import note_mounted_store_sizes

        note_mounted_store_sizes()
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error

        log_swallowed_error("app.observability.dependency_health.store_size", exc)


def evaluate_health(
    *,
    services: Mapping[str, str] | None = None,
    probes: Sequence[tuple[str, Callable[[], str]]] | None = None,
    inference_routing: Mapping[str, Any] | None = None,
    invariants: Mapping[str, Any] | None = None,
    timeout_s: float | None = None,
    load_missing_signals: bool = False,
    now: datetime | None = None,
) -> tuple[int, dict]:
    """Estate health document. 200 for ok and degraded, 503 for down.

    Pass ``probes`` to measure the stores, with one timeout each. Pass
    ``services`` to classify strings a probe already recorded (``connected``,
    ``disabled …``, ``error: …``). Quality signals come from the arguments, or
    are read when ``load_missing_signals`` is set and an argument was omitted.
    """
    at = _iso(now or datetime.now(timezone.utc))
    bound = PROBE_TIMEOUT_S if timeout_s is None else timeout_s
    measured: dict[str, tuple[str, str | None]] = {}
    if probes is not None:
        for name, fn in probes:
            started = time.perf_counter()
            measured[name] = _run_probe(fn, bound)
            _note_store_probe(name, time.perf_counter() - started)
        _note_mounted_store_sizes()
    elif services is not None:
        for name, value in services.items():
            text = value if isinstance(value, str) else "error: failed"
            measured[name] = (text, None)

    checks: list[dict[str, str]] = []
    for name in _ORDER:
        if name not in measured:
            continue
        value, forced = measured[name]
        if forced:
            checks.append(_check(name, _FAILURE[name], at, forced))
        else:
            checks.append(_classify(name, value, at))

    routing_ok = True
    invariants_ok = True
    if load_missing_signals and inference_routing is None:
        inference_routing, routing_ok = _load_routing()
    if load_missing_signals and invariants is None:
        invariants, invariants_ok = _load_invariants()
    if inference_routing is not None or invariants is not None or load_missing_signals:
        checks.extend(
            _quality(
                inference_routing,
                invariants,
                at,
                routing_ok=routing_ok,
                invariants_ok=invariants_ok,
            )
        )

    if checks:
        status = max((item["status"] for item in checks), key=lambda s: _RANK[s])
    else:
        status = "degraded"
    body = {
        "service": SERVICE,
        "version": get_version(),
        "status": status,
        "checked_at": at,
        "checks": checks,
    }
    return (503 if status == "down" else 200), body
