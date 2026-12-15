# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""
Scheduled Maintenance Engine.

Runs background tasks on configurable schedules using APScheduler.
Each run writes one ``job.finished`` record through the vendored kit's
``job()``. The Redis list remains the UI cache for ``/scheduler/log``.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

if TYPE_CHECKING:
    from core.ingest.sources.kinds import SourceKind

import config
from app.deps import get_chroma, get_neo4j, get_redis
from core.telemetry_kit.estate_telemetry import job
from core.utils.cache import log_event
from core.utils.loop_local import LoopLocal
from core.utils.swallowed import log_swallowed_error
from core.utils.time import utcnow_iso
from core.utils.tracing import background_request_id

logger = logging.getLogger("ai-companion.scheduler")

_scheduler: AsyncIOScheduler | None = None

# Hooks registered by the internal-build bootstrap (see bottom of this file).
# Each callable receives the scheduler instance and may add jobs before start.
_post_setup_hooks: list = []

# Statuses a job body already reports through ``_log_execution``. The kit
# record uses ok / failed / skipped. ``healthy`` is the health check's ok.
_RECORD_OK = frozenset({"ok", "success", "enqueued", "healthy"})
_RECORD_SKIP = frozenset({"skipped"})

# The JobRun yielded by the wrapper around the job that is running now.
# ``_log_execution`` copies a swallowed failure onto it so a normal return
# after an internal error is still ``failed``.
_active_job: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "cerid_active_job_run", default=None,
)


def _track_scheduled(name: str, func: Any) -> Any:
    """Wrap ``func`` so every exit writes one ``job.finished`` through ``job()``.

    The wrapper looks up ``impl`` on each call. Tests replace it to exercise
    the boundary without the job body. A raised exception is ``failed`` and
    is re-raised. A body that returns after ``_log_execution`` has the
    outcome that call recorded.
    """
    if getattr(func, "tracked_job", None) == name:
        return func

    async def tracked(*args: Any, **kwargs: Any) -> Any:
        with background_request_id(), job(name) as run:
            token = _active_job.set(run)
            try:
                result = tracked.impl(*args, **kwargs)  # type: ignore[attr-defined]
                if inspect.isawaitable(result):
                    result = await result
                return result
            finally:
                _active_job.reset(token)

    tracked.impl = func  # type: ignore[attr-defined]
    tracked.tracked_job = name  # type: ignore[attr-defined]
    tracked.__name__ = getattr(func, "__name__", "scheduled_job")
    tracked.__qualname__ = getattr(func, "__qualname__", tracked.__name__)
    return tracked


def _install_job_tracking(scheduler: AsyncIOScheduler) -> None:
    """Wrap every callable registered on this scheduler, including later adds."""
    original = scheduler.add_job

    def add_job(func: Any, trigger: Any = None, *args: Any, **kwargs: Any) -> Any:
        raw_id = kwargs.get("id")
        job_id = raw_id if isinstance(raw_id, str) and raw_id else str(getattr(func, "__name__", "job"))
        return original(_track_scheduled(job_id, func), trigger, *args, **kwargs)

    scheduler.add_job = add_job  # type: ignore[method-assign]


def _note_job_outcome(status: str, detail: str) -> None:
    """Copy the body's reported status onto the open ``job.finished`` run."""
    run = _active_job.get()
    if run is None:
        return
    if status in _RECORD_OK:
        run.outcome = "ok"
        run.reason = None
        return
    if status in _RECORD_SKIP:
        run.skip(detail or status)
        return
    run.fail(detail or status)


def _log_execution(job_name: str, status: str, duration: float, detail: str = "") -> None:
    """Append one row to the scheduler Redis list, the UI cache.

    The record is the ``job.finished`` line the wrapper writes. This list
    stays so ``/scheduler/log`` can keep reading it.
    """
    _note_job_outcome(status, detail)
    try:
        redis = get_redis()
        log_event(
            redis,
            event_type="scheduled_job",
            artifact_id="",
            domain="",
            filename="",
            extra={
                "job": job_name,
                "status": status,
                "duration_s": round(duration, 2),
                "detail": detail,
                "timestamp": utcnow_iso(),
            },
            log_key=config.REDIS_SCHEDULER_LOG,
        )
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        logger.warning(f"Failed to log scheduled job {job_name}: {e}")


# Outcome of the most recent _enqueue_periodic call in this task's context.
# Lets the manual-trigger wrapper (_run_and_invalidate) tell "the job body
# enqueued real work" apart from "the job body collapsed into a duplicate and
# ran nothing" — the latter must never be logged as a success (SF-2).
_last_enqueue_outcome: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "cerid_periodic_enqueue_outcome", default=None,
)


async def _enqueue_periodic(queue: Any, job: Any, job_name: str, start: float) -> str | None:
    """Enqueue a recurring job with duplicate collapse.

    Uses the queue's ``enqueue_if_absent`` when available: a job of the
    same type + payload that is still pending or running is not stacked
    again — the cadence tick that fires after it settles re-enqueues.
    Without collapse, any cadence faster than the queue's drain rate grows
    the queue forever (live-proven by the ``ingest_recovery`` interval job:
    1,459 pending duplicates). Falls back to plain ``enqueue`` for queue
    implementations without collapse support.

    Returns the enqueued job id, or ``None`` when collapsed.
    """
    record = job.new_record()
    enqueue_if_absent = getattr(queue, "enqueue_if_absent", None)
    if enqueue_if_absent is not None:
        job_id = await enqueue_if_absent(record)
    else:
        job_id = await queue.enqueue(record)
    if job_id is None:
        _last_enqueue_outcome.set("collapsed")
        _log_execution(job_name, "skipped", time.time() - start, "duplicate pending/running")
        logger.debug("%s enqueue skipped: equivalent job already pending or running", job_name)
    else:
        _last_enqueue_outcome.set("enqueued")
        _log_execution(job_name, "enqueued", time.time() - start)
        logger.debug("%s enqueued via processor job_id=%s", job_name, job_id)
    return job_id


# AF-013: compute_entity_embeddings -> compute_umap_3d -> compute_trust_state ->
# derive_domains used to be scheduled back-to-back at fixed cron offsets
# (15/30/31/32 past the hour) on the assumption each predecessor had drained
# by the time the next one's cron tick fired. _enqueue_periodic never
# confirmed that — it logs "enqueued" and returns, so a predecessor that
# overran its window produced no signal at all; the successor just ran
# (build_similarity_edges' AF-013 fix addressed its own worst case — purging
# edges before checking data existed — but the sequencing gap upstream of it
# was untouched). Task 9 replaced the fixed-cron chain with
# _run_graph_pipeline_chain, which awaits each stage in turn instead of
# racing independent crons — but a stage can still stall or fail, so these
# stages poll the processor queue's own completion record instead of
# returning at enqueue time: a stage that is still running/failed/missing
# when its allotted window elapses is logged as "timeout"/"error" rather than
# silently as "enqueued". Bounded so a stuck job can never hang the scheduler
# loop or block the chain's next stage indefinitely.
_STAGE_COMPLETION_TIMEOUT_S = float(os.getenv("SCHEDULER_STAGE_COMPLETION_TIMEOUT_S", "600"))
_STAGE_COMPLETION_POLL_S = float(os.getenv("SCHEDULER_STAGE_COMPLETION_POLL_S", "5"))


async def _enqueue_and_await_completion(
    queue: Any, job: Any, job_name: str, start: float,
) -> str | None:
    """Enqueue via ``_enqueue_periodic``, then block until the job is terminal.

    Used only by the compute_entity_embeddings/compute_umap_3d/
    compute_trust_state/derive_domains graph-pipeline stages (AF-013) — the
    other ``_enqueue_periodic`` callers (e.g. the ``ingest_recovery``
    interval job) deliberately keep fire-and-forget semantics; blocking those would
    change their cadence contract.

    Polls ``queue.list_recent`` (the same read path ``/processor/recent``
    uses) rather than inventing a new completion channel. Logs the terminal
    ``_log_execution`` status the queued path never emitted before (only
    "enqueued" was ever recorded) so a stall or failure is finally visible to
    the same execution log the direct-run fallback already writes to.
    """
    job_id = await _enqueue_periodic(queue, job, job_name, start)
    if job_id is None:
        return None  # collapsed into an already-pending/running duplicate

    from core.processor.job import JobState  # noqa: PLC0415

    list_recent = getattr(queue, "list_recent", None)
    if list_recent is None:
        # Queue implementation has no completion read path — can't observe
        # terminal state; keep the "enqueued" log _enqueue_periodic already wrote.
        return job_id

    # The completion budget covers the run, not the wait behind other jobs in
    # the processor queue, so it starts when the worker stamps started_at.
    # Until then the only bound is the age at which the queue itself treats a
    # pending job as orphaned.
    get_record = getattr(queue, "get", None)
    queue_wait_limit_s = float(getattr(config, "PROCESSOR_PENDING_STALE_TTL_S", 21600))
    enqueued_at = time.time()
    started_at: float | None = None
    while True:
        if started_at is None:
            if time.time() - enqueued_at >= queue_wait_limit_s:
                break
        elif time.time() - started_at >= _STAGE_COMPLETION_TIMEOUT_S:
            break
        await asyncio.sleep(_STAGE_COMPLETION_POLL_S)
        try:
            records = await list_recent(50)
        except Exception as exc:  # noqa: BLE001 — polling must never crash the scheduler
            log_swallowed_error("app.scheduler.await_completion", exc)
            break
        for record in records:
            if record.id != job_id:
                continue
            duration = time.time() - start
            if record.state == JobState.FAILED:
                _log_execution(job_name, "error", duration, record.error_message or "")
                logger.warning("%s job_id=%s failed: %s", job_name, job_id, record.error_message)
            elif record.state == JobState.HELD:
                _log_execution(job_name, "held", duration, "cost-cap hold")
                logger.warning("%s job_id=%s held (cost cap)", job_name, job_id)
            else:
                _log_execution(job_name, "success", duration)
                logger.info("%s job_id=%s completed state=%s", job_name, job_id, record.state)
            return job_id
        if started_at is None and get_record is not None:
            try:
                current = await get_record(job_id)
            except Exception as exc:  # noqa: BLE001 — polling must never crash the scheduler
                log_swallowed_error("app.scheduler.await_completion", exc)
                break
            if current is not None and current.started_at is not None:
                started_at = current.started_at.timestamp()

    if started_at is None:
        detail = f"job_id={job_id} not observed started or completed after {time.time() - enqueued_at:.0f}s"
    else:
        detail = (
            f"job_id={job_id} not observed completed within "
            f"{_STAGE_COMPLETION_TIMEOUT_S:.0f}s of starting"
        )
    _log_execution(job_name, "timeout", time.time() - start, detail)
    logger.warning("%s %s", job_name, detail)
    return job_id


async def _run_daily_digest() -> None:
    """Phase K Day 1 — daily LLM-synthesized activity digest.

    Gates (in order):
      1. ``daily_digest`` feature flag (Pro tier — agent enforces this too)
      2. ``CERID_DAILY_DIGEST_ENABLED`` env toggle (operator opt-in)

    Persists the digest as a KB artifact in domain="digests" and
    fires a ``digest.ready`` webhook event for the in-app surface
    to consume. Per-user local-7am is server-UTC-7am for v1; per-user
    timezone resolution is tracked for Phase K.2.
    """
    import os

    from config.features import is_feature_enabled

    start = time.time()
    if not is_feature_enabled("daily_digest"):
        _log_execution("daily_digest", "skipped", time.time() - start, "feature disabled")
        return
    # Redis override wins; env fallback. Surfaced via the
    # Settings → System → Pro Automations card.
    from utils.pro_automations import is_enabled as _automation_enabled
    if not _automation_enabled("daily_digest"):
        _log_execution("daily_digest", "skipped", time.time() - start, "operator toggle off")
        return

    try:
        from app.routers.license import current_license_watermark
        from core.agents.daily_digest import generate_daily_digest
        result = await generate_daily_digest(
            license_notice=current_license_watermark(),
            window_hours=int(os.getenv("DAILY_DIGEST_WINDOW_HOURS", "24")),
            persist=True,
        )
        duration = time.time() - start
        msg = (
            f"{result.artifact_count} artifacts, "
            f"flagged={result.flagged_count}, "
            f"inbox_urgent={result.inbox_urgent_count}, "
            f"skipped={result.skipped}"
        )
        # The job asks for the digest to be saved, so a digest that ran
        # but came back without an artifact id was not saved.
        if not result.skipped and result.persisted_artifact_id is None:
            _log_execution("daily_digest", "error", duration, f"digest was not saved; {msg}")
            logger.error("Scheduled daily digest was not saved: %s", msg)
            return
        if result.partial:
            msg = f"written summary missing ({result.partial_reason}); {msg}"
            _log_execution("daily_digest", "partial", duration, msg)
            logger.warning("Scheduled daily digest is partial: %s", msg)
        else:
            _log_execution("daily_digest", "success", duration, msg)
            logger.info("Scheduled daily digest completed: %s", msg)

        # Fire the digest.ready webhook so in-app surfaces (toast,
        # SSE bridge, future email worker) can deliver it.
        if not result.skipped:
            try:
                from utils.webhooks import fire_event
                await fire_event("digest.ready", {
                    "digest_id": result.digest_id,
                    "generated_at": result.generated_at,
                    "artifact_count": result.artifact_count,
                    "flagged_count": result.flagged_count,
                    "inbox_urgent_count": result.inbox_urgent_count,
                    "persisted_artifact_id": result.persisted_artifact_id,
                    "partial": result.partial,
                    "partial_reason": result.partial_reason,
                    "summary": (
                        "Your daily digest has its counts but no written summary."
                        if result.partial
                        else "Your daily digest is ready."
                    ),
                })
            except Exception as exc:  # noqa: BLE001
                log_swallowed_error("daily_digest.fire_event", exc)
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("daily_digest", "error", duration, str(e))
        logger.error(f"Scheduled daily digest failed: {e}")


async def _run_inbox_triage() -> None:
    """Phase J Day 2 — periodic inbox triage.

    Fetches recent unread Gmail + Outlook threads, runs LLM
    categorization per thread, and persists each as a KB artifact in
    domain="inbox". Idempotent: re-runs over the same thread update
    the same artifact via the source_id hash.

    Three guards before doing any work:
      1. inbox_triage feature flag (Pro tier — agent enforces this too)
      2. CERID_INBOX_TRIAGE_ENABLED env toggle (operator opt-in)
      3. At least one of gmail/outlook registered + configured
    """
    import os

    from config.features import is_feature_enabled

    start = time.time()
    if not is_feature_enabled("inbox_triage"):
        _log_execution("inbox_triage", "skipped", time.time() - start, "feature disabled")
        return
    # Redis override wins; env fallback when Redis is unavailable.
    # Surfaced via the Settings → System → Pro Automations card.
    from utils.pro_automations import is_enabled as _automation_enabled
    if not _automation_enabled("inbox_triage"):
        _log_execution("inbox_triage", "skipped", time.time() - start, "operator toggle off")
        return

    try:
        from core.agents.inbox_triage import triage_inboxes
        result = await triage_inboxes(
            max_results_per_source=int(os.getenv("INBOX_TRIAGE_MAX_PER_SOURCE", "30")),
            persist=True,
        )
        from app.inbox.review import record_and_apply
        filing = await record_and_apply(result)
        duration = time.time() - start
        msg = (
            f"{len(result.threads)} threads, "
            f"by_category={result.by_category}, "
            f"sources={result.sources_queried}, "
            f"skipped={len(result.skipped)}, "
            f"proposed={filing.get('proposed', 0)}, "
            f"applied={filing.get('applied', 0)}, "
            f"learned={filing.get('learned', 0)}"
        )
        _log_execution("inbox_triage", "success", duration, msg)
        logger.info("Scheduled inbox triage completed: %s", msg)
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("inbox_triage", "error", duration, str(e))
        logger.error(f"Scheduled inbox triage failed: {e}")


