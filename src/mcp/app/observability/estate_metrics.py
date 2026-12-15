# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""OpenMetrics for the memory server, through the vendored registry.

Names start with ``cerid_ai_internal_``. Cost is token counts and call
counts by model. There is no currency series. Neo4j and Chroma size and
latency are whatever the shared health probe last measured: the probe's
own elapsed time, and the store mounts that probe already knows. A scrape
does not open those stores.

An unmeasured series is left absent. ``host_name`` comes from
``~/.config/estate/host``. When that file cannot be read the exposition
carries no samples and a startup record says so. The process does not
guess a hostname.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from fastapi import APIRouter
from starlette.responses import Response

from app.observability.estate_log import OWNER, SERVICE, read_host_name
from core.utils.version import get_version

_CONTENT_TYPE = "application/openmetrics-text; version=1.0.0; charset=utf-8"
_SIZE_INTERVAL_S = 60.0
_MODEL_MAX = 200

_LOCK = threading.Lock()
_reg: Any = None
_http: Any = None
_calls: Any = None
_tokens: Any = None
_cache: Any = None
_neo4j_seconds: Any = None
_neo4j_bytes: Any = None
_chroma_seconds: Any = None
_chroma_bytes: Any = None
_host_warned = False
_size_at = 0.0

router = APIRouter()
_logger = logging.getLogger("ai-companion.metrics")


def reset_state() -> None:
    """Drop the registry so the next scrape reads the host file again."""
    global _reg, _http, _calls, _tokens, _cache
    global _neo4j_seconds, _neo4j_bytes, _chroma_seconds, _chroma_bytes
    global _host_warned, _size_at
    with _LOCK:
        _reg = None
        _http = None
        _calls = None
        _tokens = None
        _cache = None
        _neo4j_seconds = None
        _neo4j_bytes = None
        _chroma_seconds = None
        _chroma_bytes = None
        _host_warned = False
        _size_at = 0.0


def _log_host_missing() -> None:
    global _host_warned
    if _host_warned:
        return
    _host_warned = True
    _logger.warning(
        "estate host file is unreadable; /metrics omits series rather than guess host_name"
    )


def _registry() -> Any:
    """The process registry, or None when the host file cannot be read."""
    global _reg, _http, _calls, _tokens, _cache
    global _neo4j_seconds, _neo4j_bytes, _chroma_seconds, _chroma_bytes
    with _LOCK:
        if _reg is not None:
            return _reg
        host = read_host_name()
        if not host:
            _log_host_missing()
            return None
        from core.telemetry_kit.estate_telemetry_metrics import registry

        reg = registry(service=SERVICE, version=get_version(), host=host, owner=OWNER)
        _http = reg.histogram(
            "cerid_ai_internal_http_request_duration_seconds",
            "HTTP request latency.",
            ["method", "path", "status"],
        )
        _calls = reg.counter(
            "cerid_ai_internal_model_calls_total",
            "Model calls.",
            ["model"],
        )
        _tokens = reg.counter(
            "cerid_ai_internal_model_tokens_total",
            "Model tokens.",
            ["model", "kind"],
        )
        _cache = reg.counter(
            "cerid_ai_internal_cache_lookups_total",
            "Cache lookups.",
            ["result"],
        )
        _neo4j_seconds = reg.gauge(
            "cerid_ai_internal_neo4j_probe_seconds",
            "Last Neo4j health-probe latency.",
        )
        _neo4j_bytes = reg.gauge(
            "cerid_ai_internal_neo4j_store_bytes",
            "Neo4j store size.",
        )
        _chroma_seconds = reg.gauge(
            "cerid_ai_internal_chroma_probe_seconds",
            "Last Chroma health-probe latency.",
        )
        _chroma_bytes = reg.gauge(
            "cerid_ai_internal_chroma_store_bytes",
            "Chroma store size.",
        )
        _reg = reg
        return reg


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and value.isdigit():
        number = int(value)
    else:
        return None
    if number <= 0:
        return None
    return number


def _model_label(model: Any) -> str | None:
    if not isinstance(model, str):
        model = "" if model is None else str(model)
    text = " ".join(model.split())
    if not text or len(text) > _MODEL_MAX:
        return None
    return text


