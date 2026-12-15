# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Provider management endpoints — BYOK provider listing, key validation, and model config."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from http import HTTPStatus
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import config
from config.key_validation import is_usable_api_key, normalized_api_key
from config.providers import (
    PROVIDER_REGISTRY,
    get_configured_providers,
    validate_provider_key,
)
from core.routing.model_providers import (
    PROVIDER_CONFIGS,
    ProviderState,
    get_degraded_status,
    load_config,
    save_config,
)
from core.utils.loop_local import LoopLocal
from core.utils.swallowed import log_swallowed_error


# --- Response models (generated: single-return dict-literal routes) ---
class SetInternalProviderResponse(BaseModel):
    status: str
    provider: Any
    model: Any


class GetOllamaRecommendationsResponse(BaseModel):
    hardware: Any
    models: Any
    recommended: Any


class ListConfiguredProvidersResponse(BaseModel):
    providers: Any
    total: Any


class GetInternalProviderResponse(BaseModel):
    provider: Any
    model: Any
    ollama_available: Any


class EnableOllamaResponse(BaseModel):
    status: str
    provider: str
    model: Any
    url: Any


class UpdateModelProviderConfigResponse(BaseModel):
    status: str


class GetProviderResponse(BaseModel):
    name: Any
    display_name: Any
    base_url: Any
    env_var: Any
    requires_api_key: Any
    key_set: Any
    key_preview: Any
    models: Any
    test_endpoint: Any


class GetRoutingInfoResponse(BaseModel):
    ollama_available: Any
    ollama_models: Any
    model_registry: Any
    default_internal_model: Any
    smart_routing_enabled: Any


class DisableOllamaResponse(BaseModel):
    status: str
    provider: str



router = APIRouter(prefix="/providers", tags=["providers"])
logger = logging.getLogger("ai-companion.providers")


# ── Shared httpx client for OpenRouter credit probe ──────────────────────────
#
# GUI polls ``/providers/credits`` at 15s+60s cadences per tab — spawning a
# fresh ``httpx.AsyncClient`` per call caused socket-reuse failures ("Server
# disconnected without sending a response" noise).  Hoist a single lazy
# module-level client so polls share the connection pool.

_openrouter_http_client: httpx.AsyncClient | None = None
_openrouter_http_client_lock = LoopLocal(lambda: asyncio.Lock())


async def _openrouter_client() -> httpx.AsyncClient:
    """Return the shared httpx client used for OpenRouter credit probes.

    Lazily created on first use to avoid import-time side effects.  Recreated
    if a previous instance was closed (e.g. during shutdown in a test).
    """
    global _openrouter_http_client
    if _openrouter_http_client is not None and not _openrouter_http_client.is_closed:
        return _openrouter_http_client
    async with _openrouter_http_client_lock.get():
        if _openrouter_http_client is None or _openrouter_http_client.is_closed:
            _openrouter_http_client = httpx.AsyncClient(
                timeout=10,
                limits=httpx.Limits(
                    max_keepalive_connections=5,
                    max_connections=10,
                ),
            )
    return _openrouter_http_client


async def close_openrouter_client() -> None:
    """Close the shared OpenRouter credit-probe client.  Call during shutdown."""
    global _openrouter_http_client
    if _openrouter_http_client is not None and not _openrouter_http_client.is_closed:
        await _openrouter_http_client.aclose()
        _openrouter_http_client = None


# ── Pydantic models ──────────────────────────────────────────────────────────


class ValidateKeyRequest(BaseModel):
    api_key: str = Field(..., description="API key to validate against the provider")


class ValidateKeyResponse(BaseModel):
    valid: bool
    error: str | None = None


class ProviderInfo(BaseModel):
    name: str
    display_name: str
    base_url: str
    requires_api_key: bool
    key_set: bool
    key_preview: str | None = None
    models: list[str]


class ProviderListResponse(BaseModel):
    providers: list[ProviderInfo]
    total: int


# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get("", response_model=ProviderListResponse)
async def list_providers():
    """List all supported providers with their connection status."""
    providers = []
    for name, entry in PROVIDER_REGISTRY.items():
        env_var = entry["env_var"]
        api_key = os.getenv(env_var, "") if env_var else ""
        key_set = bool(api_key) or not entry["requires_api_key"]

        # Mask key preview
        key_preview = None
        if api_key and len(api_key) > 8:
            key_preview = f"{api_key[:4]}...{api_key[-4:]}"
        elif api_key:
            key_preview = "****"

        providers.append(ProviderInfo(
            name=entry["name"],
            display_name=entry["display_name"],
            base_url=entry["base_url"],
            requires_api_key=entry["requires_api_key"],
            key_set=key_set,
            key_preview=key_preview,
            models=entry["models"],
        ))

    return ProviderListResponse(providers=providers, total=len(providers))


@router.get("/configured", response_model=ListConfiguredProvidersResponse)
async def list_configured_providers():
    """Return only providers that have API keys configured."""
    configured = get_configured_providers()
    return {"providers": configured, "total": len(configured)}


@router.get("/internal", response_model=GetInternalProviderResponse)
async def get_internal_provider():
    """Return the configured internal LLM provider for pipeline operations."""
    ollama_available = False
    try:
        import httpx
        ollama_url = os.getenv("OLLAMA_URL", "http://localhost:11434")
        async with httpx.AsyncClient(timeout=3) as client:
            resp = await client.get(f"{ollama_url}/api/tags")
        ollama_available = resp.status_code == HTTPStatus.OK
    except Exception as exc:
        log_swallowed_error("app.routers.providers.get_internal_ollama_probe", exc)

    return {
        "provider": getattr(config, "INTERNAL_LLM_PROVIDER", "openrouter"),
        "model": getattr(config, "INTERNAL_LLM_MODEL", ""),
        "ollama_available": ollama_available,
    }


@router.put("/internal", response_model=SetInternalProviderResponse)
async def set_internal_provider(body: dict):
    """Update internal LLM provider configuration (runtime, not persisted to .env)."""
    provider = body.get("provider", "openrouter")
    model = body.get("model", "")

    # E1 CR-040: quenchforge is a first-class provider everywhere else
    # (internal_llm dispatch, PATCH /settings, the settings-options doc) — accept
    # it here too so the providers API can switch to the recommended Mac+AMD backend.
    if provider not in ("openrouter", "ollama", "quenchforge"):
        raise HTTPException(
            status_code=400,
            detail="Provider must be 'openrouter', 'ollama', or 'quenchforge'",
        )

    # E1 CR-007/100: write the switch to the canonical (env) plane so the
    # dispatch-side readers (get_routing_snapshot, smart_router, /health) see it —
    # pre-fix this wrote config attrs only, invisible to every env-reading path.
    from core.routing.provider_state import set_active_provider
    set_active_provider(provider, model)

    return {"status": "updated", "provider": provider, "model": model}


@router.get("/ollama/status", response_model=dict[str, Any])
async def get_ollama_status():
    """Check Ollama availability, installed models, and hardware info."""
    import httpx

    ollama_url = os.getenv("OLLAMA_URL", "http://localhost:11434")
    enabled = os.getenv("OLLAMA_ENABLED", "false").lower() in ("true", "1")
    result: dict = {
        "enabled": enabled,
        "url": ollama_url,
        "reachable": False,
        "models": [],
        "default_model": config.OLLAMA_DEFAULT_MODEL,
        "default_model_installed": False,
    }

    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{ollama_url}/api/tags")
            if resp.status_code == HTTPStatus.OK:
                result["reachable"] = True
                models_data = resp.json().get("models", [])
                result["models"] = [m.get("name", "") for m in models_data]
                result["default_model_installed"] = any(
                    config.OLLAMA_DEFAULT_MODEL in m.get("name", "")
                    for m in models_data
                )
    except Exception as exc:
        log_swallowed_error("app.routers.providers.ollama_status_probe", exc)

    return result


