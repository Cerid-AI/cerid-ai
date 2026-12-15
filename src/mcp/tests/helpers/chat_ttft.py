# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Which SSE line is a generated token.

The chat proxy writes a ``cerid_meta`` frame before any model text. A
measurement that stops on the first ``data:`` line times that frame.
An ``error`` frame fails at once and names that error. A stream that
ends without model text says so and lists the frames it carried.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any


def sse_data_is_generated_token(line: str) -> bool:
    """True when ``line`` carries model text.

    Routing frames (``cerid_meta``, ``cerid_meta_update``), ``[DONE]``,
    error objects, and a role-only delta are not tokens.
    """
    if not line.startswith("data:"):
        return False
    payload = line[len("data:") :].strip()
    if not payload or payload == "[DONE]":
        return False
    try:
        obj = json.loads(payload)
    except json.JSONDecodeError:
        return False
    if not isinstance(obj, dict):
        return False
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return False
    first = choices[0]
    delta = first.get("delta") if isinstance(first.get("delta"), dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = delta.get("content")
    if content is None:
        content = message.get("content")
    return isinstance(content, str) and content != ""


def _data_object(line: str) -> dict[str, Any] | None:
    """JSON object on a ``data:`` line, or None when the line is not one."""
    if not line.startswith("data:"):
        return None
    payload = line[len("data:") :].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        obj = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    return obj


def _error_frame_text(error: Any) -> str:
    """Name an error frame's message, type, and code."""
    if isinstance(error, dict):
        message = error.get("message")
        error_type = error.get("type")
        code = error.get("code")
    else:
        message = error
        error_type = None
        code = None
    return f"message={message!r} type={error_type!r} code={code!r}"


def _is_role_only(obj: Mapping[str, Any]) -> bool:
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return False
    delta = choices[0].get("delta")
    if not isinstance(delta, dict) or "role" not in delta:
        return False
    content = delta.get("content")
    return not (isinstance(content, str) and content != "")


def _frame_kind(line: str, obj: dict[str, Any] | None) -> str:
    """Kind of a line that is not model text, in encounter order for the failure."""
    if not line.strip():
        return "blank"
    if line.lstrip().startswith(":"):
        return "keep-alive"
    if obj is not None:
        if "error" in obj:
            return "error"
        if "cerid_meta_update" in obj:
            return "cerid_meta_update"
        if "cerid_meta" in obj:
            return "cerid_meta"
        if _is_role_only(obj):
            return "role"
        return "other"
    if line.startswith("data:"):
        payload = line[len("data:") :].strip()
        if payload == "[DONE]":
            return "done"
    return "other"


def first_generated_token_line(lines: Iterable[str]) -> str:
    """Return the first SSE line that carries model text.

    Routing frames (``cerid_meta``, ``cerid_meta_update``), role-only
    deltas, keep-alives, and blank lines are skipped. An ``error``
    object raises ``AssertionError`` at once, and the message names
    that frame's message, type, and code. When the lines run out,
    raises ``AssertionError`` with ``stream ended with no model content``
    and the frame kinds that were seen, in the order they first appeared.
    """
    seen: list[str] = []
    for line in lines:
        obj = _data_object(line)
        if obj is not None and "error" in obj:
            raise AssertionError(f"stream error frame: {_error_frame_text(obj['error'])}")
        if sse_data_is_generated_token(line):
            return line
        kind = _frame_kind(line, obj)
        if kind not in seen:
            seen.append(kind)
    listing = ", ".join(seen) if seen else "none"
    raise AssertionError(f"stream ended with no model content (frames seen: {listing})")


def served_local_chat_model(routing: Mapping[str, Any]) -> str | None:
    """The local chat model the routing snapshot (``GET /providers/routing``) says is served.

    ``ollama_models`` already holds only chat-capable names and is empty when
    the local server is unreachable; the first entry is the benchmark model.
    ``None`` means no local case can run.
    """
    if not routing.get("ollama_available"):
        return None
    models = routing.get("ollama_models")
    if not isinstance(models, list) or not models:
        return None
    first = models[0]
    return first if isinstance(first, str) and first else None
