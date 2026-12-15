# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""get_version() fallbacks after VERSION and pyproject.toml are exhausted.

The path walk and git subprocess are patched, so these tests never read the
real checkout and never run git.
"""
from __future__ import annotations

import importlib.metadata
import logging
import subprocess
from pathlib import Path

import pytest

import core.utils.version as version_mod

_FALLBACK_MARK = "fell back to 0.0.0 (source=fallback)"


class _GitResult:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture(autouse=True)
def _reset_version_cache():
    version_mod.get_version.cache_clear()
    yield
    version_mod.get_version.cache_clear()


def _pin(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setattr(version_mod, "_candidate_dirs", lambda: (root,))
    version_mod.get_version.cache_clear()


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "ai-companion.version" and record.levelno >= logging.WARNING
    ]


def _refuse(label: str):
    """Fail the test if this version source is consulted."""

    def _inner(*args, **_kwargs):
        raise AssertionError(f"{label} should not be consulted ({args!r})")

    return _inner


def test_version_file_wins_without_a_fallback_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "VERSION").write_text("2.1.0\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "ignored"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    _pin(monkeypatch, tmp_path)

    monkeypatch.setattr(version_mod.subprocess, "run", _refuse("git describe"))
    monkeypatch.setattr(importlib.metadata, "version", _refuse("importlib.metadata"))
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "2.1.0"
    assert _warnings(caplog) == []


def test_pyproject_wins_without_a_fallback_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "cerid-ai"\nversion = "1.0.10"\n',
        encoding="utf-8",
    )
    _pin(monkeypatch, tmp_path)
    monkeypatch.setattr(version_mod.subprocess, "run", _refuse("git describe"))
    monkeypatch.setattr(importlib.metadata, "version", _refuse("importlib.metadata"))
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "1.0.10"
    assert _warnings(caplog) == []


def test_poetry_version_counts_as_pyproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.poetry]\nversion = "7.7.7"\n', encoding="utf-8")
    _pin(monkeypatch, tmp_path)
    monkeypatch.setattr(version_mod.subprocess, "run", _refuse("git describe"))
    monkeypatch.setattr(importlib.metadata, "version", _refuse("importlib.metadata"))
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "7.7.7"
    assert _warnings(caplog) == []


def test_metadata_uses_project_name_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "cerid-from-pyproject"\n', encoding="utf-8")
    _pin(monkeypatch, tmp_path)
    seen: list[str] = []

    def _fake_version(name: str) -> str:
        seen.append(name)
        return "5.4.3"

    monkeypatch.setattr(importlib.metadata, "version", _fake_version)
    monkeypatch.setattr(version_mod.subprocess, "run", _refuse("git describe"))
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "5.4.3"
    assert seen == ["cerid-from-pyproject"]
    warnings = _warnings(caplog)
    assert any("source=importlib.metadata" in message for message in warnings)
    assert any("did not come from VERSION or pyproject.toml" in message for message in warnings)
    assert not any(_FALLBACK_MARK in message for message in warnings)


def test_git_describe_strips_a_leading_v_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "cerid-from-pyproject"\n', encoding="utf-8")
    _pin(monkeypatch, tmp_path)
    order: list[str] = []

    def _missing(name: str) -> str:
        order.append(f"metadata:{name}")
        raise importlib.metadata.PackageNotFoundError(name)

    def _git(args, **kwargs):
        order.append("git")
        assert list(args) == ["git", "describe", "--tags", "--always", "--dirty"]
        assert Path(kwargs["cwd"]) == Path(version_mod.__file__).resolve().parent
        assert 0 < kwargs["timeout"] <= 5
        assert kwargs["check"] is False
        assert kwargs.get("shell") in (None, False)
        return _GitResult(0, "v1.2.3-dirty\n")

    monkeypatch.setattr(importlib.metadata, "version", _missing)
    monkeypatch.setattr(version_mod.subprocess, "run", _git)
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "1.2.3-dirty"
    assert order == ["metadata:cerid-from-pyproject", "git"]
    warnings = _warnings(caplog)
    assert any("source=git describe" in message for message in warnings)
    assert not any(_FALLBACK_MARK in message for message in warnings)


def test_git_failure_warns_and_returns_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _pin(monkeypatch, tmp_path)
    monkeypatch.setattr(version_mod.subprocess, "run", lambda *_a, **_k: _GitResult(1, "", "fatal"))
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "0.0.0"
    assert any(_FALLBACK_MARK in message for message in _warnings(caplog))


def test_git_timeout_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _pin(monkeypatch, tmp_path)

    def _timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["git", "describe"], timeout=2)

    monkeypatch.setattr(version_mod.subprocess, "run", _timeout)
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "0.0.0"
    assert any(_FALLBACK_MARK in message for message in _warnings(caplog))


def test_metadata_error_falls_through_to_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "cerid-from-pyproject"\n', encoding="utf-8")
    _pin(monkeypatch, tmp_path)

    def _boom(name: str) -> str:
        raise RuntimeError(f"metadata down for {name}")

    monkeypatch.setattr(importlib.metadata, "version", _boom)
    monkeypatch.setattr(version_mod.subprocess, "run", lambda *_a, **_k: _GitResult(0, "abc1234\n"))
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "abc1234"
    assert any("source=git describe" in message for message in _warnings(caplog))


def test_broken_pyproject_falls_through_to_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "pyproject.toml").write_text("not = [toml\n", encoding="utf-8")
    _pin(monkeypatch, tmp_path)
    monkeypatch.setattr(importlib.metadata, "version", _refuse("importlib.metadata"))
    monkeypatch.setattr(version_mod.subprocess, "run", lambda *_a, **_k: _GitResult(0, "v8.8.8\n"))
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "8.8.8"
    assert any("source=git describe" in message for message in _warnings(caplog))


def test_walk_failure_never_raises_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom() -> tuple[Path, ...]:
        raise RuntimeError("walk exploded")

    monkeypatch.setattr(version_mod, "_candidate_dirs", _boom)
    version_mod.get_version.cache_clear()
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "0.0.0"
    assert any(_FALLBACK_MARK in message for message in _warnings(caplog))


def test_get_version_is_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _pin(monkeypatch, tmp_path)
    calls = {"n": 0}

    def _git(*_args, **_kwargs):
        calls["n"] += 1
        return _GitResult(0, "v1.4.0\n")

    monkeypatch.setattr(version_mod.subprocess, "run", _git)
    with caplog.at_level(logging.WARNING, logger="ai-companion.version"):
        assert version_mod.get_version() == "1.4.0"
        assert version_mod.get_version() == "1.4.0"
    assert calls["n"] == 1
    assert len([message for message in _warnings(caplog) if "source=git describe" in message]) == 1