async def _run_rectify() -> None:
    """Run the rectification agent to find duplicates, orphans, etc."""
    start = time.time()
    try:
        from core.agents.rectify import rectify
        result = await rectify(
            neo4j_driver=get_neo4j(),
            chroma_client=get_chroma(),
            redis_client=get_redis(),
            checks=None,
            auto_fix=False,
            stale_days=config.SCHEDULE_STALE_DAYS,
        )
        findings = result.get("total_findings", 0) if isinstance(result, dict) else 0
        duration = time.time() - start
        _log_execution("rectify", "success", duration, f"{findings} findings")
        logger.info(f"Scheduled rectify completed: {findings} findings in {duration:.1f}s")
        if findings > 0:
            from utils.webhooks import notify_rectify_findings
            await notify_rectify_findings(findings)
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("rectify", "error", duration, str(e))
        logger.error(f"Scheduled rectify failed: {e}")


async def _run_health_check() -> None:
    """Run a system health check."""
    start = time.time()
    try:
        from app.routers.health import health_check
        result = health_check()
        status = result.get("status", "unknown") if isinstance(result, dict) else "unknown"
        duration = time.time() - start
        _log_execution("health_check", status, duration)
        logger.info(f"Scheduled health check: {status} in {duration:.1f}s")
        if status not in ("healthy", "ok"):
            from utils.webhooks import notify_health_warning
            await notify_health_warning(status)
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("health_check", "error", duration, str(e))
        logger.error(f"Scheduled health check failed: {e}")


async def _run_stale_detection() -> None:
    """Detect stale artifacts that haven't been accessed recently."""
    start = time.time()
    try:
        from core.agents.maintenance import maintain
        result = await maintain(
            neo4j_driver=get_neo4j(),
            chroma_client=get_chroma(),
            redis_client=get_redis(),
            actions=["stale"],
            stale_days=config.SCHEDULE_STALE_DAYS,
            auto_purge=False,
        )
        stale_count = 0
        if isinstance(result, dict):
            stale_count = len(result.get("stale_artifacts", []))
        duration = time.time() - start
        _log_execution("stale_detection", "success", duration, f"{stale_count} stale")
        logger.info(f"Scheduled stale detection: {stale_count} stale in {duration:.1f}s")
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("stale_detection", "error", duration, str(e))
        logger.error(f"Scheduled stale detection failed: {e}")


async def _run_test_residue_sweep() -> None:
    """Purge crashed test runs' leftovers from the production KB (UX-14/20).

    Same sweep as POST /admin/kb/purge-test-residue, applied. The sweep's
    one-hour grace window keeps an in-flight live-stack test run's probes
    alive; only abandoned residue is removed.
    """
    start = time.time()
    try:
        from app.services.kb_hygiene import sweep_test_residue

        summary = await asyncio.to_thread(
            sweep_test_residue, get_neo4j(), get_chroma(), apply=True,
        )
        duration = time.time() - start
        detail = (
            f"{summary['artifacts_purged']} artifacts, "
            f"{summary['entities_purged']} entities"
        )
        _log_execution("test_residue_sweep", "success", duration, detail)
        logger.info(f"Scheduled test-residue sweep: {detail} in {duration:.1f}s")
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("test_residue_sweep", "error", duration, str(e))
        logger.error(f"Scheduled test-residue sweep failed: {e}")


async def _run_curator() -> None:
    """Re-run KB quality scoring in the background (AF-030, CL-8).

    Quality scores are computed at ingest but never refreshed, so they drift as
    artifacts accrue edits and relationships. This audit-mode pass re-scores each
    domain's artifacts and stores the fresh scores in the graph. Audit mode is
    cheap — local scoring + a graph write, NO LLM calls (synopsis generation
    stays off). Registered only when the operator opts in via
    CERID_CURATOR_CRON_ENABLED (see start_scheduler)."""
    start = time.time()
    try:
        from app.agents.curator import curate
        result = await curate(
            neo4j_driver=get_neo4j(),
            chroma_client=get_chroma(),
            mode="audit",
        )
        scored = result.get("artifacts_scored", 0) if isinstance(result, dict) else 0
        avg = result.get("avg_quality_score", 0.0) if isinstance(result, dict) else 0.0
        duration = time.time() - start
        _log_execution("curator", "success", duration, f"{scored} scored, avg {avg}")
        logger.info(
            "Scheduled curator completed: %s scored (avg %.4f) in %.1fs",
            scored, avg, duration,
        )
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("curator", "error", duration, str(e))
        logger.error(f"Scheduled curator failed: {e}")


async def _run_entity_embedding_merge() -> None:
    """Scheduled Tier-C entity embedding-merge sweep (AF-032, CL-8).

    Ingest runs only Tiers A+B of resolve_canonical (alias-table + string-
    normalize) to stay lean, so embedding-similar duplicate entities accumulate
    unmerged. This is the deliberate maintenance sweep that runs Tier C over the
    precomputed entity embeddings and collapses clusters via the reversible
    merge_entities machinery (dry_run=False). Double-gated: registered only when
    CERID_ENTITY_MERGE_CRON_ENABLED opts in, and run_embedding_resolution itself
    no-ops unless ENTITY_RESOLUTION_EMBED is on. Runs in a worker thread because
    run_embedding_resolution drives its own event loop (asyncio.run) internally."""
    start = time.time()
    try:
        from scripts.merge_entity_aliases import run_embedding_resolution
        result = await asyncio.to_thread(
            run_embedding_resolution, get_neo4j(), dry_run=False,
        )
        merged = (
            result.get("merge_clusters", result.get("merged_clusters", 0))
            if isinstance(result, dict) else 0
        )
        duration = time.time() - start
        _log_execution(
            "entity_embedding_merge", "success", duration, f"{merged} clusters merged",
        )
        logger.info(
            "Scheduled entity embedding-merge: %s clusters in %.1fs", merged, duration,
        )
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("entity_embedding_merge", "error", duration, str(e))
        logger.error(f"Scheduled entity embedding-merge failed: {e}")


async def _run_sync_export() -> None:
    """Scheduled incremental export to sync directory."""
    start = time.time()
    try:
        from app.sync.export import export_all
        from app.sync.manifest import read_manifest

        # Read last_exported_at from existing manifest for incremental filter
        since = None
        try:
            manifest = read_manifest(config.SYNC_DIR)
            since = manifest.get("last_exported_at")
        except (FileNotFoundError, ValueError):
            pass

        result = export_all(
            driver=get_neo4j(),
            chroma_url=config.CHROMA_URL,
            redis_client=get_redis(),
            sync_dir=config.SYNC_DIR,
            machine_id=config.MACHINE_ID,
            since=since,
        )
        neo4j_count = result.get("neo4j", {}).get("artifacts", 0)
        duration = time.time() - start
        # A vector export that failed every domain still returns a
        # success-shaped dict. Reporting "success" off the Neo4j count alone is
        # how a backup with zero vectors in it looked healthy — surface it.
        chroma = result.get("chroma", {}) or {}
        failed_domains = chroma.get("failed_domains") or {}
        chunks = chroma.get("total_chunks", 0)
        if failed_domains or (neo4j_count and not chunks):
            detail = (
                f"{neo4j_count} artifacts but chroma incomplete: "
                f"{chunks} chunks, failed={sorted(failed_domains)}"
            )
            _log_execution("sync_export", "error", duration, detail)
            logger.error("Scheduled sync export INCOMPLETE: %s", detail)
        else:
            _log_execution(
                "sync_export", "success", duration,
                f"{neo4j_count} artifacts, {chunks} chunks",
            )
            logger.info(
                "Scheduled sync export: %d artifacts, %d chunks in %.1fs",
                neo4j_count, chunks, duration,
            )
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("sync_export", "error", duration, str(e))
        logger.error("Scheduled sync export failed: %s", e)


async def _run_quarantine_purge() -> None:
    """Daily hard-purge of artifacts whose quarantine window has expired.

    Phase 6's ``pkb_quarantine`` sets ``a.purge_after`` (ISO-8601) on
    the :Artifact node when the user soft-deletes with a retention
    window. This job finds rows whose ``purge_after`` is in the past
    and DETACH DELETEs them — same final state as
    ``pkb_artifact_delete(hard=true)`` but auto-triggered by the
    retention window expiring.

    Fans chunk removal across every retrieval store (Chroma + BM25 +
    SPLADE) and busts the query caches via the content-lifecycle
    coordinator, so the vector/keyword side stays consistent with the
    Neo4j source-of-truth. Best-effort on each artifact — a single
    failure doesn't abort the batch.
    """
    start = time.time()
    purged = 0
    chunk_dropped = 0
    failed = 0
    try:
        from app.deps import get_neo4j
        from app.services.content_lifecycle import remove_content
        from core.utils.time import utcnow_iso

        now_iso = utcnow_iso()
        driver = get_neo4j()

        # 1. Find candidates whose purge window has elapsed.
        with driver.session() as session:
            result = session.run(
                """
                MATCH (a:Artifact)
                WHERE coalesce(a.archived, false) = true
                  AND a.purge_after IS NOT NULL
                  AND a.purge_after < $now
                RETURN a.id AS id, a.domain AS domain, a.filename AS filename
                LIMIT 200
                """,
                now=now_iso,
            )
            candidates = [dict(r) for r in result]

        # 2. For each, hard-delete through the content-lifecycle coordinator:
        # DETACH DELETEs the node and fans chunk removal across Chroma + BM25
        # + SPLADE, then busts the query caches.
        for c in candidates:
            artifact_id = c["id"]
            try:
                result = remove_content(artifact_id, neo4j=driver)
                if not result.found:
                    continue
                purged += 1
                chunk_dropped += result.chunk_count
            except Exception as e:
                log_swallowed_error('app.scheduler', e)
                failed += 1
                logger.warning("Quarantine purge failed for %s: %s", artifact_id, e)

        duration = time.time() - start
        _log_execution(
            "quarantine_purge", "success", duration,
            f"{purged} purged, {chunk_dropped} chunks dropped, {failed} failed",
        )
        logger.info(
            "Scheduled quarantine purge: %d artifacts removed in %.1fs "
            "(%d chunks, %d failures)",
            purged, duration, chunk_dropped, failed,
        )
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("quarantine_purge", "error", duration, str(e))
        logger.error("Scheduled quarantine purge failed: %s", e)


async def _run_tombstone_purge() -> None:
    """Weekly purge of expired tombstone records."""
    start = time.time()
    try:
        from app.sync.tombstones import purge_expired
        result = purge_expired(sync_dir=config.SYNC_DIR)
        purged = result.get("purged", 0)
        duration = time.time() - start
        _log_execution("tombstone_purge", "success", duration, f"{purged} purged")
        logger.info("Scheduled tombstone purge: %d expired in %.1fs", purged, duration)
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("tombstone_purge", "error", duration, str(e))
        logger.error("Scheduled tombstone purge failed: %s", e)


def _forget_maintenance() -> tuple[list[str], list[str]]:
    """Each step runs even when an earlier one fails, so a bad tombstone log
    cannot hold back the trash auto-empty or the remote forgets."""
    from app.services.forget import engine
    from app.sync import tombstones

    steps = [
        ("migrated", lambda: tombstones.migrate_tombstones_to_registry(sync_dir=config.SYNC_DIR)),
        ("applied", engine.apply_remote),
    ]
    # Started purges are retried whatever the window; the window only adds the age-based empty.
    steps.append(("retried", lambda: len(engine.retry_started_purges())))
    if config.FORGET_TRASH_DAYS > 0:
        steps.append(("emptied", lambda: len(engine.empty_trash(older_than_days=config.FORGET_TRASH_DAYS))))
    done: list[str] = []
    errors: list[str] = []
    for name, step in steps:
        try:
            done.append(f"{name} {step()}")
        except Exception as e:
            log_swallowed_error("app.scheduler", e, context={"step": name})
            errors.append(f"{name}: {e}")
    return done, errors


async def _run_forget_maintenance() -> None:
    """Migrate legacy tombstones, apply forgets recorded on other machines (and
    retry hides that failed at trash time), and auto-empty the trash past
    FORGET_TRASH_DAYS."""
    start = time.time()
    done, errors = await asyncio.to_thread(_forget_maintenance)
    detail = "; ".join(done + errors)
    _log_execution("forget_maintenance", "error" if errors else "success", time.time() - start, detail)
    logger.info("Scheduled forget maintenance: %s", detail)


def _load_watched_folder_records() -> list[dict[str, Any]]:
    """Snapshot the watched-folders Redis store. Returns [] when the store is
    empty or unreachable so the scheduled scan can fall back to the legacy
    SCAN_PATHS behavior."""
    try:
        from app.routers.watched_folders import _list_folder_ids, _load_folder

        redis = get_redis()
        records: list[dict[str, Any]] = []
        for fid in _list_folder_ids(redis):
            rec = _load_folder(redis, fid)
            if rec is not None:
                records.append(rec)
        return records
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        return []


def _finalize_watched_folder_scan(
    folder_id: str, stats: dict[str, int], *, disable: bool,
) -> None:
    """Persist per-folder scan stats + timestamp; disable one-time-import
    folders after their scan so they don't rescan on the next cadence."""
    try:
        from app.routers.watched_folders import _load_folder, _save_folder

        redis = get_redis()
        rec = _load_folder(redis, folder_id)
        if rec is None:
            return
        rec["stats"] = stats
        rec["last_scanned_at"] = utcnow_iso()
        if disable:
            rec["enabled"] = False
        _save_folder(redis, folder_id, rec)
    except Exception as e:
        log_swallowed_error('app.scheduler', e)