@router.post("/ollama/enable", response_model=EnableOllamaResponse)
async def enable_ollama():
    """Enable Ollama as the internal LLM provider.

    Checks connectivity, updates runtime config to route pipeline
    intelligence calls to Ollama. Does NOT persist to .env (that's done
    by start-cerid.sh or manually by the user).
    """
    import httpx

    ollama_url = os.getenv("OLLAMA_URL", "http://localhost:11434")

    # Verify Ollama is reachable
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{ollama_url}/api/tags")
            if resp.status_code != HTTPStatus.OK:
                raise HTTPException(status_code=503, detail="Ollama is not responding")
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503,
            detail=f"Cannot connect to Ollama at {ollama_url}. "
                   "Start with: ollama serve (macOS) or docker compose --profile ollama up -d",
        )

    # Update runtime config on the canonical (env) plane (E1 CR-007/100).
    from core.routing.provider_state import set_active_provider
    model = config.INTERNAL_LLM_MODEL or config.OLLAMA_DEFAULT_MODEL
    set_active_provider("ollama", model)

    return {
        "status": "enabled",
        "provider": "ollama",
        "model": config.INTERNAL_LLM_MODEL,
        "url": ollama_url,
    }


@router.post("/ollama/disable", response_model=DisableOllamaResponse)
async def disable_ollama():
    """Disable Ollama — fall back to OpenRouter for pipeline tasks."""
    from core.routing.provider_state import set_active_provider
    set_active_provider("openrouter")
    return {"status": "disabled", "provider": "openrouter"}


_PARAM_COUNT_RE = re.compile(r"(\d+(?:\.\d+)?)b(?=\D|$)", re.IGNORECASE)


def _extract_param_billions(name: str) -> float | None:
    """Parse a model's parameter count (in billions) from its name.

    Both the catalog ids below (``llama3.1:8b``) and a served local model
    name (``qwen2.5-7b``) encode size as a trailing ``<N>b`` token — the
    only handle available to scale one measured generation rate across
    models the probe never ran against.
    """
    matches = _PARAM_COUNT_RE.findall(name)
    return float(matches[-1]) if matches else None


