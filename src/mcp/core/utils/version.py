# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Single source of truth for the package version.

Resolution order, cached on the first call:

1. ``VERSION`` file (Docker build artifact, or written by the start scripts)
2. ``pyproject.toml`` (``[project].version``, else Poetry)
3. ``importlib.metadata`` for the distribution named in ``[project].name``
4. ``git describe --tags --always --dirty`` from this file's directory
5. ``0.0.0``

A version that did not come from ``VERSION`` or ``pyproject.toml`` logs a
warning naming that source. The last-resort ``0.0.0`` logs a warning too.
Lookup never raises. All runtime consumers (``/``, ``/health``,
``FastAPI(version=...)``, ``openapi.json``) must call :func:`get_version`.
"""
from __future__ import annotations

import logging
import subprocess
import tomllib
from functools import cache
from pathlib import Path

from core.utils.swallowed import log_swallowed_error

logger = logging.getLogger("ai-companion.version")

_DEFAULT = "0.0.0"
# A wedged git must not hold server startup. The process still boots when
# this checkout has no VERSION file and no usable repository.
_GIT_DESCRIBE_TIMEOUT_S = 2

_SOURCE_VERSION_FILE = "VERSION"
_SOURCE_PYPROJECT = "pyproject.toml"
_SOURCE_METADATA = "importlib.metadata"
_SOURCE_GIT = "git describe"
_SOURCE_FALLBACK = "fallback"
_PRIMARY_SOURCES = frozenset({_SOURCE_VERSION_FILE, _SOURCE_PYPROJECT})


def _candidate_dirs() -> tuple[Path, ...]:
    """This file, then each parent. Tests replace this to avoid the real tree."""
    here = Path(__file__).resolve()
    return (here, *here.parents)


def _read_version_file(path: Path) -> str | None:
    try:
        version = path.read_text().strip()
    except Exception as exc:
        log_swallowed_error("core.utils.version", exc)
        logger.warning("Failed to read %s: %s", path, exc)
        return None
    return version or None


def _read_pyproject(path: Path) -> tuple[str | None, str | None, bool]:
    """Return ``(version, distribution name, stop_walk)``.

    A parse failure sets ``stop_walk`` so a broken file still abandons the
    parent walk, which is what this function did before the later fallbacks.
    """
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
        version = data.get("project", {}).get("version") or data.get("tool", {}).get("poetry", {}).get("version")
        project = data.get("project", {})
        name = project.get("name") if isinstance(project, dict) else None
    except Exception as exc:
        log_swallowed_error("core.utils.version", exc)
        logger.warning("Failed to parse %s: %s", path, exc)
        return None, None, True
    dist_name = name.strip() if isinstance(name, str) and name.strip() else None
    if version:
        text = str(version).strip()
        if text:
            return text, dist_name, False
    return None, dist_name, False


def _version_from_metadata(dist_name: str) -> str | None:
    """Installed distribution version for ``[project].name``, or None."""
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as dist_version

    try:
        found = dist_version(dist_name)
    except PackageNotFoundError:
        return None
    except Exception as exc:
        log_swallowed_error("core.utils.version", exc)
        return None
    text = str(found).strip()
    return text or None


def _version_from_git(cwd: Path) -> str | None:
    """``git describe`` from this file's directory. A leading ``v`` is removed."""
    try:
        proc = subprocess.run(
            ["git", "describe", "--tags", "--always", "--dirty"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_GIT_DESCRIBE_TIMEOUT_S,
            check=False,
        )
    except Exception as exc:
        log_swallowed_error("core.utils.version", exc)
        return None
    if proc.returncode != 0:
        return None
    described = (proc.stdout or "").strip()
    if described.startswith("v"):
        described = described[1:]
    return described or None


def _resolve_version() -> tuple[str, str]:
    """Return ``(version, source)``. ``source`` is one of the ``_SOURCE_*`` names."""
    dist_name: str | None = None
    for parent in _candidate_dirs():
        version_file = parent / "VERSION"
        if version_file.is_file():
            found = _read_version_file(version_file)
            if found:
                return found, _SOURCE_VERSION_FILE

        candidate = parent / "pyproject.toml"
        if not candidate.is_file():
            continue
        found, name, stop = _read_pyproject(candidate)
        if dist_name is None and name:
            dist_name = name
        if found:
            return found, _SOURCE_PYPROJECT
        if stop:
            break

    if dist_name:
        found = _version_from_metadata(dist_name)
        if found:
            return found, _SOURCE_METADATA

    found = _version_from_git(Path(__file__).resolve().parent)
    if found:
        return found, _SOURCE_GIT
    return _DEFAULT, _SOURCE_FALLBACK


def _log_if_fallback(version: str, source: str) -> None:
    if source in _PRIMARY_SOURCES:
        return
    if source == _SOURCE_FALLBACK:
        logger.warning(
            "Package version fell back to %s (source=%s); "
            "VERSION, pyproject.toml, importlib.metadata, and git describe produced nothing",
            _DEFAULT,
            source,
        )
        return
    logger.warning(
        "Package version %s did not come from VERSION or pyproject.toml (source=%s)",
        version,
        source,
    )


@cache
def get_version() -> str:
    """Return the package version string. Cached. Never raises.

    Priority: VERSION file, pyproject.toml, importlib.metadata for the
    distribution named in ``[project].name``, ``git describe`` from this
    file's directory, then ``0.0.0``.
    """
    try:
        version, source = _resolve_version()
    except Exception as exc:
        log_swallowed_error("core.utils.version", exc)
        logger.warning(
            "Package version fell back to %s (source=%s); lookup failed: %s",
            _DEFAULT,
            _SOURCE_FALLBACK,
            exc,
        )
        return _DEFAULT
    _log_if_fallback(version, source)
    return version
