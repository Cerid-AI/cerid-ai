# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Scheduler jobs and ingest write ``job.finished`` through the kit's ``job()``.

The Redis lists stay as the UI cache. The record is the log line ``job()``
writes. The T3 plan counts 36 scheduler jobs. This tree's registration code
has 40 ids: ``REGISTERED_JOBS`` (the maintenance scheduler, the license job and
the two brief crons ``main`` adds) and ``TRADING_JOBS``, which a post-setup hook
registers only where the trading jobs exist, as they do not in the public tree.
Those are the jobs this test registers. It does not add any to reach 36.
Host-watchdog is not among them.
"""
from __future__ import annotations

import json
import logging
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.modules.setdefault("deps", MagicMock())

from app import scheduler as sched  # noqa: E402
from app.services.briefs.scheduler import (  # noqa: E402
    schedule_daily_brief,
    schedule_weekly_synthesis,
)
from core.telemetry_kit.estate_telemetry import RecordFormatter  # noqa: E402
from tests.helpers.telemetry_contract import check_job_finished  # noqa: E402

# Every job id ``start_scheduler`` plus the brief registrar can add when each
# gate the code already has is open. Measured against this tree, not the plan.
REGISTERED_JOBS = frozenset({
    "backfill_enrichment",
    "build_similarity_edges",
    "community_refresh",
    "compute_entity_embeddings",
    "compute_trust_state",
    "compute_umap_3d",
    "config_recommender",
    "curator",
    "daily_brief",
    "daily_digest",
    "derive_domains",
    "email_poll",
    "entity_embedding_merge",
    "folder_scan",
    "forget_maintenance",
    "graph_pipeline",
    "health_check",
    "inbox_triage",
    "ingest_recovery",
    "k_program_metrics",
    "knowledge_stats_snapshot",
    "license_reconcile",
    "memory_consolidation_sweep",
    "model_auto_update",
    "quarantine_purge",
    "rectify",
    "retention_enforce",
    "session_summaries",
    "source_poll",
    "stale_detection",
    "sync_export",
    "test_residue_sweep",
    "tombstone_purge",
    "webhook_drain",
    "weekly_synthesis",
    "wiki_drift_lint",
    "wiki_stale_sweep",
})

TRADING_JOBS = frozenset({"longshot_surface_rebuild", "platt_scaling_mirror", "trading_autoresearch"})


def _expected_jobs() -> frozenset[str]:
    hooks = {getattr(hook, "__name__", "") for hook in sched._post_setup_hooks}
    return REGISTERED_JOBS | TRADING_JOBS if "register_trading_jobs" in hooks else REGISTERED_JOBS


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@pytest.fixture
def job_records():
    """The kit logger ``job()`` writes to, formatted the way production is."""
    logger = logging.getLogger("estate_telemetry.job")
    handler = _Capture()
    handler.setFormatter(RecordFormatter(
        service="memory",
        owner="cerid-ai-internal",
        version="test",
    ))
    old_level, old_propagate = logger.level, logger.propagate
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    logger.propagate = False
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        logger.propagate = old_propagate


def _open_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Open every registration gate the code already has. No new jobs."""
    monkeypatch.setenv("CERID_BACKFILL_ENRICHMENT_ENABLED", "true")
    monkeypatch.setenv("CERID_CURATOR_CRON_ENABLED", "true")
    monkeypatch.setenv("CERID_ENTITY_MERGE_CRON_ENABLED", "true")
    config = sched.config
    monkeypatch.setattr(config, "SCHEDULE_TEST_RESIDUE_SWEEP", "0 4 * * sun")
    monkeypatch.setattr(config, "SCHEDULE_SYNC_EXPORT", "0 1 * * *")
    monkeypatch.setattr(config, "MODEL_AUTO_UPDATE_ENABLED", True)
    monkeypatch.setattr(config, "SCHEDULE_K_PROGRAM_METRICS", "0 0 * * *")
    monkeypatch.setattr(config, "SCHEDULE_FOLDER_SCAN", "0 2 * * *")
    monkeypatch.setattr(config, "SYNC_DIR", "/tmp/cerid-sync-hermetic")
    monkeypatch.setattr(config, "CERID_TRADING_ENABLED", True)
    monkeypatch.setattr(config, "SCHEDULE_TRADING_AUTORESEARCH", "0 6 * * *", raising=False)
    monkeypatch.setattr(config, "SCHEDULE_PLATT_MIRROR", "0 6 * * *", raising=False)
    monkeypatch.setattr(config, "SCHEDULE_LONGSHOT_SURFACE", "0 6 * * *", raising=False)
    # Avoid the Redis read inside the Pro-automation cadence lookup.
    monkeypatch.setattr(sched, "_automation_schedule", lambda name, env_default: env_default)


def _parsed(handler: _Capture) -> list[dict]:
    return [json.loads(line) for line in handler.lines]


async def _ok(*_args, **_kwargs):
    return "ok"


