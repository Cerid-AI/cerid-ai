# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The typecheck job installs the pins the image ships.

Installing ``requirements.txt`` resolved a newer sentry-sdk than
``requirements.lock`` on the scheduled run of 2026-11-30, and mypy failed
on call sites that match the locked SDK. The dev lock is what provides
mypy; it is not in the runtime lock.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "typecheck.sh"


def _install_lines() -> str:
    kept = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            kept.append(stripped)
    return "\n".join(kept)


def test_typecheck_installs_both_locks_and_not_the_ranges() -> None:
    body = _install_lines()
    assert "pip install --require-hashes -r src/mcp/requirements.lock" in body
    assert "pip install --require-hashes -r src/mcp/requirements-dev.lock" in body
    assert "requirements.txt" not in body
    assert "requirements-dev.txt" not in body


def test_mypy_is_pinned_in_the_dev_lock() -> None:
    lock = (REPO / "src" / "mcp" / "requirements-dev.lock").read_text(encoding="utf-8")
    assert "\nmypy==" in f"\n{lock}"
