# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Model calls forward X-Anneal-Run only to this machine's services.

A run id bound from an incoming ``X-Anneal-Run`` (the kit's correlation,
the same bind the correlation middleware performs) is copied onto a model
call whose base URL is loopback, localhost, ``host.docker.internal``, or a
single-label compose/docker name. A third-party host keeps ``X-Request-ID``
and does not receive ``X-Anneal-Run``. With no run bound, that header is
absent on every call. ``X-Request-ID`` stays the request-id contextvar.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from core.telemetry_kit.estate_telemetry import bind, from_headers
from core.utils import llm_client
from core.utils.circuit_breaker import get_breaker
from core.utils.tracing import attach_local_tracing, is_local_service_url, request_id_var

_RUN = "run-local-7f3a"
_REQ = "req-local-7f3a"
_LOCAL_BASES = (
    "http://127.0.0.1:11434",
    "http://localhost:11434/v1",
    "http://[::1]:11434",
    "http://host.docker.internal:11434",
    "http://cerid-ollama:11434",
    "http://ollama:11434",
)
_THIRD_PARTY = "https://api.openai.com/v1"


class _Response:
    status_code = 200

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._body


class _RecordingClient:
    def __init__(self, body: dict[str, Any]) -> None:
        self.posts: list[dict[str, Any]] = []
        self._body = body

    async def post(self, url: str, **kwargs: Any) -> _Response:
        self.posts.append({"url": url, "headers": dict(kwargs.get("headers") or {})})
        return _Response(self._body)

    @property
    def is_closed(self) -> bool:
        return False

    async def aclose(self) -> None:
        return None


class _RecordingCtx:
    def __init__(self, client: _RecordingClient) -> None:
        self._client = client

    async def __aenter__(self) -> _RecordingClient:
        return self._client

    async def __aexit__(self, *_: Any) -> None:
        return None


@contextmanager
def _bound_run() -> Iterator[None]:
    """Mirror CorrelationMiddleware plus RequestIDMiddleware for one call."""
    corr = from_headers({"X-Anneal-Run": _RUN, "X-Request-ID": _REQ})
    token = request_id_var.set(corr.request_id or "")
    try:
        with bind(corr):
            yield
    finally:
        request_id_var.reset(token)


def _assert_both(headers: dict[str, str]) -> None:
    assert headers.get("X-Anneal-Run") == _RUN
    assert headers.get("X-Request-ID") == _REQ


def _assert_request_only(headers: dict[str, str]) -> None:
    assert headers.get("X-Request-ID") == _REQ
    assert "X-Anneal-Run" not in headers


