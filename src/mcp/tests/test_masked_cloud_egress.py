# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The masked cloud fallback: definite spans never reach a cloud model; a local one sees them."""
from __future__ import annotations

from typing import Any

import pytest

from core.privacy.egress import mask_messages
from core.utils import llm_client

# Masking matches registered values: the fake ones these tests mask are seeded.
pytestmark = pytest.mark.usefixtures("span_registry")

SSN = "123-45-6789"
MSGS = [
    {"role": "system", "content": "You classify mail."},
    {"role": "user", "content": f"Form needs SSN {SSN} and card 4111 1111 1111 1111."},
]


def test_mask_messages_masks_text_and_parts_and_leaves_input():
    parts = [{"role": "user", "content": [{"type": "text", "text": f"SSN {SSN}"}, {"type": "image_url"}]}]
    out = mask_messages(MSGS + parts)
    assert SSN not in repr(out)
    assert out[1]["content"] == "Form needs SSN [ssn ••••6789] and card [card ••••1111]."
    assert out[2]["content"][1] == {"type": "image_url"}
    assert SSN in MSGS[1]["content"]


class _Response:
    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": "ok"}}]}


class _Client:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def post(self, _url: str, **kwargs: Any) -> _Response:
        self.sent.append(kwargs.get("json"))
        return _Response()

    @property
    def is_closed(self) -> bool:
        return False


class _Ctx:
    def __init__(self, client: _Client) -> None:
        self.client = client

    async def __aenter__(self) -> _Client:
        return self.client

    async def __aexit__(self, *_: Any) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("fn", ["call_llm", "call_llm_raw"])
async def test_cloud_client_sends_masked_messages(monkeypatch, fn):
    client = _Client()
    monkeypatch.setattr(llm_client, "_acquire_client", lambda: _Ctx(client))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    await getattr(llm_client, fn)(MSGS, model="x/y")
    assert client.sent and SSN not in repr(client.sent)
    assert "[ssn ••••6789]" in repr(client.sent)


def test_chat_masks_only_for_cloud():
    from app.routers.chat import _ChatMessage, _outbound_messages

    msgs = [_ChatMessage(role="user", content=f"SSN {SSN}")]
    assert _outbound_messages(msgs, local=True)[0].content == f"SSN {SSN}"
    assert _outbound_messages(msgs, local=False)[0].content == "SSN [ssn ••••6789]"


@pytest.mark.asyncio
async def test_local_internal_llm_is_unmasked(monkeypatch):
    from core.utils import internal_llm

    seen: list[Any] = []

    async def fake_ollama(messages, **_kw):
        seen.append(messages)
        return "ok"

    monkeypatch.setattr(internal_llm, "_resolve_stage_provider", lambda stage, default: "ollama")
    monkeypatch.setattr(internal_llm, "_call_ollama", fake_ollama)
    await internal_llm.call_internal_llm(MSGS, stage="inbox_triage")
    assert SSN in repr(seen)


@pytest.fixture
def no_registry(tmp_path, monkeypatch):
    """A DATA_DIR without a registry: a system fault, not 'can't tell'."""
    from core.privacy import registry

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "empty"))
    registry.reset_cache()
    yield
    registry.reset_cache()


@pytest.mark.real_registry
@pytest.mark.asyncio
@pytest.mark.parametrize("fn", ["call_llm", "call_llm_raw"])
async def test_an_unusable_registry_keeps_text_off_the_cloud(no_registry, monkeypatch, fn):
    from core.routing.egress import EgressRefused

    client = _Client()
    monkeypatch.setattr(llm_client, "_acquire_client", lambda: _Ctx(client))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    with pytest.raises(EgressRefused, match="span registry"):
        await getattr(llm_client, fn)(MSGS, model="x/y")
    assert client.sent == []


@pytest.mark.real_registry
def test_an_unusable_registry_refuses_masking_messages(no_registry):
    from core.routing.egress import EgressRefused, cloud_egress_refused

    assert "span registry" in cloud_egress_refused()
    with pytest.raises(EgressRefused):
        mask_messages(MSGS)


@pytest.mark.real_registry
@pytest.mark.asyncio
async def test_an_unusable_registry_keeps_a_cloud_stage_local_with_no_fallback(no_registry, monkeypatch):
    from core.utils import internal_llm

    monkeypatch.setattr(internal_llm.config, "CERID_ENVIRONMENT_PROFILE", "hybrid", raising=False)
    monkeypatch.setenv("HOST_RECOMMENDED_LOCAL_BACKEND", "ollama")
    assert internal_llm._resolve_stage_provider("inbox_triage_escalate", "openrouter") in ("ollama", "quenchforge")
    assert "span registry" in internal_llm._cloud_fallback_refused_by("wiki_summary")


@pytest.mark.real_registry
def test_health_reports_an_unusable_registry(no_registry):
    from app.routers.health import _spans_health

    out = _spans_health()
    assert out["registry_ready"] is False and "no registry" in out["registry_reason"]
