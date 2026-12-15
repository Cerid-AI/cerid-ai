# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Tests for the user-state API router."""

from __future__ import annotations

import errno
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.user_state import _sync_dir, router  # noqa: F401
from tests.helpers.forget import isolate_forget


def _private_mode_zero(*_args, **_kwargs):
    return 0

@pytest.fixture(autouse=True)
def _mock_redis():
    """Prevent accidental Redis connections and disable private mode."""
    mock_redis = MagicMock()
    mock_redis.get.return_value = None  # no private mode flag
    # The conversation delete looks its transcript artifacts up in Chroma; an
    # empty collection stands in for a conversation that was never ingested.
    mock_chroma = MagicMock()
    mock_chroma.get_or_create_collection.return_value.get.return_value = {"ids": [], "metadatas": []}
    with patch("app.deps._redis", mock_redis), \
         patch("app.deps.get_redis", return_value=mock_redis), \
         patch("app.deps.get_chroma", return_value=mock_chroma), \
         patch("app.deps.get_neo4j", return_value=MagicMock()), \
         patch("app.services.private_mode.get_private_mode_level", _private_mode_zero):
        yield


@pytest.fixture()
def sync_dir(tmp_path: Path, monkeypatch) -> Path:
    isolate_forget(monkeypatch, tmp_path)
    return tmp_path


@pytest.fixture()
def app(sync_dir: Path) -> FastAPI:
    _app = FastAPI()
    _app.include_router(router)
    with patch("app.routers.user_state._sync_dir", return_value=str(sync_dir)):
        yield _app


@pytest.fixture()
def client(app: FastAPI, sync_dir: Path) -> TestClient:
    with patch("app.routers.user_state._sync_dir", return_value=str(sync_dir)):
        yield TestClient(app)


# -- GET /user-state ----------------------------------------------------------


def test_get_summary_empty(client: TestClient):
    resp = client.get("/user-state")
    assert resp.status_code == 200
    data = resp.json()
    assert data["settings"] == {}
    assert data["preferences"] == {}
    assert data["conversation_ids"] == []


# -- POST + GET conversations -------------------------------------------------


def test_save_and_list_conversations(client: TestClient):
    resp = client.post("/user-state/conversations", json={"id": "c1", "title": "Hello"})
    assert resp.status_code == 200
    assert resp.json() == {"saved": "c1"}

    resp = client.get("/user-state/conversations")
    assert resp.status_code == 200
    convs = resp.json()
    assert len(convs) == 1
    assert convs[0]["id"] == "c1"
    assert convs[0]["title"] == "Hello"


# -- GET single conversation --------------------------------------------------


def test_get_single_conversation(client: TestClient):
    client.post("/user-state/conversations", json={"id": "c2", "title": "World"})
    resp = client.get("/user-state/conversations/c2")
    assert resp.status_code == 200
    assert resp.json()["id"] == "c2"


def test_get_missing_conversation_404(client: TestClient):
    resp = client.get("/user-state/conversations/nonexistent")
    assert resp.status_code == 404


# -- POST conversation validation ---------------------------------------------


def test_save_conversation_missing_id(client: TestClient):
    resp = client.post("/user-state/conversations", json={"title": "No ID"})
    assert resp.status_code == 400


# -- DELETE conversation ------------------------------------------------------


def test_delete_moves_the_conversation_to_trash(client: TestClient, sync_dir: Path):
    client.post("/user-state/conversations", json={"id": "del1", "title": "Delete me"})
    resp = client.delete("/user-state/conversations/del1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted"] == "del1" and body["state"] == "trashed" and body["forget_id"].startswith("fg_")

    assert client.get("/user-state/conversations/del1").status_code == 404
    assert client.get("/user-state/conversations").json() == []
    # Trash keeps the file so the forget can be restored.
    assert (sync_dir / "user" / "conversations" / "del1.json").exists()


