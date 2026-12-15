# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Health check and collection listing endpoints."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import config
from app.deps import get_chroma, get_neo4j, get_redis
from app.observability.dependency_health import evaluate_health
from config.constants import HEALTH_STATUS_CACHE_TTL_S
from core.routing.provider_state import active_provider as _active_provider
from core.routing.provider_state import is_local_provider as _is_local_provider
from core.routing.provider_state import local_backend_url as _local_backend_url
from core.utils.internal_llm import effective_local_model
from core.utils.swallowed import log_swallowed_error
from core.utils.version import get_version
from utils.encryption import CHROMA_ENCRYPTED_FIELDS, get_encryptor
from utils.local_model_server import NEUTRAL_NAME, identify_local_server


# --- Response models (generated: single-return dict-literal routes) ---
class LivenessProbeResponse(BaseModel):
    status: str


class HealthPingResponse(BaseModel):
    ok: bool



router = APIRouter()
logger = logging.getLogger("ai-companion")


@router.get("/health/ping", include_in_schema=False, response_model=HealthPingResponse)
async def health_ping() -> dict:
    """Lightweight liveness probe — no DB checks, used by Docker healthcheck."""
    return {"ok": True}


_HEALTH_CACHE_TTL = 30.0  # seconds


class CachedPayload:
    """TTL cache with stale-while-revalidate + single-flight coalescing.

    Extracted from the original F-PERF-04 /health pattern so /health,
    /health/status, and /observability/trust-score share one implementation
    instead of each hand-rolling it (Task 5).

    On a fresh-enough cache, ``get()`` returns immediately with no I/O. On a
    stale cache, it serves the stale value and kicks off exactly one
    background rebuild — concurrent callers share the same in-flight Future
    rather than each spawning their own ``asyncio.to_thread`` build (which,
    under a thundering herd, saturates the default executor's thread pool).
    On a cold cache, callers block on the first build.

    A stale-refresh failure always keeps serving the last good snapshot — a
    background rebuild's Future is never awaited by its own caller (see
    ``get()``'s stale branch), so raising there would leak an unretrieved
    exception. A cold-build failure (no snapshot to fall back to) is
    swallowed the same way by default; pass ``raise_on_cold_failure=True``
    for a cache whose caller had a real 500-on-error contract before it was
    wrapped in this cache (``/health/status``, ``/observability/trust-score``)
    so that contract still holds when there's nothing to serve instead.
    """

    def __init__(
        self,
        build: Callable[[], dict],
        ttl: float,
        empty: dict | None = None,
        error_tag: str = "app.routers.health.cached_payload_refresh",
        raise_on_cold_failure: bool = False,
    ) -> None:
        self._build = build
        self._ttl = ttl
        self._empty = empty if empty is not None else {}
        self._error_tag = error_tag
        self._raise_on_cold_failure = raise_on_cold_failure
        self._now: Callable[[], float] = time.monotonic
        self.value: dict = {}
        self.updated_at: float = 0.0
        self._lock: asyncio.Lock | None = None
        self._inflight: asyncio.Future | None = None

    def _get_lock(self) -> asyncio.Lock:
        """Lazily construct the lock so it binds to the running event loop."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def _refresh(self) -> dict:
        had_prior_value = bool(self.value)
        try:
            payload = await asyncio.to_thread(self._build)
            self.value = payload
            self.updated_at = self._now()
            return payload
        except Exception as exc:  # noqa: BLE001 — refresh boundary
            if not had_prior_value and self._raise_on_cold_failure:
                # No snapshot to fall back to, and this cache's contract is
                # to 500 rather than silently serve {} — propagate. The
                # caller awaiting this same Future (get()'s cold branch)
                # sees it; a stale-branch caller never reaches this case
                # since had_prior_value is True there.
                raise
            log_swallowed_error(self._error_tag, exc)
            return self.value or self._empty

    async def get(self) -> dict:
        now = self._now()
        age = now - self.updated_at if self.value else float("inf")
        if self.value and age < self._ttl:
            # Hot path: cache fresh — return immediately, no I/O.
            return self.value
        if self.value:
            # Stale-while-revalidate: serve the stale payload immediately and
            # kick off a background refresh shared by every concurrent caller.
            lock = self._get_lock()
            async with lock:
                now = self._now()
                if self.value and (now - self.updated_at) < self._ttl:
                    pass  # someone else refreshed while we queued
                elif self._inflight is None or self._inflight.done():
                    self._inflight = asyncio.ensure_future(self._refresh())
            return self.value
        # Cold cache — block on the first build; concurrent callers share it.
        future_to_await: asyncio.Future | None = None
        lock = self._get_lock()
        async with lock:
            if self.value:
                pass
            elif self._inflight is None or self._inflight.done():
                self._inflight = asyncio.ensure_future(self._refresh())
            future_to_await = self._inflight
        if future_to_await is not None and not self.value:
            await future_to_await
        return self.value or self._empty


# Cached quenchforge /api/tags probe. health_check() runs inside both the
# /health (30s TTL) and /health/status (15s TTL) cached rebuilds, so without
# this the probe ran on whichever cadence was faster — up to 14.8k/day.
# threading.Lock (not asyncio.Lock): health_check() is a plain sync function
# that can run concurrently on different executor threads via asyncio.to_thread.
_OLLAMA_PROBE_CACHE_TTL_S = 60.0
_ollama_probe_lock = threading.Lock()
_ollama_probe_cache: dict | None = None
_ollama_probe_cache_ts: float = 0.0


def _probe_ollama_tags(ollama_url: str) -> dict:
    """GET {ollama_url}/api/tags, cached for _OLLAMA_PROBE_CACHE_TTL_S."""
    global _ollama_probe_cache, _ollama_probe_cache_ts
    now = time.monotonic()
    with _ollama_probe_lock:
        if (
            _ollama_probe_cache is not None
            and (now - _ollama_probe_cache_ts) < _OLLAMA_PROBE_CACHE_TTL_S
        ):
            return _ollama_probe_cache
        try:
            import httpx
            resp = httpx.get(f"{ollama_url}/api/tags", timeout=1)
            models = [m.get("name", "") for m in resp.json().get("models", [])] if resp.status_code == HTTPStatus.OK else []
            result = {"reachable": True, "models": len(models), "url": ollama_url}
        except Exception as exc:
            log_swallowed_error('app.routers.health', exc)
            result = {"reachable": False, "url": ollama_url}
        _ollama_probe_cache = result
        _ollama_probe_cache_ts = now
        return result


_local_server_cache: tuple[float, str, dict] | None = None


def _probe_local_server(base_url: str) -> dict:
    """Name and version of the local model server, cached like the tags probe."""
    global _local_server_cache
    now = time.monotonic()
    with _ollama_probe_lock:
        cached = _local_server_cache
        if (
            cached is not None
            and cached[1] == base_url
            and (now - cached[0]) < _OLLAMA_PROBE_CACHE_TTL_S
        ):
            return cached[2]
        try:
            name, version = identify_local_server(base_url)
        except Exception as exc:
            log_swallowed_error("app.routers.health.local_server_probe", exc)
            name, version = NEUTRAL_NAME, None
        result = {"name": name, "version": version, "url": base_url}
        _local_server_cache = (now, base_url, result)
        return result


def _chromadb_state() -> str:
    """Connected, or ``error: …`` for the /health services map.

    ``heartbeat`` runs on every check. ``get_chroma`` only does that on the
    first connect, so a later outage would otherwise stay "connected".
    """
    try:
        client = get_chroma()
        heartbeat = getattr(client, "heartbeat", None)
        if callable(heartbeat):
            heartbeat()
        return "connected"
    except Exception as exc:
        log_swallowed_error("app.routers.health", exc)
        return f"error: {exc}"


def _redis_state() -> str:
    try:
        client = get_redis()
        client.ping()
        return "connected"
    except Exception as exc:
        log_swallowed_error("app.routers.health", exc)
        return f"error: {exc}"


def _neo4j_state() -> str:
    try:
        driver = get_neo4j()
        if driver is None:
            return "disabled (lightweight mode)"
        # get_neo4j() validates auth on first connect, but verify on every
        # health check by running a trivial query (catches stale sessions).
        with driver.session() as session:
            session.run("RETURN 1").consume()
        return "connected"
    except Exception as exc:
        log_swallowed_error("app.routers.health", exc)
        return f"error: {exc}"


def _store_probes() -> tuple[tuple[str, Any], ...]:
    return (
        ("neo4j", _neo4j_state),
        ("chromadb", _chromadb_state),
        ("redis", _redis_state),
    )


def _legacy_status(services: dict[str, str]) -> str:
    """ok → healthy, anything worse → degraded. The words /health already uses."""
    _code, body = evaluate_health(services=services)
    return "healthy" if body["status"] == "ok" else "degraded"


def apply_shared_verdict(payload: dict) -> None:
    """Write the shared verdict onto ``payload["status"]``.

    Does not heal a payload that already says degraded: a caller can carry a
    degraded verdict this function does not name (the embed-config warning is
    one of those, and it must not flip the status back to healthy). An empty
    services map is a build that did not probe; leave its status alone. HTTP
    codes are the caller's, unchanged.
    """
    if payload.get("status") == "degraded":
        return
    services = payload.get("services")
    if not isinstance(services, dict) or not services:
        return
    routing = payload.get("inference_routing")
    invariants = payload.get("invariants")
    _code, body = evaluate_health(
        services=services,
        inference_routing=routing if isinstance(routing, dict) else None,
        invariants=invariants if isinstance(invariants, dict) else None,
        load_missing_signals=True,
    )
    payload["status"] = "healthy" if body["status"] == "ok" else "degraded"


def health_check() -> dict:
    """Public — also called by mcp_sse.py execute_tool."""
    status = {
        "chromadb": _chromadb_state(),
        "redis": _redis_state(),
        "neo4j": _neo4j_state(),
    }
    # Circuit breaker states — every registered breaker, not a hardcoded pair.
    # Naming "ollama" here reported the state of a breaker a quenchforge
    # deployment never touches (and get_breaker() would have created it on
    # read), while quenchforge-chat/-embed/-rerank — the breakers that actually
    # gate inference there — stayed invisible. Read the registry directly so
    # this probe never manufactures an entry.
    breaker_states: dict[str, str] = {}
    try:
        from core.utils.circuit_breaker import _BREAKER_REGISTRY
        breaker_states = {
            name: breaker.state.value for name, breaker in _BREAKER_REGISTRY.items()
        }
    except Exception as exc:
        log_swallowed_error('app.routers.health.circuit_breakers', exc)

    # OpenRouter credit exhaustion flag (set by llm_client on 402)
    credits_exhausted = False
    try:
        redis_client = get_redis()
        credits_exhausted = redis_client.get("cerid:openrouter:credits_exhausted") == "1"
    except Exception as exc:
        log_swallowed_error("app.routers.health.credits_exhausted_probe", exc)

    # Ollama status (when enabled)
    import os
    ollama_enabled = os.getenv("OLLAMA_ENABLED", "false").lower() in ("true", "1")
    ollama_status: dict | None = None
    if ollama_enabled:
        ollama_url = os.getenv("OLLAMA_URL", "http://localhost:11434")
        ollama_status = _probe_ollama_tags(ollama_url)

    # Embedding-cache stats — read-only, no side effects. Cheap (single
    # locked dict copy). Lets operators verify the cache is doing work
    # rather than degenerating to 0% hit-rate after a config flip.
    embedding_cache_stats: dict[str, Any]
    try:
        from core.utils.embedding_cache import get_embedding_cache
        embedding_cache_stats = dict(get_embedding_cache().stats())
    except Exception as exc:
        log_swallowed_error("app.routers.health.embedding_cache_stats", exc)
        embedding_cache_stats = {"error": "stats_unavailable"}

    # Phase K6.1 — wiki freshness metrics. Cheap aggregation Cypher,
    # so we can include in every health probe. Exposes coverage,
    # p95 staleness, debounce backlog, and unresolved contradictions
    # — the headline numbers the design doc §9 calls out.
    wiki_health: dict[str, Any]
    try:
        wiki_health = _wiki_freshness_snapshot(get_neo4j())
    except Exception as exc:
        log_swallowed_error("app.routers.health.wiki_freshness_snapshot", exc)
        wiki_health = {"error": "snapshot_failed"}

    # Permanode decision-gate skips by reason (app.observability.permanode_gate).
    try:
        from app.observability.permanode_gate import skip_counts
        permanode_gate_skips = skip_counts(get_redis())
    except Exception as exc:
        log_swallowed_error("app.routers.health.permanode_gate_skips", exc)
        permanode_gate_skips = {"error": "unavailable"}

    # §7.1 regression guard — surface the resolved knowledge-pack registry
    # path + pack count so a path-resolution break (the historical "registry
    # serves 0" failure) is visible in every health probe instead of only
    # showing up as an empty /knowledge_packs/registry response downstream.
    knowledge_packs_health = _knowledge_packs_snapshot()

    result: dict = {
        "status": _legacy_status(status),
        "version": get_version(),
        "services": status,
        "circuit_breakers": breaker_states,
        "openrouter_credits_exhausted": credits_exhausted,
        "embedding_cache": embedding_cache_stats,
        "wiki_freshness": wiki_health,
        "knowledge_packs": knowledge_packs_health,
        "permanode_gate_skips": permanode_gate_skips,
        # Which backend serves the internal LLM. Read through the one runtime
        # authority so a quenchforge host is not reported (or labelled in the
        # status strip) as Ollama, and so a runtime switch needs no restart.
        "internal_llm_provider": _active_provider(),
    }
    result["encryption"] = {
        # get_encryptor() reflects whether encryption is actually operational —
        # a malformed CERID_ENCRYPTION_KEY fails FieldEncryptor construction and
        # get_encryptor() returns None, whereas is_encryption_enabled() only
        # checks that the env var is set, which would report a false positive.
        "key_present": get_encryptor() is not None,
        "fields_covered": len(CHROMA_ENCRYPTED_FIELDS),
    }
    result["spans"] = _spans_health()
    if ollama_status is not None:
        result["ollama"] = {**ollama_status, "effective_local_model": effective_local_model()}
    if ollama_enabled or _is_local_provider():
        result["local_model_server"] = _probe_local_server(_local_backend_url())
    return result


def _spans_health() -> dict:
    """Whether ingest can mask, and how many artifacts wait for it. A count
    that could not be read is None (unreported), never 0."""
    from core.privacy.registry import known_values
    from core.privacy.store import get_span_store, store_ready

    ready = store_ready()
    registry = known_values()
    try:
        pending: int | None = len(get_span_store().held_enrichment())
    except Exception as exc:  # noqa: BLE001 — observability boundary
        log_swallowed_error("app.routers.health.spans", exc)
        pending = None
    from core.privacy.mask_guard import alerts

    return {
        "store_ready": ready,
        "registry_ready": registry.ready,
        **({"registry_reason": registry.reason} if not registry.ready else {}),
        **({"registry_legacy_rows": registry.legacy_rows} if registry.legacy_rows else {}),
        "enrichment_pending": pending,
        "mask_hit_alerts": alerts(),
    }


def _knowledge_packs_snapshot() -> dict:
    """§7.1 — knowledge-pack registry health for the health probe.

    Resolves the registry path the same way the serving endpoint does
    (``default_registry_path`` → honours ``CERID_KNOWLEDGE_PACKS_REGISTRY``)
    and reports whether it exists + how many packs it holds. ``count == 0``
    with ``exists == False`` is the signature of the path-resolution
    regression this guard exists to catch.
    """
    try:
        from app.services.knowledge_packs import default_registry_path
        from core.knowledge.packs import load_registry

        path = default_registry_path()
        exists = path.exists()
        count = len(load_registry(path)) if exists else 0
        return {
            "registry_path": str(path),
            "registry_exists": exists,
            "pack_count": count,
            "ok": exists and count > 0,
        }
    except Exception as exc:
        log_swallowed_error("app.routers.health.knowledge_packs_snapshot", exc)
        return {"ok": False, "error": "snapshot_failed"}


def _wiki_freshness_snapshot(driver) -> dict:
    """Phase K6.1 — knowledge architecture freshness metrics.

    Single Cypher query returning:
      * total_entities — denominator for coverage
      * entities_with_summary — numerator for coverage
      * entities_active — entities with mention_count >= WIKI_ACTIVE_MIN_MENTIONS
      * entities_active_with_summary — coverage among active entities
      * unresolved_contradictions — entities whose summary is older than a
        finding (``UNRESOLVED_CONTRADICTION_PREDICATE``, shared with the
        scheduler's resolver), excluding entities parked for a human
      * contradictions_needing_human[_by_reason] — entities the resolver
        parked with a stored reason (junk name, human-edit protected, refresh
        skipped/failed)
      * coverage_target / summarised_scope / coverage_note — the deliberate
        scope of summarisation, explaining the total-coverage gap
    """
    if driver is None:
        return {"available": False, "reason": "neo4j_unavailable"}

    from app.db.neo4j.wiki import (  # noqa: PLC0415
        NEEDS_HUMAN_PREDICATE,
        UNRESOLVED_CONTRADICTION_PREDICATE,
        summary_gap_breakdown,
    )

    active_min = int(config.WIKI_ACTIVE_MIN_MENTIONS)
    try:
        with driver.session() as session:
            # Coverage + active counts
            cov = session.run(
                """
                MATCH (e:Entity)
                WITH count(e) AS total,
                     sum(CASE WHEN e.summary IS NOT NULL THEN 1 ELSE 0 END) AS with_summary,
                     sum(CASE WHEN coalesce(e.mention_count, 0) >= $active_min THEN 1 ELSE 0 END) AS active,
                     sum(CASE WHEN coalesce(e.mention_count, 0) >= $active_min AND e.summary IS NOT NULL THEN 1 ELSE 0 END) AS active_with_summary
                RETURN total, with_summary, active, active_with_summary
                """,
                active_min=active_min,
            ).single()
            total = int(cov["total"] or 0) if cov else 0
            with_summary = int(cov["with_summary"] or 0) if cov else 0
            active = int(cov["active"] or 0) if cov else 0
            active_with_summary = int(cov["active_with_summary"] or 0) if cov else 0

            # Contradictions: ONE predicate (finding newer than summary),
            # shared with the scheduler's resolver. Entities the resolver
            # parked for a human are reported separately, with the reason.
            contra = session.run(
                f"""
                MATCH (e:Entity)-[:HAS_CONTRADICTION]->(f:ContradictionFinding)
                WHERE {UNRESOLVED_CONTRADICTION_PREDICATE}
                WITH e, collect(CASE WHEN {NEEDS_HUMAN_PREDICATE} THEN true ELSE false END) AS parked
                RETURN e.wiki_needs_human_reason AS reason,
                       all(p IN parked WHERE p) AS needs_human
                """
            )
            unresolved_count = 0
            needs_human_by_reason: dict[str, int] = {}
            for row in contra:
                if row["needs_human"]:
                    reason = row["reason"] or "unknown"
                    needs_human_by_reason[reason] = needs_human_by_reason.get(reason, 0) + 1
                else:
                    unresolved_count += 1

            from datetime import datetime, timedelta, timezone

            # Why active entities have no summary: one aggregate query.
            backoff_days = int(os.environ.get("WIKI_REFRESH_SKIP_BACKOFF_DAYS", "7"))
            gap = summary_gap_breakdown(
                session,
                active_min,
                (datetime.now(tz=timezone.utc) - timedelta(days=backoff_days)).isoformat(),
            )

            # Wiki log activity in the last 24h
            last_day = (datetime.now(tz=timezone.utc) - timedelta(hours=24)).isoformat()
            activity = session.run(
                "MATCH (k:KnowledgeLog) WHERE k.ts >= $since RETURN count(k) AS c",
                since=last_day,
            ).single()
            log_activity_24h = int(activity["c"] or 0) if activity else 0

        coverage_pct = (
            round(100.0 * with_summary / total, 1) if total else 0.0
        )
        active_coverage_pct = (
            round(100.0 * active_with_summary / active, 1) if active else 0.0
        )

        return {
            "available": True,
            "total_entities": total,
            "entities_with_summary": with_summary,
            "coverage_pct": coverage_pct,
            "active_entities": active,
            "active_entities_with_summary": active_with_summary,
            "active_coverage_pct": active_coverage_pct,
            "active_without_summary": {
                "no_source": gap["no_source"],
                "backoff": gap["backoff"],
                "backoff_by_reason": gap["backoff_by_reason"],
                "eligible": gap["eligible"],
            },
            "unresolved_contradictions": unresolved_count,
            "contradictions_needing_human": sum(needs_human_by_reason.values()),
            "contradictions_needing_human_by_reason": needs_human_by_reason,
            "summarised_scope": f"mention_count>={active_min}",
            "coverage_target": {
                "scope": "active_entities",
                "min_mentions": active_min,
                "metric": "active_coverage_pct",
            },
            "coverage_note": (
                f"Only entities with mention_count >= {active_min} are "
                "deliberately summarised (daily backfill). coverage_pct counts "
                "every entity, so it stays low by design; track "
                "active_coverage_pct against the target."
            ),
            "log_activity_24h": log_activity_24h,
        }
    except Exception as exc:
        log_swallowed_error("app.routers.health.wiki_freshness_query", exc)
        return {"available": False, "reason": "query_failed"}


_start_time = time.time()

# Cached OpenRouter auth probe result (refreshed every 30s in degradation_status)
_openrouter_auth_cache: bool | None = None
_openrouter_auth_cache_ts: float = 0.0


# The stages of pipeline_providers each inference lane actually answers.
# Stages with no lane (nothing records a fallback for them) keep their
# configured provider.
_STAGE_LANES = {
    "claim_extraction": "llm",
    "query_decomposition": "llm",
    "topic_extraction": "llm",
    "memory_resolution": "llm",
    "reranking": "rerank",
    "verification_simple": "llm",
    "verification_complex": "llm",
    "chat_generation": "llm",
}

# The consumer-relevant subset /sdk/v1/health reports; /health/detailed must
# not report *fewer* features than the plain endpoint.
_CONSUMER_FEATURE_KEYS = (
    "enable_hallucination_check",
    "enable_feedback_loop",
    "enable_self_rag",
    "enable_memory_extraction",
)


def _consumer_feature_toggles() -> dict:
    """The feature toggles SDK consumers gate their UI on. Never raises."""
    try:
        from config.features import FEATURE_TOGGLES

        return {k: v for k, v in FEATURE_TOGGLES.items() if k in _CONSUMER_FEATURE_KEYS}
    except Exception as exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.consumer_feature_toggles", exc)
        return {}


def _serving_pipeline_providers(configured: dict[str, str]) -> dict[str, str]:
    """Per-stage providers corrected by what actually served the lane.

    ``configured`` is operator intent. A lane recorded as degraded by
    :mod:`core.utils.inference_health` is being answered by its fallback, so
    every stage riding that lane reports the fallback instead — otherwise this
    table advertises quenchforge for a stage the CPU ONNX path is serving,
    contradicting ``inference_routing`` in the same payload.
    """
    try:
        from core.utils import inference_health

        snap = inference_health.snapshot()
    except Exception as exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.serving_pipeline_providers", exc)
        return dict(configured)
    serving = dict(configured)
    for stage, lane in _STAGE_LANES.items():
        lane_state = snap.get(lane)
        if stage in serving and lane_state and lane_state.get("degraded"):
            serving[stage] = lane_state.get("serving") or serving[stage]
    return serving


def degradation_status() -> dict:
    """Extended health check with degradation tier and uptime."""
    base = health_check()
    mgr = None
    try:
        from utils.degradation import DegradationManager
        mgr = DegradationManager()
        tier = mgr.current_tier().value  # .value → lowercase ("full"), not .name ("FULL")
    except Exception as exc:
        log_swallowed_error('app.routers.health', exc)
        tier = "unknown"
    base["degradation_tier"] = tier
    base["uptime_seconds"] = int(time.time() - _start_time)
    base["features"] = _consumer_feature_toggles()

    # Pipeline provider routing — tells the frontend which tasks use local models.
    # E1 CR-024: resolve the provider + local-ness through the one authority so a
    # quenchforge deployment (also local, on :11434) is not reported as cloud.
    # The configured intent lives under ``pipeline_providers_configured``; the
    # serving table below overrides any stage whose lane has actually fallen
    # back, so this block can no longer claim quenchforge for a stage the CPU
    # ONNX fallback is answering.
    from core.routing.provider_state import active_provider, is_local_provider
    provider = active_provider()
    is_local = is_local_provider(provider)
    configured = {
        "claim_extraction": provider if is_local else "openrouter",
        "query_decomposition": provider if is_local else "openrouter",
        "topic_extraction": provider if is_local else "openrouter",
        "memory_resolution": provider if is_local else "openrouter",
        "reranking": provider if is_local else "openrouter",
        "verification_simple": provider if is_local else "openrouter",
        "verification_complex": provider if is_local else "openrouter",
        "chat_generation": provider if is_local else "openrouter",
    }
    base["pipeline_providers_configured"] = configured
    base["pipeline_providers"] = _serving_pipeline_providers(configured)

    if mgr is None:
        # The manager never constructed — its capability claims are unknown,
        # not True. Reporting True here overwrote the one signal that says
        # the degradation subsystem itself is dead.
        base["can_retrieve"] = None
        base["can_verify"] = None
        base["can_generate"] = None
    else:
        try:
            base["can_retrieve"] = mgr.can_retrieve()
            base["can_verify"] = mgr.can_verify()
            base["can_generate"] = mgr.can_generate()
        except Exception as exc:
            log_swallowed_error('app.routers.health', exc)
            base["can_retrieve"] = None
            base["can_verify"] = None
            base["can_generate"] = None

    # Inference tier — provider, GPU, latencies
    try:
        from utils.inference_config import inference_health_payload
        base["inference"] = inference_health_payload()
    except Exception as exc:
        log_swallowed_error("app.routers.health.inference_health_payload", exc)


    # E1 CR-023: surface the local-LLM/rerank fallback degradation the /health
    # inference_routing snapshot records. /health/status previously omitted it, so
    # a GUI polling this endpoint could not show a live serving!=configured
    # fallback (pipeline_providers above is config-intent, not runtime liveness).
    try:
        from core.utils.inference_routing import get_routing_snapshot
        base["inference_routing"] = get_routing_snapshot()
    except Exception as exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.degradation_inference_routing", exc)
        base.setdefault("inference_routing", {})

    # OpenRouter auth probe — runs on extended health only (15s poll interval)
    # Cached for 30s to avoid hammering the OpenRouter auth endpoint.
    #
    # The /auth/key endpoint can return 401 intermittently (rate limiting) even
    # when completions are working fine.  If the probe returns 401 but the
    # completion client's consecutive-failure counter is 0, completions are
    # succeeding and we report auth_ok=True to avoid a false-positive UI error.
    global _openrouter_auth_cache, _openrouter_auth_cache_ts
    now = time.monotonic()
    if now - _openrouter_auth_cache_ts > 30.0:
        try:
            import httpx

            from core.utils.llm_client import get_consecutive_auth_failures
            api_key = os.getenv("OPENROUTER_API_KEY", "")
            if api_key:
                resp = httpx.get(
                    "https://openrouter.ai/api/v1/auth/key",
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=3,
                )
                if resp.status_code == HTTPStatus.OK:
                    _openrouter_auth_cache = True
                elif resp.status_code == HTTPStatus.UNAUTHORIZED and get_consecutive_auth_failures() == 0:
                    # /auth/key returned 401 but completions are succeeding —
                    # treat as a transient probe false positive.
                    _openrouter_auth_cache = True
                else:
                    _openrouter_auth_cache = resp.status_code == HTTPStatus.OK
            else:
                _openrouter_auth_cache = None  # no key configured
        except Exception as exc:
            log_swallowed_error('app.routers.health', exc)
            # Network error on the probe itself — fall back to completion health.
            try:
                from core.utils.llm_client import get_consecutive_auth_failures
                _openrouter_auth_cache = get_consecutive_auth_failures() == 0
            except Exception as exc:
                log_swallowed_error('app.routers.health', exc)
                _openrouter_auth_cache = False
        _openrouter_auth_cache_ts = now
    base["openrouter_auth_ok"] = _openrouter_auth_cache
    apply_shared_verdict(base)
    return base


def list_collections() -> dict:
    """Public — also called by mcp_sse.py execute_tool."""
    chroma = get_chroma()
    collections = chroma.list_collections()
    return {"total": len(collections), "collections": [c.name for c in collections]}


@router.get("/health/live", response_model=LivenessProbeResponse)
def liveness_probe():
    """Kubernetes-style liveness probe — always returns 200."""
    return {"status": "alive"}


def _invariants_snapshot() -> dict:
    """Build the invariants block for /health, swallowing any top-level error.

    Task 14: reports observable data-layer facts beyond "connected".  A
    total failure of the probe module itself is treated as a critical
    invariant violation (503) — if we can't measure health, we can't
    claim it.
    """
    try:
        chroma = None
        redis_client = None
        neo4j_driver = None
        try:
            chroma = get_chroma()
        except Exception as exc:
            log_swallowed_error("app.routers.health.invariants_snapshot.get_chroma", exc)
        try:
            redis_client = get_redis()
        except Exception as exc:
            log_swallowed_error("app.routers.health.invariants_snapshot.get_redis", exc)
        try:
            neo4j_driver = get_neo4j()
        except Exception as exc:
            log_swallowed_error("app.routers.health.invariants_snapshot.get_neo4j", exc, redis_client=redis_client)
        if neo4j_driver is None:
            # Lightweight mode — skip the orphan check, NLI still matters.
            snap: dict[str, Any] = {
                "verification_report_orphans": 0,
                "fact_orphans": 0,
                "two_store_residual": 0,
                "vector_visible_archived": 0,
                "collections_empty": [],
                "custom_collections": [],
                "errors": [],
            }
            # Sink-wiring is neo4j-independent — report the real value even here.
            try:
                from core.ingest.sources.ingest_sink import get_source_ingest_fn
                snap["source_ingest_fn_wired"] = get_source_ingest_fn() is not None
            except Exception as exc:
                log_swallowed_error('app.routers.health', exc)
                snap["source_ingest_fn_wired"] = False
            from app.startup.invariants import (
                _probe_chroma,
                _probe_nli,
                fact_orphan_warnings,
                get_vector_space_snapshot,
                healthy_from,
            )
            try:
                if chroma is not None:
                    snap.update(_probe_chroma(chroma, neo4j_driver))
            except Exception as exc:
                log_swallowed_error('app.routers.health', exc)
                errs = snap["errors"]
                if isinstance(errs, list):
                    errs.append(f"chroma: {exc}")
            snap.update(_probe_nli())
            snap["healthy_invariants"] = healthy_from(snap)
            snap["invariant_warnings"] = fact_orphan_warnings(snap.get("fact_orphans", 0))
            snap["embedding_vector_space"] = get_vector_space_snapshot()
            snap["mcp"] = _mcp_tool_summary()
            return snap
        # Task 5: run_invariants() (the divergence probe's Chroma gets) runs
        # on its own background cadence, not inline on the /health request
        # path — see app.startup.invariants.refresh_invariants_loop. The
        # cheap nli_model_loaded flag is re-read and healthy_invariants
        # recomputed on every rebuild below, so a background snapshot frozen
        # mid-refresh (e.g. a cold model cache at boot) can't pin /health at
        # 503 for a whole INVARIANTS_REFRESH_S cycle after the model loads.
        # The embedding_vector_space snapshot is re-probed on the same loop
        # (not only at boot) and carries checked_at, so a reader can tell a
        # fresh verdict from one the embedder was down for.
        from app.startup.invariants import (
            _probe_nli,
            fact_orphan_warnings,
            get_invariants_snapshot,
            get_vector_space_snapshot,
            healthy_from,
        )
        snap = get_invariants_snapshot()
        pending = snap.get("status") == "pending"
        snap.update(_probe_nli())
        if not pending:
            snap["healthy_invariants"] = healthy_from(snap)
            snap["invariant_warnings"] = fact_orphan_warnings(snap.get("fact_orphans", 0))
        snap["embedding_vector_space"] = get_vector_space_snapshot()
        snap["mcp"] = _mcp_tool_summary()
        return snap
    except Exception as exc:
        log_swallowed_error('app.routers.health', exc)
        logger.warning("invariants snapshot failed: %s", exc)
        return {"healthy_invariants": False, "errors": [str(exc)]}


def _mcp_tool_summary(window_minutes: int = 60) -> dict[str, Any]:
    """Roll up MCP tool-call metrics for the /health.invariants.mcp surface.

    Reads the ``mcp_tool_call`` counter and ``mcp_tool_call_duration_ms``
    histogram written by ``app.tools.execute_tool``'s instrumentation
    wrapper (Phase 2.1). Aggregates over a rolling window so callers
    can see "are tools healthy right now?" without running queries
    against the full /observability/metrics surface.

    Returns:
        {
            window_minutes: 60,
            calls: {ok: int, error: int, total: int, error_rate: float},
            latency_ms: {p50, p95, p99, avg, max, count},
            top_tools_by_error: [{tool, error_class, count}],
        }

    Errors are swallowed via ``log_swallowed_error`` so a metrics-
    backend hiccup never sinks /health.
    """
    summary: dict[str, Any] = {
        "window_minutes": window_minutes,
        "calls": {"ok": 0, "error": 0, "total": 0, "error_rate": 0.0},
        "latency_ms": {"p50": None, "p95": None, "p99": None, "avg": None, "max": None, "count": 0},
        "top_tools_by_error": [],
    }
    try:
        from utils.metrics import get_metrics_collector
        collector = get_metrics_collector()

        counter_points = collector.get_metrics("mcp_tool_call", window_minutes)
        ok = sum(1 for p in counter_points if (p.tags or {}).get("outcome") == "ok")
        err = sum(1 for p in counter_points if (p.tags or {}).get("outcome") == "error")
        total = ok + err
        summary["calls"] = {
            "ok": ok,
            "error": err,
            "total": total,
            "error_rate": round(err / total, 3) if total else 0.0,
        }

        # Latency histogram aggregates via the collector's stat helper.
        agg = collector.get_aggregated_metrics(window_minutes=window_minutes)
        lat = agg.get("mcp_tool_call_duration_ms")
        if lat:
            summary["latency_ms"] = {
                "p50": lat.get("p50"),
                "p95": lat.get("p95"),
                "p99": lat.get("p99"),
                "avg": lat.get("avg"),
                "max": lat.get("max"),
                "count": lat.get("count", 0),
            }

        # Top error-by-class. Counter points carry an `error_class` tag
        # when outcome=error.
        if err:
            by_pair: dict[tuple[str, str], int] = {}
            for p in counter_points:
                t = p.tags or {}
                if t.get("outcome") != "error":
                    continue
                k = (t.get("tool", "?"), t.get("error_class", "?"))
                by_pair[k] = by_pair.get(k, 0) + 1
            top = sorted(by_pair.items(), key=lambda x: -x[1])[:5]
            summary["top_tools_by_error"] = [
                {"tool": tool, "error_class": cls, "count": n}
                for (tool, cls), n in top
            ]
    except Exception as exc:  # noqa: BLE001 — observability boundary
        log_swallowed_error("app.routers.health.mcp_tool_summary", exc)
    return summary


def _load_recommendations(
    redis_client, dismissed_prefix: str, hash_key: str,
) -> list[dict]:
    """Read ``cerid:recommendations`` and filter per-tenant dismissals.

    Cycle 3.2 helper for the /health endpoint. Returns a list of
    ``{id, label, reason, triggered_at, corpus_size, enable_payload}``
    dicts in declaration order (registry order). Callers should treat
    an empty list as "no nudges, all features either off-and-fine or
    already on".

    For now Cerid is single-tenant by default; we read the "default"
    tenant's dismissals set. Multi-tenant installations route
    /health per tenant via middleware (out of scope for v0.93.3).
    """
    if redis_client is None:
        return []
    try:
        raw_hash = redis_client.hgetall(hash_key) or {}
    except Exception as exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.load_recs.hgetall", exc)
        return []
    if not raw_hash:
        return []

    try:
        dismissed = redis_client.smembers(f"{dismissed_prefix}default") or set()
    except Exception as exc:  # noqa: BLE001
        log_swallowed_error("app.routers.health.load_recs.smembers", exc)
        dismissed = set()

    # Normalize bytes → str (redis-py returns bytes by default).
    def _s(v: Any) -> str:
        return v.decode() if isinstance(v, bytes) else str(v)

    dismissed_str = {_s(d) for d in dismissed}

    out: list[dict] = []
    import json as _json
    for key, value in raw_hash.items():
        rec_id = _s(key)
        if rec_id in dismissed_str:
            continue
        try:
            entry = _json.loads(_s(value))
        except Exception as exc:  # noqa: BLE001
            log_swallowed_error("app.routers.health.load_recs.json", exc)
            continue
        out.append(entry)
    return out


def _saml_unavailable_reason() -> str:
    """Why ``sso_saml`` cannot serve on this install, or "" when it can."""
    import config.features as _features

    if not _features.CERID_MULTI_USER:
        return (
            "app/routers/saml.py is registered only when CERID_MULTI_USER=true; "
            "SSO issues a session for an IdP-attested user and single-user mode "
            "has none"
        )
    return ""


#: Flags whose in-process implementation is mounted CONDITIONALLY. Each entry
#: answers "why can this not serve right now", and an empty string means it can.
#: Without this, `implementation: "in_process"` is a claim no runtime state can
#: contradict — which is exactly how a paid flag ends up entitled and served by
#: nothing.
_CONDITIONAL_IMPLEMENTATIONS: dict[str, Any] = {
    "sso_saml": _saml_unavailable_reason,
}


def _pro_feature_health() -> dict:
    """Per-Pro-flag liveness: entitled, implemented, and why not if not.

    ``degraded`` is the actionable bit — a flag the current tier entitles whose
    backing plugin failed to load. Desktop-implemented features (Apple
    connectors, Spotlight donation) have no backend plugin by design, so they
    are reported ``implementation: "desktop"`` rather than counted as broken.
    """
    import config.features as features
    from plugins import get_failed_plugins, get_loaded_plugins

    loaded = get_loaded_plugins()
    failed = get_failed_plugins()

    # flag -> the failure that withheld it
    blocked: dict[str, dict] = {}
    for info in failed.values():
        for flag in info.get("feature_flags") or []:
            blocked[flag] = info
    # A failed plugin often does not declare feature_flags; fall back to its
    # own name so a plugin named after its flag is still attributed.
    for key, info in failed.items():
        blocked.setdefault(str(info.get("name") or key), info)

    supplied: set[str] = set()
    for info in loaded.values():
        supplied.update(info.get("feature_flags") or [])
        supplied.add(str(info.get("name", "")))

    out: dict[str, dict] = {}
    degraded: list[str] = []
    for flag in sorted(features.FEATURE_FLAGS):
        if features._get_feature_tier(flag) not in ("pro", "enterprise"):
            continue
        entitled = bool(features.FEATURE_FLAGS.get(flag))
        entry: dict[str, object] = {"entitled": entitled}
        if flag in features.PLANNED_FEATURES:
            entry["implementation"] = "planned"
        elif flag in blocked:
            info = blocked[flag]
            entry["implementation"] = "backend_plugin"
            entry["loaded"] = False
            entry["blocked_reason"] = f"{info.get('error_type')}: {info.get('error')}"
            if entitled:
                degraded.append(flag)
        elif flag in supplied:
            entry["implementation"] = "backend_plugin"
            entry["loaded"] = True
        else:
            # No backend plugin claims it, so it must say where it DOES live.
            # This used to be a catch-all "in_process_or_desktop" that
            # `degraded` never drew from, which made 14 of 27 paid flags
            # structurally unfalsifiable: deleting a broken plugin, or adding a
            # flag nobody implemented, both landed here and read as fine.
            declared = features.NON_PLUGIN_IMPLEMENTATIONS.get(flag)
            entry["implementation"] = declared or "unknown"
            if declared in (None, "unimplemented") and entitled:
                degraded.append(flag)
            if declared == "unimplemented":
                entry["blocked_reason"] = (
                    "declared unimplemented: no plugin, no gate, no call site"
                )
            elif declared is None:
                entry["blocked_reason"] = (
                    "no backend plugin supplies this flag and it is not declared "
                    "in config.features.NON_PLUGIN_IMPLEMENTATIONS"
                )
        # An in_process declaration is a claim about a router that is mounted.
        # `sso_saml` names app/routers/saml.py, which is registered only under
        # CERID_MULTI_USER — so on a single-user Enterprise install the flag was
        # entitled, declared implemented, and served by nothing. That is the
        # same substitution as a residual bucket, one flag wide: a declaration
        # that cannot be false is not a declaration. The flag itself is now off
        # in single-user mode (config.features), so `degraded` no longer fires
        # there; the reason still reports so the operator can see why.
        if flag in _CONDITIONAL_IMPLEMENTATIONS:
            reason = _CONDITIONAL_IMPLEMENTATIONS[flag]()
            if reason:
                entry["blocked_reason"] = reason
                entry["loaded"] = False
                if entitled:
                    degraded.append(flag)
        out[flag] = entry

    # The tier the flags above were computed at. Reported so a caller can tell
    # WHICH tier it is looking at: scripts/lint-pro-feature-health.py's
    # --require-tier could only ask "is anything entitled?", so
    # `--require-tier enterprise` passed happily against a Pro stack — a check
    # named after a tier that never compared one.
    return {
        "tier": features.FEATURE_TIER,
        "degraded": sorted(degraded),
        "features": out,
    }


def _build_health_payload() -> dict:
    """Run the blocking health checks + invariants snapshot + augmentations.

    Lives in its own helper so the async ``/health`` endpoint can hand
    this off via ``asyncio.to_thread`` instead of blocking the event
    loop on Neo4j cold-cache queries. See F-PERF-04.

    All trust-score / processor-metrics / memory-consolidation /
    inference-routing / recommendations augmentations also run on the
    worker thread for the same reason — they each touch Redis or Neo4j.
    """
    result = health_check()
    result["invariants"] = _invariants_snapshot()
    # Encryption key. Reported as an invariant but deliberately NOT folded into
    # ``healthy_invariants`` (503) or the overall ``status``: encryption is
    # opt-in, so every existing keyless install would flip to degraded/503 —
    # tests/beta/smoke.sh S-02 and the slo-live-stack gate both require
    # status == "healthy" — and a restart cannot supply a key, so a 503 would
    # only make the orchestrator unhappy without any remedy it can apply.
    try:
        from utils.encryption_key import key_invariant

        result["invariants"]["encryption_key"] = key_invariant(
            os.getenv("CERID_ENCRYPTION_KEY", "")
        )
    except Exception as _exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.encryption_key", _exc)
        result["invariants"]["encryption_key"] = {
            "ok": False, "state": "unknown", "reason": "key check failed",
        }
    # Paid-feature liveness. The invariant worth watching is `entitled and not
    # loaded`: the customer is paying for a feature whose implementation the
    # runtime dropped. Three Pro plugins sat in exactly that state because
    # plugin load failures were logged at ERROR and then discarded.
    # scripts/lint-pro-feature-health.py gates on the `degraded` list.
    try:
        result["pro_features"] = _pro_feature_health()
    except Exception as _exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.pro_features", _exc)
    # Audit-log write failures. `audit_log.audit()` deliberately does not raise
    # — an unwritable log must not brick a self-hosted install — so this is the
    # surface that keeps "the log stopped recording" from being indistinguishable
    # from "nothing happened worth recording".
    try:
        from core.utils import audit_log as _audit_log

        result["audit_log"] = {
            "write_failures": _audit_log.write_failure_count(),
            "segments": len(_audit_log.segments()),
        }
    except Exception as _exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.audit_log", _exc)
    # Phase E.5 (v0.92): trust-score summary alongside core invariants.
    # Pure metadata — not part of the healthy/degraded gate. Failures
    # here must never affect the /health response code.
    try:
        from app.services.trust_score import trust_score_24h_summary
        try:
            _ts_driver = get_neo4j()
        except Exception as _exc:  # noqa: BLE001 — observability augmentation only
            log_swallowed_error("app.routers.health.trust_score_24h.get_neo4j", _exc)
            _ts_driver = None
        result["invariants"]["trust_score_24h"] = trust_score_24h_summary(_ts_driver)
    except Exception as _exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.trust_score_24h", _exc)
    # Phase 3b (v0.92): processor metrics alongside core invariants.
    # Pure metadata — not part of the healthy/degraded gate. Failures
    # must never affect the /health response code.
    try:
        from app.processor.metrics import (
            _sync_cost_usd_7d,
            _sync_jobs_completed_24h,
            _sync_throttled_ticks,
        )
        _proc_redis = None
        try:
            _proc_redis = get_redis()
        except Exception as _exc:  # noqa: BLE001
            log_swallowed_error("app.routers.health.processor_metrics.get_redis", _exc)

        if _proc_redis is not None:
            result["invariants"]["processor_jobs_completed_24h"] = (
                _sync_jobs_completed_24h(_proc_redis)
            )
            result["invariants"]["processor_cost_usd_7d"] = float(
                _sync_cost_usd_7d(_proc_redis)
            )
            result["invariants"]["processor_throttled_ticks"] = (
                _sync_throttled_ticks(_proc_redis, 3600.0)
            )
        else:
            result["invariants"]["processor_jobs_completed_24h"] = 0
            result["invariants"]["processor_cost_usd_7d"] = 0.0
            result["invariants"]["processor_throttled_ticks"] = 0
    except Exception as _exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.processor_metrics", _exc)
        result["invariants"].setdefault("processor_jobs_completed_24h", 0)
        result["invariants"].setdefault("processor_cost_usd_7d", 0.0)
        result["invariants"].setdefault("processor_throttled_ticks", 0)
    # Phase O.2 (v0.92): memory consolidation failure count alongside core
    # invariants. Pure metadata — not part of the healthy/degraded gate.
    # Failures here must never affect the /health response code.
    try:
        from app.services.memory_metrics import memory_consolidation_failures_24h as _mcf24h

        _mcf_redis = None
        try:
            _mcf_redis = get_redis()
        except Exception as _exc:  # noqa: BLE001
            log_swallowed_error(
                "app.routers.health.memory_consolidation_failures.get_redis", _exc
            )
        if _mcf_redis is not None:
            result["invariants"]["memory_consolidation_failures_last_24h"] = _mcf24h(
                _mcf_redis
            )
        else:
            result["invariants"]["memory_consolidation_failures_last_24h"] = 0
    except Exception as _exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.memory_consolidation_failures", _exc)
        result["invariants"].setdefault("memory_consolidation_failures_last_24h", 0)
    # v0.93.8 — inference routing snapshot. Pure metadata.
    try:
        from core.utils.inference_routing import get_routing_snapshot
        result["inference_routing"] = get_routing_snapshot()
    except Exception as _exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.inference_routing", _exc)
        result.setdefault("inference_routing", {})
    # Cycle 3.2 — adaptive feature recommendations. Pure metadata.
    try:
        from app.routers.recommendations import _DISMISSED_SET_PREFIX, _REDIS_HASH_KEY
        _rec_redis = None
        try:
            _rec_redis = get_redis()
        except Exception as _exc:  # noqa: BLE001
            log_swallowed_error(
                "app.routers.health.recommendations.get_redis", _exc,
            )
        result["recommended_features"] = _load_recommendations(
            _rec_redis, _DISMISSED_SET_PREFIX, _REDIS_HASH_KEY,
        )
    except Exception as _exc:  # noqa: BLE001 — observability augmentation only
        log_swallowed_error("app.routers.health.recommendations", _exc)
        result.setdefault("recommended_features", [])
    return result


def _build_failed_payload() -> dict:
    """The payload served when the health build itself never produced one.

    Carries an explicit ``status`` so no consumer has to infer health from
    an absent key — an empty ``services`` dict used to pass the ``all()``
    gate below and render a total probe failure as HTTP 200 "healthy".
    """
    return {
        "status": "degraded",
        "error": "health build failed",
        "version": get_version(),
        "services": {},
        "invariants": {},
    }


_health_payload_cache = CachedPayload(
    build=_build_health_payload,
    ttl=_HEALTH_CACHE_TTL,
    empty=_build_failed_payload(),
    error_tag="app.routers.health.refresh_health_cache",
)


def is_ready() -> bool:
    """Whether the app has finished its lifespan boot sequence.

    ``_health_payload_cache.updated_at`` stays ``0.0`` until the /health
    pre-warm in the lifespan (``app/main.py``) completes its first build —
    reused here rather than adding a separate readiness flag.
    """
    return _health_payload_cache.updated_at > 0


@router.get("/health")
async def health_check_endpoint():
    """Return infrastructure health.

    Returns HTTP 200 when all required services are reachable ("healthy") and
    HTTP 503 when any are down ("degraded").  The Docker HEALTHCHECK uses
    ``curl -f`` which fails on non-2xx, so this causes ``docker ps`` to show
    the container as *unhealthy* when a network split isolates MCP from infra.

    The Neo4j "disabled (lightweight mode)" state is treated as healthy — it
    is intentional, not a connectivity failure.

    Task 14: the response additionally carries an ``invariants`` block with
    observable data-layer facts (empty Chroma collections, orphan
    VerificationReports, NLI model load status).  A critical invariant
    violation flips the endpoint to 503 even when transport connections
    are nominally healthy.
    """
    # F-PERF-04: stale-while-revalidate + single-flight coalescing (Task 5:
    # extracted into CachedPayload, shared with /health/status and
    # /observability/trust-score). With the lifespan pre-warm wired, a
    # genuinely cold cache only happens if the pre-warm itself failed at boot.
    result = await _health_payload_cache.get()

    # Annotate a copy — ``result`` is the shared cache object and the
    # inference-lane verdict below is per-request, not part of the build.
    result = dict(result)

    # A service is "ok" when connected OR intentionally disabled (lightweight neo4j).
    def _ok(v: str) -> bool:
        return v == "connected" or v.startswith("disabled")

    services = result.get("services") or {}
    # An empty dict means the probe never ran — ``all()`` over it is True,
    # which is how a total build failure used to be served as "healthy".
    services_ok = bool(services) and all(_ok(v) for v in services.values())
    invariants_ok = result.get("invariants", {}).get("healthy_invariants", True)
    http_status = 200 if (services_ok and invariants_ok) else 503

    # Transports being reachable is not the whole story: an inference lane
    # that has silently fallen back to its local fallback (rerank → CPU ONNX,
    # LLM → OpenRouter) degrades every request while every transport probe
    # stays green. Fold that into the reported status. The HTTP code stays
    # 200 — a degraded lane is still a serving container, and flipping the
    # orchestrator's verdict on a fallback would restart-loop the stack.
    degraded_lanes = sorted(
        name
        for name, lane in (result.get("inference_routing") or {}).items()
        if isinstance(lane, dict) and lane.get("degraded")
    )
    if degraded_lanes:
        result["degraded_lanes"] = degraded_lanes
    # EMBEDDING_MODEL, the served embed model and the stored vector space must
    # name one model. The detail lives on inference_routing.embed.config_mismatch;
    # this lifts it to a top-level warning that stands apart from ``status``,
    # which may already read degraded for an unrelated reason.
    embed_mismatch = ((result.get("inference_routing") or {}).get("embed") or {}).get("config_mismatch")
    if embed_mismatch:
        result["warnings"] = [
            *(result.get("warnings") or []),
            {"code": "embed_config_mismatch", "conflicts": embed_mismatch.get("conflicts", [])},
        ]
    # The status string is the shared verdict (stores, lanes, vector space,
    # fact orphans). HTTP stays on the services and invariants gate above:
    # a lane, a mismatch or fact orphans read degraded at 200, because a
    # restart cannot repair them and a 503 would restart-loop the stack.
    apply_shared_verdict(result)
    if http_status == HTTPStatus.OK:
        return result
    return JSONResponse(content=result, status_code=503)


_health_status_cache = CachedPayload(
    build=degradation_status,
    ttl=HEALTH_STATUS_CACHE_TTL_S,
    empty={},
    error_tag="app.routers.health.refresh_health_status_cache",
    # degradation_status() 500ed directly before this cache existed —
    # keep that contract when there's no prior snapshot to fall back to.
    raise_on_cold_failure=True,
)


@router.get("/health/status")  # response-model-allowed: dynamic response (shape varies)
async def health_status_endpoint():
    """Extended health check with degradation tier and uptime.

    Cached for HEALTH_STATUS_CACHE_TTL_S with the same stale-while-revalidate
    + single-flight pattern as /health (Task 5) — 14.8k/day polls previously
    ran a live Neo4j RETURN 1, breaker reads, and a quenchforge /api/tags
    probe on every call.
    """
    return await _health_status_cache.get()


@router.get("/healthz")  # response-model-allowed: estate health document
async def healthz_endpoint():
    """Estate /healthz. 200 for ok and degraded, 503 for down.

    Same verdict as /health and /health/status. Those two keep their bodies
    and status codes until T4 moves the Hub. No credential: checks carry a
    fixed phrase, never the exception text.
    """
    code, body = await asyncio.to_thread(
        evaluate_health,
        probes=_store_probes(),
        load_missing_signals=True,
    )
    return JSONResponse(status_code=code, content=body)


@router.get("/jobs/expected")  # response-model-allowed: estate job schedule
def jobs_expected_endpoint():
    """Live schedule for the telemetry plane. No credential.

    Each job is the id ``job.finished`` writes, the trigger, and the next
    run. 503 with an empty list when the scheduler is not running.
    """
    from app.scheduler import jobs_expected_body

    code, body = jobs_expected_body()
    return JSONResponse(status_code=code, content=body)


@router.get("/collections")  # response-model-allowed: dynamic response (shape varies)
def list_collections_endpoint():
    return list_collections()


@router.get("/scheduler")  # response-model-allowed: dynamic response (shape varies)
def scheduler_status_endpoint():
    """Return status of all scheduled jobs."""
    from app.scheduler import get_job_status

    return get_job_status()


@router.get("/scheduler/log")  # response-model-allowed: dynamic response (shape varies)
def scheduler_log_endpoint(
    response: Response,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Return scheduled-job runs, newest first."""
    try:
        redis_client = get_redis()
        total = redis_client.llen(config.REDIS_SCHEDULER_LOG)
        raw = redis_client.lrange(config.REDIS_SCHEDULER_LOG, offset, offset + limit - 1)
        runs = [json.loads(r) for r in raw]
    except Exception as e:
        logger.error(f"Scheduler log error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Has-More"] = "true" if offset + len(runs) < total else "false"
    return runs


@router.post("/scheduler/jobs/{job_id}/run")
async def scheduler_run_job_endpoint(job_id: str):
    """Manually trigger a scheduled job now ("a refresh gets a refresh").

    Runs the job out-of-band on the app loop and busts the serving caches it
    feeds (e.g. compute_umap_3d → the Constellation projection). Returns
    immediately; the job runs in the background.
    """
    from app.scheduler import trigger_job

    try:
        return trigger_job(job_id)
    except KeyError:
        return JSONResponse(
            status_code=404,
            content={"detail": f"unknown job '{job_id}'"},
        )
    except ValueError as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
