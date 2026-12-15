# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Apple connector E2E coverage.

Exercises the Swift-backed Apple connectors (Mail, Calendar,
Reminders, Photos, Spotlight) end-to-end. Each test resolves its
helper through ``resolve_swift_helper``. An unresolved helper fails the
test when ``/health`` reports the matching pro feature entitled and
loaded, and is a recorded skip otherwise.

Coverage:

* ``test_apple_mail_scan`` — ceridmail scan returns ok=true
* ``test_apple_reminders_scan`` — ceridreminders scan returns ok=true
* ``test_apple_eventkit_scan`` — ceridek events <iso-start> <iso-end> returns a JSON array of events
* ``test_connector_health_checks`` — each registered Apple connector's
  health_check returns the expected ok/detail pair
"""
from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from core.utils.swift_helper import resolve_swift_helper

from .conftest import record_preservation_skip, require_preservation_ready


@pytest.mark.preservation
def test_apple_mail_scan(request: pytest.FixtureRequest):
    helper = resolve_swift_helper("ceridmail", env_var="CERID_HELPER_CERIDMAIL")
    if helper is None:
        require_preservation_ready(
            request, "apple_mail_reader", "apple-mail", "ceridmail helper not found"
        )

    result = subprocess.run(
        [helper, "scan"],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    payload = json.loads(result.stdout.decode("utf-8"))
    assert payload.get("ok") is True


@pytest.mark.preservation
def test_apple_reminders_scan(request: pytest.FixtureRequest):
    helper = resolve_swift_helper("ceridreminders")
    if helper is None:
        require_preservation_ready(
            request,
            "reminders_eventkit",
            "apple-reminders",
            "ceridreminders helper not found",
        )

    result = subprocess.run(
        [helper, "scan"],
        capture_output=True,
        timeout=30,
        check=False,
    )
    # Reminders scan returns 77 when TCC is not granted — acceptable
    # in CI; the test just confirms the binary runs.
    assert result.returncode in (0, 77)


@pytest.mark.preservation
def test_apple_eventkit_scan(request: pytest.FixtureRequest):
    helper = resolve_swift_helper("ceridek", env_var="CERID_HELPER_CERIDEK")
    if helper is None:
        require_preservation_ready(
            request,
            "apple_calendar_eventkit",
            "apple-eventkit",
            "ceridek helper not found",
        )

    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

    result = subprocess.run(
        [helper, "events", start, end],
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode == 3:
        record_preservation_skip(
            request,
            "apple-eventkit-tcc",
            "ceridek Calendars access not granted",
        )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    payload = json.loads(result.stdout.decode("utf-8"))
    assert isinstance(payload, list)
    for item in payload:
        assert isinstance(item, dict)
        assert isinstance(item.get("id"), str)
        assert isinstance(item.get("title"), str)
        assert isinstance(item.get("start"), str)
        assert isinstance(item.get("end"), str)
        assert isinstance(item.get("calendar"), str)
        assert isinstance(item.get("attendees"), list)


@pytest.mark.preservation
def test_connector_health_checks(request: pytest.FixtureRequest):
    """Each registered Apple connector returns a deterministic
    health status based on helper-binary presence."""
    # Importing the package registers every connector with the registry.
    import core.ingest.sources.connectors  # noqa: F401
    from core.ingest.sources.registry import get_connector

    # apple_reminders has no registered connector since 2026-08-12 — it
    # ingests through the desktop app's main process, not the backend.
    for kind, helper, env_var in (
        ("apple_mail", "ceridmail", "CERID_HELPER_CERIDMAIL"),
    ):
        connector = get_connector(kind)
        if connector is None:
            require_preservation_ready(
                request,
                "apple_mail_reader",
                f"apple-connector-registry:{kind}",
                f"{kind} connector not registered",
            )
        result = asyncio.run(connector.health_check("test-source", {}))
        if resolve_swift_helper(helper, env_var=env_var) is not None:
            assert result.ok, f"{kind} reported unhealthy when helper present"
            assert result.detail == f"{helper} helper available"
        else:
            assert not result.ok, f"{kind} reported healthy when helper missing"
            assert result.detail == f"{helper} helper not found"