def test_permanent_delete_removes_the_sync_file(client: TestClient, sync_dir: Path):
    client.post("/user-state/conversations", json={"id": "del2", "title": "Delete me"})
    with patch("app.services.content_lifecycle.remove_conversation_transcripts", return_value=[]) as purge:
        resp = client.delete("/user-state/conversations/del2", params={"permanent": "true"})
    assert resp.status_code == 200
    assert resp.json()["state"] == "purged"
    purge.assert_called_once_with("del2")
    assert not (sync_dir / "user" / "conversations" / "del2.json").exists()
    assert client.get("/user-state/conversations/del2").status_code == 404


# -- POST bulk conversations --------------------------------------------------


def test_bulk_save_conversations(client: TestClient):
    body = [
        {"id": "b1", "title": "Bulk 1"},
        {"id": "b2", "title": "Bulk 2"},
        {"id": "b3", "title": "Bulk 3"},
    ]
    resp = client.post("/user-state/conversations/bulk", json=body)
    assert resp.status_code == 200
    assert resp.json() == {"saved": 3, "gone": []}

    resp = client.get("/user-state/conversations")
    assert len(resp.json()) == 3


# -- PATCH preferences --------------------------------------------------------


def test_patch_preferences(client: TestClient):
    resp = client.patch("/user-state/preferences", json={"theme": "dark"})
    assert resp.status_code == 200

    # Verify via summary
    resp = client.get("/user-state")
    prefs = resp.json()["preferences"]
    assert prefs["theme"] == "dark"


def test_patch_preferences_merges(client: TestClient):
    client.patch("/user-state/preferences", json={"theme": "dark"})
    client.patch("/user-state/preferences", json={"fontSize": 14})

    resp = client.get("/user-state")
    prefs = resp.json()["preferences"]
    assert prefs["theme"] == "dark"
    assert prefs["fontSize"] == 14


def test_patch_preferences_503_when_sync_dir_not_writable(client: TestClient):
    """A PermissionError from the sync write is a 503, not an unhandled 500."""
    with patch(
        "app.routers.user_state.write_preferences_with_retry",
        new=AsyncMock(side_effect=PermissionError(errno.EACCES, "Permission denied")),
    ):
        resp = client.patch("/user-state/preferences", json={"theme": "dark"})

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail == (
        "UI preferences were not saved: the sync directory is not writable "
        "by the server. Fix ownership or permissions of the sync folder."
    )
    assert "Traceback" not in resp.text
    assert "Permission denied" not in detail


def test_patch_preferences_503_keeps_dropbox_lock_message(client: TestClient):
    """EDEADLK exhaustion still reports the Dropbox lock, not the permissions message."""
    with patch(
        "app.routers.user_state.write_preferences_with_retry",
        new=AsyncMock(return_value=False),
    ):
        resp = client.patch("/user-state/preferences", json={"theme": "dark"})

    assert resp.status_code == 503
    assert resp.json()["detail"] == (
        "UI preferences were not saved to cloud sync — another "
        "process (likely Dropbox) held the file lock. Retry in a "
        "moment or pause Dropbox briefly."
    )


# -- Summary includes conversation IDs ---------------------------------------


def test_summary_includes_conversation_ids(client: TestClient):
    client.post("/user-state/conversations", json={"id": "s1", "title": "Sum 1"})
    client.post("/user-state/conversations", json={"id": "s2", "title": "Sum 2"})

    resp = client.get("/user-state")
    ids = resp.json()["conversation_ids"]
    assert set(ids) == {"s1", "s2"}


# -- 412 when sync_dir is empty -----------------------------------------------
# 412 Precondition Failed (not 503) because the missing sync directory is a
# user-configuration state the client can resolve, not a transient server
# unavailability — and 4xx keeps the error out of Sentry's default 5xx capture.


def test_write_412_when_no_sync_dir():
    _app = FastAPI()
    _app.include_router(router)
    with patch("app.routers.user_state._sync_dir", return_value=""):
        c = TestClient(_app)
        resp = c.post("/user-state/conversations", json={"id": "x", "title": "y"})
        assert resp.status_code == 412

        resp = c.post("/user-state/conversations/bulk", json=[{"id": "x"}])
        assert resp.status_code == 412

        resp = c.delete("/user-state/conversations/x")
        assert resp.status_code == 412

        resp = c.patch("/user-state/preferences", json={"a": 1})
        assert resp.status_code == 412
