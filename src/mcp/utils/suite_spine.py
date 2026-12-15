# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Payload-free suite envelopes.

One fact, owned here: a named caller reached Cerid, or an in-process agent
actuation said so in a closed envelope. The ring keeps ``from``, ``to``,
``kind``, ``outcome``, ``latencyMs``, and the server's clock. A query, a
title, a path, a file, or an amount is rejected with the event, not stored
beside it.

A retrieval's similarity is a second fact on the same stream: the domain, the
score, the rank, the call that produced it, and the clock. The chunk's text
is not a field of that fact. A score at or above zero is kept, including one
a quality boost pushed past one. When a request skips a row, one omit frame
says how many were kept and how many were not drawn. A chunk may also name
the anneal run that produced it. A row that has no run id stays closed
without that field.

The Deck reads the live ring through ``GET /sdk/v1/suite/stream`` and the
last day through ``GET /sdk/v1/suite/recent``. It does not read this module.
The day file holds the same closed fields and drops a row after 24 hours.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import math
import os
import re
import threading
import time
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

_SYSTEMS = frozenset({
    "cerid-ai",
    "boardroom",
    "trading",
    "finance",
    "hub",
    "operator",
    "local-model",
    "steward",
    "supervisor",
    "gui",
    "household",
    "ingest",
    "stage",
})
_DOMAIN = re.compile(r"^domain/[a-z][a-z0-9_]{0,63}$")
_TOKEN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RUN_ID = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_CLIENTS = {
    "trading-agent": "trading",
    "cerid-finance": "finance",
    "cerid-anneal": "supervisor",
    "gui": "gui",
    "household-helper": "household",
    "stage": "stage",
    # One ingest node. These writers already reach Cerid. An eval harness does not.
    "apple_mail": "ingest",
    "apple_notes": "ingest",
    "apple_calendar": "ingest",
    "apple_photos": "ingest",
    "apple_reminders": "ingest",
    "imessage": "ingest",
    "folder_scanner": "ingest",
    "cli-ingest": "ingest",
    "webhook": "ingest",
}
_CHUNK_CAP = 8
_CHUNK_FIELDS = ("domain", "score", "rank", "call", "at")
_OMIT_FIELDS = ("kept", "omitted", "at")
_KINDS = frozenset({"sdk", "mcp", "retrieval"})
_OUTCOMES = frozenset({"ok", "error", "denied"})
_FIELDS = ("from", "to", "kind", "outcome", "latencyMs")
_RING_MAX = 256
_LATENCY_MAX_MS = 3_600_000
_RETAIN_MS = 24 * 60 * 60 * 1000
_RETAIN_CAP = 20_000

_lock = threading.Lock()
# Compaction (dropping rows past 24 hours) runs at most this often, or once appends pass the cap: a rewrite per
# event cost a full read and write of the day file about four times a second (2026-12-07).
_COMPACT_EVERY_MS = 10 * 60 * 1000
_compact = {"at": 0, "appended": 0}
_ring: deque[dict[str, Any]] = deque(maxlen=_RING_MAX)
_seq = 0
_call = 0
_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("suite_spine_run_id", default=None)


def suite_node(client_id: object) -> str | None:
    """The suite node an ``X-Client-ID`` maps to. An unknown client does not."""
    if not isinstance(client_id, str):
        return None
    return _CLIENTS.get(client_id)


def register_suite_client(client_id: str, node: str) -> None:
    """Add one caller. An internal product registers its own client id at bootstrap."""
    if not client_id or node not in _SYSTEMS:
        return
    _CLIENTS[client_id] = node


def bind_request_run(header: object) -> contextvars.Token[str | None] | None:
    """Bind a valid anneal run id for this task. An invalid header binds nothing."""
    if not isinstance(header, str) or _RUN_ID.fullmatch(header) is None:
        return None
    return _run_id.set(header)


def reset_request_run(token: contextvars.Token[str | None]) -> None:
    _run_id.reset(token)


def _bound_run() -> str | None:
    bound = _run_id.get()
    if isinstance(bound, str) and _RUN_ID.fullmatch(bound) is not None:
        return bound
    return None


def _node(value: object) -> bool:
    return (isinstance(value, str) and value in _SYSTEMS) or (
        isinstance(value, str) and _DOMAIN.fullmatch(value) is not None
    )