async def _run_folder_scan() -> None:
    """Scheduled folder scan — ingests new files from the enabled watched
    folders in the store. When no folders are registered, falls back to the
    legacy SCAN_PATHS / ARCHIVE_PATH env configuration (the pre-store
    behavior). Folders created with ``import_mode="once"`` are scanned a
    single time and then disabled."""
    start = time.time()
    try:
        from app.services.folder_scanner import scan_folder, scan_vault

        total_ingested = 0
        total_skipped = 0
        total_errored = 0

        folders = _load_watched_folder_records()
        if folders:
            for rec in folders:
                if not rec.get("enabled", True):
                    continue
                path = rec.get("path", "")
                if not Path(path).is_dir():
                    logger.warning(f"Watched folder path not found: {path}")
                    continue
                ingested = skipped = errored = 0
                try:
                    # AF-048: thread the operator's quality/size caps into the
                    # watched-folders path too — previously only the legacy
                    # branch passed them, so watched folders silently used the
                    # scan_* defaults (0.4 / 50) regardless of config.
                    _scan_min_quality = getattr(config, "SCAN_MIN_QUALITY", 0.4)
                    _scan_max_file_mb = getattr(config, "SCAN_MAX_FILE_SIZE_MB", 50)
                    if rec.get("is_vault"):
                        scan_iter = scan_vault(
                            path,
                            rec.get("vault_config"),
                            exclude_patterns=set(rec.get("exclude_patterns") or []),
                            min_quality=_scan_min_quality,
                            max_file_size_mb=_scan_max_file_mb,
                        )
                    else:
                        scan_iter = scan_folder(
                            path,
                            exclude_patterns=set(rec.get("exclude_patterns") or []),
                            min_quality=_scan_min_quality,
                            max_file_size_mb=_scan_max_file_mb,
                        )
                    async for result in scan_iter:
                        if result.status == "ingested":
                            ingested += 1
                        elif result.status in ("duplicate", "low_quality", "skipped", "unsupported"):
                            skipped += 1
                        elif result.status == "error":
                            errored += 1
                except Exception as e:  # one bad folder must not abort the sweep
                    log_swallowed_error('app.scheduler', e)
                    errored += 1
                total_ingested += ingested
                total_skipped += skipped
                total_errored += errored
                _finalize_watched_folder_scan(
                    rec["id"],
                    {"ingested": ingested, "skipped": skipped, "errored": errored},
                    disable=rec.get("import_mode") == "once",
                )
        else:
            # Legacy behavior — no watched folders registered.
            scan_paths = config.SCAN_PATHS.split(":") if hasattr(config, "SCAN_PATHS") else [config.ARCHIVE_PATH]
            for path in scan_paths:
                if not Path(path).is_dir():
                    logger.warning(f"Scan path not found: {path}")
                    continue
                async for result in scan_folder(
                    path,
                    min_quality=getattr(config, "SCAN_MIN_QUALITY", 0.4),
                    max_file_size_mb=getattr(config, "SCAN_MAX_FILE_SIZE_MB", 50),
                ):
                    if result.status == "ingested":
                        total_ingested += 1
                    elif result.status in ("duplicate", "low_quality", "skipped"):
                        total_skipped += 1
                    elif result.status == "error":
                        total_errored += 1

        duration = time.time() - start
        detail = f"ingested={total_ingested} skipped={total_skipped} errored={total_errored}"
        _log_execution("folder_scan", "success", duration, detail)
        logger.info(f"Folder scan complete: {detail} ({duration:.1f}s)")
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        _log_execution("folder_scan", "error", time.time() - start, str(e))
        logger.error(f"Folder scan failed: {e}")


async def _run_email_poll() -> None:
    """Scheduled IMAP poll — ingest new unseen mail when a mailbox is configured.

    A no-op (logged "skipped") when no mailbox is configured, so the job is safe
    to register unconditionally. Dedup (processed-UID set) and circuit-breaking
    live in ``poll_email()``; this wrapper only drives the cadence + logging.
    """
    start = time.time()
    try:
        from app.data_sources.email_imap import poll_email

        result = await poll_email()
        duration = time.time() - start
        status = result.get("status", "")
        if status == "not_configured":
            _log_execution("email_poll", "skipped", duration, "no mailbox configured")
            return
        if status == "circuit_open":
            _log_execution("email_poll", "skipped", duration, "circuit open")
            return
        if status == "error":
            _log_execution("email_poll", "error", duration, str(result.get("error", "")))
            return
        detail = f"ingested={result.get('messages', 0)}"
        _log_execution("email_poll", "success", duration, detail)
        if result.get("messages"):
            logger.info("email_poll: %s in %.1fs", detail, duration)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        log_swallowed_error('app.scheduler', e)
        _log_execution("email_poll", "error", time.time() - start, str(e))
        logger.error("email_poll scheduled job failed: %s", e)


async def _run_ingest_recovery() -> None:
    """Phase O.1 — scan for stale pending Chroma chunks and heal them.

    Enqueues an ``IngestRecoveryJob`` via the processor queue when one is
    available on ``app.state``; otherwise calls the recovery service directly
    so the cron always runs even when the processor is not initialised.

    The job class is imported lazily inside the callback to prevent module-load
    races during startup (the scheduler is started before processor_queue is
    wired onto ``app.state``).
    """
    start = time.time()
    try:
        # Try to enqueue via the processor queue (preferred path).
        try:
            from app.main import app as _app  # type: ignore[import]  # FastAPI app
            queue = getattr(getattr(_app, "state", None), "processor_queue", None)
        except Exception as exc:
            log_swallowed_error('app.scheduler', exc)
            queue = None

        if queue is not None:
            # Lazy import to avoid circular imports at module load time.
            from app.processor.jobs.ingest_recovery import IngestRecoveryJob
            await _enqueue_periodic(queue, IngestRecoveryJob(), "ingest_recovery", start)
        else:
            # Fallback: run the recovery service directly. AF-003: group by
            # artifact_id (same as the processor job's grouped path) so this
            # fallback also rebuilds chunk_count as the real N, not 1.
            from app.services.ingest_recovery import (
                group_orphans_by_artifact,
                recover_artifact,
                scan_orphans,
            )
            orphans = await scan_orphans()
            groups = group_orphans_by_artifact(orphans)
            committed = purged = deferred = 0
            for group in groups.values():
                action = await recover_artifact(group)
                action_val = str(action.value) if hasattr(action, "value") else str(action)
                if action_val == "committed":
                    committed += 1
                elif action_val == "purged":
                    purged += 1
                else:
                    deferred += 1
            duration = time.time() - start
            detail = f"orphans={len(orphans)} committed={committed} purged={purged} deferred={deferred}"
            _log_execution("ingest_recovery", "success", duration, detail)
            logger.info("ingest_recovery (direct): %s in %.1fs", detail, duration)
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("ingest_recovery", "error", duration, str(e))
        logger.error("ingest_recovery scheduled job failed: %s", e)


def _classify_contradiction_row(
    row: Any, human_edit_cutoff_iso: str, max_failures: int,
) -> str | None:
    """Terminal outcome for one unresolved-contradiction entity, or None to refresh.

    Returns the stored needs-human reason when a refresh cannot or must not
    resolve it: a junk name (the enqueue gate would drop it silently), a
    human-edited summary inside its protection window, a refresh that already
    ran after the finding and wrote nothing, or one that keeps failing.
    """
    from app.processor.subscribers.wiki_refresh import is_junk_name_for_enqueue  # noqa: PLC0415

    name = row.get("name") or ""
    if name and is_junk_name_for_enqueue(str(name)):
        return "junk_entity_name"
    if (
        row.get("edited_by") == "user"
        and (row.get("summary_updated_at") or "") >= human_edit_cutoff_iso
    ):
        return "human_edit_protected"
    if int(row.get("failures") or 0) >= max_failures:
        return "refresh_failed"
    attempted_at = row.get("attempted_at")
    latest = row.get("latest_finding_at") or ""
    attempt_reason = row.get("attempt_reason")
    # A stamp with no stored reason explains nothing: parking on it yields the
    # useless "refresh_skipped:unknown". Force a refresh instead, so the next
    # run resolves it or parks it with a concrete reason.
    if attempted_at and attempted_at >= latest and attempt_reason:
        return f"refresh_skipped:{attempt_reason}"
    return None


async def _run_wiki_drift_lint() -> None:
    """Phase K2.4 — daily wiki contradiction resolver + summary backfill.

    Two passes, both surfaced as enqueued refreshes:

    1. **Unresolved contradictions** — entities where a
       :ContradictionFinding is newer than the summary (the SAME predicate
       /health counts, ``UNRESOLVED_CONTRADICTION_PREDICATE``). Each gets a
       terminal outcome: a forced sweep-origin refresh that regenerates the
       summary, or — when a refresh cannot or must not resolve it — a stored
       ``wiki_needs_human_reason`` that /health reports separately.
    2. **Summary backfill** — every ACTIVE entity (mention_count >=
       ``WIKI_ACTIVE_MIN_MENTIONS``, the threshold /health uses) with no
       summary, bounded by ``WIKI_BACKFILL_LIMIT`` per run.

    Contradictions are bounded by WIKI_DRIFT_LINT_LIMIT (default 50) per run.
    """
    import os
    start = time.time()
    try:
        from app.db.neo4j.wiki import (  # noqa: PLC0415
            NEEDS_HUMAN_PREDICATE,
            UNRESOLVED_CONTRADICTION_PREDICATE,
            mark_needs_human,
            summary_gap_breakdown,
        )
        from app.deps import get_neo4j  # noqa: PLC0415
        from app.processor.subscribers.wiki_refresh import (  # noqa: PLC0415
            HUMAN_EDIT_PROTECT_WINDOW_S,
            enqueue_refresh,
        )

        limit = int(os.environ.get("WIKI_DRIFT_LINT_LIMIT", "50"))
        backfill_limit = config.WIKI_BACKFILL_LIMIT
        threshold = int(config.WIKI_ACTIVE_MIN_MENTIONS)
        max_failures = config.WIKI_REFRESH_MAX_FAILURES
        backoff_days = int(os.environ.get("WIKI_REFRESH_SKIP_BACKOFF_DAYS", "7"))
        driver = get_neo4j()
        if driver is None:
            _log_execution("wiki_drift_lint", "skipped", time.time() - start, "neo4j unavailable")
            logger.warning("wiki_drift_lint: Neo4j unavailable, skipping")
            return

        now_utc = datetime.now(tz=timezone.utc)
        human_edit_cutoff = (
            now_utc - timedelta(seconds=HUMAN_EDIT_PROTECT_WINDOW_S)
        ).isoformat()

        def _scan() -> dict[str, Any]:
            with driver.session() as session:
                # Findings newer than the entity's summary, minus the ones
                # already parked for a human after that finding.
                contra_rows = session.run(
                    f"""
                    MATCH (e:Entity)-[:HAS_CONTRADICTION]->(f:ContradictionFinding)
                    WHERE {UNRESOLVED_CONTRADICTION_PREDICATE}
                      AND NOT {NEEDS_HUMAN_PREDICATE}
                    RETURN e.canonical_id AS slug,
                           e.name AS name,
                           e.summary_edited_by AS edited_by,
                           e.summary_updated_at AS summary_updated_at,
                           e.summary_attempted_at AS attempted_at,
                           e.summary_attempt_reason AS attempt_reason,
                           coalesce(e.summary_failures, 0) AS failures,
                           max(f.detected_at) AS latest_finding_at
                    ORDER BY latest_finding_at DESC
                    LIMIT $lim
                    """,
                    lim=limit,
                )
                contradiction_slugs: list[str] = []
                needs_human: list[tuple[str, str]] = []
                for r in contra_rows:
                    if not r.get("slug"):
                        continue
                    reason = _classify_contradiction_row(r, human_edit_cutoff, max_failures)
                    if reason:
                        needs_human.append((r["slug"], reason))
                    else:
                        contradiction_slugs.append(r["slug"])

                # Summary backfill: every ACTIVE entity (the threshold
                # /health uses) with no summary. Skips human-edit-protected
                # entities, entities with no artifact to summarise from, and
                # entities whose last attempt skipped inside the backoff
                # window — otherwise the same unsummarisable entities would
                # hold every run's budget (see mark_summary_attempt).
                gap_rows = session.run(
                    """
                    MATCH (e:Entity)
                    WHERE e.summary IS NULL
                      AND coalesce(e.mention_count, 0) >= $threshold
                      AND NOT (
                        e.summary_edited_by = 'user'
                        AND e.summary_updated_at >= $human_edit_cutoff
                      )
                      AND exists((:Artifact)-[:MENTIONS]->(e))
                      AND (e.summary_attempted_at IS NULL
                           OR e.summary_attempted_at < $attempt_cutoff)
                    RETURN e.canonical_id AS slug
                    ORDER BY e.mention_count DESC
                    LIMIT $lim
                    """,
                    threshold=threshold,
                    human_edit_cutoff=human_edit_cutoff,
                    attempt_cutoff=(now_utc - timedelta(days=backoff_days)).isoformat(),
                    lim=backfill_limit,
                )
                gap_slugs = [r["slug"] for r in gap_rows if r["slug"]]
                try:
                    breakdown = summary_gap_breakdown(
                        session, threshold,
                        (now_utc - timedelta(days=backoff_days)).isoformat(),
                    )
                except Exception as exc:  # noqa: BLE001 — reporting only
                    log_swallowed_error("app.scheduler.wiki_drift_lint.breakdown", exc)
                    breakdown = None

            return {
                "contradiction": contradiction_slugs,
                "gap": gap_slugs,
                "breakdown": breakdown,
                "needs_human": needs_human,
            }

        buckets = await asyncio.to_thread(_scan)
        forced = 0
        debounced = 0
        enqueue_failed = 0
        needs_human_marked = 0
        marked_at = datetime.now(tz=timezone.utc).isoformat()
        for slug, reason in buckets["needs_human"]:
            # Terminal outcome: stored reason, reported by /health separately.
            try:
                await asyncio.to_thread(mark_needs_human, driver, slug, reason, marked_at)
                needs_human_marked += 1
            except Exception as exc:  # noqa: BLE001 — one bad slug must not abort the batch
                enqueue_failed += 1
                log_swallowed_error(
                    "app.scheduler.wiki_drift_lint.mark_needs_human",
                    exc,
                    context={"slug": slug, "reason": reason},
                )
        for slug in buckets["contradiction"]:
            # Contradictions bypass debounce — fresh summary now.
            # origin="sweep": this IS the catch-up path, so it must not
            # defer to interactive demand or the live rolling-hour cap
            # (a deferral leaves the finding open until the next sweep).
            # WB-44: enqueue_refresh now raises on a genuine Redis failure
            # instead of swallowing it — catch per-slug so one bad slug
            # doesn't abort the rest of this batch, but count it so the
            # run's own status reflects it instead of reporting success.
            try:
                if enqueue_refresh(slug, force=True, origin="sweep"):
                    forced += 1
            except Exception as exc:  # noqa: BLE001 — one bad slug must not abort the batch
                enqueue_failed += 1
                log_swallowed_error(
                    "app.scheduler.wiki_drift_lint.enqueue_contradiction",
                    exc,
                    context={"slug": slug},
                )
        for slug in buckets["gap"]:
            try:
                if enqueue_refresh(slug, force=False, origin="sweep"):
                    debounced += 1
            except Exception as exc:  # noqa: BLE001 — one bad slug must not abort the batch
                enqueue_failed += 1
                log_swallowed_error(
                    "app.scheduler.wiki_drift_lint.enqueue_gap",
                    exc,
                    context={"slug": slug},
                )

        duration = time.time() - start
        detail = (
            f"contradictions={len(buckets['contradiction'])} forced={forced} "
            f"needs_human={needs_human_marked} "
            f"backfill picked={len(buckets['gap'])} enqueued={debounced} "
            f"failed={enqueue_failed} gaps={len(buckets['gap'])}"
        )
        bd = buckets.get("breakdown")
        if bd:
            by_reason = ",".join(f"{k}:{v}" for k, v in sorted(bd["backoff_by_reason"].items()))
            detail += (
                f" no_source={bd['no_source']} backoff={bd['backoff']}"
                f"[{by_reason}] eligible={bd['eligible']}"
            )
        if enqueue_failed:
            _log_execution("wiki_drift_lint", "error", duration, detail)
            logger.error("wiki_drift_lint: %s in %.1fs", detail, duration)
        else:
            _log_execution("wiki_drift_lint", "success", duration, detail)
            logger.info("wiki_drift_lint: %s in %.1fs", detail, duration)
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("wiki_drift_lint", "error", duration, str(e))
        logger.error("wiki_drift_lint failed: %s", e)


