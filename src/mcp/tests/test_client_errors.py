# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""POST /client-errors accepts a capped browser record and logs it."""
from __future__ import annotations

import json
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.client_errors import MAX_BODY_BYTES, router
from config.settings import CLIENT_RATE_LIMITS

_RECORD = {
    "message": "render failed",
    "name": "TypeError",
    "stack": "TypeError: render failed\n    at Pane (pane.tsx:10:1)",
    "path": "/chat",
    "release": "1.0.10",
    "timestamp": "2026-11-02T15:04:05.000Z",
}


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_valid_record_is_accepted_and_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="ai-companion.client_errors"):
        response = _client().post(
            "/client-errors",
            content=json.dumps(_RECORD),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 204
    assert response.content == b""
    text = caplog.text
    assert "browser_client_error" in text
    assert "name=TypeError" in text
    assert "path=/chat" in text
    assert "release=1.0.10" in text
    assert "message=render failed" in text
    assert "at Pane (pane.tsx:10:1)" in text


def test_oversize_body_is_rejected(caplog):
    with caplog.at_level(logging.WARNING, logger="ai-companion.client_errors"):
        response = _client().post(
            "/client-errors",
            content=b"{" + b"x" * (MAX_BODY_BYTES + 1),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413
    assert "browser_client_error" not in caplog.text


def test_malformed_body_is_rejected(caplog):
    junk = {
        **_RECORD,
        "cookie": "session=secret",
        "note": "user typed this into the chat box",
    }
    with caplog.at_level(logging.WARNING, logger="ai-companion.client_errors"):
        extra = _client().post("/client-errors", json=junk)
        broken = _client().post(
            "/client-errors",
            content=b"{",
            headers={"content-type": "application/json"},
        )
        query = _client().post(
            "/client-errors",
            json={**_RECORD, "path": "/chat?q=secret"},
        )
    assert extra.status_code == 422
    assert broken.status_code == 422
    assert query.status_code == 422
    assert "browser_client_error" not in caplog.text
    assert "session=secret" not in extra.text
    assert "user typed this" not in extra.text


def test_newline_in_message_is_one_escaped_log_line(caplog):
    payload = {
        **_RECORD,
        "message": "before\nafter",
        "release": "1.0.10\rforged",
    }
    with caplog.at_level(logging.WARNING, logger="ai-companion.client_errors"):
        response = _client().post(
            "/client-errors",
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 204
    assert len(caplog.records) == 1
    logged = caplog.records[0].getMessage()
    assert "\n" not in logged
    assert "\r" not in logged
    assert "message=before\\nafter" in logged
    assert "release=1.0.10\\rforged" in logged
    assert "\\n    at Pane" in logged
    lines = [line for line in caplog.text.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "before\\nafter" in lines[0]


def test_route_uses_the_existing_rate_limiter():
    for client_id in ("gui", "_default"):
        limit, window = CLIENT_RATE_LIMITS[client_id]["/client-errors"]
        assert limit >= 1
        assert window == 60