def _latency(value: object) -> int | None | bool:
    """A millisecond count, None, or False when the value is not a latency."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if not (0 <= value <= _LATENCY_MAX_MS):
        return False
    return int(value)


def accept(raw: object) -> dict[str, Any] | None:
    """The closed envelope, or None. Extra keys reject the whole event.

    ``runId`` is optional. A present one must be an anneal run-id token.
    """
    if not isinstance(raw, dict):
        return None
    keys = set(raw)
    if keys != set(_FIELDS) and keys != set(_FIELDS) | {"runId"}:
        return None
    latency = _latency(raw["latencyMs"])
    if latency is False:
        return None
    if not _node(raw["from"]) or not _node(raw["to"]) or raw["from"] == raw["to"]:
        return None
    if raw["kind"] not in _KINDS or raw["outcome"] not in _OUTCOMES:
        return None
    item = {
        "from": raw["from"],
        "to": raw["to"],
        "kind": raw["kind"],
        "outcome": raw["outcome"],
        "latencyMs": latency,
        "at": int(time.time() * 1000),
    }
    if "runId" in raw:
        run_id = raw["runId"]
        if not isinstance(run_id, str) or _RUN_ID.fullmatch(run_id) is None:
            return None
        item["runId"] = run_id
    return item


def _retain_path() -> Path:
    return Path(os.getenv("DATA_DIR", "data")) / "suite-spine.jsonl"


def _closed_body(item: dict[str, Any]) -> dict[str, Any]:
    event = item.get("event")
    if event == "chunk":
        return _chunk_body(item)
    if event == "omit":
        return {key: item[key] for key in _OMIT_FIELDS}
    keys = (*_FIELDS, "at") if "runId" not in item else (*_FIELDS, "runId", "at")
    return {key: item[key] for key in keys}


def _persist_locked(item: dict[str, Any]) -> None:
    """Append the row; compact the day file on its interval or past the cap. Caller holds the lock."""
    try:
        path = _retain_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        now = int(item["at"])
        line = json.dumps(_closed_body(item), separators=(",", ":"))
        due = now - _compact["at"] >= _COMPACT_EVERY_MS or _compact["appended"] >= _RETAIN_CAP // 4
        if not due:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            _compact["appended"] += 1
            return
        floor = now - _RETAIN_MS
        kept: list[str] = []
        if path.exists():
            for old in path.read_text(encoding="utf-8").splitlines():
                if not old:
                    continue
                try:
                    row = json.loads(old)
                except json.JSONDecodeError:
                    continue
                at = row.get("at") if isinstance(row, dict) else None
                if isinstance(at, int) and not isinstance(at, bool) and at >= floor:
                    kept.append(old)
        kept.append(line)
        if len(kept) > _RETAIN_CAP:
            kept = kept[-_RETAIN_CAP:]
        tmp = path.with_suffix(".jsonl.tmp")
        tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        _compact["at"] = now
        _compact["appended"] = 0
    except OSError:
        return


def _with_bound_run(raw: object) -> object:
    if not isinstance(raw, dict) or "runId" in raw:
        return raw
    bound = _bound_run()
    if bound is None:
        return raw
    return {**raw, "runId": bound}


def record(raw: object) -> bool:
    """Append one accepted envelope. The clock is stamped here, not by the caller."""
    global _seq
    item = accept(_with_bound_run(raw))
    if item is None:
        return False
    with _lock:
        _seq += 1
        item["seq"] = _seq
        _ring.append(item)
        _persist_locked(item)
    return True


def note_suite_metadata(metadata: object) -> None:
    """Project ``metadata['suite']`` onto the ring. Anything else, including the message, is ignored."""
    if not isinstance(metadata, dict):
        return
    suite = metadata.get("suite")
    if isinstance(suite, dict):
        record(suite)


def _chunk_score(row: dict[str, Any]) -> float | None:
    if "relevance" in row:
        raw = row["relevance"]
    elif "adjusted_score" in row:
        raw = row["adjusted_score"]
    elif "score" in row:
        raw = row["score"]
    else:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw) or raw < 0:
        return None
    return float(raw)


def _chunk_domain(row: dict[str, Any], fallback: str | None) -> str | None:
    raw = row.get("domain")
    if isinstance(raw, str) and _TOKEN.fullmatch(raw):
        return raw
    if isinstance(fallback, str) and _TOKEN.fullmatch(fallback):
        return fallback
    return None


def _next_call() -> int:
    global _call
    with _lock:
        _call += 1
        return _call


def _chunk_body(item: dict[str, Any]) -> dict[str, Any]:
    body = {key: item[key] for key in _CHUNK_FIELDS}
    run_id = item.get("runId")
    if isinstance(run_id, str):
        body["runId"] = run_id
    return body


def _append_chunk(domain: str, score: float, rank: int, call: int) -> bool:
    global _seq
    if not (0 <= rank < _CHUNK_CAP):
        return False
    item = {
        "event": "chunk",
        "domain": domain,
        "score": score,
        "rank": rank,
        "call": call,
        "at": int(time.time() * 1000),
    }
    bound = _bound_run()
    if bound is not None:
        item["runId"] = bound
    with _lock:
        _seq += 1
        item["seq"] = _seq
        _ring.append(item)
        _persist_locked(item)
    return True


def _append_omit(kept: int, omitted: int) -> None:
    global _seq
    item = {
        "event": "omit",
        "kept": kept,
        "omitted": omitted,
        "at": int(time.time() * 1000),
    }
    with _lock:
        _seq += 1
        item["seq"] = _seq
        _ring.append(item)
        _persist_locked(item)


def note_retrieval_rows(client_id: object, rows: object, *, fallback_domain: str | None = None) -> None:
    """Record up to eight similarities for a mapped client. Text on a row is ignored.

    Every chunk from one call shares that call's number. A skipped row, including
    one past the cap, produces one omit frame and no text.
    """
    if suite_node(client_id) is None or not isinstance(rows, list):
        return
    call = _next_call()
    rank = 0
    kept = 0
    for row in rows:
        if rank >= _CHUNK_CAP:
            break
        if not isinstance(row, dict):
            continue
        domain = _chunk_domain(row, fallback_domain)
        score = _chunk_score(row)
        if domain is None or score is None:
            continue
        if _append_chunk(domain, score, rank, call):
            rank += 1
            kept += 1
    omitted = len(rows) - kept
    if omitted > 0:
        _append_omit(kept, omitted)


def recent(after_seq: int = 0) -> list[dict[str, Any]]:
    with _lock:
        return [dict(item) for item in _ring if item["seq"] > after_seq]


def retained(since: int = 0) -> list[dict[str, Any]]:
    """Closed records at or after ``since``, newest last, from the day file."""
    floor = max(since, int(time.time() * 1000) - _RETAIN_MS)
    with _lock:
        try:
            text = _retain_path().read_text(encoding="utf-8")
        except OSError:
            return []
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        at = row.get("at")
        if isinstance(at, int) and not isinstance(at, bool) and at >= floor:
            rows.append(row)
    if len(rows) > _RETAIN_CAP:
        rows = rows[-_RETAIN_CAP:]
    return rows


def clear_for_tests() -> None:
    global _seq, _call
    with _lock:
        _ring.clear()
        _seq = 0
        _call = 0
        _compact["at"] = 0
        _compact["appended"] = 0
        _run_id.set(None)
        try:
            _retain_path().unlink(missing_ok=True)
        except OSError:
            return


def frame(item: dict[str, Any]) -> str:
    event = item.get("event")
    if event == "chunk":
        return f"event: chunk\ndata: {json.dumps(_chunk_body(item), separators=(',', ':'))}\n\n"
    if event == "omit":
        body = {key: item[key] for key in _OMIT_FIELDS}
        return f"event: omit\ndata: {json.dumps(body, separators=(',', ':'))}\n\n"
    keys = (*_FIELDS, "at") if "runId" not in item else (*_FIELDS, "runId", "at")
    body = {key: item[key] for key in keys}
    return f"event: suite\ndata: {json.dumps(body, separators=(',', ':'))}\n\n"


async def stream_events() -> AsyncIterator[str]:
    """Replay the ring, then poll it. Comment lines keep the connection open while nothing arrives."""
    last = 0
    while True:
        batch = recent(last)
        if batch:
            for item in batch:
                last = item["seq"]
                yield frame(item)
        else:
            yield ": keepalive\n\n"
        await asyncio.sleep(0.25)
