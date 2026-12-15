# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared base client logic for sync and async variants."""

from __future__ import annotations

import ipaddress
import uuid
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from cerid.__version__ import SDK_PROTOCOL_VERSION
from cerid.errors import ProtocolVersionError

DEFAULT_TIMEOUT = 30.0
SDK_PREFIX = "/sdk/v1"
_LOCAL_HOSTS = frozenset({"localhost", "host.docker.internal"})


def _is_local_service_url(url: str) -> bool:
    """A destination on this machine. A dotted host that is not loopback is not.

    ``X-Anneal-Run`` stays off a third-party host. Single-label names are
    compose services and docker DNS aliases, which are this machine.
    """
    host = urlsplit(url).hostname if url else None
    if not host:
        return False
    host = host.lower().rstrip(".")
    if host in _LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return "." not in host


class _BaseClient:
    """Configuration and header logic shared by both client variants."""

    def __init__(
        self,
        base_url: str,
        client_id: str,
        api_key: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        run_id: Optional[str] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.api_key = api_key
        self.timeout = timeout
        self.run_id = run_id

    def _tracing_headers(self, destination: str) -> Dict[str, str]:
        """A fresh request id, and the run id only for a local destination."""
        headers = {"X-Request-ID": str(uuid.uuid4())}
        if self.run_id and _is_local_service_url(destination):
            headers["X-Anneal-Run"] = self.run_id
        return headers

    def _stamp_request(self, request: Any) -> None:
        """httpx request hook. Replaces the id frozen into the client defaults.

        A request that leaves this machine drops ``X-Anneal-Run`` even when the
        client's own base URL is local and the default headers carry it.
        """
        tracing = self._tracing_headers(str(request.url))
        request.headers["X-Request-ID"] = tracing["X-Request-ID"]
        if "X-Anneal-Run" in tracing:
            request.headers["X-Anneal-Run"] = tracing["X-Anneal-Run"]
        else:
            request.headers.pop("X-Anneal-Run", None)

    async def _stamp_request_async(self, request: Any) -> None:
        self._stamp_request(request)

    def _build_headers(self) -> Dict[str, str]:
        # Do not default Content-Type: application/json. json= posts let httpx
        # set it; multipart ingest_bytes needs a boundary Content-Type instead.
        # httpx 0.28 also rejects Content-Type: None as an unset.
        headers: Dict[str, str] = {
            "X-Client-ID": self.client_id,
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        headers.update(self._tracing_headers(self.base_url))
        return headers

    def _url(self, path: str) -> str:
        """Build the full URL for an SDK endpoint path."""
        return f"{self.base_url}{SDK_PREFIX}{path}"

    def _assert_protocol_compatible(self, server_version: object) -> None:
        """Compare the server's stated wire protocol against this client's pin.

        Called from the responses that carry the server's version (health,
        health/detailed, settings) — the only place it is stated — so the check
        costs no extra round trip. A server that states no usable version is
        unknown, not incompatible.
        """
        if not isinstance(server_version, str) or not server_version:
            return
        if server_version.split(".")[0] == SDK_PROTOCOL_VERSION.split(".")[0]:
            return
        raise ProtocolVersionError(
            f"Server wire protocol {server_version} is incompatible with this "
            f"SDK, which was built against {SDK_PROTOCOL_VERSION}. Upgrade "
            "cerid-sdk to a release that targets the server's major version.",
            server_version,
        )

    def _build_json(self, **kwargs: Any) -> Dict[str, Any]:
        """Build a JSON body, dropping None values."""
        return {k: v for k, v in kwargs.items() if v is not None}

    def _http_timeout(self, timeout: Optional[float] = None) -> float:
        return self.timeout if timeout is None else timeout

    def _write_headers(self, idempotency_key: Optional[str] = None) -> Dict[str, str]:
        return {"Idempotency-Key": idempotency_key or str(uuid.uuid4())}