async def _run_wiki_stale_sweep() -> None:
    """Phase K1.4 — nightly wiki refresh sweep.

    Finds entities whose summary is overdue (``next_refresh_due < now()``)
    and enqueues ``WikiRefreshJob`` for the top-``WIKI_STALE_SWEEP_LIMIT``
    ranked by ``mention_count DESC``. Bounded to prevent a fresh corpus
    from melting the LOW priority queue.

    The wiki refresh job itself is the same code path used by the
    ingest-triggered enqueue (Phase K1.3); this sweep is the catch-all
    for entities whose ingest happened before K1.1 shipped, or whose
    debounce window expired without a new event.
    """
    import os
    start = time.time()
    try:
        from app.deps import get_neo4j  # noqa: PLC0415
        from app.processor.subscribers.wiki_refresh import (  # noqa: PLC0415
            HUMAN_EDIT_PROTECT_WINDOW_S,
            enqueue_refresh,
        )

        limit = int(os.environ.get("WIKI_STALE_SWEEP_LIMIT", "100"))
        driver = get_neo4j()
        if driver is None:
            _log_execution("wiki_stale_sweep", "skipped", time.time() - start, "neo4j unavailable")
            logger.warning("wiki_stale_sweep: Neo4j unavailable, skipping")
            return

        # 24h since-last-refresh matches what next_refresh_due represents
        # on the read path (wiki_pages._compute_next_refresh).
        cutoff_iso = (datetime.now(tz=timezone.utc) - timedelta(hours=24)).isoformat()

        # Retry window for entities whose last refresh produced no summary.
        # Long relative to the 24h staleness cutoff on purpose: re-running a
        # summary the corpus cannot support costs a full LLM call and yields
        # the same sentinel. 0 disables the backoff (every skip retried
        # nightly, the pre-2026-08-27 behaviour).
        backoff_days = int(os.environ.get("WIKI_REFRESH_SKIP_BACKOFF_DAYS", "7"))
        attempt_cutoff_iso = (
            datetime.now(tz=timezone.utc) - timedelta(days=backoff_days)
        ).isoformat()

        def _scan_with_cutoff() -> list[str]:
            with driver.session() as session:
                result = session.run(
                    """
                    MATCH (e:Entity)
                    WHERE (e.summary IS NULL
                       OR e.summary_updated_at IS NULL
                       OR e.summary_updated_at < $cutoff
                       // Raised by a live refresh that deferred to this sweep
                       // (WikiRefreshJob._mark_stale_for_sweep); cleared by the
                       // summary write that eventually lands.
                       OR e.summary_refresh_due = true)
                      AND NOT (
                        e.summary_edited_by = 'user'
                        AND e.summary_updated_at >= $human_edit_cutoff
                      )
                      // Skip entities with no artifact to summarise FROM.
                      // WikiRefreshJob returns skipped="no_source_artifacts"
                      // for these and writes nothing — including no new
                      // summary_updated_at — so they re-qualify every night
                      // and, ranked by mention_count, consume the whole
                      // nightly budget forever while refreshable entities
                      // starve. 3,188 of 5,520 entities were in this state.
                      // They become refreshable again the moment any artifact
                      // mentions them, via the ingest-triggered path.
                      AND exists((:Artifact)-[:MENTIONS]->(e))
                      // Same defect, one gate further down: an entity that
                      // HAS artifacts but whose excerpts cannot support a
                      // summary skips as insufficient_excerpts / no_chunks /
                      // empty_summary, writes nothing, and re-qualifies
                      // tomorrow. Measured 2026-08-27: 77 of that night's 88
                      // skips were the same entities as the night before
                      // (88%), each paying a max_tokens=1024 local LLM call
                      // that is the head-of-line block starving the four
                      // graph-pipeline stages — derive_domains waited 26 min
                      // behind this queue against a 600s budget, then ran in
                      // 4.4s. Meanwhile 2,407 entities were eligible and
                      // ~2,300 never got a turn.
                      //
                      // Back off on the recorded ATTEMPT rather than skipping
                      // such entities forever: new artifacts make an entity
                      // summarisable, and the ingest-triggered path does not
                      // consult this property, so real improvements still
                      // refresh immediately.
                      AND (e.summary_attempted_at IS NULL
                           OR e.summary_attempted_at < $attempt_cutoff)
                    RETURN e.canonical_id AS slug
                    ORDER BY coalesce(e.mention_count, 0) DESC
                    LIMIT $lim
                    """,
                    cutoff=cutoff_iso,
                    attempt_cutoff=attempt_cutoff_iso,
                    human_edit_cutoff=(
                        datetime.now(tz=timezone.utc)
                        - timedelta(seconds=HUMAN_EDIT_PROTECT_WINDOW_S)
                    ).isoformat(),
                    lim=limit,
                )
                return [row["slug"] for row in result if row["slug"]]

        slugs = await asyncio.to_thread(_scan_with_cutoff)
        enqueued = 0
        enqueue_failed = 0
        skipped_budget = 0
        wall_clock_s = config.WIKI_STALE_SWEEP_WALL_CLOCK_S
        for index, slug in enumerate(slugs):
            # Task 9: up to WIKI_STALE_SWEEP_LIMIT (100) candidates enqueued
            # with no wall-clock cap could run unbounded. Stop before
            # enqueueing more once the budget elapses — the un-enqueued
            # slugs' summary state is untouched, so they re-qualify tomorrow.
            if time.time() - start >= wall_clock_s:
                skipped_budget = len(slugs) - index
                logger.warning(
                    "wiki_stale_sweep: wall-clock budget %.0fs exceeded — "
                    "skipping %d remaining candidate(s)",
                    wall_clock_s, skipped_budget,
                )
                break
            # Force=False so per-entity debounce still applies; if the
            # subscriber already enqueued for this slug in the last
            # WIKI_REFRESH_DEBOUNCE_TTL seconds, the sweep skips it.
            # WB-44: enqueue_refresh now raises on a genuine Redis failure —
            # catch per-slug so one bad slug doesn't abort the rest of the
            # sweep the way the old swallow-and-continue behavior did, but
            # count it so the run's own status reflects it.
            # origin="sweep" (Task 3) exempts the resulting job from the
            # interactive-demand deferral and the live rolling-hour rate
            # limit — this IS the catch-up path those defer to.
            try:
                if enqueue_refresh(slug, force=False, origin="sweep"):
                    enqueued += 1
            except Exception as exc:  # noqa: BLE001 — one bad slug must not abort the batch
                enqueue_failed += 1
                log_swallowed_error(
                    "app.scheduler.wiki_stale_sweep.enqueue",
                    exc,
                    context={"slug": slug},
                )

        duration = time.time() - start
        detail = (
            f"candidates={len(slugs)} enqueued={enqueued} failed={enqueue_failed} "
            f"skipped_budget={skipped_budget} limit={limit}"
        )
        if enqueue_failed:
            _log_execution("wiki_stale_sweep", "error", duration, detail)
            logger.error("wiki_stale_sweep: %s in %.1fs", detail, duration)
        else:
            _log_execution("wiki_stale_sweep", "success", duration, detail)
            logger.info("wiki_stale_sweep: %s in %.1fs", detail, duration)
    except Exception as e:
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("wiki_stale_sweep", "error", duration, str(e))
        logger.error("wiki_stale_sweep failed: %s", e)


async def _run_config_recommender() -> None:
    """Cycle 3.2 — periodic evaluation of the recommendation registry.

    Mirrors :func:`_run_ingest_recovery` exactly: try enqueueing via
    the processor queue (preferred path), fall back to running the
    body directly when the queue isn't on ``app.state`` yet (early
    startup / lightweight mode).
    """
    start = time.time()
    try:
        try:
            from app.main import app as _app  # type: ignore[import]
            queue = getattr(getattr(_app, "state", None), "processor_queue", None)
        except Exception as exc:  # noqa: BLE001 — queue probe is best-effort
            log_swallowed_error("app.scheduler.config_recommender.queue_probe", exc)
            queue = None

        if queue is not None:
            from app.processor.jobs.config_recommender import ConfigRecommenderJob
            await _enqueue_periodic(queue, ConfigRecommenderJob(), "config_recommender", start)
        else:
            from app.deps import get_neo4j, get_redis
            from app.processor.jobs.config_recommender import run_recommender_sync

            try:
                driver = get_neo4j()
            except Exception as exc:  # noqa: BLE001 — direct-call fallback only
                log_swallowed_error("app.scheduler.config_recommender.get_neo4j", exc)
                driver = None
            try:
                redis_client = get_redis()
            except Exception as exc:  # noqa: BLE001 — direct-call fallback only
                log_swallowed_error("app.scheduler.config_recommender.get_redis", exc)
                redis_client = None
            meta = run_recommender_sync(driver, redis_client)
            duration = time.time() - start
            detail = (
                f"corpus={meta['corpus_size']} "
                f"writes={meta['recommendations_written']}"
            )
            _log_execution("config_recommender", "success", duration, detail)
            logger.info(
                "config_recommender (direct): %s in %.1fs", detail, duration,
            )
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("config_recommender", "error", duration, str(e))
        logger.error("config_recommender scheduled job failed: %s", e)


