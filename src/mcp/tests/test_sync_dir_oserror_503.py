# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""A sync-folder OSError on PATCH must be 503, not an uncaught 500.

``_write_with_edeadlk_retry`` re-raises every OSError except EDEADLK.
Permission denied on the sync directory used to escape both routers.
"""

from __future__ import annotations

import errno
import logging
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.settings import router as settings_router
from app.routers.user_state import router as user_state_router

# These strings are the pre-existing EDEADLK 503 bodies. Callers pass them
# through unchanged; a rewrite here would break clients that match on them.
_SETTINGS_EDEADLK_DETAIL = (
    "Settings were not saved to cloud sync — another process "
    "(likely Dropbox) held the file lock. Try again or pause "
    "Dropbox briefly."
)
_PREFERENCES_EDEADLK_DETAIL = (
    "UI preferences were not saved to cloud sync — another "
    "process (likely Dropbox) held the file lock. Retry in a "
    "moment or pause Dropbox briefly."
)
_SETTINGS_OS_ERROR_DETAIL = (
    "Settings were not saved: the sync directory is not writable "
    "by the server. Fix ownership or permissions of the sync folder."
)
_PREFERENCES_OS_ERROR_DETAIL = (
    "UI preferences were not saved: the sync directory is not writable "
    "by the server. Fix ownership or permissions of the sync folder."
)


@pytest.fixture
def unwritable_sync_dir(tmp_path: Path):
    """A real directory the process cannot create files in.

    Mode 0o500 is read and execute only. Root ignores those bits, so the
    cases that need a genuine EACCES skip there. Teardown puts the write
    bit back before pytest removes the tree.
    """
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory mode bits")
    sync = tmp_path / "sync"
    sync.mkdir()
    sync.chmod(0o500)
    try:
        yield sync
    finally:
        sync.chmod(0o700)


def _assert_oserror_503(
    resp,
    caplog: pytest.LogCaptureFixture,
    sync: Path,
    expected_detail: str,
) -> None:
    assert resp.status_code == 503, resp.text
    body = resp.json()
    detail = body["detail"]
    assert isinstance(detail, str) and detail.strip()
    assert detail == expected_detail
    assert "Permission denied" not in detail
    assert str(sync) not in detail
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors, (
        "expected the OSError to be logged; "
        f"saw {[(r.levelname, r.getMessage()) for r in caplog.records]}"
    )
    logged = " ".join(r.getMessage() for r in errors)
    assert "errno=" in logged
    assert "strerror=" in logged
    assert "Permission denied" in logged or str(sync) in logged


def test_patch_settings_unwritable_sync_dir_is_503(
    unwritable_sync_dir: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import config

    monkeypatch.setattr(config, "SYNC_DIR", str(unwritable_sync_dir))
    # The handler applies the value before the write. Put it back even
    # though the file never lands.
    monkeypatch.setattr(config, "CATEGORIZE_MODE", config.CATEGORIZE_MODE)
    app = FastAPI()
    app.include_router(settings_router)
    client = TestClient(app)
    with caplog.at_level(logging.ERROR):
        resp = client.patch("/settings", json={"categorize_mode": "manual"})
    _assert_oserror_503(resp, caplog, unwritable_sync_dir, _SETTINGS_OS_ERROR_DETAIL)


def test_patch_preferences_unwritable_sync_dir_is_503(
    unwritable_sync_dir: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import config

    monkeypatch.setattr(config, "SYNC_DIR", str(unwritable_sync_dir))
    app = FastAPI()
    app.include_router(user_state_router)
    client = TestClient(app)
    with caplog.at_level(logging.ERROR):
        resp = client.patch("/user-state/preferences", json={"theme": "dark"})
    _assert_oserror_503(
        resp, caplog, unwritable_sync_dir, _PREFERENCES_OS_ERROR_DETAIL,
    )


async def _write_returns_false(*_args, **_kwargs) -> bool:
    return False


async def _raise_edeadlk(*_args, **_kwargs) -> bool:
    raise OSError(errno.EDEADLK, "Resource deadlock avoided")


def test_settings_edeadlk_detail_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import config

    monkeypatch.setattr(config, "SYNC_DIR", str(tmp_path))
    monkeypatch.setattr(config, "CATEGORIZE_MODE", config.CATEGORIZE_MODE)
    app = FastAPI()
    app.include_router(settings_router)
    client = TestClient(app)
    with patch(
        "app.sync.user_state.write_settings_with_retry",
        new=_write_returns_false,
    ):
        resp = client.patch("/settings", json={"categorize_mode": "manual"})
    assert resp.status_code == 503
    assert resp.json()["detail"] == _SETTINGS_EDEADLK_DETAIL


def test_preferences_edeadlk_detail_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import config

    monkeypatch.setattr(config, "SYNC_DIR", str(tmp_path))
    app = FastAPI()
    app.include_router(user_state_router)
    client = TestClient(app)
    with patch(
        "app.routers.user_state.write_preferences_with_retry",
        new=_write_returns_false,
    ):
        resp = client.patch("/user-state/preferences", json={"theme": "dark"})
    assert resp.status_code == 503
    assert resp.json()["detail"] == _PREFERENCES_EDEADLK_DETAIL


def test_settings_raised_edeadlk_uses_lock_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import config

    monkeypatch.setattr(config, "SYNC_DIR", str(tmp_path))
    monkeypatch.setattr(config, "CATEGORIZE_MODE", config.CATEGORIZE_MODE)
    app = FastAPI()
    app.include_router(settings_router)
    client = TestClient(app)
    with patch(
        "app.sync.user_state.write_settings_with_retry",
        new=_raise_edeadlk,
    ):
        resp = client.patch("/settings", json={"categorize_mode": "manual"})
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail == _SETTINGS_EDEADLK_DETAIL
    assert "Resource deadlock avoided" not in detail


def test_preferences_raised_edeadlk_uses_lock_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import config

    monkeypatch.setattr(config, "SYNC_DIR", str(tmp_path))
    app = FastAPI()
    app.include_router(user_state_router)
    client = TestClient(app)
    with patch(
        "app.routers.user_state.write_preferences_with_retry",
        new=_raise_edeadlk,
    ):
        resp = client.patch("/user-state/preferences", json={"theme": "dark"})
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail == _PREFERENCES_EDEADLK_DETAIL
    assert "Resource deadlock avoided" not in detail
