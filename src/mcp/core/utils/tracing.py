# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Request tracing context — contextvars accessors with no FastAPI dependency.

These functions read values set by the middleware but have no FastAPI/Starlette
imports themselves, making them safe for use in core agents and utilities.

``X-Anneal-Run`` is added only for a destination on this machine. A third-party
host keeps the request id and client id and does not receive the run id.
"""

from __future__ import annotations

import contextvars
import ipaddress
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit

from core.telemetry_kit.estate_telemetry import RUN_HEADER, Correlation, bind, current, outbound_headers

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default=""
)
client_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "client_id", default="unknown"
)

# Cerid AI's own identity on a call it makes to a service on this machine.
# The model server counts calls by X-Client-ID; forwarding the inbound
# caller's id (often "unknown" for background work) would credit Cerid's calls
# to whoever asked, or to nobody. The run id still says on whose behalf.
SELF_CLIENT_ID = "cerid-ai"

# Names that mean this host even though they contain a dot. Compose service
# names, container names, and docker DNS aliases are single labels and are
# classified below; they are not listed here because the container image does
# not carry the compose files.
_EXPLICIT_LOCAL_HOSTS = frozenset({"localhost", "host.docker.internal"})


def get_request_id() -> str:
    """Get the current request ID from context."""
    return request_id_var.get()


def get_client_id() -> str:
    """Get the current client ID from context."""
    return client_id_var.get()


@contextmanager
def background_request_id(request_id: str | None = None) -> Iterator[str]:
    """Give work outside a request its own request id, kept inside a request.

    The model server logs the ``X-Request-ID`` it receives, and the kit writes
    the bound id on ``job.finished``, so a background call joins to its job.
    Without this every background call sent an empty id. ``request_id`` names
    work that already has an id, such as a processor job.
    """
    bound = current()
    existing = bound.request_id or request_id_var.get()
    if existing:
        yield existing
        return
    rid = request_id or str(uuid.uuid4())
    token = request_id_var.set(rid)
    try:
        with bind(Correlation(bound.run_id, rid)):
            yield rid
    finally:
        request_id_var.reset(token)


def is_local_service_url(url: str) -> bool:
    """True when ``url`` names a service on this machine.

    Loopback addresses (``127.0.0.0/8``, ``::1``), ``localhost``, and
    ``host.docker.internal`` are local. So is a single-label hostname: that is
    how Compose addresses a service, a container, or a network alias
    (``ollama``, ``cerid-ollama``, ``ai-companion-chroma``). A dotted name other
    than ``host.docker.internal`` is a third party. Nothing is resolved in DNS.
    """
    host = urlsplit(url).hostname if url else None
    if not host:
        return False
    host = host.lower().rstrip(".")
    if host in _EXPLICIT_LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return "." not in host


def local_run_headers(destination: str | None) -> dict[str, str]:
    """``X-Anneal-Run`` when a run is bound and ``destination`` is local.

    The value comes from the kit's ``outbound_headers``, which reads the run id
    bound from an incoming header. A missing run, or a third-party destination,
    yields an empty dict so nothing new is added to that call.
    """
    if not destination or not is_local_service_url(destination):
        return {}
    run = outbound_headers().get(RUN_HEADER)
    if not run:
        return {}
    return {RUN_HEADER: run}


def tracing_headers(destination: str | None = None) -> dict[str, str]:
    """Build tracing headers from current context for outgoing HTTP calls.

    ``X-Request-ID`` is always the contextvar value. ``X-Client-ID`` is
    ``SELF_CLIENT_ID`` for a local ``destination``, since Cerid makes that
    call, and the inbound caller's id otherwise. ``X-Anneal-Run`` is included
    only for a local ``destination`` with a run bound. Omit ``destination``
    (or pass a third-party URL) and the run id is not sent. ``X-Client-Key``
    is a credential and is never copied onto an outbound call, a trace
    attribute, or a metric label.
    """
    local = bool(destination) and is_local_service_url(destination or "")
    headers = {
        "X-Request-ID": request_id_var.get(),
        "X-Client-ID": SELF_CLIENT_ID if local else client_id_var.get(),
    }
    headers.update(local_run_headers(destination))
    return headers


def attach_local_tracing(request: object) -> None:
    """httpx request hook: copy tracing headers onto a local-service call.

    A non-local URL is left untouched, including an empty ``X-Request-ID``.
    """
    url = str(getattr(request, "url", "") or "")
    headers = getattr(request, "headers", None)
    if headers is None or not is_local_service_url(url):
        return
    for key, value in tracing_headers(url).items():
        headers[key] = value


async def attach_local_tracing_async(request: object) -> None:
    """The same hook for ``httpx.AsyncClient``, which awaits every event hook."""
    attach_local_tracing(request)