async def _run_k_program_metrics() -> None:
    """Phase S4 of the unified GA program — daily K-program metrics
    snapshot. Runs ``scripts/k_program_metrics.py --cron`` in-process so
    the output lands in ``tasks/<monday>-k-program-metrics.md`` and the
    operator inherits 14 days of timestamped rows without leaving the
    container.

    The script is process-isolated by design — it opens its own Neo4j
    and Redis drivers from the same env the MCP picked up. Running it
    in-process here keeps the scheduling consistent with the other
    K-program crons (wiki_stale_sweep, wiki_drift_lint).
    """
    start = time.time()
    try:
        import subprocess
        from pathlib import Path

        # Locate the repo root by looking for the script, rather than assuming a
        # fixed depth. `parents[3]` assumed the source layout
        # (src/mcp/app/scheduler.py); in the container the file is
        # /app/app/scheduler.py, which has only 3 parents — so this raised
        # IndexError *before* reaching the not-found guard below, failing the job
        # every midnight instead of skipping cleanly.
        here = Path(__file__).resolve()
        script = None
        for parent in here.parents:
            candidate = parent / "scripts" / "k_program_metrics.py"
            if candidate.exists():
                script = candidate
                break
        if script is None:
            _log_execution(
                "k_program_metrics", "skipped", time.time() - start, "script not present",
            )
            logger.info(
                "k_program_metrics script not present (host-side operator tool) "
                "— skipping scheduled run",
            )
            return
        # Use the same Python the container is running.
        import sys as _sys

        result = subprocess.run(
            [_sys.executable, str(script), "--cron"],
            cwd=str(script.parent.parent),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        duration = time.time() - start
        if result.returncode != 0:
            _log_execution(
                "k_program_metrics",
                "error",
                duration,
                result.stderr.strip().split("\n")[-1][:200],
            )
            logger.error(
                "k_program_metrics scheduled job failed (rc=%d): %s",
                result.returncode,
                result.stderr.strip()[-500:],
            )
            return
        # Successful run; stderr carries the human-readable path emit
        detail = result.stderr.strip().split("\n")[-1][:200] if result.stderr else ""
        _log_execution("k_program_metrics", "success", duration, detail)
        logger.info("k_program_metrics snapshot complete in %.1fs", duration)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("k_program_metrics", "error", duration, str(e))
        logger.error("k_program_metrics scheduled job failed: %s", e)


async def _run_retention_enforce() -> None:
    """Nightly per-source retention enforcement. Walks every
    (:Source) and applies its ``retention_policy``, purging artifacts
    that fall outside the policy window.
    """
    start = time.time()
    try:
        from app.services.retention import enforce_all_retention

        summary = enforce_all_retention()
        duration = time.time() - start
        _log_execution(
            "retention_enforce",
            "success",
            duration,
            f"purged={summary.get('total_purged', 0)}",
        )
        logger.info(
            "retention_enforce complete: %d artifacts purged in %.1fs",
            summary.get("total_purged", 0),
            duration,
        )
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("retention_enforce", "error", duration, str(e))
        logger.error("retention_enforce scheduled job failed: %s", e)


async def _run_knowledge_stats_snapshot() -> None:
    """Daily Knowledge Stats snapshot for sparkline rendering.
    Writes one :KnowledgeStatsSnapshot node per day; idempotent
    re-runs overwrite the same day's payload via MERGE.
    """
    start = time.time()
    try:
        from app.db.neo4j.stats import fetch_current_stats, write_stats_snapshot
        from app.deps import get_neo4j

        driver = get_neo4j()
        # Synchronous driver calls; keep them off the scheduler's event loop.
        snapshot = await asyncio.to_thread(fetch_current_stats, driver)
        await asyncio.to_thread(write_stats_snapshot, driver, snapshot)
        duration = time.time() - start
        artifacts = snapshot.get("nodes", {}).get("artifacts", 0)
        _log_execution(
            "knowledge_stats_snapshot",
            "success",
            duration,
            f"artifacts={artifacts}",
        )
        logger.info("knowledge_stats_snapshot complete: artifacts=%d in %.1fs", artifacts, duration)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("knowledge_stats_snapshot", "error", duration, str(e))
        logger.error("knowledge_stats_snapshot scheduled job failed: %s", e)


async def _run_model_auto_update() -> None:
    """Adopt the latest in-family model for every role from the OpenRouter
    catalog (gated by MODEL_AUTO_UPDATE_ENABLED). Same-family + must-exist
    bounds the drift; the change applies on the next Bifrost restart."""
    start = time.time()
    try:
        from app.routers.models import apply_latest_assignments

        outcome = await apply_latest_assignments()
        applied = outcome.get("applied", [])
        tier_updates = outcome.get("tier_updates", [])
        duration = time.time() - start
        _log_execution(
            "model_auto_update",
            "success",
            duration,
            f"applied={len(applied)} tiers={len(tier_updates)}",
        )
        if applied:
            logger.info(
                "model_auto_update: %d role(s) updated to latest in-family", len(applied)
            )
        if tier_updates:
            logger.info(
                "model_auto_update: %d smart-router tier id(s) refreshed", len(tier_updates)
            )
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("model_auto_update", "error", duration, str(e))
        logger.error("model_auto_update scheduled job failed: %s", e)


async def _run_community_refresh() -> None:
    """Weekly Leiden community re-detection + summary refresh (graph/atlas).

    Re-clusters the entity graph (GDS Leiden — cheap), rewrites Community nodes,
    IN_COMMUNITY edges, and the scalar Entity.community_id the renderers read,
    then summarizes communities lacking a summary (skip-existing bounds the
    single-GPU LLM cost). Gated via SCHEDULE_COMMUNITY_REFRESH.
    """
    start = time.time()
    try:
        from app.db.neo4j.community_detection import detect_communities
        from app.db.neo4j.community_summaries import summarize_communities
        from app.deps import get_chroma, get_neo4j

        driver = get_neo4j()
        if driver is None:
            _log_execution("community_refresh", "skipped", time.time() - start, "neo4j unavailable")
            return
        det = await asyncio.to_thread(detect_communities, driver)
        _summary_cap = int(getattr(config, "COMMUNITY_SUMMARY_MAX_PER_RUN", 200)) or None
        summ = await summarize_communities(driver, get_chroma(), max_communities=_summary_cap)
        # CL-6/AF-035: the weekly re-clustering rewrites Entity.community_id that
        # the emb3d serving cache embeds — bust it on completion so the graph
        # renderers don't serve the prior partition for up to 24 h. Previously
        # only the MANUAL trigger path busted; the scheduled cron never did.
        _bust_job_caches("community_refresh")
        duration = time.time() - start
        detail = (
            f"edges={det.get('edges', det.get('skipped', '?'))} "
            f"summarised={summ.get('summarised', '?')}"
        )
        _log_execution("community_refresh", "success", duration, detail)
        logger.info("community_refresh: %s in %.1fs", detail, duration)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("community_refresh", "error", duration, str(e))
        logger.error("community_refresh scheduled job failed: %s", e)


async def _run_compute_entity_embeddings() -> None:
    """Nightly per-entity embedding compute (mean-pool mention chunk vectors).

    First stage of the AF-013 graph pipeline (_run_graph_pipeline_chain) so
    semantic kNN edges and layout both pick up fresh embeddings. Also
    registered standalone, paused, for manual per-stage triggers (Task 9). AF-013:
    when queued, blocks on the job's own completion (bounded by
    _STAGE_COMPLETION_TIMEOUT_S) so a stall or failure is logged instead of
    silently outliving the window before the chain's next stage starts.
    """
    start = time.time()
    try:
        from app.processor.jobs.compute_entity_embeddings import ComputeEntityEmbeddingsJob  # noqa: PLC0415

        try:
            from app.main import app as _app  # type: ignore[import]
            queue = getattr(getattr(_app, "state", None), "processor_queue", None)
        except Exception as exc:
            log_swallowed_error('app.scheduler', exc)
            queue = None

        job = ComputeEntityEmbeddingsJob()
        if queue is not None:
            await _enqueue_and_await_completion(queue, job, "compute_entity_embeddings", start)
        else:
            async def _noop(_pct: float) -> None:
                return None

            result = await job.run(_noop)
            _log_execution(
                "compute_entity_embeddings",
                "success",
                time.time() - start,
                f"written={result.metadata.get('written', 0)} skipped={result.metadata.get('skipped', 0)}",
            )
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("compute_entity_embeddings", "error", duration, str(e))
        logger.error("compute_entity_embeddings scheduled job failed: %s", e)


async def _run_build_similarity_edges() -> None:
    """Nightly SIMILAR_TO kNN edge materialisation.

    Second stage of the AF-013 graph pipeline (_run_graph_pipeline_chain),
    between compute_entity_embeddings and compute_umap_3d, so the force
    layout springs pick up fresh semantic edges. Gated via SEMANTIC_EDGE_ENABLED
    (SCHEDULE_BUILD_SIMILARITY_EDGES only gates its standalone, paused,
    manual-trigger registration — Task 9). Best-effort — failure is logged
    but does not block compute_umap_3d.
    """
    if not config.SEMANTIC_EDGE_ENABLED:
        _log_execution("build_similarity_edges", "skipped", 0.0, "disabled")
        return

    start = time.time()
    try:
        from app.db.neo4j.semantic_edges import build_similarity_edges
        from app.deps import get_neo4j

        driver = get_neo4j()
        if driver is None:
            _log_execution("build_similarity_edges", "skipped", time.time() - start, "neo4j unavailable")
            return

        result = await asyncio.to_thread(
            build_similarity_edges,
            driver,
            k=config.SEMANTIC_EDGE_K,
            threshold=config.SEMANTIC_EDGE_THRESHOLD,
        )
        duration = time.time() - start
        detail = (
            f"edges_created={result.get('edges_created', '?')} "
            f"entities={result.get('entities_with_embeddings', '?')}"
        )
        _log_execution("build_similarity_edges", "success", duration, detail)
        logger.info("build_similarity_edges: %s in %.1fs", detail, duration)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("build_similarity_edges", "error", duration, str(e))
        logger.error("build_similarity_edges scheduled job failed: %s", e)


async def _run_compute_umap_3d() -> None:
    """Nightly Constellation 3D-coordinate compute.

    Enqueues ComputeUmap3DJob via the processor queue when available, else runs
    it directly (mirrors _run_ingest_recovery). Emits the deterministic fallback
    layout today (no umap dependency); coords key off community_id so the
    Constellation/atlas view renders. Third stage of the AF-013 graph pipeline
    (_run_graph_pipeline_chain). AF-013: when queued, blocks on the job's own
    completion so a stall/failure is logged before the chain's next stage
    (compute_trust_state) starts.
    """
    start = time.time()
    try:
        from app.processor.jobs.compute_umap_3d import ComputeUmap3DJob

        try:
            from app.main import app as _app  # type: ignore[import]
            queue = getattr(getattr(_app, "state", None), "processor_queue", None)
        except Exception as exc:
            log_swallowed_error('app.scheduler', exc)
            queue = None

        job = ComputeUmap3DJob()
        if queue is not None:
            await _enqueue_and_await_completion(queue, job, "compute_umap_3d", start)
        else:
            async def _noop(_pct: float) -> None:
                return None

            await job.run(_noop)
            _log_execution("compute_umap_3d", "success", time.time() - start)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("compute_umap_3d", "error", duration, str(e))
        logger.error("compute_umap_3d scheduled job failed: %s", e)


async def _run_compute_trust_state() -> None:
    """Nightly Entity.trust_state derivation from VerificationReport evidence.

    Fourth stage of the AF-013 graph pipeline (_run_graph_pipeline_chain),
    after compute_umap_3d, so trust_state is fresh when Constellation renders.
    AF-013: when queued, blocks on the job's own completion so a stall/failure
    is logged before the chain's next stage (derive_domains) starts.
    """
    start = time.time()
    try:
        from app.processor.jobs.compute_trust_state import ComputeTrustStateJob  # noqa: PLC0415

        try:
            from app.main import app as _app  # type: ignore[import]
            queue = getattr(getattr(_app, "state", None), "processor_queue", None)
        except Exception as exc:
            log_swallowed_error('app.scheduler', exc)
            queue = None

        job = ComputeTrustStateJob()
        if queue is not None:
            await _enqueue_and_await_completion(queue, job, "compute_trust_state", start)
        else:
            async def _noop(_pct: float) -> None:
                return None

            result = await job.run(_noop)
            dist = result.metadata.get("distribution", {})
            _log_execution(
                "compute_trust_state",
                "success",
                time.time() - start,
                f"written={result.metadata.get('written', 0)} dist={dist}",
            )
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("compute_trust_state", "error", duration, str(e))
        logger.error("compute_trust_state scheduled job failed: %s", e)


async def _run_derive_domains() -> None:
    """Nightly Entity.primary_domain derivation from artifact MENTIONS.

    Fifth and final stage of the AF-013 graph pipeline
    (_run_graph_pipeline_chain), after compute_trust_state, so
    primary_domain is fresh when graph surfaces render. (Task 9: previously
    ran standalone even when SCHEDULE_COMPUTE_UMAP_3D was empty — now runs
    as part of the chain regardless of the other stages' own SCHEDULE_*
    settings, which gate only their standalone manual-trigger registration.)
    AF-013: when queued, blocks on the job's own completion so a stall/failure
    is logged rather than silent.
    """
    start = time.time()
    try:
        from app.processor.jobs.derive_domains import DeriveDomainsJob  # noqa: PLC0415

        try:
            from app.main import app as _app  # type: ignore[import]
            queue = getattr(getattr(_app, "state", None), "processor_queue", None)
        except Exception as exc:
            log_swallowed_error('app.scheduler', exc)
            queue = None

        job = DeriveDomainsJob()
        if queue is not None:
            await _enqueue_and_await_completion(queue, job, "derive_domains", start)
        else:
            async def _noop(_pct: float) -> None:
                return None

            result = await job.run(_noop)
            _log_execution(
                "derive_domains",
                "success",
                time.time() - start,
                f"written={result.metadata.get('written', 0)} "
                f"orphans_cleared={result.metadata.get('orphans_cleared', 0)}",
            )
        # CL-6/AF-036: the emb3d serving-cache bust now lives INSIDE
        # DeriveDomainsJob (self-bust ON COMPLETION), so it fires for the queue
        # path (worker runs the job minutes after this enqueue) as well as the
        # direct run above — the old enqueue-time _bust_job_caches here busted
        # BEFORE the job ran, re-warming stale pre-derivation data. Removed.
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("derive_domains", "error", duration, str(e))
        logger.error("derive_domains scheduled job failed: %s", e)


# Task 9: the five stages above used to be registered on their own fixed
# crons (15/22/30/31/32 past the hour), racing each predecessor's completion
# whenever it overran its window (compute_umap_3d's serial community-summary
# batch, see COMMUNITY_SUMMARY_WALL_CLOCK_S, was the worst offender — 40min-3h
# on this host against a 600s stage window). Each _run_* function above
# already blocks on its own terminal state (_enqueue_and_await_completion) or
# runs synchronously in-process (build_similarity_edges), so simply awaiting
# them in order is sufficient: stage N+1 can never start before stage N
# reaches a terminal state or its own _STAGE_COMPLETION_TIMEOUT_S fires.
# Registered once, on the first stage's cron — see start_scheduler().
#
# Each stage keeps its own SCHEDULE_* setting as its on/off switch: the cron
# expression no longer decides WHEN a chained stage runs, but an empty value
# still means "disabled", the same contract every other scheduled job honours.
# (job id, SCHEDULE_* setting, default cron, coroutine)
_GRAPH_PIPELINE_STAGES = (
    ("compute_entity_embeddings", "SCHEDULE_COMPUTE_ENTITY_EMBEDDINGS", "15 3 * * *",
     _run_compute_entity_embeddings),
    ("build_similarity_edges", "SCHEDULE_BUILD_SIMILARITY_EDGES", "22 3 * * *",
     _run_build_similarity_edges),
    ("compute_umap_3d", "SCHEDULE_COMPUTE_UMAP_3D", "30 3 * * *",
     _run_compute_umap_3d),
    ("compute_trust_state", "SCHEDULE_COMPUTE_TRUST_STATE", "31 3 * * *",
     _run_compute_trust_state),
    ("derive_domains", "SCHEDULE_DERIVE_DOMAINS", "32 3 * * *",
     _run_derive_domains),
)


async def _run_graph_pipeline_chain() -> None:
    """Run the AF-013 graph-pipeline stages back-to-back, in order, skipping
    any stage whose own SCHEDULE_* setting an operator has emptied."""
    for job_name, setting, default, stage in _GRAPH_PIPELINE_STAGES:
        if not getattr(config, setting, default):
            logger.info(
                "graph_pipeline: %s disabled (%s is empty) — skipping", job_name, setting,
            )
            continue
        await stage()


async def _run_backfill_enrichment() -> None:
    """Phase 5.3 Track A — enrich tags + sub_category on bare artifacts.

    Gated by ``CERID_BACKFILL_ENRICHMENT_ENABLED`` (operator opt-in — the job
    runs the classifier per artifact). Metadata-only: never changes domain,
    so conversations are enriched in place. Self-idles once the backlog
    drains (scan returns 0).
    """
    start = time.time()
    try:
        from app.processor.jobs.backfill_enrichment import BackfillEnrichmentJob  # noqa: PLC0415

        try:
            from app.main import app as _app  # type: ignore[import]
            queue = getattr(getattr(_app, "state", None), "processor_queue", None)
        except Exception as exc:
            log_swallowed_error('app.scheduler', exc)
            queue = None

        job = BackfillEnrichmentJob()
        if queue is not None:
            await _enqueue_periodic(queue, job, "backfill_enrichment", start)
        else:
            async def _noop(_pct: float) -> None:
                return None

            result = await job.run(_noop)
            _log_execution(
                "backfill_enrichment", "success", time.time() - start,
                f"enriched={result.metadata.get('enriched', 0)} "
                f"scanned={result.metadata.get('scanned', 0)}",
            )
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        _log_execution("backfill_enrichment", "error", time.time() - start, str(e))
        logger.error("backfill_enrichment scheduled job failed: %s", e)


async def _run_memory_consolidation_sweep() -> None:
    """Weekly SAFE memory archival sweep — archival only, no LLM re-abstraction.

    Calls archive_old_memories (cheap, no LLM): marks old conversation memories
    archived/deprioritized. Per research, continuous aggressive LLM consolidation
    degrades utility below baseline, so supersession stays write-time + explicit;
    this scheduled path does only the safe archival. Gated via
    SCHEDULE_MEMORY_CONSOLIDATION.
    """
    start = time.time()
    try:
        from app.deps import get_neo4j
        from core.agents.memory import archive_old_memories

        driver = get_neo4j()
        if driver is None:
            _log_execution(
                "memory_consolidation_sweep", "skipped", time.time() - start, "neo4j unavailable",
            )
            return
        res = await archive_old_memories(driver)
        duration = time.time() - start
        detail = f"archived={res.get('archived_count', '?')}"
        _log_execution("memory_consolidation_sweep", "success", duration, detail)
        logger.info("memory_consolidation_sweep: %s in %.1fs", detail, duration)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        log_swallowed_error('app.scheduler', e)
        duration = time.time() - start
        _log_execution("memory_consolidation_sweep", "error", duration, str(e))
        logger.error("memory_consolidation_sweep scheduled job failed: %s", e)


async def _run_session_summaries() -> None:
    """Phase E (bi-temporal memory plan) — once-per-session summarization scan.

    Finds conversations idle >= SESSION_SUMMARY_IDLE_MIN (default 30) minutes
    with no session-summary artifact yet, or with one marked stale because a
    memory it summarized was superseded or forgotten, and enqueues a SessionSummaryJob per
    conversation (bounded by SESSION_SUMMARY_SCAN_LIMIT, default 20;
    ``enqueue_session_summary_job`` collapses duplicates via enqueue_if_absent).

    DARK behind ENABLE_SESSION_SUMMARIZATION (default OFF): with the flag off
    the scan returns immediately, so the registered cron is a no-op. Idle proxy:
    the :Conversation node carries no last-activity timestamp, so the newest
    non-summary EXTRACTED_FROM artifact's ``ingested_at`` stands in for it.
    """
    import os

    start = time.time()
    from config.features import ENABLE_SESSION_SUMMARIZATION

    if not ENABLE_SESSION_SUMMARIZATION:
        return  # dark by default — no-op until the Phase E gate flips

    try:
        from app.processor.jobs.session_summary import enqueue_session_summary_job

        driver = get_neo4j()
        if driver is None:
            _log_execution("session_summaries", "skipped", time.time() - start, "neo4j unavailable")
            return

        idle_min = int(os.environ.get("SESSION_SUMMARY_IDLE_MIN", "30"))
        cap = int(os.environ.get("SESSION_SUMMARY_SCAN_LIMIT", "20"))
        cutoff = (
            datetime.now(tz=timezone.utc) - timedelta(minutes=idle_min)
        ).isoformat()

        def _scan() -> list[str]:
            with driver.session() as session:
                rows = session.run(
                    """
                    MATCH (a:Artifact)-[:EXTRACTED_FROM]->(c:Conversation)
                    WHERE coalesce(a.memory_scope, '') <> 'session_summary'
                      AND coalesce(a.archived, false) = false
                    WITH c, max(a.ingested_at) AS last_activity
                    WHERE last_activity < $cutoff
                    OPTIONAL MATCH (s:Artifact)-[:EXTRACTED_FROM]->(c)
                      WHERE s.memory_scope = 'session_summary' AND coalesce(s.archived, false) = false
                    WITH c, last_activity, collect(s) AS summaries
                    WHERE size(summaries) = 0
                       OR any(x IN summaries WHERE coalesce(x.summary_stale, false))
                    RETURN c.id AS cid
                    ORDER BY last_activity ASC
                    LIMIT $cap
                    """,
                    cutoff=cutoff,
                    cap=cap,
                )
                return [r["cid"] for r in rows if r["cid"]]

        cids = await asyncio.to_thread(_scan)
        enqueued = 0
        for cid in cids:
            if enqueue_session_summary_job(cid) is not None:
                enqueued += 1

        duration = time.time() - start
        detail = f"idle_conversations={len(cids)} enqueued={enqueued} limit={cap}"
        _log_execution("session_summaries", "success", duration, detail)
        if enqueued:
            logger.info("session_summaries: %s in %.1fs", detail, duration)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("session_summaries", "error", duration, str(e))
        logger.error("session_summaries scheduled job failed: %s", e)


# AF-019: entries were ingested one at a time (each ingest_content call awaited
# in turn), so a run draining WEBHOOK_DRAIN_MAX_PER_RUN entries paid their
# combined latency serially. Bounded by the same concurrency budget as the
# rest of ingestion (config.INGEST_CONCURRENCY) rather than a new knob.
_webhook_drain_semaphore = LoopLocal(lambda: asyncio.Semaphore(config.INGEST_CONCURRENCY))


async def _drain_webhook_entry(
    source_id: str, domain: str, raw: str,
) -> tuple[int, int, str | None]:
    """Ingest one drained webhook entry under the shared concurrency limit.

    Returns ``(ingested_count, failed_count, deadletter_raw)`` — ``deadletter_raw``
    is the original payload when it should be pushed to the deadletter list,
    else ``None``. Never raises: a poison entry is isolated, not propagated.
    """
    import json as _json

    from app.services.ingestion import ingest_content

    async with _webhook_drain_semaphore.get():
        try:
            entry = _json.loads(raw)
            arts = entry.get("normalized") or [
                {"content": _json.dumps(entry.get("payload", {})), "title": "webhook payload"}
            ]
            ingested = 0
            for art in arts:
                content = (art.get("content") or "").strip()
                if not content:
                    continue
                meta = {
                    "source_id": source_id,
                    "source_type": "webhook",
                    "title": art.get("title", ""),
                    "url": art.get("url", ""),
                }
                # ingest_content is sync + dedup-safe (content-hash), so a
                # re-delivery is idempotent.
                await asyncio.to_thread(
                    ingest_content, content=content, domain=domain, metadata=meta,
                )
                ingested += 1
            return ingested, 0, None
        except Exception as exc:  # noqa: BLE001 — isolate poison entries
            log_swallowed_error("app.scheduler.webhook_drain.ingest", exc)
            return 0, 1, raw


async def _run_webhook_drain() -> None:
    """Consume cerid:webhook_inbox:* and route entries into the KB.

    The webhook receiver (POST /sdk/v1/ingest/webhook/{token}) verifies the
    token + HMAC, normalizes via the adapter recipe, rpush'es onto
    cerid:webhook_inbox:{source_id}, and returns 202 — but nothing consumed that
    list, so every webhook payload was accepted then stranded. This is that
    consumer. Per entry: LPOP → ingest_content (dedup-safe, bounded-concurrency
    via _webhook_drain_semaphore) → on failure move to
    cerid:webhook_deadletter:{source_id} so one poison entry can't loop forever
    or stall the source. Bounded per run. Gated via SCHEDULE_WEBHOOK_DRAIN.

    A Source that is gone (driver up, ``get_source`` returns None) is not
    ingested: the inbox key is deleted. There is no silent ``general``
    fallback for a missing node. If the driver is unavailable or the lookup
    raises, the list is left in place — an outage must not drop payloads.
    """
    start = time.time()
    try:
        rc = get_redis()
        if rc is None:
            _log_execution("webhook_drain", "skipped", time.time() - start, "redis unavailable")
            return
        driver = get_neo4j()
        if driver is None:
            # Can't tell a deleted source from an outage. Leave every inbox.
            _log_execution("webhook_drain", "skipped", time.time() - start, "neo4j unavailable")
            return
        max_per_run = int(getattr(config, "WEBHOOK_DRAIN_MAX_PER_RUN", 200))
        keys = [
            k.decode() if isinstance(k, bytes) else k
            for k in rc.scan_iter(match="cerid:webhook_inbox:*", count=100)
        ]
        drained = 0  # AF-019: drained is the GLOBAL per-run bound
        dropped_missing = 0
        pending: list[asyncio.Task[tuple[int, int, str | None]]] = []
        pending_source_ids: list[str] = []
        for key in keys:
            if drained >= max_per_run:  # AF-019: cap across ALL matched keys, not per-key
                break
            source_id = key.rsplit(":", 1)[-1]
            # Confirm the Source before any LPOP. create_source never sets a
            # top-level s.domain; the target lives in the JSON config, which
            # source_poll already reads. A missing node is not domain
            # "general" — that fallback used to ingest payloads after delete.
            try:
                from app.db.neo4j.sources import get_source

                src = get_source(driver, source_id)
            except Exception as exc:  # noqa: BLE001 — outage must not drop the inbox
                log_swallowed_error("app.scheduler.webhook_drain.domain", exc)
                continue
            if src is None:
                logger.warning(
                    "webhook_drain: no Source for %s; dropping inbox without ingest",
                    source_id,
                )
                try:
                    rc.delete(key)
                except Exception as exc:  # noqa: BLE001 — leave the list if Redis refuses
                    log_swallowed_error("app.scheduler.webhook_drain.drop_missing_source", exc)
                else:
                    dropped_missing += 1
                continue
            domain = "general"
            cfg = src.get("config") if isinstance(src, dict) else None
            if not isinstance(cfg, dict):
                cfg = {}
            chosen = cfg.get("domain") or (src.get("domain") if isinstance(src, dict) else None) or "general"
            if isinstance(chosen, str) and chosen.strip():
                domain = chosen.strip()
            while drained < max_per_run:
                raw = rc.lpop(key)
                if raw is None:
                    break
                drained += 1
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                pending.append(asyncio.ensure_future(_drain_webhook_entry(source_id, domain, raw)))
                pending_source_ids.append(source_id)

        ingested = failed = 0
        if pending:
            results = await asyncio.gather(*pending, return_exceptions=True)
            for source_id, result in zip(pending_source_ids, results, strict=True):
                if isinstance(result, BaseException):
                    failed += 1
                    log_swallowed_error("app.scheduler.webhook_drain.task", result)
                    continue
                entry_ingested, entry_failed, deadletter_raw = result
                ingested += entry_ingested
                failed += entry_failed
                if deadletter_raw is not None:
                    try:
                        rc.rpush(f"cerid:webhook_deadletter:{source_id}", deadletter_raw)
                    except Exception as dlx:  # noqa: BLE001
                        log_swallowed_error("app.scheduler.webhook_drain.deadletter", dlx)

        duration = time.time() - start
        detail = f"keys={len(keys)} ingested={ingested} failed={failed} drained={drained}/{max_per_run}"
        if dropped_missing:
            detail += f" dropped_missing={dropped_missing}"
        # AF-019: a run that drained entries but ingested nothing, or that hit
        # any failure, is not "success" — the prior unconditional success log
        # hid poisoned/empty drains from observability.
        if failed and ingested:
            status = "partial"
        elif failed or (drained and not ingested):
            status = "error"
        else:
            status = "success"
        _log_execution("webhook_drain", status, duration, detail)
        if ingested or failed:
            logger.info("webhook_drain: %s in %.1fs", detail, duration)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("webhook_drain", "error", duration, str(e))
        logger.error("webhook_drain scheduled job failed: %s", e)


# apple_reminders is NOT pollable: its container-side SourceConnector was
# removed (the Linux MCP container can never run the ceridreminders helper);
# it now ingests through the desktop app like the other Apple bridge kinds.
_POLLABLE_KINDS: tuple[SourceKind, ...] = (
    "rss",
    "url_watch",
    "apple_mail",
)


def _publish_source_activity(rc, event) -> None:
    """Publish a SourceArtifactEvent to the Redis pubsub channel the
    ``/observability/source-activity`` SSE endpoint subscribes to.

    Best-effort: a publish failure must never interrupt the poll loop that
    is actually responsible for ingesting the artifact.
    """
    import json as _json

    from core.ingest.sources.base import SOURCE_ACTIVITY_CHANNEL

    try:
        rc.publish(
            SOURCE_ACTIVITY_CHANNEL,
            _json.dumps({
                "type": "artifact",
                "source_id": event.source_id,
                "artifact_id": event.artifact_id,
                "elapsed_ms": event.elapsed_ms,
                "title": event.title,
                "domain": event.domain,
            }),
        )
    except Exception as exc:  # noqa: BLE001 — observability boundary, never blocks ingestion
        log_swallowed_error("app.scheduler.source_poll.publish_activity", exc)


async def _run_source_poll() -> None:
    """Drive SourceConnector.fetch_since for active pollable sources on a cadence.

    The missing spine of incremental connector ingestion: for each connected
    rss/url_watch source it reads the sync cursor, async-iterates fetch_since
    (which fetches the feed, ingests each new entry via the DI ingest sink, and
    yields a per-artifact event), and persists event.cursor_after after EACH
    ingested artifact — so the cursor only advances past committed work
    (crash-safe at-least-once resume; ingest_content dedups re-delivery).
    Bounded per source. Gated via SCHEDULE_SOURCE_POLL.
    """
    start = time.time()
    try:
        import core.ingest.sources.connectors as _conns  # noqa: F401 — side-effect: registers connectors
        from app.db.neo4j.sources import list_sources
        from app.services.sync_cursor import get_cursor, set_cursor
        from core.ingest.sources.registry import get_connector

        rc = get_redis()
        driver = get_neo4j()
        if driver is None:
            _log_execution("source_poll", "skipped", time.time() - start, "neo4j unavailable")
            return
        max_arts = int(getattr(config, "SOURCE_POLL_MAX_ARTIFACTS_PER_SOURCE", 50))
        polled = ingested = 0
        from config.features import is_tier_met
        from core.ingest.sources.kinds import KIND_TIER

        for kind in _POLLABLE_KINDS:
            # Gate per KIND, not per job: rss and url_watch are core and must
            # keep polling. `apple_mail` is Pro and had NO check here at all —
            # unlike _run_daily_digest and _run_inbox_triage, which both gate
            # before doing any work. This job is registered unconditionally at
            # */15, so a community install with such a source on record kept
            # ingesting mail indefinitely. POST /sources now refuses to create
            # them, but that does nothing for sources created before that
            # landed, which is exactly the population this loop walks.
            if KIND_TIER.get(kind) == "pro" and not is_tier_met("pro"):
                logger.debug("source_poll: skipping %s — requires Pro", kind)
                continue
            connector = get_connector(kind)
            if connector is None:
                continue
            for src in list_sources(driver, kind=kind):
                status = src.get("status")
                if status and status != "connected":
                    continue  # skip paused / error / needs_auth
                source_id = src.get("id")
                if not source_id:
                    continue
                cfg = dict(src.get("config") or {})
                cfg.setdefault("domain", src.get("domain", "general"))
                cursor = get_cursor(rc, driver, source_id)
                polled += 1
                n = 0
                try:
                    async for event in connector.fetch_since(source_id, cursor, cfg):
                        # Persist after each committed artifact — crash-safe.
                        set_cursor(rc, driver, source_id, event.cursor_after)
                        ingested += 1
                        n += 1
                        _publish_source_activity(rc, event)
                        if n >= max_arts:
                            break
                except Exception as exc:  # noqa: BLE001 — one source's failure mustn't stop the sweep
                    log_swallowed_error("app.scheduler.source_poll.fetch", exc)
        duration = time.time() - start
        detail = f"polled={polled} ingested={ingested}"
        # AF-021: polled>0 with ingested==0 is not distinguishable from a healthy
        # "nothing new" run if we always log "success" — it's also what an
        # unwired ingest sink or a fully-swallowed fetch_since failure looks
        # like, indefinitely. Report a non-success status so that case is
        # visible instead of blending into every genuinely quiet poll.
        status = "empty" if polled and not ingested else "success"
        _log_execution("source_poll", status, duration, detail)
        if ingested:
            logger.info("source_poll: %s in %.1fs", detail, duration)
    except Exception as e:  # noqa: BLE001 — scheduler error surface
        duration = time.time() - start
        _log_execution("source_poll", "error", duration, str(e))
        logger.error("source_poll scheduled job failed: %s", e)


def _automation_schedule(name: str, env_default: str) -> str:
    """Effective cron for a Pro automation: operator override, else env.

    ``utils.pro_automations.get_schedule`` already resolves
    Redis-override -> env -> default; the scheduler simply never called it, so
    ``PUT /settings/pro-automations/{name}`` persisted a cadence that nothing
    read. Falls back to the env value if Redis is unreachable, so a cache
    outage cannot silently unschedule a customer's automation.
    """
    try:
        from utils.pro_automations import get_schedule
        return get_schedule(name)
    except Exception as exc:  # noqa: BLE001 — never block startup on this
        log_swallowed_error("app.scheduler.automation_schedule", exc)
        return env_default


def reschedule_automation(name: str) -> bool:
    """Apply a changed cadence to the RUNNING scheduler.

    Without this a cadence change would only take effect on the next restart,
    which is the same "returns 200, changes nothing" the stored-but-unread
    schedule already produced — just with a longer fuse. Returns False when
    there is no live scheduler or no such job, so the caller can say so.
    """
    if _scheduler is None:
        return False
    cron = _automation_schedule(name, "")
    try:
        if not cron:
            # Empty means disabled: drop the job rather than leaving the old
            # cadence running.
            if _scheduler.get_job(name):
                _scheduler.remove_job(name)
            return True
        if _scheduler.get_job(name) is None:
            return False
        _scheduler.reschedule_job(name, trigger=CronTrigger.from_crontab(cron))
        logger.info("automation %s rescheduled to %r", name, cron)
        return True
    except Exception as exc:  # noqa: BLE001 — a bad cron must not 500 the API
        log_swallowed_error("app.scheduler.reschedule_automation", exc)
        return False


# ---------------------------------------------------------------------------
# Manual job trigger ("if they want a refresh they get a refresh")
#
# trigger_job() runs a job out-of-band on the app's event loop and, once it
# completes, busts the serving caches that job feeds so the next read
# recomputes from fresh data (e.g. compute_umap_3d → the Constellation cache).
#
# The callable is resolved from the live scheduler's own job record
# (``job.func``) rather than a hand-maintained id→fn map — so every job the
# scheduler knows about is triggerable, including ones added by internal-build
# hooks, and the registry can never drift out of sync with the add_job() calls.
# ---------------------------------------------------------------------------

# Serving caches each job feeds. After a manual run we delete these key
# patterns so the next reader recomputes instead of serving the stale
# projection. Keep entries here only when the (job → cache) link is exact.
_JOB_CACHE_PATTERNS: dict[str, list[str]] = {
    "compute_umap_3d": ["cerid:graph:emb3d:*"],
    "community_refresh": ["cerid:graph:emb3d:*"],
    "config_recommender": ["cerid:recommendations*"],
    # CL-6/AF-036: derive_domains was removed here — DeriveDomainsJob now
    # self-busts cerid:graph:emb3d:* ON COMPLETION (single-owner model), so both
    # its scheduled (queue→worker) and manual (run-now) paths bust exactly once
    # after the write lands, instead of the old enqueue-time bust that re-warmed
    # stale pre-derivation data.
}

# Manual runs in flight, so a double-click can't stack a second pass over a
# job that declares max_instances=1.
_manual_running: set[str] = set()


def _bust_job_caches(job_id: str) -> int:
    """Delete every serving-cache key the job feeds. Returns keys dropped."""
    patterns = _JOB_CACHE_PATTERNS.get(job_id)
    if not patterns:
        return 0
    redis = get_redis()
    if redis is None:
        return 0
    dropped = 0
    for pattern in patterns:
        try:
            for key in redis.scan_iter(match=pattern, count=200):
                redis.delete(key)
                dropped += 1
        except Exception as exc:  # noqa: BLE001 — cache bust is best-effort
            log_swallowed_error("app.scheduler.trigger.cache_bust", exc)
    return dropped


async def _run_and_invalidate(job_id: str, func: Any, args: Any, kwargs: Any) -> None:
    """Run a job's callable, then bust its serving caches.

    CL-5/AF-040: guarantees a ``_log_execution`` outcome on EVERY exit (success
    or error) so a manually-triggered job's run is always observable — the
    manual path previously logged nothing of its own and inherited whatever gaps
    the underlying job body had.
    """
    _mt_start = time.time()
    _last_enqueue_outcome.set(None)
    try:
        result = func(*(args or ()), **(kwargs or {}))
        if asyncio.iscoroutine(result):
            await result
        if _last_enqueue_outcome.get() == "collapsed":
            # The job body collapsed into an existing pending/running duplicate
            # and ran nothing — the body already logged "skipped". Logging
            # "success" here is exactly the false record SF-2 diagnosed, and
            # busting the serving caches would re-warm them from stale data.
            logger.info(
                "manual trigger %s: collapsed into pending/running duplicate — no run occurred",
                job_id,
            )
            return
        dropped = _bust_job_caches(job_id)
        if dropped:
            logger.info("manual trigger %s: busted %d cache key(s)", job_id, dropped)
        _log_execution(job_id, "success", time.time() - _mt_start, "manual trigger")
    except Exception as exc:  # noqa: BLE001 — surface, don't crash the loop task
        log_swallowed_error("app.scheduler.trigger.run", exc, context={"job": job_id})
        _log_execution(job_id, "error", time.time() - _mt_start, f"manual trigger: {exc}")
    finally:
        _manual_running.discard(job_id)


# Scheduler jobs whose cron body enqueues a processor job of the SAME name
# with an empty payload (via _enqueue_periodic → enqueue_if_absent). Run-now
# pre-checks these against the queue so a trigger that would collapse into a
# live duplicate says so, instead of answering "started" and logging a
# success for a run that never happened (SF-2). New _enqueue_periodic call
# sites should be added here; the contextvar backstop in _run_and_invalidate
# keeps the execution log honest even for ones that are not.
_QUEUE_BACKED_JOBS: frozenset[str] = frozenset({
    "ingest_recovery",
    "config_recommender",
    "compute_entity_embeddings",
    "compute_umap_3d",
    "compute_trust_state",
    "derive_domains",
    "backfill_enrichment",
})


def _live_duplicate_job_id(job_type: str) -> str | None:
    """Id of a live pending/running processor duplicate for ``job_type``.

    Delegates to the queue's own ``find_active_job_id``, which prunes
    restart-orphaned stale markers as it scans — so a stale marker never
    reads as "live" here. Fail-open: any error means "no duplicate found"
    and the trigger proceeds (the pre-fix behaviour).
    """
    try:
        from app.db.redis.processor_queue import find_active_job_id  # noqa: PLC0415

        redis = get_redis()
        if redis is None:
            return None
        return find_active_job_id(redis, job_type, payload={})
    except Exception as exc:  # noqa: BLE001 — pre-check must never block a trigger
        log_swallowed_error("app.scheduler.trigger.duplicate_check", exc)
        return None


def trigger_job(job_id: str) -> dict[str, Any]:
    """Fire a scheduled job immediately, out-of-band, on the running loop.

    The job must be live in the scheduler — a job gated off in this deployment
    is simply absent and reported as unknown rather than force-run. Concurrent
    manual runs of the same job are coalesced. For queue-backed jobs, a
    genuinely live pending/running duplicate is reported as
    ``collapsed_into_pending`` — never "started" — and no execution record is
    written for a run that did not happen; a stale restart-orphaned marker is
    pruned by the check itself, so the trigger then runs for real.

    Raises:
        KeyError: no such live job (router → 404).
        ValueError: scheduler not running, or the job is already running.
    """
    if _scheduler is None:
        raise ValueError("scheduler not running")
    job = _scheduler.get_job(job_id)
    if job is None:
        raise KeyError(job_id)
    if job_id in _manual_running:
        raise ValueError(f"job '{job_id}' is already running")

    if job_id in _QUEUE_BACKED_JOBS:
        existing = _live_duplicate_job_id(job_id)
        if existing is not None:
            logger.info(
                "manual trigger %s: live duplicate %s already pending/running — not started",
                job_id, existing,
            )
            return {
                "status": "collapsed_into_pending",
                "id": job_id,
                "name": job.name,
                "existing_job_id": existing,
                "detail": (
                    f"an equivalent '{job_id}' job is already pending or running "
                    f"(processor job {existing}); no new run was started"
                ),
            }

    _manual_running.add(job_id)
    asyncio.create_task(
        _run_and_invalidate(job_id, job.func, job.args, job.kwargs),
    )
    return {
        "status": "started",
        "id": job_id,
        "name": job.name,
        "invalidates": _JOB_CACHE_PATTERNS.get(job_id, []),
    }


def start_scheduler() -> AsyncIOScheduler:
    """Create and start the scheduler with configured jobs."""
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    # APScheduler's default misfire_grace_time is 1s. Several jobs share the
    # 03:00 tick and the first ones block the event loop with sync Neo4j work
    # for ~1.5s, so later jobs on the same tick were discarded as "missed" —
    # the nightly wiki-refresh sweep never ran once in the 6 days of logs
    # examined, pinning wiki coverage at 47%. coalesce collapses a backlog into
    # one run rather than a thundering herd after downtime.
    # (services/briefs/scheduler.py already set a 3600s grace for this reason.)
    _scheduler = AsyncIOScheduler(
        job_defaults={"misfire_grace_time": 300, "coalesce": True},
    )
    _install_job_tracking(_scheduler)

    _scheduler.add_job(
        _run_rectify,
        CronTrigger.from_crontab(config.SCHEDULE_RECTIFY),
        id="rectify",
        name="Daily rectification",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_health_check,
        CronTrigger.from_crontab(config.SCHEDULE_HEALTH_CHECK),
        id="health_check",
        name="Health check",
        replace_existing=True,
    )
    _scheduler.add_job(
        _run_stale_detection,
        CronTrigger.from_crontab(config.SCHEDULE_STALE_DETECTION),
        id="stale_detection",
        name="Weekly stale detection",
        replace_existing=True,
    )

    # UX-14/20 — the guard against crashed test runs' residue re-accreting.
    # Empty cron string disables (same convention as the digest cron).
    if config.SCHEDULE_TEST_RESIDUE_SWEEP:
        _scheduler.add_job(
            _run_test_residue_sweep,
            CronTrigger.from_crontab(config.SCHEDULE_TEST_RESIDUE_SWEEP),
            id="test_residue_sweep",
            name="Weekly test-residue purge",
            replace_existing=True,
            max_instances=1,
        )

    # Phase K Day 1 — daily digest (default 7 AM UTC when
    # CERID_DAILY_DIGEST_ENABLED is set + daily_digest feature on).
    # Prefer the operator's stored cadence over the env default. Both Pro
    # automations expose a schedule through PUT /settings/pro-automations/{name},
    # which persisted it to Redis — and nothing ever read it back, because the
    # scheduler registered straight from config.SCHEDULE_*. A paying customer's
    # cadence change returned 200 and did nothing. get_schedule() already
    # resolves Redis override -> env -> default, so this is the read that was
    # missing, not new policy. Empty still means "do not register".
    _digest_cron = _automation_schedule("daily_digest", getattr(config, "SCHEDULE_DAILY_DIGEST", ""))
    if _digest_cron:
        _scheduler.add_job(
            _run_daily_digest,
            CronTrigger.from_crontab(_digest_cron),
            id="daily_digest",
            name="Daily digest (Pro)",
            replace_existing=True,
            max_instances=1,
        )

    # Phase J Day 2 — inbox triage (every 15 min by default when
    # CERID_INBOX_TRIAGE_ENABLED is set + inbox_triage feature on).
    # Empty SCHEDULE_INBOX_TRIAGE disables the cron entirely.
    _triage_cron = _automation_schedule("inbox_triage", getattr(config, "SCHEDULE_INBOX_TRIAGE", ""))
    if _triage_cron:
        _scheduler.add_job(
            _run_inbox_triage,
            CronTrigger.from_crontab(_triage_cron),
            id="inbox_triage",
            name="Inbox triage (Pro)",
            replace_existing=True,
            max_instances=1,  # block overlapping runs (LLM cost)
        )

    # Phase 5.3 Track A — enrichment backfill. Operator opt-in via
    # CERID_BACKFILL_ENRICHMENT_ENABLED (the job classifies per artifact);
    # off by default even though SCHEDULE_BACKFILL_ENRICHMENT has a cron.
    if (
        os.getenv("CERID_BACKFILL_ENRICHMENT_ENABLED", "").lower() in ("true", "1", "yes")
        and config.SCHEDULE_BACKFILL_ENRICHMENT
    ):
        _scheduler.add_job(
            _run_backfill_enrichment,
            CronTrigger.from_crontab(config.SCHEDULE_BACKFILL_ENRICHMENT),
            id="backfill_enrichment",
            name="Enrichment backfill (Track A)",
            replace_existing=True,
            max_instances=1,  # block overlapping runs (LLM cost)
        )

    # AF-030 (CL-8) — background KB quality re-scoring (audit mode). Operator
    # opt-in via CERID_CURATOR_CRON_ENABLED; off by default even though
    # SCHEDULE_CURATOR carries a cron. Audit mode is cheap (local scoring + a
    # graph write, no LLM), so max_instances=1 just prevents a slow run from
    # stacking on itself.
    if (
        os.getenv("CERID_CURATOR_CRON_ENABLED", "").lower() in ("true", "1", "yes")
        and config.SCHEDULE_CURATOR
    ):
        _scheduler.add_job(
            _run_curator,
            CronTrigger.from_crontab(config.SCHEDULE_CURATOR),
            id="curator",
            name="KB quality re-scoring (curator audit)",
            replace_existing=True,
            max_instances=1,
        )

    # AF-032 (CL-8) — Tier-C entity embedding-merge sweep. Operator opt-in via
    # CERID_ENTITY_MERGE_CRON_ENABLED; off by default even though
    # SCHEDULE_ENTITY_MERGE carries a cron, and the sweep is a second time
    # no-op unless ENTITY_RESOLUTION_EMBED is on. max_instances=1 — merges
    # mutate the graph, so a slow run must never stack on itself.
    if (
        os.getenv("CERID_ENTITY_MERGE_CRON_ENABLED", "").lower() in ("true", "1", "yes")
        and config.SCHEDULE_ENTITY_MERGE
    ):
        _scheduler.add_job(
            _run_entity_embedding_merge,
            CronTrigger.from_crontab(config.SCHEDULE_ENTITY_MERGE),
            id="entity_embedding_merge",
            name="Entity embedding-merge sweep (Tier C)",
            replace_existing=True,
            max_instances=1,
        )

    # Sync export (optional — empty SCHEDULE_SYNC_EXPORT disables)
    if getattr(config, "SCHEDULE_SYNC_EXPORT", ""):
        _scheduler.add_job(
            _run_sync_export,
            CronTrigger.from_crontab(config.SCHEDULE_SYNC_EXPORT),
            id="sync_export",
            name="Incremental sync export",
            replace_existing=True,
        )

    # Weekly tombstone purge (always active — negligible cost)
    _scheduler.add_job(
        _run_tombstone_purge,
        CronTrigger.from_crontab("0 5 * * 0"),  # Sunday 5 AM
        id="tombstone_purge",
        name="Weekly tombstone purge",
        replace_existing=True,
    )

    if config.SYNC_DIR:
        # An interval, plus a run a minute after startup: a desktop asleep at any
        # fixed hour would otherwise never apply remote forgets or empty its trash.
        _scheduler.add_job(
            _run_forget_maintenance,
            "interval",
            minutes=15,
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=60),
            id="forget_maintenance",
            name="Forget maintenance (remote forgets, trash auto-empty)",
            replace_existing=True,
            max_instances=1,
        )

    # Weekly auto-adoption of the latest in-family model per role from the
    # OpenRouter catalog. Off unless MODEL_AUTO_UPDATE_ENABLED is set.
    # A missing flag stays off, matching core.routing.model_catalog.
    if getattr(config, "MODEL_AUTO_UPDATE_ENABLED", False):
        _scheduler.add_job(
            _run_model_auto_update,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_MODEL_AUTO_UPDATE", "0 6 * * 1"),
            ),
            id="model_auto_update",
            name="Auto-update models to latest in-family",
            replace_existing=True,
            max_instances=1,
        )

    # Phase K1.4 — nightly wiki refresh sweep (3 AM local). Catches
    # entities whose summaries are overdue (next_refresh_due elapsed)
    # and weren't picked up by the on-ingest subscriber (Phase K1.3).
    # Bounded to WIKI_STALE_SWEEP_LIMIT (default 100) per night.
    # Empty SCHEDULE_WIKI_STALE_SWEEP disables (settings.py).
    if getattr(config, "SCHEDULE_WIKI_STALE_SWEEP", "0 3 * * *"):
        _scheduler.add_job(
            _run_wiki_stale_sweep,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_WIKI_STALE_SWEEP", "0 3 * * *"),
            ),
            id="wiki_stale_sweep",
            name="Wiki refresh sweep (stale entities)",
            replace_existing=True,
            max_instances=1,
        )

    # Phase K2.4 — daily wiki drift lint (4 AM). Two-pass scan: (a) entities
    # whose contradiction finding is newer than the summary (forced refresh,
    # or parked for a human with a reason), (b) active entities with no
    # summary (bounded backfill). Empty SCHEDULE_WIKI_DRIFT_LINT disables.
    if getattr(config, "SCHEDULE_WIKI_DRIFT_LINT", "0 4 * * *"):
        _scheduler.add_job(
            _run_wiki_drift_lint,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_WIKI_DRIFT_LINT", "0 4 * * *"),
            ),
            id="wiki_drift_lint",
            name="Wiki drift lint (contradictions + coverage gaps)",
            replace_existing=True,
            max_instances=1,
        )

    # Graph/atlas freshness — weekly Leiden re-detection + summaries. Gated;
    # empty SCHEDULE_COMMUNITY_REFRESH disables. Writes Entity.community_id so
    # the graph renderers light up; skip-existing summaries bound GPU cost.
    if getattr(config, "SCHEDULE_COMMUNITY_REFRESH", "0 2 * * 0"):
        _scheduler.add_job(
            _run_community_refresh,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_COMMUNITY_REFRESH", "0 2 * * 0"),
            ),
            id="community_refresh",
            name="Leiden community re-detection + summaries",
            replace_existing=True,
            max_instances=1,
        )

    # Task 9: compute_entity_embeddings -> build_similarity_edges ->
    # compute_umap_3d -> compute_trust_state -> derive_domains now run as one
    # chain (_run_graph_pipeline_chain), triggered once on the first stage's
    # cron, instead of five independent crons racing each predecessor's
    # completion. Each stage below stays registered individually — paused
    # (next_run_time=None disables its OWN automatic firing without removing
    # it from the job store) — so the manual per-stage trigger endpoint and
    # the cache-invalidation registry (_JOB_CACHE_PATTERNS, _QUEUE_BACKED_JOBS)
    # keep resolving them exactly as before.
    if getattr(config, "SCHEDULE_COMPUTE_ENTITY_EMBEDDINGS", "15 3 * * *"):
        _scheduler.add_job(
            _run_graph_pipeline_chain,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_COMPUTE_ENTITY_EMBEDDINGS", "15 3 * * *"),
            ),
            id="graph_pipeline",
            name=(
                "Nightly graph pipeline (entity embeddings -> similarity "
                "edges -> umap -> trust state -> domains)"
            ),
            replace_existing=True,
            max_instances=1,
        )

    # Per-entity embeddings. Gated via SCHEDULE_COMPUTE_ENTITY_EMBEDDINGS;
    # empty string disables (also skips registering the chain above).
    if getattr(config, "SCHEDULE_COMPUTE_ENTITY_EMBEDDINGS", "15 3 * * *"):
        _scheduler.add_job(
            _run_compute_entity_embeddings,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_COMPUTE_ENTITY_EMBEDDINGS", "15 3 * * *"),
            ),
            id="compute_entity_embeddings",
            name="Per-entity embedding compute (mean-pooled mention chunks)",
            replace_existing=True,
            max_instances=1,
            next_run_time=None,
        )

    # Semantic kNN edge materialisation. Also gated by SEMANTIC_EDGE_ENABLED;
    # empty SCHEDULE_BUILD_SIMILARITY_EDGES disables registration independently
    # (flag takes precedence in the job body).
    if getattr(config, "SCHEDULE_BUILD_SIMILARITY_EDGES", "22 3 * * *"):
        _scheduler.add_job(
            _run_build_similarity_edges,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_BUILD_SIMILARITY_EDGES", "22 3 * * *"),
            ),
            id="build_similarity_edges",
            name="Semantic kNN edge materialisation (SIMILAR_TO)",
            replace_existing=True,
            max_instances=1,
            next_run_time=None,
        )

    # Constellation 3D coords. Gated; empty SCHEDULE_COMPUTE_UMAP_3D disables
    # registration. Fallback layout today (no umap dep); keyed off community_id.
    if getattr(config, "SCHEDULE_COMPUTE_UMAP_3D", "30 3 * * *"):
        _scheduler.add_job(
            _run_compute_umap_3d,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_COMPUTE_UMAP_3D", "30 3 * * *"),
            ),
            id="compute_umap_3d",
            name="Constellation 3D coordinate compute",
            replace_existing=True,
            max_instances=1,
            next_run_time=None,
        )

    # Entity trust_state derivation. Gated; empty SCHEDULE_COMPUTE_TRUST_STATE
    # disables registration.
    if getattr(config, "SCHEDULE_COMPUTE_TRUST_STATE", "31 3 * * *"):
        _scheduler.add_job(
            _run_compute_trust_state,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_COMPUTE_TRUST_STATE", "31 3 * * *"),
            ),
            id="compute_trust_state",
            name="Entity trust_state derivation",
            replace_existing=True,
            max_instances=1,
            next_run_time=None,
        )

    # Domain backbone derivation. Gated; empty SCHEDULE_DERIVE_DOMAINS disables
    # registration. Now runs as part of the chain above regardless of
    # SCHEDULE_COMPUTE_UMAP_3D (previously ran standalone when umap was empty).
    if getattr(config, "SCHEDULE_DERIVE_DOMAINS", "32 3 * * *"):
        _scheduler.add_job(
            _run_derive_domains,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_DERIVE_DOMAINS", "32 3 * * *"),
            ),
            id="derive_domains",
            name="Entity domain derivation",
            replace_existing=True,
            max_instances=1,
            next_run_time=None,
        )

    # Memory archival sweep — weekly, SAFE (archival only, no LLM). Gated;
    # empty SCHEDULE_MEMORY_CONSOLIDATION disables.
    if getattr(config, "SCHEDULE_MEMORY_CONSOLIDATION", "0 5 * * 0"):
        _scheduler.add_job(
            _run_memory_consolidation_sweep,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_MEMORY_CONSOLIDATION", "0 5 * * 0"),
            ),
            id="memory_consolidation_sweep",
            name="Memory archival sweep (safe consolidation)",
            replace_existing=True,
            max_instances=1,
        )

    # Phase E (bi-temporal memory plan) — once-per-session summarization scan.
    # Enqueues a SessionSummaryJob per idle conversation lacking a summary. The
    # scan body no-ops unless ENABLE_SESSION_SUMMARIZATION is on (dark by
    # default), so registration is safe. Empty SCHEDULE_SESSION_SUMMARIES
    # disables the cron entirely.
    if getattr(config, "SCHEDULE_SESSION_SUMMARIES", "*/15 * * * *"):
        _scheduler.add_job(
            _run_session_summaries,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_SESSION_SUMMARIES", "*/15 * * * *"),
            ),
            id="session_summaries",
            name="Session summarization scan (idle conversations)",
            replace_existing=True,
            max_instances=1,
        )

    # Webhook-inbox drain — consume cerid:webhook_inbox:* into the KB (the
    # receiver returns 202 + enqueues; this is the missing consumer). Every 2
    # min by default. Gated; empty SCHEDULE_WEBHOOK_DRAIN disables.
    if getattr(config, "SCHEDULE_WEBHOOK_DRAIN", "*/2 * * * *"):
        _scheduler.add_job(
            _run_webhook_drain,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_WEBHOOK_DRAIN", "*/2 * * * *"),
            ),
            id="webhook_drain",
            name="Webhook inbox drain",
            replace_existing=True,
            max_instances=1,
        )

    # Connector polling — drive fetch_since for active rss/url_watch sources,
    # advancing the cursor only past committed artifacts (crash-safe). Every 15
    # min by default. Gated; empty SCHEDULE_SOURCE_POLL disables.
    if getattr(config, "SCHEDULE_SOURCE_POLL", "*/15 * * * *"):
        _scheduler.add_job(
            _run_source_poll,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_SOURCE_POLL", "*/15 * * * *"),
            ),
            id="source_poll",
            name="Connector polling (fetch_since)",
            replace_existing=True,
            max_instances=1,
        )

    # IMAP mailbox polling — ingest new unseen mail on a cadence. Self-skips
    # when no mailbox is configured. Every 15 min by default; gated, empty
    # SCHEDULE_EMAIL_POLL disables.
    if getattr(config, "SCHEDULE_EMAIL_POLL", "*/15 * * * *"):
        _scheduler.add_job(
            _run_email_poll,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_EMAIL_POLL", "*/15 * * * *"),
            ),
            id="email_poll",
            name="IMAP mailbox polling",
            replace_existing=True,
            max_instances=1,
        )

    # Cycle 3.2 — config recommender: scan corpus + flag state every
    # 6 h and refresh cerid:recommendations in Redis.  LOW priority,
    # zero LLM cost; mirrors the ingest_recovery enqueue-or-direct
    # fallback so it always runs even before processor_queue is wired.
    _scheduler.add_job(
        _run_config_recommender,
        CronTrigger.from_crontab(
            getattr(config, "SCHEDULE_CONFIG_RECOMMENDER", "0 */6 * * *"),
        ),
        id="config_recommender",
        name="Adaptive config recommender",
        replace_existing=True,
        max_instances=1,
    )

    # Phase S4 of the unified GA program — K-program metrics snapshot.
    # Runs scripts/k_program_metrics.py --cron once per day so the
    # 14-day soak window captures six metrics (wiki coverage, p95
    # staleness, faithfulness, chunks-per-answer, memory→entity
    # linkage, contradiction p95) into tasks/<monday>-k-program-metrics.md.
    # Empty SCHEDULE_K_PROGRAM_METRICS disables the in-process cron
    # (operator may prefer host-side launchd / system cron).
    if getattr(config, "SCHEDULE_K_PROGRAM_METRICS", ""):
        _scheduler.add_job(
            _run_k_program_metrics,
            CronTrigger.from_crontab(config.SCHEDULE_K_PROGRAM_METRICS),
            id="k_program_metrics",
            name="K-program metrics snapshot (S4 soak)",
            replace_existing=True,
            max_instances=1,
        )

    # Daily Knowledge Stats snapshot for the Sources hero sparklines.
    # Default midnight UTC; empty SCHEDULE_KNOWLEDGE_STATS_SNAPSHOT disables.
    if getattr(config, "SCHEDULE_KNOWLEDGE_STATS_SNAPSHOT", "0 0 * * *"):
        _scheduler.add_job(
            _run_knowledge_stats_snapshot,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_KNOWLEDGE_STATS_SNAPSHOT", "0 0 * * *"),
            ),
            id="knowledge_stats_snapshot",
            name="Knowledge Stats daily snapshot",
            replace_existing=True,
            max_instances=1,
        )

    # Nightly per-source retention enforcement. Default 2 AM UTC;
    # empty SCHEDULE_RETENTION_ENFORCE disables.
    if getattr(config, "SCHEDULE_RETENTION_ENFORCE", "0 2 * * *"):
        _scheduler.add_job(
            _run_retention_enforce,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_RETENTION_ENFORCE", "0 2 * * *"),
            ),
            id="retention_enforce",
            name="Per-source retention enforcement",
            replace_existing=True,
            max_instances=1,
        )

    # v0.95.1 Phase 6 follow-up — quarantine auto-purge: daily sweep of
    # :Artifact nodes whose purge_after has elapsed. Drops the Neo4j
    # node + ChromaDB chunks (+ BM25/SPLADE via remove_content). Soft path
    # is pkb_quarantine; this job is what eventually hard-deletes.
    # Empty SCHEDULE_QUARANTINE_PURGE disables (settings.py).
    if getattr(config, "SCHEDULE_QUARANTINE_PURGE", "0 3 * * *"):
        _scheduler.add_job(
            _run_quarantine_purge,
            CronTrigger.from_crontab(
                getattr(config, "SCHEDULE_QUARANTINE_PURGE", "0 3 * * *"),
            ),
            id="quarantine_purge",
            name="Quarantine auto-purge (retention-window expiry)",
            replace_existing=True,
            max_instances=1,
        )

    # Phase O.1 — ingest recovery: scan for stale pending Chroma chunks and
    # roll them forward or purge. Cadence: INGEST_RECOVERY_INTERVAL_S (the
    # justification is on the setting). Uses a processor_queue if one is
    # available on app.state; falls back to direct service call otherwise.
    _scheduler.add_job(
        _run_ingest_recovery,
        "interval",
        seconds=config.INGEST_RECOVERY_INTERVAL_S,
        id="ingest_recovery",
        name="Ingest orphan recovery",
        replace_existing=True,
        max_instances=1,
    )

    # Invoke any registered internal-build hooks (no-op in the public build;
    # set by the module-level bootstrap block at the bottom of this file).
    for hook in _post_setup_hooks:
        hook(_scheduler)

    # Folder scan (opt-in — empty SCHEDULE_FOLDER_SCAN disables)
    scan_cron = getattr(config, "SCHEDULE_FOLDER_SCAN", "")
    if scan_cron:
        _scheduler.add_job(
            _run_folder_scan,
            CronTrigger.from_crontab(scan_cron),
            id="folder_scan",
            name="Autonomous folder scan",
            replace_existing=True,
        )
        logger.info(f"Folder scan scheduled: {scan_cron}")

    _scheduler.start()
    logger.info("Scheduler started with %d jobs", len(_scheduler.get_jobs()))
    return _scheduler