@router.get("/ollama/recommendations", response_model=GetOllamaRecommendationsResponse)
async def get_ollama_recommendations():
    """Return hardware-aware model recommendations for the setup wizard.

    Response shape matches the frontend ``OllamaRecommendations`` interface:
    ``{ hardware, models, recommended }``.
    """
    # --- hardware info (prefer HOST_* env vars set by start-cerid.sh) --------
    from utils.host_info import get_host_hardware

    hw = get_host_hardware()
    ram_gb = hw.ram_gb  # used by model compatibility checks below

    hardware = {
        "ram_gb": hw.ram_gb,
        "cpu": hw.cpu,
        "gpu": hw.gpu,
        "gpu_type": hw.gpu_type,
        "platform": hw.os,
    }

    # --- model catalogue with RAM-based compatibility -----------------------
    _MODELS = [
        {
            "id": "llama3.2:1b",
            "name": "Llama 3.2 1B",
            "origin": "meta",
            "size_gb": 1.3,
            "min_ram_gb": 4,
            "description": "Ultra-light model for basic tasks",
            "strengths": "Fast responses, minimal resource usage",
            "tier": "lightweight",
        },
        {
            "id": "llama3.2:3b",
            "name": "Llama 3.2 3B",
            "origin": "meta",
            "size_gb": 2.0,
            "min_ram_gb": 6,
            "description": "Compact model with good general capability",
            "strengths": "Balanced speed and quality for pipeline tasks",
            "tier": "lightweight",
        },
        {
            "id": "llama3.1:8b",
            "name": "Llama 3.1 8B",
            "origin": "meta",
            "size_gb": 4.7,
            "min_ram_gb": 10,
            "description": "Strong general-purpose model",
            "strengths": "High quality reasoning and instruction following",
            "tier": "balanced",
        },
        {
            "id": "mistral:7b",
            "name": "Mistral 7B",
            "origin": "mistral",
            "size_gb": 4.1,
            "min_ram_gb": 10,
            "description": "Efficient 7B model with strong performance",
            "strengths": "Fast inference, good at structured output",
            "tier": "balanced",
        },
        {
            "id": "qwen2.5:14b",
            "name": "Qwen 2.5 14B",
            "origin": "alibaba",
            "size_gb": 9.0,
            "min_ram_gb": 18,
            "description": "Large model for demanding tasks",
            "strengths": "Excellent reasoning, multilingual support",
            "tier": "performance",
        },
        {
            "id": "llama3.3:70b",
            "name": "Llama 3.3 70B",
            "origin": "meta",
            "size_gb": 40.0,
            "min_ram_gb": 48,
            "description": "Flagship model for maximum quality",
            "strengths": "Near-frontier reasoning and knowledge",
            "tier": "performance",
        },
    ]

    # Measured generation rate for whatever model is actually served locally,
    # scaled across the rest of the catalog by parameter count. Only resolve
    # the served model name when a rate exists — an unmeasured/cloud-only
    # config has nothing to scale and skips the extra gateway round trip.
    from utils.inference_config import get_inference_config

    gen_tok_s = get_inference_config().local_gen_tok_s
    served_model: str | None = None
    served_params: float | None = None
    if gen_tok_s:
        from core.utils.internal_llm import effective_local_model_async
        served_model = await effective_local_model_async()
        served_params = _extract_param_billions(served_model)

    models = []
    for m in _MODELS:
        min_ram: int = m["min_ram_gb"]  # type: ignore[assignment]
        compatible = ram_gb >= min_ram
        expected_tokens_per_sec: float | None = None
        if gen_tok_s and served_params:
            if m["id"] == served_model:
                expected_tokens_per_sec = round(gen_tok_s, 1)
            else:
                candidate_params = _extract_param_billions(str(m["id"]))
                if candidate_params:
                    expected_tokens_per_sec = round(gen_tok_s * served_params / candidate_params, 1)
        models.append({
            **m,
            "compatible": compatible,
            "recommended": False,
            "expected_tokens_per_sec": expected_tokens_per_sec,
        })

    # Pick the best compatible model as recommended
    recommended_id = "llama3.2:3b"  # fallback
    for m in reversed(models):
        if m["compatible"]:
            recommended_id = str(m["id"])
            break

    # Mark the recommended model
    for m in models:
        if m["id"] == recommended_id:
            m["recommended"] = True
            break

    return {
        "hardware": hardware,
        "models": models,
        "recommended": recommended_id,
    }


# UX-10 — the GUI polls this endpoint at 15s (status bar) + 60s (settings)
# per tab, and every poll used to hit OpenRouter upstream. One TTL'd result
# collapses all tabs/cadences to at most one upstream probe per minute.
# Error results are cached too: hammering a failing upstream faster than the
# TTL cannot help. The unconfigured (no usable key) response is never cached
# so a freshly-entered key takes effect immediately.
_CREDITS_CACHE_TTL_SECONDS = 60.0
_credits_cache: tuple[float, dict] | None = None


