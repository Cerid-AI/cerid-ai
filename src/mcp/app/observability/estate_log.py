# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""JSON log records for the memory server, through the vendored telemetry kit.

The kit's ``RecordFormatter`` is the formatter. This module only installs it,
reads ``host`` from ``~/.config/estate/host``, and keeps uvicorn's access
lines on that same formatter. It does not reimplement the record shape, and
the vendored kit is not edited.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from core.telemetry_kit.estate_telemetry import RecordFormatter
from core.utils.version import get_version

# Catalog owner. The memory server is the service the plane calls "memory".
SERVICE = "memory"
OWNER = "cerid-ai-internal"

# Routine health polls and the live schedule are not access lines at info.
# Exact paths for the kit middleware; the access filter also treats anything
# under /health/ as quiet.
QUIET_PATHS = (
    "/healthz",
    "/health",
    "/health/live",
    "/health/ping",
    "/health/status",
    "/health/ready",
    "/metrics",
    "/jobs/expected",
)
_QUIET_EXACT = frozenset({"/healthz", "/health", "/metrics", "/jobs/expected"})
_QUIET_PREFIXES = ("/health/",)

# uvicorn.protocols.http.httptools_impl.RequestResponseCycle.send
_UVICORN_ACCESS = '%s - "%s %s HTTP/%s" %d'
_HOST_MAX = 128


def host_file() -> Path:
    """The catalog host id, one line, written per host. Never ``os.hostname()``."""
    return Path.home() / ".config" / "estate" / "host"


def read_host_name() -> str | None:
    """The first line of the host file, or None when it cannot be read.

    An empty file is omitted. The caller does not guess a hostname.
    """
    try:
        text = host_file().read_text(encoding="utf-8")
    except OSError:
        return None
    lines = text.splitlines()
    line = lines[0].strip().lstrip("\ufeff") if lines else ""
    if not line or len(line) > _HOST_MAX:
        return None
    return line


# uvicorn's access line formats (client, method, path, http_version, status).
_ACCESS_ARGS = 5


class _AccessFilter(logging.Filter):
    """Drop health polls and strip a query string from uvicorn's access line.

    The query is part of uvicorn's message arguments. Leaving it there would
    put a token carried in the URL into ``msg``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg != _UVICORN_ACCESS or not isinstance(record.args, tuple):
            return True
        if len(record.args) < _ACCESS_ARGS:
            return True
        client, method, path, version, status = record.args[:_ACCESS_ARGS]
        if not isinstance(path, str):
            return True
        path = path.split("?", 1)[0]
        if path in _QUIET_EXACT or path.startswith(_QUIET_PREFIXES):
            return False
        record.args = (client, method, path, version, status)
        return True


def _ensure_access_filter(handler: logging.Handler) -> None:
    if any(isinstance(existing, _AccessFilter) for existing in handler.filters):
        return
    handler.addFilter(_AccessFilter())


_OWNED = "_estate_record_handler"


def install_record_logging() -> RecordFormatter:
    """Point the root logger and ``uvicorn.access`` at one kit formatter.

    Only the root handler this function installed is replaced, so a second
    call re-reads the host file; handlers it did not install (a test harness's
    capture handlers, an embedding host's) are left alone, as ``basicConfig``
    left them.
    ``RequestIdFilter`` is not attached: its ``"-"`` placeholder would be
    written out as ``request_id``, and it would hide the id bound from the
    request headers. Call again after pointing ``HOME`` at a fixture; the
    host file is read here, not at import.
    """
    host = read_host_name()
    formatter = RecordFormatter(
        service=SERVICE,
        owner=OWNER,
        version=get_version(),
        host=host,
    )
    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, _OWNED, False):
            root.removeHandler(existing)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    setattr(handler, _OWNED, True)
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    access = logging.getLogger("uvicorn.access")
    if not access.handlers:
        access.addHandler(logging.StreamHandler(sys.stdout))
    for access_handler in access.handlers:
        # A handler also on the root logger is not uvicorn's access handler: pytest
        # attaches its shared capture handlers to every non-propagating logger, and
        # reformatting them broke every later caplog test (record.message missing).
        if access_handler in root.handlers:
            continue
        access_handler.setFormatter(formatter)
        _ensure_access_filter(access_handler)
    access.setLevel(logging.INFO)
    access.propagate = False

    if host is None:
        logging.getLogger("ai-companion").warning(
            "estate host file missing; host omitted",
            extra={"event": "estate.host.missing"},
        )
    return formatter
