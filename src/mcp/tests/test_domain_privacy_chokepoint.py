# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""The key_pii read lock is enforced at the retrieval chokepoint.

F018: ``utils.domain_privacy.visible_domains`` was applied by exactly one
caller (``pkb_search_filtered``), so ``/query``, ``/sdk/v1/search`` and the
chat pipeline all reached the ``domain_messages`` collection by a second
door. These tests drive the real ``multi_domain_query`` against a fake Chroma
client and assert on the collections it actually opens — so a future caller
that hands the raw request domains straight through cannot re-open the door.

F113: adjacent-domain expansion must not escape a consumer's
``allowed_domains`` isolation even when ``strict_domains`` is left False.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import config


def _empty_chroma_results() -> dict[str, Any]:
    return {
        "ids": [[]],
        "documents": [[]],
        "metadatas": [[]],
        "distances": [[]],
    }


class _RecordingChromaClient:
    """Records which domain collections were opened for a query."""

    def __init__(self) -> None:
        self.opened: list[str] = []

    def list_collections(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=config.collection_name(d)) for d in (*config.DOMAINS, "key_pii")]

    def get_collection(self, name: str) -> Any:
        self.opened.append(name)
        return SimpleNamespace(query=lambda **kw: _empty_chroma_results())


@pytest.fixture
def _no_bm25(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.retrieval import bm25 as bm25_mod

    monkeypatch.setattr(bm25_mod, "is_available", lambda: False)


@pytest.fixture
def _as_gui():
    from core.utils.tracing import client_id_var

    token = client_id_var.set("gui")
    yield
    client_id_var.reset(token)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_bm25", "_as_gui")
async def test_named_key_pii_never_reaches_chroma() -> None:
    """domains=["key_pii"] without the grant must open no collection."""
    from core.agents import query_agent

    client = _RecordingChromaClient()

    results = await query_agent.multi_domain_query(
        query="what is the routing number", domains=["key_pii"], top_k=5, chroma_client=client,
    )

    assert client.opened == [], f"read-locked domain reached ChromaDB: {client.opened!r}"
    assert results == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_bm25", "_as_gui")
async def test_messages_are_searched_like_any_domain() -> None:
    """Content decides, never source: a messages domain is ordinary."""
    from core.agents import query_agent

    client = _RecordingChromaClient()

    await query_agent.multi_domain_query(query="anything", domains=["messages"], top_k=3, chroma_client=client)

    assert client.opened == [config.collection_name("messages")]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_bm25")
async def test_a_client_grant_opens_key_pii_only_for_that_client() -> None:
    import config.settings
    from core.agents import query_agent
    from core.utils.tracing import client_id_var

    registry = config.settings.CONSUMER_REGISTRY
    previous = registry.get("key-reader")
    registry["key-reader"] = {"key_pii_domains": True}
    token = client_id_var.set("key-reader")
    try:
        granted = _RecordingChromaClient()
        await query_agent.multi_domain_query(query="anything", domains=["key_pii"], top_k=3, chroma_client=granted)
        assert granted.opened == [config.collection_name("key_pii")]

        other = client_id_var.set("unknown")
        try:
            denied = _RecordingChromaClient()
            await query_agent.multi_domain_query(query="anything", domains=["key_pii"], top_k=3, chroma_client=denied)
            assert denied.opened == []
        finally:
            client_id_var.reset(other)
    finally:
        client_id_var.reset(token)
        if previous is None:
            registry.pop("key-reader", None)
        else:
            registry["key-reader"] = previous


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_bm25", "_as_gui")
async def test_agent_query_naming_a_locked_domain_is_restricted_not_empty() -> None:
    """The envelope says the read was refused; the routes turn that into a 403."""
    from core.agents import query_agent

    client = _RecordingChromaClient()

    result = await query_agent.agent_query(
        query="anything", domains=["key_pii"], top_k=3, use_reranking=False, chroma_client=client,
    )

    assert client.opened == [], f"locked domain reached ChromaDB: {client.opened!r}"
    assert result.get("retrieval_reason") == "consumer_domain_restricted"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_bm25")
async def test_adjacent_expansion_respects_allowed_domains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F113: cross-domain bleed must stay inside the consumer's allow-list.

    ``strict_domains`` is left at its default False — the historical bypass.
    """
    from core.agents import query_agent

    client = _RecordingChromaClient()

    await query_agent.agent_query(
        query="quarterly numbers",
        domains=["finance"],
        top_k=3,
        use_reranking=False,
        chroma_client=client,
        allowed_domains=["finance", "general"],
        strict_domains=False,
    )

    escaped = {
        name for name in client.opened
        if name not in {config.collection_name("finance"), config.collection_name("general")}
    }
    assert not escaped, f"adjacent-domain bleed escaped allowed_domains: {sorted(escaped)}"