@router.get("/credits", response_model=dict[str, Any])
async def get_provider_credits():
    """Get OpenRouter credit balance and usage stats (cached ~60s)."""
    global _credits_cache
    api_key = normalized_api_key(os.getenv("OPENROUTER_API_KEY"))
    if not is_usable_api_key(api_key):
        return {"configured": False, "message": "No OpenRouter API key configured"}

    now = time.monotonic()
    if _credits_cache is not None and now - _credits_cache[0] < _CREDITS_CACHE_TTL_SECONDS:
        return _credits_cache[1]

    result: dict = {
        "configured": True,
        "provider": "openrouter",
        "top_up_url": "https://openrouter.ai/settings/credits",
        "account_url": "https://openrouter.ai/settings",
        "signup_url": "https://openrouter.ai/auth",
    }

    try:
        client = await _openrouter_client()
        headers = {"Authorization": f"Bearer {api_key}"}

        # Get credits balance
        credits_resp = await client.get(
            "https://openrouter.ai/api/v1/credits",
            headers=headers,
        )
        if credits_resp.status_code == HTTPStatus.OK:
            credits_data = credits_resp.json().get("data", {})
            total = credits_data.get("total_credits", 0)
            used = credits_data.get("total_usage", 0)
            result["balance"] = round(total - used, 2)
            result["total_credits"] = total
            result["total_usage"] = round(used, 2)

        # Get usage stats
        key_resp = await client.get(
            "https://openrouter.ai/api/v1/auth/key",
            headers=headers,
        )
        if key_resp.status_code == HTTPStatus.OK:
            key_data = key_resp.json().get("data", {})
            result["usage_daily"] = round(key_data.get("usage_daily", 0), 4)
            result["usage_weekly"] = round(key_data.get("usage_weekly", 0), 2)
            result["usage_monthly"] = round(key_data.get("usage_monthly", 0), 2)
            result["is_free_tier"] = key_data.get("is_free_tier", False)

        # A 401/403 means OpenRouter rejected the key. Do not invent
        # "exhausted" from a balance that was never parsed. exhausted / low / ok
        # are only derived once /credits actually returned a balance. A
        # rejection wins over that derivation: a zero balance next to a 401
        # is still an invalid key.
        rejected = (
            credits_resp.status_code in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
            or key_resp.status_code in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
        )
        if rejected:
            result["status"] = "invalid_key"
            result["warning"] = "OpenRouter rejected the API key"
        elif "balance" in result:
            balance = result["balance"]
            if balance <= 0:
                result["status"] = "exhausted"
                result["warning"] = "Credits exhausted — add credits to continue using paid models"
            elif balance < 5:
                result["status"] = "low"
                result["warning"] = f"Low credits (${balance:.2f} remaining)"
            else:
                result["status"] = "ok"
    except Exception as e:
        log_swallowed_error('app.routers.providers', e)
        logger.warning("OpenRouter credit check failed: %s", e)
        result["error"] = str(e)
        result["status"] = "error"

    _credits_cache = (now, result)
    return result


@router.get("/routing", response_model=GetRoutingInfoResponse)
async def get_routing_info():
    """Return smart routing configuration and current state."""
    from core.routing import smart_router

    ollama_available = await smart_router._check_ollama()
    # Read after the check, through the module. The check REBINDS the list, so
    # a name imported beside it kept the list from before the first check and
    # this endpoint answered "available, no models" for ever.
    local_chat_models = [
        m for m in smart_router._ollama_models if smart_router._is_chat_capable(m)
    ]

    return {
        "ollama_available": ollama_available,
        "ollama_models": local_chat_models if ollama_available else [],
        "model_registry": smart_router.get_model_registry(),
        "default_internal_model": config.INTERNAL_LLM_MODEL or config.INTERNAL_LLM_MODEL_DEFAULT,
        "smart_routing_enabled": getattr(config, "SMART_ROUTING_ENABLED", True),
    }


@router.get("/config")  # response-model-allowed: dynamic response (shape varies)
async def get_model_provider_config():
    """Get the full model provider configuration (keys masked)."""
    from app.deps import get_redis

    redis = get_redis()
    cfg = load_config(redis)
    result = cfg.to_dict()

    # Mask API keys in response — never send full key to frontend
    for name, state in result["providers"].items():
        if state.get("api_key"):
            key = state["api_key"]
            state["api_key_preview"] = (
                f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "****"
            )
            state["api_key_set"] = True
            del state["api_key"]  # Remove full key
        else:
            state["api_key_set"] = False

    # Add provider metadata for the frontend
    result["provider_info"] = {
        k: {
            "display_name": v["display_name"],
            "signup_url": v["signup_url"],
            "is_aggregator": v.get("is_aggregator", False),
            "is_local": v.get("is_local", False),
            "models": v.get("models", []),
        }
        for k, v in PROVIDER_CONFIGS.items()
    }

    result["degraded"] = get_degraded_status(cfg)

    return result