def stop_scheduler() -> None:
    """Gracefully shut down the scheduler."""
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")
        _scheduler = None


def _commercial_billing_present() -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec("routers.billing") is not None
    except (ImportError, AttributeError, ValueError):
        return False


async def _run_community_license_reconcile() -> None:
    """Drop an expired key and end a lapsed trial. The status endpoints only
    report, so without this an expiry would hold until the next restart."""
    start = time.time()
    try:
        from app.routers.license import reconcile_license_state

        tier = reconcile_license_state(get_redis())
        _log_execution("license_reconcile", "ok", time.time() - start, f"tier={tier}")
    except Exception as e:
        log_swallowed_error("app.scheduler.license_reconcile", e)
        _log_execution("license_reconcile", "error", time.time() - start, str(e))
        logger.warning("Scheduled license reconcile failed: %s", e)


def register_community_license_job(scheduler: AsyncIOScheduler) -> None:
    # The commercial build registers its own job under the same id; both
    # own the same Redis keys, so only one of them may run.
    if _commercial_billing_present():
        return
    scheduler.add_job(
        _run_community_license_reconcile,
        "interval",
        hours=1,
        id="license_reconcile",
        name="License expiry reconcile",
        replace_existing=True,
        max_instances=1,
    )


_post_setup_hooks.append(register_community_license_job)