@pytest.mark.asyncio
async def test_local_model_call_forwards_run_and_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bound run rides along to loopback and compose names, not to a third party."""
    sent: list[_RecordingClient] = []

    def _install(base_url: str) -> _RecordingCtx:
        client = _RecordingClient({"choices": [{"message": {"content": "ok"}}], "usage": {}})
        sent.append(client)
        return _RecordingCtx(client)

    monkeypatch.setattr(llm_client, "_acquire_direct_client", _install)
    get_breaker("run-forward").reset()

    with _bound_run():
        for base_url in _LOCAL_BASES:
            await llm_client._call_openai_compatible(
                [{"role": "user", "content": "hi"}],
                model="local-slot",
                base_url=base_url,
                api_key="test-key",  # pragma: allowlist secret
                breaker_name="run-forward",
            )
            _assert_both(sent[-1].posts[-1]["headers"])

        await llm_client._call_openai_compatible(
            [{"role": "user", "content": "hi"}],
            model="gpt-4o-mini",
            base_url=_THIRD_PARTY,
            api_key="test-key",  # pragma: allowlist secret
            breaker_name="run-forward",
        )
        _assert_request_only(sent[-1].posts[-1]["headers"])

        await llm_client._call_anthropic(
            [{"role": "user", "content": "hi"}],
            model="claude",
            base_url="https://api.anthropic.com",
            api_key="test-key",  # pragma: allowlist secret
            breaker_name="run-forward",
        )
        _assert_request_only(sent[-1].posts[-1]["headers"])


@pytest.mark.asyncio
async def test_openrouter_call_keeps_request_id_and_drops_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.delenv("BYOK_DIRECT_PROVIDERS", raising=False)
    client = _RecordingClient({"choices": [{"message": {"content": "ok"}}], "usage": {}})
    monkeypatch.setattr(llm_client, "_acquire_client", lambda: _RecordingCtx(client))
    get_breaker("openrouter").reset()

    with _bound_run():
        await llm_client.call_llm([{"role": "user", "content": "hi"}], model="x/y")

    _assert_request_only(client.posts[-1]["headers"])


@pytest.mark.asyncio
async def test_ollama_direct_forwards_both_headers_to_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INTERNAL_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:11434")
    client = _RecordingClient({"message": {"content": "ok"}, "model": "slot"})
    calls: list[dict[str, Any]] = []

    async def _post(url: str, json: Any = None, **kwargs: Any) -> _Response:
        calls.append({"url": url, "headers": dict(kwargs.get("headers") or {})})
        return _Response({"message": {"content": "ok"}, "model": "slot"})

    client.post = _post  # type: ignore[method-assign]
    monkeypatch.setattr(
        "core.utils.internal_llm._get_ollama_client",
        _async_return(client),
    )
    get_breaker("ollama").reset()

    with _bound_run():
        await llm_client._call_ollama_direct(
            [{"role": "user", "content": "hi"}],
            model="llama3.2",
            temperature=0.1,
            max_tokens=8,
        )

    assert calls[0]["url"] == "http://127.0.0.1:11434/api/chat"
    _assert_both(calls[0]["headers"])


@pytest.mark.asyncio
async def test_no_run_bound_sends_no_anneal_run_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[_RecordingClient] = []

    def _install(_base_url: str) -> _RecordingCtx:
        client = _RecordingClient({"choices": [{"message": {"content": "ok"}}], "usage": {}})
        sent.append(client)
        return _RecordingCtx(client)

    monkeypatch.setattr(llm_client, "_acquire_direct_client", _install)
    get_breaker("run-forward").reset()
    token = request_id_var.set(_REQ)
    try:
        for base_url in ("http://127.0.0.1:11434", "http://ollama:11434", _THIRD_PARTY):
            await llm_client._call_openai_compatible(
                [{"role": "user", "content": "hi"}],
                model="local-slot",
                base_url=base_url,
                api_key="test-key",  # pragma: allowlist secret
                breaker_name="run-forward",
            )
            _assert_request_only(sent[-1].posts[-1]["headers"])
    finally:
        request_id_var.reset(token)


def _async_return(value: Any):
    async def _inner():
        return value

    return _inner


def test_local_service_is_loopback_localhost_docker_host_or_single_label() -> None:
    """No DNS. Dotted third-party and LAN addresses are not this machine."""
    assert is_local_service_url("http://127.0.0.1:11434")
    assert is_local_service_url("http://127.0.0.2:8080/v1")
    assert is_local_service_url("http://[::1]:11434")
    assert is_local_service_url("http://localhost:11434/v1")
    assert is_local_service_url("http://host.docker.internal:11434")
    assert is_local_service_url("http://ollama:11434")
    assert is_local_service_url("http://cerid-ollama:11434/api/chat")
    assert is_local_service_url("http://ai-companion-chroma:8000")
    assert not is_local_service_url("https://openrouter.ai/api/v1")
    assert not is_local_service_url("https://api.openai.com/v1")
    assert not is_local_service_url("https://api.anthropic.com")
    assert not is_local_service_url("https://generativelanguage.googleapis.com/v1beta")
    assert not is_local_service_url("http://192.168.1.10:11434")
    assert not is_local_service_url("http://8.8.8.8")
    assert not is_local_service_url("")


def test_request_hook_forwards_run_only_on_a_local_url() -> None:
    local = httpx.Request("POST", "http://cerid-ollama:11434/api/chat")
    remote = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    with _bound_run():
        attach_local_tracing(local)
        attach_local_tracing(remote)
    assert local.headers["X-Anneal-Run"] == _RUN
    assert local.headers["X-Request-ID"] == _REQ
    assert "X-Anneal-Run" not in remote.headers
    assert "X-Request-ID" not in remote.headers


def test_async_clients_await_the_async_hook():
    """httpx.AsyncClient awaits every event hook; a sync hook breaks every call (2026-11-25 crash loop)."""
    import asyncio

    import httpx

    from core.utils.tracing import attach_local_tracing_async

    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200)

    async def call() -> int:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            event_hooks={"request": [attach_local_tracing_async]},
        ) as client:
            response = await client.get("http://127.0.0.1:11434/health")
            return response.status_code

    assert asyncio.run(call()) == 200


def test_every_async_client_registers_the_async_hook():
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]
    for rel in ("app/routers/ollama_proxy.py", "core/utils/internal_llm.py", "utils/quenchforge_client.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "[attach_local_tracing]" not in text, rel
        assert "[attach_local_tracing_async]" in text, rel


def test_every_model_route_call_site_goes_through_the_tracing_headers():
    """A module that calls a model route on the local server reaches it through a client or header builder that
    stamps X-Client-ID: a hooked client (attach_local_tracing_async, or internal_llm's _get_ollama_client) or
    tracing_headers. A new call site that builds its own client is a call the model server counts as unattributed."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[1]
    route = re.compile(r"[\"'/](api/chat|api/generate|api/embed|api/embeddings|v1/embeddings|v1/chat/completions)[\"']")
    stamped = ("attach_local_tracing_async", "tracing_headers(", "_get_ollama_client(")
    found = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("tests/", ".venv/")) or "/tests/" in rel:
            continue
        text = path.read_text(encoding="utf-8")
        if not route.search(text):
            continue
        found.append(rel)
        assert any(marker in text for marker in stamped), f"{rel} calls a model route without the tracing headers"
    # The scan saw the known call sites, so an empty glob cannot pass it.
    assert {"core/utils/internal_llm.py", "utils/quenchforge_client.py", "app/routers/ollama_proxy.py"} <= set(found)