async def _boom(*_args, **_kwargs):
    raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_every_registered_scheduler_job_emits_job_finished(job_records, monkeypatch):
    """Each registered job is wrapped: success and a raised failure each emit one record."""
    _open_gates(monkeypatch)
    sched.stop_scheduler()
    try:
        scheduler = sched.start_scheduler()
        scheduler.pause()
        schedule_daily_brief(scheduler, MagicMock())
        schedule_weekly_synthesis(scheduler, MagicMock())
        jobs = list(scheduler.get_jobs())
        found = {job.id for job in jobs}
        expected = _expected_jobs()
        assert found == expected, (
            f"found {len(found)}, list has {len(expected)}; "
            f"extra {sorted(found - expected)}; "
            f"missing {sorted(expected - found)}"
        )

        for aps_job in jobs:
            wrapped = aps_job.func
            assert getattr(wrapped, "tracked_job", None) == aps_job.id, aps_job.id

            wrapped.impl = _ok
            job_records.lines.clear()
            await wrapped()
            records = _parsed(job_records)
            assert len(records) == 1, aps_job.id
            ok_record = records[0]
            assert check_job_finished(ok_record) == [], ok_record
            assert ok_record["event"] == "job.finished"
            assert ok_record["job"] == aps_job.id
            assert ok_record["outcome"] == "ok"
            assert "reason" not in ok_record

            wrapped.impl = _boom
            job_records.lines.clear()
            with pytest.raises(RuntimeError, match="boom"):
                await wrapped()
            records = _parsed(job_records)
            assert len(records) == 1, aps_job.id
            failed = records[0]
            assert check_job_finished(failed) == [], failed
            assert failed["job"] == aps_job.id
            assert failed["outcome"] == "failed"
            assert failed["reason"] == "RuntimeError"
    finally:
        sched.stop_scheduler()


@pytest.mark.asyncio
async def test_a_swallowed_error_is_failed_and_redis_keeps_the_row(job_records, monkeypatch):
    """A job that returns after logging an error still records failed.

    The Redis list remains the UI cache. It is not the record.
    """
    import fakeredis

    _open_gates(monkeypatch)
    fake = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(sched, "get_redis", lambda: fake)
    sched.stop_scheduler()
    try:
        scheduler = sched.start_scheduler()
        scheduler.pause()
        wrapped = scheduler.get_job("rectify").func
        assert getattr(wrapped, "tracked_job", None) == "rectify"

        async def _body():
            sched._log_execution("rectify", "error", 0.1, "neo4j down")

        wrapped.impl = _body
        job_records.lines.clear()
        await wrapped()
    finally:
        sched.stop_scheduler()

    records = _parsed(job_records)
    assert len(records) == 1
    assert check_job_finished(records[0]) == [], records[0]
    assert records[0]["job"] == "rectify"
    assert records[0]["outcome"] == "failed"
    assert records[0]["reason"] == "neo4j down"

    cached = [json.loads(row) for row in fake.lrange(sched.config.REDIS_SCHEDULER_LOG, 0, -1)]
    assert len(cached) == 1
    assert cached[0]["event"] == "scheduled_job"
    assert cached[0]["job"] == "rectify"
    assert cached[0]["status"] == "error"


def test_ingest_run_emits_job_finished(job_records):
    """One ingest, with the stores stubbed, writes one ok record and still caches the row."""
    from app.services.ingestion import ingest_content

    collection = MagicMock()
    chroma = MagicMock()
    chroma.get_or_create_collection.return_value = collection
    driver = MagicMock()
    session = MagicMock()
    driver.session.return_value.__enter__ = MagicMock(return_value=session)
    driver.session.return_value.__exit__ = MagicMock(return_value=False)
    session.run.return_value.single.return_value = None
    redis = MagicMock()

    job_records.lines.clear()
    with (
        patch("app.services.ingestion.get_redis", return_value=redis),
        patch("app.services.ingestion.get_neo4j", return_value=driver),
        patch("app.services.ingestion.get_chroma", return_value=chroma),
        patch("app.services.ingestion.graph") as mock_graph,
        patch("app.services.ingestion.cache.log_event") as log_event,
        patch("app.services.ingestion.config.STORAGE_BACKPRESSURE_ENABLED", False),
        patch("app.services.ingestion._enqueue_entity_extraction_if_enabled"),
        patch("app.services.ingestion._enqueue_hype_jobs_if_enabled"),
    ):
        mock_graph.find_artifact_by_filename.return_value = None
        mock_graph.create_artifact.return_value = None
        mock_graph.discover_relationships.return_value = 0
        result = ingest_content(
            "unique content for the job.finished record",
            domain="coding",
            metadata={"filename": "note.txt"},
            enrich=False,
        )

    assert result["status"] == "success"
    records = _parsed(job_records)
    assert len(records) == 1
    assert check_job_finished(records[0]) == [], records[0]
    assert records[0]["job"] == "ingest"
    assert records[0]["outcome"] == "ok"
    assert "reason" not in records[0]
    assert log_event.call_args.kwargs["event_type"] == "ingest"


def test_ingest_that_raises_emits_a_failed_record(job_records, monkeypatch):
    from app.services.ingest_ontology import OntologyError
    from app.services.ingestion import ingest_content
    from config import taxonomy

    # A domain of its own that ingest refuses, so the test holds in a tree with no operational domains.
    monkeypatch.setitem(taxonomy.OPERATIONAL_ONTOLOGY, "job-finished-test", {"corpus": False})
    job_records.lines.clear()
    with pytest.raises(OntologyError):
        ingest_content("nope", domain="job-finished-test")

    records = _parsed(job_records)
    assert len(records) == 1
    assert check_job_finished(records[0]) == [], records[0]
    assert records[0]["job"] == "ingest"
    assert records[0]["outcome"] == "failed"
    assert records[0]["reason"] == "OntologyError"


@pytest.mark.asyncio
async def test_a_scheduled_job_names_its_model_calls_by_request_id(job_records):
    """The model server logs the request id it receives; job.finished carries the same one."""
    from core.utils.tracing import tracing_headers

    seen: list[str] = []

    async def _calls_the_model_server():
        seen.append(tracing_headers("http://host.docker.internal:11434")["X-Request-ID"])

    wrapped = sched._track_scheduled("source_poll", _calls_the_model_server)
    for _ in range(2):
        await wrapped()
    records = _parsed(job_records)
    assert [r["request_id"] for r in records] == seen
    assert all(seen) and seen[0] != seen[1]
    assert all(check_job_finished(r) == [] for r in records)
