# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Local log for browser errors when Sentry has no DSN.

The production web build posts here (``POST /client-errors``, reached by the
SPA as ``/api/mcp/client-errors`` so nginx can inject the API key). The record
is a capped diagnostic: message, name, truncated stack, url path, release,
timestamp. Cookies and anything outside that shape are rejected.
"""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

logger = logging.getLogger("ai-companion.client_errors")

router = APIRouter(tags=["client-errors"])

# Small on purpose. A stack trace fits; a pasted document does not.
MAX_BODY_BYTES = 4096

_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_ERROR_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_$]{0,79}$")


class ClientErrorRecord(BaseModel):
    """The only fields the browser is allowed to send."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=500)
    name: str = Field(min_length=1, max_length=80)
    stack: str = Field(default="", max_length=2000)
    path: str = Field(min_length=1, max_length=300)
    release: str = Field(default="", max_length=80)
    timestamp: str = Field(min_length=20, max_length=40)

    @field_validator("name")
    @classmethod
    def name_is_an_error_name(cls, value: str) -> str:
        if _ERROR_NAME.fullmatch(value) is None:
            raise ValueError("name must be an error name")
        return value

    @field_validator("path")
    @classmethod
    def path_is_a_url_path(cls, value: str) -> str:
        if (
            not value.startswith("/")
            or "?" in value
            or "#" in value
            or "\\" in value
            or "://" in value
            or " " in value
        ):
            raise ValueError("path must be a url path")
        return value

    @field_validator("timestamp")
    @classmethod
    def timestamp_is_utc(cls, value: str) -> str:
        if _TIMESTAMP.fullmatch(value) is None:
            raise ValueError("timestamp must be UTC ISO-8601")
        return value


def _malformed() -> HTTPException:
    return HTTPException(status_code=422, detail="malformed client error record")


def _oversize() -> HTTPException:
    return HTTPException(status_code=413, detail="client error record exceeds size cap")


def _log_field_table() -> dict[int, str]:
    """C0 controls (and DEL) become visible escapes. Backslash is escaped too."""
    table = {code: f"\\x{code:02x}" for code in range(ord(" "))}
    table[ord("\n")] = "\\n"
    table[ord("\r")] = "\\r"
    table[ord("\t")] = "\\t"
    table[ord("\x7f")] = "\\x7f"
    table[ord("\\")] = "\\\\"
    return table


_LOG_FIELD = str.maketrans(_log_field_table())


def _log_field(value: str) -> str:
    """One physical log line. A raw newline in a field would forge another."""
    return value.translate(_LOG_FIELD)


@router.post("/client-errors", status_code=204)
async def report_client_error(request: Request) -> Response:
    """Log one browser error. Body over the cap or off-shape is refused."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            size = int(declared)
        except ValueError:
            raise _malformed() from None
        if size < 0 or size > MAX_BODY_BYTES:
            raise _oversize()

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise _oversize()
        chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode())

    raw = b"".join(chunks)
    if not raw:
        raise _malformed()
    try:
        record = ClientErrorRecord.model_validate_json(raw)
    except ValidationError:
        raise _malformed() from None

    logger.warning(
        "browser_client_error name=%s path=%s release=%s timestamp=%s message=%s stack=%s",
        _log_field(record.name),
        _log_field(record.path),
        _log_field(record.release),
        _log_field(record.timestamp),
        _log_field(record.message),
        _log_field(record.stack),
    )
    return Response(status_code=204)
