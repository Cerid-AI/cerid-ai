# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""A placeholder or malformed API key is not configured.

GET /setup/status, the configured-providers list, and the OpenRouter
credits probe share ``config.key_validation.is_usable_api_key``. An
OpenRouter 401/403 is ``invalid_key``, not a zero balance.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.key_validation import KEY_PLACEHOLDERS


# Assembled at runtime so the source has no key-shaped literal.
def _well_formed_key() -> str:
    return "sk-or-v1-" + ("a" * 48)  # pragma: allowlist secret


def _malformed_keys() -> list[str]:
    return [
        "x" * 15,  # shorter than the minimum
        ("a" * 10) + " " + ("b" * 10),  # internal whitespace
        ("a" * 10) + "\n" + ("b" * 10),  # internal control character
        "<" + ("a" * 20) + ">",  # angle-bracket template
        "your-openrouter-key-here",  # your-...-here template text
        '"' + "(from .env)" + '"',  # quoted display sentinel
    ]


_UNUSABLE = [*KEY_PLACEHOLDERS, *_malformed_keys()]

_LOCAL_ENV = (
    "INTERNAL_LLM_PROVIDER",
    "INTERNAL_LLM_MODEL",
    "OLLAMA_URL",
    "OLLAMA_DEFAULT_MODEL",
    "QUENCHFORGE_URL",
)


@pytest.fixture()
def setup_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """GET /setup/status with service probes stubbed out (no network)."""
    import app.routers.setup as setup

    async def _no_services() -> dict[str, str]:
        return {}

    monkeypatch.setattr(setup, "_service_statuses", _no_services)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    for name in _LOCAL_ENV:
        monkeypatch.delenv(name, raising=False)

    app = FastAPI()
    app.include_router(setup.router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_credits_cache():
    from app.routers import providers as providers_mod

    providers_mod._openrouter_http_client = None
    providers_mod._credits_cache = None
    yield
    providers_mod._openrouter_http_client = None
    providers_mod._credits_cache = None


def test_placeholder_set_matches_the_display_sentinels() -> None:
    assert KEY_PLACEHOLDERS == {"(from .env)", "(configured)", "__env__"}


@pytest.mark.parametrize("value", _UNUSABLE)
def test_unusable_key_is_not_configured(
    setup_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", value)

    body = setup_client.get("/setup/status").json()

    assert body["configured"] is False
    assert body["setup_required"] is True
    assert "OPENROUTER_API_KEY" in body["missing_keys"]
    assert "openrouter" not in body["configured_providers"]


@pytest.mark.parametrize(
    "value",
    [
        _well_formed_key(),
        '  "' + _well_formed_key() + '"  ',
    ],
)
def test_well_formed_key_is_configured(
    setup_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", value)

    body = setup_client.get("/setup/status").json()

    assert body["configured"] is True
    assert body["setup_required"] is False
    assert body["missing_keys"] == []
    assert "openrouter" in body["configured_providers"]


def _credits_client(handler):
    client = MagicMock()
    client.is_closed = False
    client.get = AsyncMock(side_effect=handler)
    client.aclose = AsyncMock()
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_rejected_key_is_invalid_not_exhausted(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    from app.routers import providers as providers_mod

    monkeypatch.setenv("OPENROUTER_API_KEY", _well_formed_key())

    def _get(url, **kwargs):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = {"error": "unauthorized"}
        return resp

    with patch.object(
        providers_mod.httpx,
        "AsyncClient",
        return_value=_credits_client(_get),
    ):
        result = await providers_mod.get_provider_credits()

    assert result["configured"] is True
    assert result["status"] == "invalid_key"
    assert result["status"] != "exhausted"
    assert result["warning"] == "OpenRouter rejected the API key"
    assert "balance" not in result


@pytest.mark.asyncio
async def test_zero_balance_is_still_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.routers import providers as providers_mod

    monkeypatch.setenv("OPENROUTER_API_KEY", _well_formed_key())

    def _get(url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        if str(url).endswith("/credits"):
            resp.json.return_value = {"data": {"total_credits": 0, "total_usage": 0}}
        else:
            resp.json.return_value = {"data": {}}
        return resp

    with patch.object(
        providers_mod.httpx,
        "AsyncClient",
        return_value=_credits_client(_get),
    ):
        result = await providers_mod.get_provider_credits()

    assert result["balance"] == 0.0
    assert result["status"] == "exhausted"


@pytest.mark.asyncio
async def test_unusable_key_is_not_configured_and_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A placeholder must not be served from, or written into, the credits cache."""
    from app.routers import providers as providers_mod

    monkeypatch.setenv("OPENROUTER_API_KEY", "(from .env)")
    missing = await providers_mod.get_provider_credits()
    assert missing["configured"] is False
    assert missing["message"]
    assert providers_mod._credits_cache is None

    monkeypatch.setenv("OPENROUTER_API_KEY", _well_formed_key())

    def _get(url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"data": {"total_credits": 4.0, "total_usage": 1.0}}
        return resp

    with patch.object(
        providers_mod.httpx,
        "AsyncClient",
        return_value=_credits_client(_get),
    ):
        live = await providers_mod.get_provider_credits()

    assert live["configured"] is True
    assert live["balance"] == 3.0
    assert live["status"] == "low"

    monkeypatch.setenv("OPENROUTER_API_KEY", "__env__")
    again = await providers_mod.get_provider_credits()
    assert again["configured"] is False
    assert again is not live
