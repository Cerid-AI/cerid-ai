# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Hermetic integrity of the vendored estate telemetry kit.

Recomputes every SHA-256 in ``core/telemetry_kit/VENDOR.json`` over the
vendored file bytes. A local edit that does not re-pin the manifest fails
this test. The kit is edited in cerid-stage and re-vendored, never here.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

KIT_DIR = Path(__file__).resolve().parents[1] / "core" / "telemetry_kit"


def vendor_hash_problems(kit_dir: Path) -> list[str]:
    """Names whose bytes do not match the SHA-256 pinned in ``VENDOR.json``.

    Also reports a missing manifest, a manifest with no files, a missing
    file, and a name that is not a single path component.
    """
    manifest_path = kit_dir / "VENDOR.json"
    if not manifest_path.is_file():
        return [f"missing {manifest_path.name}"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"VENDOR.json is not valid JSON ({exc})"]
    if not isinstance(manifest, dict):
        return ["VENDOR.json is not an object"]
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        return ["VENDOR.json files is empty"]

    problems: list[str] = []
    for name in sorted(files):
        expected = files[name]
        if not isinstance(name, str) or not isinstance(expected, str) or expected == "":
            problems.append(f"{name!r} is not a file and hash")
            continue
        if name in ("", ".", "..") or "/" in name or "\\" in name:
            problems.append(f"{name} is not a single file in the kit directory")
            continue
        path = kit_dir / name
        if not path.is_file():
            problems.append(f"{name} is missing")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            problems.append(f"{name} hash drift: VENDOR.json has {expected}, file is {actual}")
    return problems


@pytest.mark.unit
def test_vendored_kit_matches_vendor_json_hashes():
    problems = vendor_hash_problems(KIT_DIR)
    assert problems == [], problems
