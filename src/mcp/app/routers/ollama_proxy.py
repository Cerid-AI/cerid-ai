# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Ollama local LLM proxy — chat, model listing, and model pull endpoints.

Proxies requests to a local Ollama server for air-gapped deployments.
All httpx calls use the ``ollama`` circuit breaker for graceful degradation.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from core.utils.circuit_breaker import CircuitOpenError, get_breaker


# --- Response models (generated: single-return dict-literal routes) ---
class GetRecommendationsResponse(BaseModel):
    recommendations: Any



router = APIRouter(prefix="/ollama", tags=["ollama"])
logger = logging.getLogger("ai-companion.ollama")

_TIMEOUT = 120.0  # Ollama inference can be slow on first load
_CONNECT_TIMEOUT = 10.0

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ollama_base_url() -> str:
    """Return the base URL of the active Ollama-protocol backend.

    When ``INTERNAL_LLM_PROVIDER=quenchforge`` the routing layer
    (``core.routing.smart_router`` + ``core.utils.internal_llm``) already
    switches the *chat* path to ``QUENCHFORGE_URL``.  This proxy router
    is the OTHER consumer of the Ollama wire — model listing
    (``/api/tags``), model show (``/api/show``), and model pull
    (``/api/pull``).  Without this switch the Settings → Models page
    and pull flow always hit ``OLLAMA_URL`` regardless of provider,
    which silently breaks installations that run both services on
    different ports.

    Falls back to ``OLLAMA_URL`` when no override applies.  Both env
    vars resolve to ``http://localhost:11434`` by default, so a single-
    service install at the default port stays correct either way.
    """
    provider = os.getenv("INTERNAL_LLM_PROVIDER", "").strip().lower()
    if provider == "quenchforge":
        url = os.getenv("QUENCHFORGE_URL", "")
        if url:
            return url
    return os.getenv("OLLAMA_URL", "http://localhost:11434")


def _ollama_enabled() -> bool:
    """Check if the Ollama-protocol proxy is enabled.

    Returns True when EITHER ``OLLAMA_ENABLED=true`` (the original
    Ollama-only switch) OR ``INTERNAL_LLM_PROVIDER=quenchforge`` (the
    operator has explicitly picked Quenchforge — which speaks the same
    wire format on the same proxy router).  Otherwise the model-listing
    + pull surfaces would return 503 against a working Quenchforge
    backend, which is what the v0.93.7 fix corrects.
    """
    if os.getenv("OLLAMA_ENABLED", "false").lower() in ("true", "1", "yes"):
        return True
    return os.getenv("INTERNAL_LLM_PROVIDER", "").strip().lower() == "quenchforge"


def _backend_name() -> str:
    """Name of the backend this proxy is actually talking to.

    ``_ollama_base_url()`` already switches to Quenchforge; the operator-facing
    text has to follow it, or a failure points the operator at the daemon whose
    ``ollama serve`` would take the port Quenchforge needs.
    """
    provider = os.getenv("INTERNAL_LLM_PROVIDER", "").strip().lower()
    return "Quenchforge" if provider == "quenchforge" else "Ollama"


def _connect_hint(base_url: str) -> str:
    """Remediation text for an unreachable backend, named correctly."""
    if _backend_name() == "Quenchforge":
        return (
            f"Cannot connect to Quenchforge at {base_url}. Is the Quenchforge "
            "service running? Start it with `quenchforge serve` (or restart its "
            "service manager). Do not run `ollama serve` — it would bind the "
            "port Quenchforge needs."
        )
    return (
        f"Cannot connect to Ollama at {base_url}. "
        "Is Ollama running? Try: ollama serve"
    )


def _require_enabled() -> None:
    """Raise 503 if the local-model proxy is not enabled."""
    if not _ollama_enabled():
        raise HTTPException(
            status_code=503,
            detail=(
                "Local model integration is disabled. Set OLLAMA_ENABLED=true "
                "or INTERNAL_LLM_PROVIDER=quenchforge to enable."
            ),
        )


def _client_kwargs() -> dict[str, Any]:
    """Shared httpx.AsyncClient keyword arguments."""
    from core.utils.tracing import attach_local_tracing_async

    return {
        "timeout": httpx.Timeout(_TIMEOUT, connect=_CONNECT_TIMEOUT),
        "event_hooks": {"request": [attach_local_tracing_async]},
    }


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class ChatMessage(BaseModel):
    role: str
    content: str


