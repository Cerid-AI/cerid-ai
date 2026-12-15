# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Every /sdk/v1 write refuses a domain the consumer may not write, before the store.

``_require_write_grant`` is the one check. These tests pin the routes that
used to skip it (external, voice-note) and the routes that already called
it, so a later edit cannot drop the check on one of them. memory/extract
is gated on the registry ``memory_write`` flag (see
``tests/test_memory_write_grant.py``), not on ``_require_write_grant``.
The ingest and purge functions are mocked: nothing here touches a store.
The upload tests mock only the store call under the real domain decision.
"""
from __future__ import annotations

import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.sdk import router as sdk_router

# Unregistered. CONSUMER_REGISTRY["_default"] is general only, so projects
# and conversations are outside the grant. general itself is allowed, which
# is why the routes that hard-code general use cerid-finance instead.
E2E = {"X-Client-ID": "e2e-test"}
# Writable finance only. inbox is a record-typed read, not a write grant,
# and general is not on the list.
FINANCE = {"X-Client-ID": "cerid-finance"}

EXTERNAL_BODY = {
    "source_type": "readwise",
    "payload": {"text": "hello", "url": "https://example.test/a"},
    "field_mappings": {"content": "text", "source_uri": "url"},
}


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(sdk_router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _private_mode_off(monkeypatch):
    # request_policy binds the function at import, so patch that name.
    # The module attribute is what the other SDK tests patch.
    monkeypatch.setattr("app.services.private_mode.get_private_mode_level", lambda: 0)
    monkeypatch.setattr("app.services.request_policy.get_private_mode_level", lambda: 0)
    monkeypatch.setattr("config.CERID_MULTI_USER", False)


def _assert_restricted(resp):
    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    assert detail["retrieval_reason"] == "consumer_domain_restricted"
    assert detail["retrieval_skipped"] is True


def test_ingest_refuses_a_domain_outside_the_grant(client):
    with patch("app.routers.sdk.ingest_content") as spy:
        resp = client.post(
            "/sdk/v1/ingest",
            json={"content": "hello", "domain": "projects"},
            headers=E2E,
        )
    _assert_restricted(resp)
    spy.assert_not_called()


def test_ingest_allows_a_domain_the_consumer_may_write(client, monkeypatch):
    import config.settings

    monkeypatch.setitem(
        config.settings.CONSUMER_REGISTRY,
        "projects-writer",
        {"allowed_domains": ["projects"], "strict_domains": True, "rate_limits": {}},
    )
    with patch("app.routers.sdk.ingest_content", MagicMock(return_value={"status": "ok"})) as spy:
        resp = client.post(
            "/sdk/v1/ingest",
            json={"content": "hello", "domain": "projects"},
            headers={"X-Client-ID": "projects-writer"},
        )
    assert resp.status_code == 200, resp.text
    assert spy.call_args.kwargs["domain"] == "projects"


def test_file_ingest_refuses_a_domain_outside_the_grant(client):
    with patch("app.routers.sdk.ingest_file") as spy:
        resp = client.post(
            "/sdk/v1/ingest/file",
            json={"file_path": "/tmp/x.txt", "domain": "projects"},
            headers=E2E,
        )
    _assert_restricted(resp)
    spy.assert_not_called()


def test_upload_refuses_a_domain_outside_the_grant(client):
    with patch("app.routers.upload.upload_file_endpoint", new=AsyncMock()) as spy:
        resp = client.post(
            "/sdk/v1/ingest/upload",
            params={"domain": "projects"},
            files={"file": ("note.txt", b"hello", "text/plain")},
            headers=E2E,
        )
    _assert_restricted(resp)
    spy.assert_not_called()


def test_external_ingest_refuses_a_consumer_that_cannot_write_general(client):
    """ExternalIngestRequest has no domain. The batch always lands in general."""
    with patch("app.routers.sdk.ingest_external") as spy:
        resp = client.post("/sdk/v1/ingest/external", json=EXTERNAL_BODY, headers=FINANCE)
    _assert_restricted(resp)
    spy.assert_not_called()


def test_voice_note_refuses_before_transcription(client):
    """The transcript is stored in general. Refuse before whisper runs."""
    mod = types.ModuleType("plugins.meeting_capture")
    mod.decode = MagicMock()
    mod.decode.to_pcm16 = MagicMock(side_effect=lambda p: p)
    mod.transcribe = MagicMock()
    mod.transcribe.transcribe_pcm = MagicMock(return_value={"text": "remember the milk"})
    with (
        patch.dict(sys.modules, {"plugins.meeting_capture": mod}),
        patch("app.services.ingestion.ingest_content") as ingest,
    ):
        resp = client.post(
            "/sdk/v1/ingest/voice-note",
            files={"audio": ("voice.wav", b"RIFFfake", "audio/wav")},
            headers=FINANCE,
        )
    _assert_restricted(resp)
    mod.decode.to_pcm16.assert_not_called()
    mod.transcribe.transcribe_pcm.assert_not_called()
    ingest.assert_not_called()


def test_delete_artifact_refuses_a_domain_outside_the_grant(client):
    art = {"id": "projartifact", "domain": "projects", "filename": "x.md", "chunk_count": 1}
    with (
        patch("app.deps.get_neo4j", lambda: MagicMock()),
        patch("app.db.neo4j.artifacts.get_artifact", return_value=art),
        patch("app.services.forget.engine.purge_artifact") as purge,
    ):
        resp = client.delete("/sdk/v1/artifacts/projartifact", headers=E2E)
    _assert_restricted(resp)
    purge.assert_not_called()


def test_forget_preview_refuses_a_domain_outside_the_grant(client):
    art = {"id": "projartifact", "domain": "projects"}
    with (
        patch("app.deps.get_neo4j", lambda: MagicMock()),
        patch("app.db.neo4j.artifacts.get_artifact", return_value=art),
        patch("app.services.forget.confirm.preview_for_token") as preview,
    ):
        resp = client.post(
            "/sdk/v1/forget/preview",
            json={"subjects": [{"kind": "artifact", "id": "projartifact"}], "mode": "trash"},
            headers=E2E,
        )
    _assert_restricted(resp)
    preview.assert_not_called()


def _stored_domain(call) -> str:
    if len(call.args) >= 2:
        return call.args[1]
    return call.kwargs.get("domain", "")


def _store_result(*_args, **_kwargs):
    domain = _args[1] if len(_args) >= 2 else _kwargs.get("domain", "")
    return {"status": "success", "artifact_id": "art-1", "domain": domain}


def test_a_trading_only_upload_is_stored_as_trading(client, monkeypatch, tmp_path):
    """upload.py rewrites a domain outside config.DOMAINS to general.

    The grant approved trading. The store must be called with trading.
    upload_file_endpoint is not mocked: its domain decision runs if this
    route still delegates to it, and a store call with general fails.
    """
    import config.settings

    monkeypatch.setitem(
        config.settings.CONSUMER_REGISTRY,
        "trading-only",
        {"allowed_domains": ["trading"], "strict_domains": True, "rate_limits": {}},
    )
    monkeypatch.setattr("config.ARCHIVE_PATH", str(tmp_path))
    with patch("app.services.ingestion.ingest_content", side_effect=_store_result) as store:
        resp = client.post(
            "/sdk/v1/ingest/upload",
            params={"domain": "trading"},
            files={"file": ("note.txt", b"hello trading note", "text/plain")},
            headers={"X-Client-ID": "trading-only"},
        )
    assert resp.status_code == 200, resp.text
    domains = [_stored_domain(call) for call in store.call_args_list]
    assert domains == ["trading"], domains
    assert "general" not in domains


def test_a_granted_domain_upload_would_file_as_general_is_refused(client, monkeypatch):
    """A domain neither config.DOMAINS nor the file ingest keeps is not stored."""
    import config.settings

    monkeypatch.setitem(
        config.settings.CONSUMER_REGISTRY,
        "odd-writer",
        {"allowed_domains": ["not-a-domain"], "strict_domains": True, "rate_limits": {}},
    )
    with patch("app.services.ingestion.ingest_content", side_effect=_store_result) as store:
        resp = client.post(
            "/sdk/v1/ingest/upload",
            params={"domain": "not-a-domain"},
            files={"file": ("note.txt", b"hello", "text/plain")},
            headers={"X-Client-ID": "odd-writer"},
        )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "not-a-domain" in detail
    assert "/sdk/v1/ingest/file" in detail
    store.assert_not_called()


def test_gui_upload_of_an_operational_domain_still_uses_the_upload_rewrite(client):
    """An unrestricted caller keeps today's upload.py behaviour."""
    with patch("app.services.ingestion.ingest_content", side_effect=_store_result) as store:
        operational = client.post(
            "/sdk/v1/ingest/upload",
            params={"domain": "trading"},
            files={"file": ("note.txt", b"hello gui", "text/plain")},
            headers={"X-Client-ID": "gui"},
        )
        kept = client.post(
            "/sdk/v1/ingest/upload",
            params={"domain": "projects"},
            files={"file": ("plan.txt", b"hello project", "text/plain")},
            headers={"X-Client-ID": "gui"},
        )
    assert operational.status_code == 200, operational.text
    assert kept.status_code == 200, kept.text
    domains = [_stored_domain(call) for call in store.call_args_list]
    assert domains == ["general", "projects"], domains
