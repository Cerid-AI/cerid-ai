# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Resolve a Cerid Swift helper binary.

Lookup order, first existing file wins:

1. ``env_var``, when that argument is set and the path exists
2. ``shutil.which(name)`` (the desktop app puts helpers on ``PATH``)
3. ``<repo>/packages/desktop/swift/build/<name>``
4. ``$CERID_APPLE_HELPER_DIR/<name>``

Step 4 is the last fallback. When ``CERID_APPLE_HELPER_DIR`` is unset the
result matches the per-plugin lookups this replaced.
"""
from __future__ import annotations

import os
import shutil


def _repo_root() -> str:
    # This file is src/mcp/core/utils/swift_helper.py. Four parents up is the
    # repository root, the same depth as plugins/<name>/data_source.py.
    return os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."),
    )


def _env_override(env_var: str | None) -> str | None:
    """Return ``env_var`` when it names an existing file.

    The known helper overrides are read as string literals so
    ``scripts/gen_env_example.py`` keeps them in ``.env.example``. A caller
    may still pass another name; that one is read through the variable.
    """
    if not env_var:
        return None
    if env_var == "CERID_HELPER_CERIDMAIL":
        override = os.getenv("CERID_HELPER_CERIDMAIL")
    elif env_var == "CERID_HELPER_CERIDEK":
        override = os.getenv("CERID_HELPER_CERIDEK")
    else:
        override = os.getenv(env_var)
    if override and os.path.exists(override):
        return override
    return None


def resolve_swift_helper(name: str, env_var: str | None = None) -> str | None:
    """Return the helper binary path, or None when no candidate exists."""
    override = _env_override(env_var)
    if override:
        return override

    on_path = shutil.which(name)
    if on_path:
        return on_path

    dev_path = os.path.join(
        _repo_root(), "packages", "desktop", "swift", "build", name,
    )
    if os.path.exists(dev_path):
        return dev_path

    helper_dir = os.getenv("CERID_APPLE_HELPER_DIR")
    if helper_dir:
        candidate = os.path.join(helper_dir, name)
        if os.path.exists(candidate):
            return candidate
    return None
