# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Count a product's SDK call without keeping what it asked.

The caller is ``X-Client-ID``, mapped onto the suite node that already exists
for that product. A retrieval also names its domain, and only the domain:
the rest of the body is parsed and dropped. A 403 whose body says
``consumer_domain_restricted`` or ``private_mode`` is a refusal at the domain
wall. Any other failure is an error. The GUI, the household helper, and the house writers (mail, notes, calendar,
photos, reminders, messages, the folder scanner, the cli, and the webhook)
are suite nodes. Those writers share one ingest node. An eval harness is not
a suite link. An unknown client is not recorded.

An ingest that names a domain also counts the write onto that domain. The
domain token is the only field kept. A valid ``X-Anneal-Run`` is copied onto
the envelopes and the chunks of that request. An invalid one is omitted and
the request still succeeds.
"""

from __future__ import annotations

import json
import re
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from utils.suite_spine import bind_request_run, record, reset_request_run, suite_node

_RETRIEVAL = frozenset({
    "/sdk/v1/query",
    "/sdk/v1/search",
    "/sdk/v1/memory/recall",
})
_SDK = _RETRIEVAL | frozenset({
    "/sdk/v1/llm/complete",
    "/sdk/v1/ingest",
    "/sdk/v1/hallucination",
    "/sdk/v1/memory/extract",
})
_DENIED = frozenset({"consumer_domain_restricted", "private_mode"})
_DOMAIN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_BODY_CAP = 65_536
_DENIAL_CAP = 4_096
_FORBIDDEN = 403
_CLIENT_ERROR = 400


def _domains(body: bytes) -> list[str]:
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeError):
        return []
    if not isinstance(parsed, dict):
        return []
    found: list[str] = []
    one = parsed.get("domain")
    if isinstance(one, str):
        found.append(one)
    many = parsed.get("domains")
    if isinstance(many, list):
        found.extend(item for item in many if isinstance(item, str))
    out: list[str] = []
    for item in found:
        if _DOMAIN.fullmatch(item) and item not in out:
            out.append(item)
    return out


def _reason_in(body: bytes) -> str | None:
    if len(body) > _DENIAL_CAP:
        return None
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    detail = parsed.get("detail")
    reason = detail.get("retrieval_reason") if isinstance(detail, dict) else parsed.get("retrieval_reason")
    return reason if isinstance(reason, str) else None


async def _denial(response: Response) -> tuple[str | None, Response]:
    """The domain-wall reason, if this 403 names one. A drained body is put back."""
    if response.status_code != _FORBIDDEN:
        return None, response
    body = getattr(response, "body", None)
    if isinstance(body, (bytes, bytearray)):
        return _reason_in(bytes(body)), response
    chunks: list[bytes] = []
    async for chunk in response.body_iterator:  # type: ignore[attr-defined]
        chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode())
    raw = b"".join(chunks)
    rebuilt = Response(
        content=raw,
        status_code=response.status_code,
        headers=dict(response.headers),
        media_type=response.media_type,
    )
    return _reason_in(raw), rebuilt


class SuiteSpineMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        token = bind_request_run(request.headers.get("x-anneal-run"))
        try:
            return await self._count(request, call_next)
        finally:
            if token is not None:
                reset_request_run(token)

    async def _count(self, request: Request, call_next):
        path = request.url.path.rstrip("/") or "/"
        client = suite_node(request.headers.get("x-client-id", ""))
        watch = request.method == "POST" and client is not None and path in _SDK
        domains: list[str] = []
        if watch and (path in _RETRIEVAL or path == "/sdk/v1/ingest"):
            length = request.headers.get("content-length")
            if length is not None and length.isdigit() and int(length) <= _BODY_CAP:
                domains = _domains(await request.body())
        start = time.perf_counter()
        response = await call_next(request)
        if not watch or client is None:
            return response
        elapsed = int((time.perf_counter() - start) * 1000)
        reason, response = await _denial(response)
        if reason in _DENIED:
            outcome = "denied"
        elif response.status_code >= _CLIENT_ERROR:
            outcome = "error"
        else:
            outcome = "ok"
        record({
            "from": client,
            "to": "cerid-ai",
            "kind": "sdk",
            "outcome": outcome,
            "latencyMs": elapsed,
        })
        if path in _RETRIEVAL:
            for domain in domains:
                record({
                    "from": "cerid-ai",
                    "to": f"domain/{domain}",
                    "kind": "retrieval",
                    "outcome": outcome,
                    "latencyMs": elapsed,
                })
        elif path == "/sdk/v1/ingest":
            for domain in domains:
                record({
                    "from": client,
                    "to": f"domain/{domain}",
                    "kind": "sdk",
                    "outcome": outcome,
                    "latencyMs": elapsed,
                })
        return response