class OllamaChatRequest(BaseModel):
    model: str = Field(..., description="Ollama model name (e.g. 'llama3.2')")
    messages: list[ChatMessage]
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None


class ChatResponse(BaseModel):
    model: str
    message: ChatMessage
    done: bool = True
    total_duration: int | None = None
    eval_count: int | None = None


class OllamaModel(BaseModel):
    name: str
    size: int | None = None
    digest: str | None = None
    modified_at: str | None = None


class ModelsResponse(BaseModel):
    models: list[OllamaModel]


class PullRequest(BaseModel):
    model: str = Field(..., description="Model name to pull (e.g. 'llama3.2')")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/models", response_model=ModelsResponse)
async def list_ollama_models():
    """List models installed on the local Ollama server."""
    _require_enabled()
    breaker = get_breaker("ollama")
    base_url = _ollama_base_url()

    async def _fetch_models() -> dict:
        async with httpx.AsyncClient(**_client_kwargs()) as client:
            resp = await client.get(f"{base_url}/api/tags")
            resp.raise_for_status()
            return resp.json()

    try:
        data = await breaker.call(_fetch_models)
    except CircuitOpenError:
        raise HTTPException(
            status_code=503,
            detail=(
                f"{_backend_name()} is temporarily unavailable (circuit breaker "
                f"open). {_connect_hint(base_url)}"
            ),
        )
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail=_connect_hint(base_url))
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=504,
            detail=f"{_backend_name()} request timed out ({_CONNECT_TIMEOUT}s connect).",
        )
    except Exception as exc:
        logger.error("%s model list failed: %s", _backend_name(), exc)
        raise HTTPException(status_code=502, detail=f"{_backend_name()} error: {exc}")

    raw_models = data.get("models", [])
    models = [
        OllamaModel(
            name=m.get("name", ""),
            size=m.get("size"),
            digest=m.get("digest"),
            modified_at=m.get("modified_at"),
        )
        for m in raw_models
    ]
    return ModelsResponse(models=models)


@router.post("/chat", response_model=None)  # response-model-allowed: dual-mode stream/JSON (StreamingResponse or dict)
async def chat_completion(req: OllamaChatRequest):
    """Proxy a chat completion request to local Ollama.

    Supports both streaming (SSE) and non-streaming responses.
    Accepts the same message format as OpenRouter/Bifrost for compatibility.
    """
    _require_enabled()
    breaker = get_breaker("ollama")
    base_url = _ollama_base_url()

    # Translate to Ollama /api/chat format
    ollama_payload: dict[str, Any] = {
        "model": req.model,
        "messages": [{"role": m.role, "content": m.content} for m in req.messages],
        "stream": req.stream,
    }
    if req.temperature is not None:
        ollama_payload["options"] = ollama_payload.get("options", {})
        ollama_payload["options"]["temperature"] = req.temperature
    if req.max_tokens is not None:
        ollama_payload["options"] = ollama_payload.get("options", {})
        ollama_payload["options"]["num_predict"] = req.max_tokens

    if req.stream:
        return await _stream_chat(base_url, ollama_payload, breaker)
    else:
        return await _sync_chat(base_url, ollama_payload, breaker)