@router.put("/config", response_model=UpdateModelProviderConfigResponse)
async def update_model_provider_config(body: dict):
    """Update model provider configuration (persists to Redis)."""
    from app.deps import get_redis

    redis = get_redis()
    cfg = load_config(redis)

    # Update providers
    providers_update = body.get("providers", {})
    for pname, updates in providers_update.items():
        if pname not in cfg.providers:
            cfg.providers[pname] = ProviderState()
        state = cfg.providers[pname]

        if "enabled" in updates:
            state.enabled = updates["enabled"]
        if "api_key" in updates and updates["api_key"]:
            state.api_key = updates["api_key"]
            # Also write to env for backward compatibility with existing code paths
            env_var = PROVIDER_CONFIGS.get(pname, {}).get("env_var", "")
            if env_var:
                os.environ[env_var] = updates["api_key"]
        if "url" in updates:
            state.url = updates["url"]
            # E1 CR-099: the local-backend URL was write-only (no dispatch
            # reader — dispatch resolves QUENCHFORGE_URL/OLLAMA_URL from env via
            # provider_state.local_backend_url). Project the edit onto that env
            # plane so it actually takes effect.
            if pname == "quenchforge":
                os.environ["QUENCHFORGE_URL"] = updates["url"]
            elif pname == "ollama":
                os.environ["OLLAMA_URL"] = updates["url"]
        if "is_default" in updates:
            # Only one provider can be default
            if updates["is_default"]:
                for p in cfg.providers.values():
                    p.is_default = False
            state.is_default = updates["is_default"]

    # Update model overrides
    if "model_overrides" in body:
        cfg.model_overrides.update(body["model_overrides"])

    save_config(redis, cfg)

    # E1 CR-008: project the enabled direct providers onto the canonical (env)
    # plane so BYOK dispatch (chat + call_llm) takes effect immediately on this
    # runtime, not only after the next restart. The coherent writer, mirroring how
    # the provider-switch endpoints route through set_active_provider.
    from core.routing.model_providers import enabled_direct_providers
    from core.routing.provider_state import project_byok_env
    project_byok_env(enabled_direct_providers(cfg))

    return {"status": "updated"}


@router.get("/{name}", response_model=GetProviderResponse)
async def get_provider(name: str):
    """Get details for a single provider including available models."""
    if name not in PROVIDER_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown provider: {name}")

    entry = PROVIDER_REGISTRY[name]
    env_var = entry["env_var"]
    api_key = os.getenv(env_var, "") if env_var else ""
    key_set = bool(api_key) or not entry["requires_api_key"]

    key_preview = None
    if api_key and len(api_key) > 8:
        key_preview = f"{api_key[:4]}...{api_key[-4:]}"
    elif api_key:
        key_preview = "****"

    return {
        "name": entry["name"],
        "display_name": entry["display_name"],
        "base_url": entry["base_url"],
        "env_var": env_var,
        "requires_api_key": entry["requires_api_key"],
        "key_set": key_set,
        "key_preview": key_preview,
        "models": entry["models"],
        "test_endpoint": entry["test_endpoint"],
    }


@router.post("/{name}/validate", response_model=ValidateKeyResponse)
async def validate_key(name: str, req: ValidateKeyRequest):
    """Validate an API key against a provider's test endpoint.

    Makes a real HTTP call to the provider to verify the key is valid.
    Key storage is handled separately via PUT /config.
    """
    if name not in PROVIDER_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown provider: {name}")

    logger.info("Validating key for provider: %s", name)
    valid, error = await validate_provider_key(name, req.api_key)

    return ValidateKeyResponse(
        valid=valid,
        error=error if not valid else None,
    )
