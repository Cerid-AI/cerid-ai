# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""GET /jobs/expected is the live schedule, with no credential.

The body names each job the way ``job.finished`` does, plus the trigger and
the next run. It carries no job arguments, display names, or other payload.
The set of jobs is whatever registration put on the scheduler.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.modules.setdefault("deps", MagicMock())

from app import scheduler as sched  # noqa: E402
from app.services.briefs.scheduler import (  # noqa: E402
    schedule_daily_brief,
    schedule_weekly_synthesis,
)
from core.telemetry_kit.estate_telemetry import RecordFormatter  # noqa: E402
from core.utils.version import get_version  # noqa: E402

_RFC3339_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_JOB_KEYS = frozenset({"job", "trigger", "next_run"})
_RUNNING_KEYS = frozenset({"service", "version", "checked_at", "jobs"})
_STOPPED_KEYS = _RUNNING_KEYS | {"status"}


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
    monkeypatch.setattr(sched, "_automation_schedule", lambda name, env_default: env_default)


def _app() -> FastAPI:
    from app.routers.health import router

    app = FastAPI()
    app.include_router(router)
    return app


def _parsed(handler: _Capture) -> list[dict]:
    return [json.loads(line) for line in handler.lines]


def _parse_rfc3339(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


async def _ok(*_args, **_kwargs):
    return "ok"


@pytest.mark.unit
def test_jobs_expected_is_503_when_the_scheduler_is_not_running():
    sched.stop_scheduler()
    response = TestClient(_app()).get("/jobs/expected")
    assert response.status_code == 503
    body = response.json()
    assert set(body) == _STOPPED_KEYS
    assert body["service"] == "memory"
    assert body["version"] == get_version()
    assert body["status"] == "not_running"
    assert body["jobs"] == []
    assert _RFC3339_Z.match(body["checked_at"])
    checked = _parse_rfc3339(body["checked_at"])
    assert abs((datetime.now(timezone.utc) - checked).total_seconds()) < 5


@pytest.mark.unit
@pytest.mark.asyncio
async def test_every_registered_job_matches_its_job_finished_name(job_records, monkeypatch):
    """The route's ``job`` is the field ``job.finished`` writes, for each registered job.

    The set comes from registration (gates open, plus the brief crons ``main``
    adds). It is not a list kept in the test.
    """
    _open_gates(monkeypatch)
    sched.stop_scheduler()
    try:
        scheduler = sched.start_scheduler()
        scheduler.pause()
        schedule_daily_brief(scheduler, MagicMock())
        schedule_weekly_synthesis(scheduler, MagicMock())
        registered = list(scheduler.get_jobs())
        assert registered, "registration produced no jobs"

        finished: dict[str, str] = {}
        for aps_job in registered:
            wrapped = aps_job.func
            assert getattr(wrapped, "tracked_job", None), aps_job.id
            wrapped.impl = _ok
            job_records.lines.clear()
            await wrapped()
            records = _parsed(job_records)
            assert len(records) == 1, aps_job.id
            assert records[0]["event"] == "job.finished"
            finished[aps_job.id] = records[0]["job"]

        response = TestClient(_app()).get("/jobs/expected")
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == _RUNNING_KEYS
        assert body["service"] == "memory"
        assert body["version"] == get_version()
        assert _RFC3339_Z.match(body["checked_at"])
        assert "status" not in body

        listed = body["jobs"]
        assert isinstance(listed, list)
        by_job = {}
        for item in listed:
            assert set(item) == _JOB_KEYS, item
            assert item["job"] not in by_job, item["job"]
            by_job[item["job"]] = item
        assert set(by_job) == set(finished.values())

        text = response.text
        assert "MagicMock" not in text
        for aps_job in registered:
            name = finished[aps_job.id]
            item = by_job[name]
            assert item["job"] == name
            assert item["trigger"] == str(aps_job.trigger)
            if aps_job.next_run_time is None:
                assert item["next_run"] is None
            else:
                assert item["next_run"] is not None
                assert _RFC3339_Z.match(item["next_run"])
                expected = aps_job.next_run_time
                if expected.tzinfo is None:
                    expected = expected.replace(tzinfo=timezone.utc)
                got = _parse_rfc3339(item["next_run"])
                assert abs((got - expected.astimezone(timezone.utc)).total_seconds()) < 0.002
            if aps_job.name and aps_job.name not in (item["job"], item["trigger"]):
                assert aps_job.name not in text
            for value in item.values():
                if isinstance(value, str):
                    assert "://" not in value
                    assert "@" not in value
    finally:
        sched.stop_scheduler()


@pytest.mark.unit
def test_jobs_expected_needs_no_api_key_off_loopback(monkeypatch):
    key = secrets.token_hex(16)
    monkeypatch.setenv("CERID_BIND_ADDR", "0.0.0.0")
    monkeypatch.setenv("CERID_API_KEY", key)
    monkeypatch.delenv("CERID_IN_CONTAINER", raising=False)
    monkeypatch.setattr("app.middleware.auth._CONTAINER_MARKERS", ())
    sched.stop_scheduler()

    from app.middleware.auth import APIKeyMiddleware
    from app.middleware.jwt_auth import EXEMPT_PATHS as jwt_exempt
    from app.routers.health import router

    assert "/jobs/expected" in jwt_exempt

    app = FastAPI()
    app.include_router(router)
    app.add_middleware(APIKeyMiddleware, api_key=key)
    response = TestClient(app).get("/jobs/expected")
    assert response.status_code == 503
    assert response.json()["status"] == "not_running"
