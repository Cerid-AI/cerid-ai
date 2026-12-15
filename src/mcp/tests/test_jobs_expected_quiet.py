# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""GET /jobs/expected is quiet in the request log, the way /healthz is.

The server passes ``QUIET_PATHS`` into the kit. The vendored kit is not
edited. The uvicorn access filter drops the same path.
"""
from __future__ import annotations

import logging

import pytest

from app.observability.estate_log import _UVICORN_ACCESS, QUIET_PATHS, _AccessFilter
from core.telemetry_kit.estate_telemetry import CorrelationMiddleware


def test_jobs_expected_is_configured_quiet_like_healthz():
    from app.main import app

    assert "/healthz" in QUIET_PATHS
    assert "/jobs/expected" in QUIET_PATHS
    wired = [layer for layer in app.user_middleware if layer.cls is CorrelationMiddleware]
    assert wired, "the server does not install the kit middleware"
    assert "/jobs/expected" in wired[0].kwargs["quiet_paths"]

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=_UVICORN_ACCESS,
        args=("client", "GET", "/jobs/expected?token=nope", "1.1", 200),
        exc_info=None,
    )
    assert _AccessFilter().filter(record) is False


class _Levels(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.rows: list[tuple[int, str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.rows.append((record.levelno, record.getMessage(), str(getattr(record, "path", ""))))


@pytest.mark.unit
@pytest.mark.asyncio
async def test_jobs_expected_request_record_is_debug():
    handler = _Levels()
    logger = logging.getLogger("test.jobs.expected.quiet")
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    middleware = CorrelationMiddleware(app, logger=logger, quiet_paths=QUIET_PATHS)

    async def call(path: str, query: bytes) -> None:
        await middleware(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": query,
                "headers": [],
                "client": ("127.0.0.1", 9),
                "server": ("127.0.0.1", 80),
            },
            receive,
            send := _collect(),
        )
        assert send.started

    await call("/jobs/expected", b"token=nope")
    assert handler.rows, "no request record"
    level, message, logged_path = handler.rows[-1]
    assert level == logging.DEBUG
    assert logged_path == "/jobs/expected"
    assert "nope" not in message
    assert "nope" not in logged_path

    await call("/scheduler", b"")
    level, _message, logged_path = handler.rows[-1]
    assert logged_path == "/scheduler"
    assert level == logging.INFO


class _Sent:
    def __init__(self) -> None:
        self.started = False

    async def __call__(self, message):
        if message.get("type") == "http.response.start":
            self.started = True


def _collect() -> _Sent:
    return _Sent()
