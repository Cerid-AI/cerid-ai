# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Request ID middleware — generates or propagates X-Request-ID for tracing.

The request ID is stored in a ``contextvars.ContextVar`` so that any async
code executing within the request lifecycle can access it via
``get_request_id()`` without explicit parameter passing.

ContextVar declarations and accessor functions live in ``core.utils.tracing``
so they can be imported by core agents and utilities without pulling in
Starlette/FastAPI dependencies.
"""
from __future__ import annotations

import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from core.telemetry_kit.estate_telemetry import current, from_headers
from core.utils.tracing import (  # noqa: F401
    client_id_var,
    get_client_id,
    get_request_id,
    request_id_var,
    tracing_headers,
)

# Header name, not a credential value. Kept off the correlation header map.
_OMIT_FROM_CORRELATION = "x-client-key"


def _headers_for_correlation(request: Request) -> dict[str, str]:
    """Inbound headers minus the per-consumer credential."""
    return {
        key: value
        for key, value in request.headers.items()
        if key.lower() != _OMIT_FROM_CORRELATION
    }


class RequestIDMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # The outer correlation middleware has already minted or copied the id.
        # Reuse it so request.state, the response header and the log record
        # name one request. On its own (tests), mint the same way the kit does:
        # an id outside the estate pattern is dropped, not copied.
        bound = current()
        if bound.request_id:
            request_id = bound.request_id
        else:
            # X-Client-Key is a credential. Drop it before correlation parsing
            # so the value is not copied into the header map that parser builds.
            request_id = from_headers(_headers_for_correlation(request)).request_id or str(uuid.uuid4())
        request.state.request_id = request_id

        # The client id is a label. The client key is not stored on request
        # state or in the client-id contextvar.
        client_id = request.headers.get("X-Client-ID", "gui")
        request.state.client_id = client_id

        # Store in contextvars for agent/service code
        rid_token = request_id_var.set(request_id)
        cid_token = client_id_var.set(client_id)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            request_id_var.reset(rid_token)
            client_id_var.reset(cid_token)
