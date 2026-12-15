# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Settings writes must not move updated_at unless a value changed.

A no-op PATCH leaves the stamp alone. POST /settings/restore puts a
document back, including its original updated_at, only when the body is
a fresh server signature from GET /settings/snapshot. Offline: TestClient,
no live stack.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.settings import _sign_settings_snapshot, router
from app.sync.user_state import read_host_settings, read_settings, write_host_settings, write_settings
from utils.features import set_toggle

_STAMP = "2020-01-01T00:00:00+00:00"


def _seed(sync_dir: Path, document: dict) -> None:
    path = sync_dir / "user"
    path.mkdir(parents=True, exist_ok=True)
    (path / "settings.json").write_text(json.dumps(document) + "\n", encoding="utf-8")


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    return app


@pytest.fixture()
def saved_feedback_loop():
    import config

    original = config.ENABLE_FEEDBACK_LOOP
    try:
        yield
    finally:
        set_toggle("enable_feedback_loop", original)


def test_write_settings_noop_keeps_updated_at(tmp_path: Path) -> None:
    document = {
        "enable_feedback_loop": False,
        "cost_sensitivity": "medium",
        "updated_at": _STAMP,
        "machine_id": "operator-machine",
    }
    _seed(tmp_path, document)

    write_settings(str(tmp_path), {"enable_feedback_loop": False, "updated_at": "1999-01-01T00:00:00+00:00"})

    assert read_settings(str(tmp_path)) == document


def test_write_settings_real_change_bumps_updated_at(tmp_path: Path) -> None:
    _seed(tmp_path, {"enable_feedback_loop": False, "updated_at": _STAMP, "machine_id": "operator-machine"})

    write_settings(str(tmp_path), {"enable_feedback_loop": True})

    saved = read_settings(str(tmp_path))
    assert saved["enable_feedback_loop"] is True
    assert saved["updated_at"] != _STAMP


def test_write_host_settings_noop_keeps_updated_at(tmp_path: Path) -> None:
    path = tmp_path / "host_settings.json"
    write_host_settings(str(path), {"rerank_provider": "sidecar"})
    first = read_host_settings(str(path))

    write_host_settings(str(path), {"rerank_provider": "sidecar"})

    assert read_host_settings(str(path)) == first

    write_host_settings(str(path), {"rerank_provider": "quenchforge"})
    changed = read_host_settings(str(path))
    assert changed["rerank_provider"] == "quenchforge"
    assert changed["updated_at"] != first["updated_at"]


def test_patch_noop_keeps_updated_at(tmp_path: Path, saved_feedback_loop: None) -> None:
    del saved_feedback_loop
    document = {
        "enable_feedback_loop": False,
        "cost_sensitivity": "medium",
        "updated_at": _STAMP,
        "machine_id": "operator-machine",
    }
    _seed(tmp_path, document)
    set_toggle("enable_feedback_loop", False)

    with patch("config.SYNC_DIR", str(tmp_path)), TestClient(_app()) as client:
        same = client.patch("/settings", json={"enable_feedback_loop": False})
        assert same.status_code == 200
        assert read_settings(str(tmp_path)) == document

        changed = client.patch("/settings", json={"enable_feedback_loop": True})
        assert changed.status_code == 200
        bumped = read_settings(str(tmp_path))
        assert bumped["enable_feedback_loop"] is True
        assert bumped["updated_at"] != _STAMP
        assert bumped["cost_sensitivity"] == "medium"
        stamp = bumped["updated_at"]

        again = client.patch("/settings", json={"enable_feedback_loop": True, "updated_at": "1999-01-01T00:00:00+00:00"})
        assert again.status_code == 200
        assert read_settings(str(tmp_path))["updated_at"] == stamp


def _restore_body(document: dict, issued_at: str, signature: str, memory: dict | None = None) -> dict:
    return {
        "document": document,
        "memory": {} if memory is None else memory,
        "issued_at": issued_at,
        "signature": signature,
    }


def test_restore_rejects_forged_or_tampered_signature(tmp_path: Path, saved_feedback_loop: None) -> None:
    """A beta-test header does not authorize a body this process did not sign."""
    del saved_feedback_loop
    document = {
        "enable_feedback_loop": False,
        "cost_sensitivity": "medium",
        "updated_at": _STAMP,
        "machine_id": "operator-machine",
    }
    _seed(tmp_path, document)
    set_toggle("enable_feedback_loop", False)

    with patch("config.SYNC_DIR", str(tmp_path)), TestClient(_app()) as client:
        snap = client.get("/settings/snapshot")
        assert snap.status_code == 200
        body = snap.json()
        assert client.patch("/settings", json={"enable_feedback_loop": True}).status_code == 200
        changed = read_settings(str(tmp_path))
        assert changed != document

        forged = client.post(
            "/settings/restore",
            json=_restore_body(body["document"], body["issued_at"], "0" * 64),
            headers={"X-Client-ID": "beta-test"},
        )
        assert forged.status_code == 403
        assert read_settings(str(tmp_path)) == changed

        short = client.post(
            "/settings/restore",
            json=_restore_body(body["document"], body["issued_at"], "not-a-signature"),
            headers={"X-Client-ID": "beta-test"},
        )
        assert short.status_code == 403
        assert read_settings(str(tmp_path)) == changed

        tampered = dict(body["document"])
        tampered["cost_sensitivity"] = "low"
        tampered_doc = client.post(
            "/settings/restore",
            json=_restore_body(tampered, body["issued_at"], body["signature"]),
            headers={"X-Client-ID": "beta-test"},
        )
        assert tampered_doc.status_code == 403
        assert read_settings(str(tmp_path)) == changed

        moved_clock = client.post(
            "/settings/restore",
            json=_restore_body(body["document"], datetime.now(timezone.utc).isoformat(), body["signature"]),
            headers={"X-Client-ID": "beta-test"},
        )
        assert moved_clock.status_code == 403
        assert read_settings(str(tmp_path)) == changed


