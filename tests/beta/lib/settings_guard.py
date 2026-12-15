# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Put the shared settings document back after a beta /settings write.

Settings are one file, ``user/settings.json``. The server has tenant ids for
auth and retrieval, and PATCH /settings never reads them, so these tests
cannot aim at a test tenant. GET /settings/snapshot returns that document
with a server signature; POST /settings/restore writes the same document
back when the test ends, including when it raises.

This module runs in the beta image, which does not install the MCP server.
It talks to the snapshot route instead of signing anything itself.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


class SettingsRestoreError(AssertionError):
    """The settings document could not be snapshotted or put back."""


def _require(response: Any, what: str) -> dict[str, Any]:
    status = getattr(response, "status_code", None)
    if status != 200:
        text = getattr(response, "text", "")
        raise SettingsRestoreError(f"{what} failed ({status}): {text}")
    body = response.json()
    if not isinstance(body, dict):
        raise SettingsRestoreError(f"{what} did not return an object")
    return body


@contextmanager
def restore_settings_after(client: Any) -> Iterator[None]:
    """Snapshot ``/settings/snapshot`` and restore that document in a ``finally``."""
    snapshot = _require(client.get("/settings/snapshot"), "GET /settings/snapshot")
    document = snapshot.get("document")
    issued_at = snapshot.get("issued_at")
    signature = snapshot.get("signature")
    if not isinstance(document, dict):
        raise SettingsRestoreError("GET /settings/snapshot document is not an object")
    if not isinstance(issued_at, str) or not isinstance(signature, str):
        raise SettingsRestoreError("GET /settings/snapshot is missing issued_at or signature")
    runtime = _require(client.get("/settings"), "GET /settings")
    memory: dict[str, Any] = {}
    if "enable_feedback_loop" in runtime:
        memory["enable_feedback_loop"] = runtime["enable_feedback_loop"]
    document = copy.deepcopy(document)

    try:
        yield
    finally:
        restored = client.post(
            "/settings/restore",
            json={
                "document": document,
                "memory": memory,
                "issued_at": issued_at,
                "signature": signature,
            },
        )
        status = getattr(restored, "status_code", None)
        if status != 200:
            text = getattr(restored, "text", "")
            raise SettingsRestoreError(
                f"POST /settings/restore failed ({status}): {text}"
            )