def observe_http_request(method: str, path: str, status: int, seconds: float) -> None:
    """Record one request latency. ``path`` is the route template."""
    if _registry() is None or _http is None:
        return
    if not isinstance(method, str) or not method.isascii() or not method.isalpha():
        method = "OTHER"
    else:
        method = method.upper()
    if not isinstance(path, str) or not path or any(ch in path for ch in " \n\r"):
        path = "unmatched"
    if isinstance(status, bool) or not isinstance(status, int):
        return
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
        return
    _http.labels(method=method, path=path, status=str(status)).observe(float(seconds))


def observe_model_usage(model: Any, prompt_tokens: Any, completion_tokens: Any) -> None:
    """Count one model call, and its tokens when the provider reported them.

    Token counts are the usage. This function takes no money value.
    """
    label = _model_label(model)
    if label is None or _registry() is None or _calls is None or _tokens is None:
        return
    _calls.labels(model=label).inc()
    prompt = _count(prompt_tokens)
    completion = _count(completion_tokens)
    if prompt is not None:
        _tokens.labels(model=label, kind="prompt").inc(prompt)
    if completion is not None:
        _tokens.labels(model=label, kind="completion").inc(completion)


def observe_cache_lookup(result: str) -> None:
    """Record one cache lookup. ``result`` is ``hit`` or ``miss``."""
    if result not in ("hit", "miss") or _registry() is None or _cache is None:
        return
    _cache.labels(result=result).inc()


def observe_store_latency(name: str, seconds: float) -> None:
    """Last latency of a health probe that already ran."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
        return
    if _registry() is None:
        return
    if name == "neo4j" and _neo4j_seconds is not None:
        _neo4j_seconds.set(float(seconds))
    elif name in ("chroma", "chromadb") and _chroma_seconds is not None:
        _chroma_seconds.set(float(seconds))


def observe_store_size(name: str, size_bytes: int) -> None:
    """Store size in bytes. A missing or empty measurement is not recorded."""
    number = _count(size_bytes)
    if number is None or _registry() is None:
        return
    if name == "neo4j" and _neo4j_bytes is not None:
        _neo4j_bytes.set(number)
    elif name in ("chroma", "chromadb") and _chroma_bytes is not None:
        _chroma_bytes.set(number)


def _dir_bytes(path: str) -> int | None:
    if not path or not os.path.isdir(path):
        return None
    total = 0
    found = False
    for dirpath, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                continue
            found = True
    if not found or total <= 0:
        return None
    return total


def note_mounted_store_sizes() -> None:
    """Bytes on the store mounts the health probe already uses.

    Same directories as the storage report (``NEO4J_DATA_DIR/databases``,
    ``CHROMA_PERSIST_DIR``). No Neo4j session and no Chroma client. An
    absent mount stays unmeasured. Repeated calls inside a minute reuse
    the last walk.
    """
    global _size_at
    now = time.monotonic()
    with _LOCK:
        if now - _size_at < _SIZE_INTERVAL_S:
            return
        _size_at = now
    neo_root = os.getenv("NEO4J_DATA_DIR", "/neo4j-data")
    neo = _dir_bytes(os.path.join(neo_root, "databases"))
    chroma = _dir_bytes(os.getenv("CHROMA_PERSIST_DIR", "/chroma/chroma"))
    if neo is not None:
        observe_store_size("neo4j", neo)
    if chroma is not None:
        observe_store_size("chroma", chroma)


def render() -> tuple[bytes, str]:
    reg = _registry()
    if reg is None:
        return b"# EOF\n", _CONTENT_TYPE
    return reg.exposition()


@router.get("/metrics", include_in_schema=False)
def metrics_endpoint() -> Response:
    """OpenMetrics scrape. No credential. No store calls."""
    body, content_type = render()
    return Response(content=body, media_type=content_type)


def _install_llm_usage_observer() -> None:
    """Point the LLM client at this counter. core/ cannot import app/."""
    from core.utils.llm_client import set_model_usage_observer

    set_model_usage_observer(observe_model_usage)


_install_llm_usage_observer()