def test_restore_rejects_expired_snapshot(tmp_path: Path, saved_feedback_loop: None) -> None:
    del saved_feedback_loop
    document = {
        "enable_feedback_loop": False,
        "cost_sensitivity": "medium",
        "updated_at": _STAMP,
        "machine_id": "operator-machine",
    }
    _seed(tmp_path, document)
    set_toggle("enable_feedback_loop", False)
    issued_at = (datetime.now(timezone.utc) - timedelta(minutes=15, seconds=30)).isoformat()
    signature = _sign_settings_snapshot(document, issued_at)

    with patch("config.SYNC_DIR", str(tmp_path)), TestClient(_app()) as client:
        assert client.patch("/settings", json={"enable_feedback_loop": True}).status_code == 200
        changed = read_settings(str(tmp_path))

        expired = client.post(
            "/settings/restore",
            json=_restore_body(document, issued_at, signature, {"enable_feedback_loop": False}),
            headers={"X-Client-ID": "beta-test"},
        )
        assert expired.status_code == 403
        assert expired.json()["detail"] == "Settings snapshot has expired."
        assert read_settings(str(tmp_path)) == changed


def test_restore_rejects_unknown_document_key(tmp_path: Path, saved_feedback_loop: None) -> None:
    del saved_feedback_loop
    document = {
        "enable_feedback_loop": False,
        "cost_sensitivity": "medium",
        "updated_at": _STAMP,
        "machine_id": "operator-machine",
        "not_a_setting": "injected",
    }
    _seed(tmp_path, {"enable_feedback_loop": False, "updated_at": _STAMP, "machine_id": "operator-machine"})
    set_toggle("enable_feedback_loop", False)
    issued_at = datetime.now(timezone.utc).isoformat()
    signature = _sign_settings_snapshot(document, issued_at)

    with patch("config.SYNC_DIR", str(tmp_path)), TestClient(_app()) as client:
        assert client.patch("/settings", json={"enable_feedback_loop": True}).status_code == 200
        changed = read_settings(str(tmp_path))

        rejected = client.post(
            "/settings/restore",
            json=_restore_body(document, issued_at, signature),
            headers={"X-Client-ID": "beta-test"},
        )
        assert rejected.status_code == 400
        assert rejected.json()["detail"] == "Unknown settings document key: not_a_setting"
        assert read_settings(str(tmp_path)) == changed
        assert "not_a_setting" not in read_settings(str(tmp_path))


def test_snapshot_round_trip_leaves_values_and_updated_at(tmp_path: Path, saved_feedback_loop: None) -> None:
    del saved_feedback_loop
    document = {
        "enable_feedback_loop": False,
        "cost_sensitivity": "medium",
        "updated_at": _STAMP,
        "machine_id": "operator-machine",
    }
    _seed(tmp_path, document)
    set_toggle("enable_feedback_loop", False)

    with patch("config.SYNC_DIR", str(tmp_path)), TestClient(_app()) as client:
        before = read_settings(str(tmp_path))
        snap = client.get("/settings/snapshot")
        assert snap.status_code == 200
        body = snap.json()
        assert body["document"] == before

        assert client.patch("/settings", json={"enable_feedback_loop": True}).status_code == 200
        assert read_settings(str(tmp_path))["updated_at"] != before["updated_at"]

        restored = client.post(
            "/settings/restore",
            json=_restore_body(
                body["document"],
                body["issued_at"],
                body["signature"],
                {"enable_feedback_loop": False},
            ),
        )
        assert restored.status_code == 200
        assert restored.json() == {"restored": True}
        assert read_settings(str(tmp_path)) == before
        assert read_settings(str(tmp_path))["updated_at"] == before["updated_at"]
        assert client.get("/settings").json()["enable_feedback_loop"] is False


def test_restore_of_empty_document_removes_the_file(tmp_path: Path, saved_feedback_loop: None) -> None:
    """A missing snapshot comes back as a missing file, not a new stamp."""
    del saved_feedback_loop
    set_toggle("enable_feedback_loop", False)

    with patch("config.SYNC_DIR", str(tmp_path)), TestClient(_app()) as client:
        snap = client.get("/settings/snapshot")
        assert snap.status_code == 200
        body = snap.json()
        assert body["document"] == {}

        assert client.patch("/settings", json={"enable_feedback_loop": True}).status_code == 200
        assert (tmp_path / "user" / "settings.json").exists()

        restored = client.post(
            "/settings/restore",
            json=_restore_body(body["document"], body["issued_at"], body["signature"], {"enable_feedback_loop": False}),
        )
        assert restored.status_code == 200
        assert read_settings(str(tmp_path)) == {}
        assert client.get("/settings").json()["enable_feedback_loop"] is False