def get_scheduler() -> AsyncIOScheduler | None:
    """Get the current scheduler instance."""
    return _scheduler


def get_job_status() -> dict[str, Any]:
    """Return status of all scheduled jobs."""
    if _scheduler is None:
        return {"status": "not_running", "jobs": []}
    jobs = []
    for scheduled in _scheduler.get_jobs():
        jobs.append({
            "id": scheduled.id,
            "name": scheduled.name,
            "next_run": str(scheduled.next_run_time) if scheduled.next_run_time else None,
            "trigger": str(scheduled.trigger),
        })
    return {"status": "running", "jobs": jobs}


def _rfc3339(moment: datetime) -> str:
    """RFC 3339 UTC with milliseconds and Z."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _finished_job_name(scheduled: Any) -> str:
    """The ``job`` field ``job.finished`` writes for this registration.

    The tracking wrapper records that name. The scheduler id is the same
    value when the job was registered with one; the wrapper wins if they differ.
    """
    tracked = getattr(scheduled.func, "tracked_job", None)
    if isinstance(tracked, str) and tracked:
        return tracked
    return str(scheduled.id)


def jobs_expected_body(now: datetime | None = None) -> tuple[int, dict[str, Any]]:
    """Live schedule for GET /jobs/expected.

    Each entry is the ``job.finished`` name, the trigger, and the next run.
    No arguments, display names, or other payload. 503 when the scheduler
    is not running.
    """
    from core.utils.version import get_version

    checked = now if now is not None else datetime.now(timezone.utc)
    body: dict[str, Any] = {
        "service": "memory",
        "version": get_version(),
        "checked_at": _rfc3339(checked),
        "jobs": [],
    }
    if _scheduler is None:
        body["status"] = "not_running"
        return int(HTTPStatus.SERVICE_UNAVAILABLE), body
    entries: list[dict[str, Any]] = []
    for scheduled in _scheduler.get_jobs():
        nxt = scheduled.next_run_time
        entries.append({
            "job": _finished_job_name(scheduled),
            "trigger": str(scheduled.trigger),
            "next_run": _rfc3339(nxt) if nxt is not None else None,
        })
    body["jobs"] = entries
    return int(HTTPStatus.OK), body
