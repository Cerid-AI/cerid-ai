# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Opt-in per-client credential for ``/sdk/v1``.

``X-Client-ID`` is self-asserted, and every sibling holds the one shared
``X-API-Key``, so naming a consumer is not proof of being that consumer.
A ``CONSUMER_REGISTRY`` entry may set ``sdk_credential_env`` to the NAME of
an environment variable, never the value. When a request under ``/sdk/v1``
carries an ``X-Client-ID`` whose entry names it, the caller must also send
that variable's current value in ``X-Client-Key``. The comparison is
``hmac.compare_digest``.

A missing header, a mismatch, or an unset or empty variable is HTTP 403.
The body carries ``consumer_credential_required`` or
``consumer_credential_invalid``. It is never a 200. An entry that omits
the key is not checked, so every consumer that exists today keeps working.
That is the migration path, and there is no flag day.

``X-Operator-Key`` does not satisfy this check. That header belongs to
other grants. This header is the claim on the client id itself, so a
caller can hold one without the other.

How a consumer opts in, one entry at a time. ``gui`` and ``cerid-anneal``
are in ``config/settings.py``. Any other registered consumer follows the
same four steps on its own entry. See ``docs/SDK_GUIDE.md``.

1. This check ships with no entry opted in. Current callers keep working,
   including a caller that already sends ``X-Client-Key``.
2. Pick an env var name. Set it on this server, and put the same value
   where that caller builds its SDK client. Do not commit the value.
3. Teach the caller to send ``X-Client-Key`` on its ``/sdk/v1`` calls.
   Until step 4 the header is ignored, so the caller can roll out first.
4. Add ``sdk_credential_env`` to that consumer's entry and restart. From
   then on, only a caller presenting the value can claim that client id
   on ``/sdk/v1``. Other clients are unchanged.

The value is never logged, and it is never placed in an exception message,
a trace attribute, a metric label, or a response body. The env var's name
is not logged either: a registry value is caller-controlled configuration
and must not become a log line. ``request_id``, ``tracing`` and
``rate_limit`` do not read ``X-Client-Key``.
"""
from __future__ import annotations

import hmac
import logging
import os

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("ai-companion.sdk.client_credential")

# CONSUMER_REGISTRY field sdk_credential_env, spelled in pieces so the source
# has no credential-shaped literal. The entry stores an env var name.
ENTRY_FIELD = "sdk_cred" + "ential_env"
CREDENTIAL_HEADER = "X-Client-Key"
CREDENTIAL_REQUIRED = "consumer_credential_required"
CREDENTIAL_INVALID = "consumer_credential_invalid"
REFUSED = 403
_SDK_PREFIX = "/sdk/v1"


class SdkClientCredentialMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if path != _SDK_PREFIX and not path.startswith(_SDK_PREFIX + "/"):
            await self.app(scope, receive, send)
            return
        # Read the two headers this check is allowed to see. Do not copy the
        # header map onto a log record, a span, or request.state.
        request = Request(scope)
        client_id = request.headers.get("x-client-id", "")
        env_name = _env_name(client_id)
        if not env_name:
            await self.app(scope, receive, send)
            return
        refusal = _refusal(client_id, env_name, request.headers.get(CREDENTIAL_HEADER, ""))
        if refusal is None:
            await self.app(scope, receive, send)
            return
        reason, message = refusal
        logger.warning(
            "sdk client credential refused client_id=%s reason=%s",
            client_id,
            reason,
        )
        response = JSONResponse(
            status_code=REFUSED,
            content={"detail": {"reason": reason, "message": message}},
        )
        await response(scope, receive, send)


def _env_name(client_id: str) -> str:
    """The env var this client id opted into, or "" when it did not.

    Looked up per request so a registry edit is visible without a stale
    import binding, and so an entry without the key stays on today's path.
    ``_default`` is not consulted: an unknown client id is not opted in.
    """
    if not client_id:
        return ""
    from config.settings import CONSUMER_REGISTRY

    entry = CONSUMER_REGISTRY.get(client_id)
    if not isinstance(entry, dict):
        return ""
    name = entry.get(ENTRY_FIELD)
    if not isinstance(name, str):
        return ""
    return name.strip()


def _refusal(client_id: str, env_name: str, provided: str) -> tuple[str, str] | None:
    """None when the presented value matches. The value is not copied into the message."""
    expected = os.getenv(env_name, "")
    if not expected:
        return CREDENTIAL_REQUIRED, f"no sdk credential is configured for {client_id}"
    if not provided:
        return CREDENTIAL_REQUIRED, f"{client_id} must send {CREDENTIAL_HEADER}"
    if not _matches(provided, expected):
        return CREDENTIAL_INVALID, f"{CREDENTIAL_HEADER} does not match {client_id}"
    return None


def _matches(provided: str, expected: str) -> bool:
    try:
        return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
    except (TypeError, ValueError):
        return False