async def _sync_chat(
    base_url: str, payload: dict, breaker: Any,
) -> dict:
    """Non-streaming chat: single request/response."""

    async def _do_chat() -> dict:
        async with httpx.AsyncClient(**_client_kwargs()) as client:
            resp = await client.post(f"{base_url}/api/chat", json=payload)
            resp.raise_for_status()
            return resp.json()

    try:
        data = await breaker.call(_do_chat)
    except CircuitOpenError:
        raise HTTPException(
            status_code=503,
            detail=(
                f"{_backend_name()} is temporarily unavailable (circuit breaker "
                f"open). {_connect_hint(base_url)}"
            ),
        )
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail=_connect_hint(base_url))
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=504,
            detail=(
                f"{_backend_name()} chat request timed out. "
                "Model may still be loading."
            ),
        )
    except httpx.HTTPStatusError as exc:
        logger.warning("Ollama chat HTTP error: %s", exc)
        raise HTTPException(
            status_code=exc.response.status_code,
            detail=f"Ollama returned error: {exc.response.text[:500]}",
        )
    except Exception as exc:
        logger.error("Ollama chat failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"Ollama error: {exc}")

    return data


async def _stream_chat(
    base_url: str, payload: dict, breaker: Any,
) -> StreamingResponse:
    """Streaming chat: SSE response from Ollama's NDJSON stream."""

    async def _event_generator():
        try:
            async with httpx.AsyncClient(**_client_kwargs()) as client:
                async with client.stream(
                    "POST", f"{base_url}/api/chat", json=payload,
                ) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        # Ollama streams NDJSON — convert to SSE
                        yield f"data: {line}\n\n"
            # A clean stream is a success — let the breaker recover from
            # HALF_OPEN and reset the failure count.
            await breaker.record_success()
        except httpx.ConnectError as exc:
            # Feed the breaker: a streamed failure that is only surfaced as a
            # 200 SSE error event must still count toward tripping the breaker
            # this endpoint gates on, or it can never open (CR-068).
            await breaker.record_failure(exc)
            error_payload = json.dumps({"error": _connect_hint(base_url)})
            yield f"data: {error_payload}\n\n"
        except httpx.TimeoutException as exc:
            await breaker.record_failure(exc)
            error_payload = json.dumps(
                {"error": f"{_backend_name()} stream timed out"}
            )
            yield f"data: {error_payload}\n\n"
        except Exception as exc:
            await breaker.record_failure(exc)
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error('app.routers.ollama_proxy', exc)
            logger.error("Ollama stream error: %s", exc)
            error_payload = json.dumps({"error": f"Ollama stream error: {exc}"})
            yield f"data: {error_payload}\n\n"

    # Check circuit breaker before starting stream
    current_state = breaker.state
    from core.utils.circuit_breaker import CircuitState

    if current_state == CircuitState.OPEN:
        raise HTTPException(
            status_code=503,
            detail=(
                f"{_backend_name()} is temporarily unavailable (circuit breaker "
                f"open). {_connect_hint(base_url)}"
            ),
        )

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/recommendations", response_model=GetRecommendationsResponse)
async def get_recommendations():
    """Return recommended Ollama models per pipeline stage."""
    _require_enabled()
    from utils.ollama_models import get_recommended_models
    return {"recommendations": get_recommended_models()}


@router.post("/pull")
async def pull_model(req: PullRequest):
    """Pull (download) a model to the local Ollama server.

    Returns a streaming response with download progress.

    Quenchforge interop note (v0.93.8): the Quenchforge gateway returns
    HTTP 501 on /api/pull because it does not implement model pull —
    operators are expected to either drop GGUF files into the configured
    models dir or run ``quenchforge migrate-from-ollama`` to symlink
    existing Ollama models.  We surface this directly to the client as
    a friendly error rather than letting raise_for_status() propagate
    as a generic ``Ollama pull error: HTTP 501``.
    """
    _require_enabled()
    base_url = _ollama_base_url()
    provider = os.getenv("INTERNAL_LLM_PROVIDER", "").strip().lower()
    is_quenchforge = provider == "quenchforge"

    async def _progress_generator():
        # Quenchforge short-circuit: don't even round-trip to /api/pull —
        # surface the upstream's documented hint immediately so the UI
        # can render a useful message.
        if is_quenchforge:
            error_payload = json.dumps({
                "error": "Quenchforge does not support model pull from this UI.",
                "hint": (
                    "Run `quenchforge migrate-from-ollama` in a terminal to "
                    "symlink your existing Ollama models, or drop a GGUF "
                    "file into Quenchforge's models directory.  See "
                    "https://github.com/cerid-ai/quenchforge#models"
                ),
                "status": "not_implemented",
            })
            yield f"data: {error_payload}\n\n"
            return

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(600.0, connect=_CONNECT_TIMEOUT),
            ) as client:
                async with client.stream(
                    "POST",
                    f"{base_url}/api/pull",
                    json={"name": req.model, "stream": True},
                ) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        yield f"data: {line}\n\n"
        except httpx.ConnectError:
            error_payload = json.dumps({"error": _connect_hint(base_url)})
            yield f"data: {error_payload}\n\n"
        except Exception as exc:
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error('app.routers.ollama_proxy', exc)
            logger.error("Ollama pull failed: %s", exc)
            error_payload = json.dumps({"error": f"Ollama pull error: {exc}"})
            yield f"data: {error_payload}\n\n"

    return StreamingResponse(
        _progress_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
