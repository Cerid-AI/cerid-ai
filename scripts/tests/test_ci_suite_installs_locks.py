# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The test and mutation jobs install the pins the image ships.

The typecheck job was pinned in the same way after the 2026-11-30 run.
These two still installed ``requirements.txt``, and the 2026-12-03 test
job collected against sentry-sdk 3.x. ``sentry_sdk.scrubber`` is the 2.72
module the lock and the call sites use.
"""
from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = (
    REPO / "scripts" / "ci" / "test.sh",
    REPO / "scripts" / "ci" / "mutation.sh",
)


def _install_lines(path: Path) -> str:
    kept = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            kept.append(stripped)
    return "\n".join(kept)


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda path: path.name)
def test_suite_jobs_install_both_locks_and_not_the_ranges(script: Path) -> None:
    body = _install_lines(script)
    assert "pip install --require-hashes -r src/mcp/requirements.lock" in body
    assert "pip install --require-hashes -r src/mcp/requirements-dev.lock" in body
    assert "requirements.txt" not in body
    assert "requirements-dev.txt" not in body
    assert "pip install pytest " not in body


def test_mutation_script_still_runs_the_harness() -> None:
    body = _install_lines(REPO / "scripts" / "ci" / "mutation.sh")
    assert "python scripts/mutation_check.py" in body


def test_preservation_install_takes_the_locked_bcrypt_wheel() -> None:
    """chromadb pulls bcrypt. An unpinned install on the Mac Pro built it
    from source on 2026-12-03 and stopped because Rust was not there.
    The lock ships 5.0.0, which publishes a wheel."""
    if not (REPO / ".sync-manifest.yaml").exists():
        pytest.skip("the public tree keeps its own ci.yml, which the sync manifest leaves to hand")
    text = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "--only-binary=bcrypt" in text
    assert "bcrypt==5.0.0" in text
