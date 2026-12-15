# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Memory-server log lines are estate records, including uvicorn's access line.

``run_id`` is copied from ``X-Anneal-Run`` only. ``request_id`` is copied from
``X-Request-ID`` or minted. ``host`` is the catalog host id in
``~/.config/estate/host``, which this test points at a tmp file.

TestClient does not run uvicorn, so the access line is emitted by the same
call uvicorn's HTTP protocol makes (``uvicorn.access`` with that message
template) while the request's correlation is still bound. The formatter on
that logger is the one the server installs.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from core.telemetry_kit.estate_telemetry import RecordFormatter
from tests.helpers.telemetry_contract import check_record

_HOST_ID = "estate-host-tmp"
_RUN = "run-7f3a"
_REQUEST = "req-7f3a"
_REQUEST_NO_RUN = "req-no-run"
_PROBE = "/__estate_log_probe__"
# uvicorn.protocols.http.httptools_impl.RequestResponseCycle.send
_UVICORN_ACCESS = '%s - "%s %s HTTP/%s" %d'


class _Capture(logging.Handler):
    def __init__(self, bucket: list[str]) -> None:
        super().__init__(level=logging.INFO)
        self.bucket = bucket

    def emit(self, record: logging.LogRecord) -> None:
        self.bucket.append(self.format(record))


class _UvicornAccess:
    """The access log uvicorn writes from its protocol, outside the ASGI app."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_access(message: Message) -> None:
            if message.get("type") == "http.response.start":
                logging.getLogger("uvicorn.access").info(
                    _UVICORN_ACCESS,
                    "testclient:50000",
                    scope.get("method", "-"),
                    scope.get("path", "-"),
                    scope.get("http_version", "1.1"),
                    int(message.get("status", 0)),
                )
            await send(message)

        await self.app(scope, receive, send_with_access)


def _formatter(logger_name: str) -> RecordFormatter:
    logger = logging.getLogger(logger_name)
    # Handlers the app did not install (pytest's capture handlers) stay on the logger.
    for handler in logger.handlers:
        if isinstance(handler.formatter, RecordFormatter):
            return handler.formatter
    raise AssertionError(f"{logger_name} has no record formatter installed")


def _parse(lines: list[str]) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for line in lines:
        parsed.append(json.loads(line))
    return parsed


@pytest.fixture
def memory_app(tmp_path, monkeypatch):
    """The real app, with the estate host file and the API key pointed away from the machine."""
    home = tmp_path / "home"
    host = home / ".config" / "estate" / "host"
    host.parent.mkdir(parents=True)
    host.write_text(_HOST_ID + "\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CERID_API_KEY", "")
    monkeypatch.setenv("CERID_BIND_ADDR", "127.0.0.1")
    monkeypatch.setenv("CERID_MULTI_USER", "false")
    monkeypatch.delenv("CERID_IN_CONTAINER", raising=False)
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.delenv("SENTRY_DSN_MCP", raising=False)

    from app.observability.estate_log import install_record_logging

    install_record_logging()
    from app.main import app

    # Import runs install once, possibly before this fixture's HOME. Read again.
    install_record_logging()
    return app


def _attach(logger_name: str, bucket: list[str]) -> _Capture:
    handler = _Capture(bucket)
    handler.setFormatter(_formatter(logger_name))
    logging.getLogger(logger_name).addHandler(handler)
    return handler


@pytest.mark.unit
def test_request_records_carry_ids_and_a_missing_run_is_omitted(memory_app):
    from starlette.testclient import TestClient

    app_lines: list[str] = []
    access_lines: list[str] = []
    app_handler = _attach("", app_lines)  # root logger, where app records propagate
    access_handler = _attach("uvicorn.access", access_lines)
    try:
        client = TestClient(_UvicornAccess(memory_app))
        with_run = client.get(
            _PROBE,
            headers={"X-Anneal-Run": _RUN, "X-Request-ID": _REQUEST},
        )
        assert with_run.headers.get("x-request-id") == _REQUEST

        app_records = [row for row in _parse(app_lines) if row.get("request_id") == _REQUEST]
        access_records = [row for row in _parse(access_lines) if row.get("request_id") == _REQUEST]
        assert app_records, app_lines
        assert access_records, access_lines
        for row in app_records + access_records:
            assert check_record(row) == [], row
            assert row["request_id"] == _REQUEST
            assert row["run_id"] == _RUN
            assert row["host"] == _HOST_ID

        app_lines.clear()
        access_lines.clear()
        without_run = client.get(_PROBE, headers={"X-Request-ID": _REQUEST_NO_RUN})
        assert without_run.headers.get("x-request-id") == _REQUEST_NO_RUN

        app_records = [row for row in _parse(app_lines) if row.get("request_id") == _REQUEST_NO_RUN]
        access_records = [row for row in _parse(access_lines) if row.get("request_id") == _REQUEST_NO_RUN]
        assert app_records, app_lines
        assert access_records, access_lines
        for row in app_records + access_records:
            assert check_record(row) == [], row
            assert row["request_id"] == _REQUEST_NO_RUN
            assert "run_id" not in row
            assert row["host"] == _HOST_ID
    finally:
        logging.getLogger().removeHandler(app_handler)
        logging.getLogger("uvicorn.access").removeHandler(access_handler)
