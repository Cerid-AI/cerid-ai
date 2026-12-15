# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""F-21 and I-03 leave the settings document, including updated_at, unchanged.

Offline: the beta tests run against TestClient through the same
``restore_settings_after`` guard the live harness uses. No live stack.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_BETA_ROOT = Path(__file__).resolve().parents[3] / "tests" / "beta"
if str(_BETA_ROOT) not in sys.path:
    sys.path.insert(0, str(_BETA_ROOT))

import functional as beta_functional  # noqa: E402
import integration as beta_integration  # noqa: E402
from lib.settings_guard import restore_settings_after  # noqa: E402

from app.sync.user_state import read_settings  # noqa: E402
from utils.features import set_toggle  # noqa: E402

_SEED = {
    "enable_feedback_loop": False,
    "cost_sensitivity": "medium",
    "updated_at": "2020-01-01T00:00:00+00:00",
    "machine_id": "operator-machine",
}


@pytest.fixture()
def beta_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import config
    from app.routers.settings import router as settings_router
    from app.routers.user_state import router as user_state_router

    sync = tmp_path / "sync"
    user = sync / "user"
    user.mkdir(parents=True)
    (user / "settings.json").write_text(json.dumps(_SEED) + "\n", encoding="utf-8")
    monkeypatch.setattr(config, "SYNC_DIR", str(sync))
    original = config.ENABLE_FEEDBACK_LOOP
    set_toggle("enable_feedback_loop", False)
    app = FastAPI()
    app.include_router(settings_router)
    app.include_router(user_state_router)
    try:
        with TestClient(app) as client:
            yield client, sync
    finally:
        set_toggle("enable_feedback_loop", original)


def test_f21_leaves_settings_document_unchanged(beta_stack: tuple) -> None:
    client, sync = beta_stack
    before = read_settings(str(sync))

    with restore_settings_after(client):
        beta_functional.test_f21_update_setting(client, None)

    assert read_settings(str(sync)) == before
    assert client.get("/settings").json()["enable_feedback_loop"] is False


def test_i03_leaves_settings_document_unchanged(beta_stack: tuple) -> None:
    client, sync = beta_stack
    before = read_settings(str(sync))

    with restore_settings_after(client):
        beta_integration.test_i03_settings_roundtrip(client, None)

    assert read_settings(str(sync)) == before
    assert before["updated_at"] == "2020-01-01T00:00:00+00:00"
    assert client.get("/settings").json()["enable_feedback_loop"] is False


def test_guard_rejects_a_tampered_snapshot(beta_stack: tuple) -> None:
    client, sync = beta_stack
    before = read_settings(str(sync))
    snap = client.get("/settings/snapshot")
    assert snap.status_code == 200
    body = snap.json()
    tampered = dict(body["document"])
    tampered["cost_sensitivity"] = "low"

    rejected = client.post(
        "/settings/restore",
        json={
            "document": tampered,
            "memory": {},
            "issued_at": body["issued_at"],
            "signature": body["signature"],
        },
    )
    assert rejected.status_code == 403
    assert read_settings(str(sync)) == before
    assert before["updated_at"] == "2020-01-01T00:00:00+00:00"


def test_restore_runs_when_the_write_raises(beta_stack: tuple) -> None:
    client, sync = beta_stack
    before = read_settings(str(sync))

    with pytest.raises(RuntimeError, match="boom"):
        with restore_settings_after(client):
            response = client.patch("/settings", json={"enable_feedback_loop": True})
            assert response.status_code == 200
            assert read_settings(str(sync))["updated_at"] != before["updated_at"]
            raise RuntimeError("boom")

    assert read_settings(str(sync)) == before
    assert client.get("/settings").json()["enable_feedback_loop"] is False
