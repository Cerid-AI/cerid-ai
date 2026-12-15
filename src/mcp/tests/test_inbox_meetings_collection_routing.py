# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Inbox and meeting writes land in the collection retrieval queries.

Stores are in-process stubs. The ingest functions and the retrieval query
are the real ones, so a domain-name mismatch fails this file.
"""
from __future__ import annotations

import secrets
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest


class _Named:
    def __init__(self, name: str) -> None:
        self.name = name


async def _quiet_categorize(*_args, **_kwargs) -> dict:
    """Keep the real ingest path off the classifier's network call."""
    return {}


@contextmanager
def _stubbed_stores():
    """Chroma / Neo4j / Redis / graph doubles, matching the ingestion tests."""
    collection = MagicMock()
    collection.count.return_value = 0
    chroma_client = MagicMock()
    opened: list[str] = []

    def _open(*args, **kwargs):
        name = kwargs.get("name")
        if name is None and args:
            name = args[0]
        opened.append(name)
        return collection

    chroma_client.get_or_create_collection.side_effect = _open

    driver = MagicMock()
    session = MagicMock()
    driver.session.return_value.__enter__ = MagicMock(return_value=session)
    driver.session.return_value.__exit__ = MagicMock(return_value=False)
    session.run.return_value.single.return_value = None

    with (
        patch("app.services.ingestion.get_chroma", return_value=chroma_client),
        patch("app.services.ingestion.get_neo4j", return_value=driver),
        patch("app.services.ingestion.get_redis", return_value=MagicMock()),
        patch("app.services.ingestion.graph") as mock_graph,
        patch("app.services.ingestion.ai_categorize", new=_quiet_categorize),
    ):
        mock_graph.find_artifact_by_filename.return_value = None
        mock_graph.find_artifact_by_external_id.return_value = None
        mock_graph.find_artifact_by_source_path.return_value = None
        mock_graph.create_artifact.return_value = None
        mock_graph.discover_relationships.return_value = 0
        yield opened


async def _collection_retrieval_queries(domain: str) -> str:
    """The collection name ``multi_domain_query`` asks Chroma for."""
    import config
    from core.agents.query_agent import invalidate_collection_count_cache, multi_domain_query

    invalidate_collection_count_cache(domain)
    col_name = config.collection_name(domain)
    asked: list[str] = []
    client = MagicMock()
    client.list_collections.return_value = [_Named(col_name)]

    def _get_collection(*, name: str):
        asked.append(name)
        found = MagicMock()
        found.count.return_value = 0
        return found

    client.get_collection.side_effect = _get_collection
    await multi_domain_query("where did I leave that note", domains=[domain], chroma_client=client)
    assert asked == [col_name]
    return asked[0]


@pytest.mark.asyncio
async def test_inbox_item_is_written_to_the_collection_retrieval_reads(monkeypatch):
    """A correspondence row goes through ``_persist_to_kb`` and the ingest sink."""
    import asyncio

    import core.agents.inbox_triage as agent
    import core.ingest.sources.ingest_sink as sink_mod
    from app.inbox.hooks import rag_route_hook
    from core.agents.inbox_triage import TriagedThread, _persist_to_kb

    seen_meta: dict = {}

    async def _sink(content, *, domain="general", metadata=None):
        from app.services.ingestion import ingest_content

        seen_meta.update(metadata or {})
        res = await asyncio.to_thread(
            ingest_content,
            content,
            domain,
            metadata or {},
            on_forgotten="skip",
        )
        return res.get("artifact_id") if isinstance(res, dict) else None

    monkeypatch.setattr(sink_mod, "_ingest_fn", _sink)
    monkeypatch.setattr(agent, "_rag_route", rag_route_hook)

    thread = TriagedThread(
        thread_id="thr-1",
        source="gmail",
        participants=["ada@example.com"],
        subject="Thursday lunch",
        message_count=1,
        latest_at="2026-11-02T00:00:00Z",
        category="personal",
        summary="lunch on thursday",
        suggested_action="reply",
        utility="correspondence",
        action="keep",
        writable=True,
    )
    with _stubbed_stores() as opened:
        await _persist_to_kb(thread, "http://unused", "See you Thursday at noon.")

    assert opened, "inbox persist did not open a collection"
    assert opened[0] == await _collection_retrieval_queries("inbox")
    assert seen_meta["external_id"] == "inbox_triage:gmail:thr-1"
    assert seen_meta["source_kind"] == "inbox_triage"
    assert thread.artifact_id


@pytest.mark.asyncio
async def test_meeting_item_is_written_to_the_collection_retrieval_reads():
    """``_ingest_to_kb`` is the upload path; it calls ``ingest_content``."""
    from app.routers.meetings import _ingest_to_kb

    with _stubbed_stores() as opened:
        artifact_id = await _ingest_to_kb(
            filename="standup.m4a",
            transcript_text="hello from the thursday standup",
            segments=[{"speaker": "a", "text": "hello"}],
            language="en",
            duration=12.0,
            speakers_detected=2,
            calendar_meta={"calendar_event_id": "evt-1", "calendar_event_title": "Standup"},
            summary_result={"summary": "standup", "action_items": ["ship the fix"]},
        )

    assert artifact_id
    assert opened, "meeting ingest did not open a collection"
    assert opened[0] == await _collection_retrieval_queries("meetings")


@pytest.mark.asyncio
async def test_inbox_http_fallback_sends_runtime_api_key(monkeypatch):
    """Unwired sink still authenticates. The key is generated here, not literal."""
    import core.ingest.sources.ingest_sink as sink_mod
    from core.agents.inbox_triage import _post_ingest

    monkeypatch.setattr(sink_mod, "_ingest_fn", None)
    api_key = secrets.token_urlsafe(18)
    monkeypatch.setenv("CERID_API_KEY", api_key)
    captured: dict = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"artifact_id": "art-http"}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json, headers):
            captured["url"] = url
            captured["headers"] = headers
            captured["domain"] = json["domain"]
            return _Resp()

    with patch("httpx.AsyncClient", return_value=_Client()):
        artifact_id = await _post_ingest(
            "http://mcp.test",
            {
                "content": "Thursday lunch",
                "source_id": "inbox_triage:gmail:thr-9",
                "metadata": {"record_type": "mail_thread", "source": "inbox_triage"},
            },
            "inbox",
        )

    assert artifact_id == "art-http"
    assert captured["domain"] == "inbox"
    assert captured["url"] == "http://mcp.test/ingest/structured"
    assert captured["headers"]["X-Client-ID"] == "inbox_triage"
    assert captured["headers"]["X-API-Key"] == api_key
