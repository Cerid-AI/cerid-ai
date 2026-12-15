# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""A restricted read errors (403), never an empty 200: /agent/query and the root /artifacts list."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import agents
from app.routers.artifacts import router as artifacts_router
from config.settings import CONSUMER_REGISTRY


@pytest.fixture
def agent_client():
    app = FastAPI()
    app.include_router(agents.router)
    with (
        patch.object(agents, "get_chroma", return_value=MagicMock()),
        patch.object(agents, "get_neo4j", return_value=MagicMock()),
        patch.object(agents, "get_graph_store", return_value=MagicMock()),
        patch.object(agents, "get_redis", return_value=MagicMock()),
    ):
        yield TestClient(app, raise_server_exceptions=False)


def test_agent_query_naming_key_pii_without_the_grant_is_403(agent_client):
    full = AsyncMock()
    with patch("core.agents.query_agent.agent_query_full", new=full):
        r = agent_client.post("/agent/query", json={"query": "routing number", "domains": ["key_pii"], "skip_cache": True})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["retrieval_reason"] == "consumer_domain_restricted"
    full.assert_not_awaited()


def test_agent_query_restricted_by_the_core_scope_is_403(agent_client):
    restricted = {"context": "", "sources": [], "results": [], "retrieval_skipped": True,
                  "retrieval_reason": "consumer_domain_restricted"}
    with patch("core.agents.query_agent.agent_query_full", new=AsyncMock(return_value=restricted)):
        r = agent_client.post("/agent/query", json={"query": "q", "domains": ["finance"], "skip_cache": True},
                              headers={"X-Client-ID": "cerid-anneal"})
    assert r.status_code == 403


def _artifacts():
    app = FastAPI()
    app.include_router(artifacts_router)
    return TestClient(app)


def _list(params: dict, headers: dict | None = None):
    with (
        patch("app.routers.artifacts.get_neo4j", return_value=MagicMock()),
        patch("app.routers.artifacts.graph.list_artifacts", return_value=[]) as lst,
        patch("app.routers.artifacts.graph.count_artifacts", return_value=0) as cnt,
    ):
        r = _artifacts().get("/artifacts", params=params, headers=headers or {})
    return r, lst, cnt


def test_artifacts_hold_a_restricted_consumer_to_its_wall(monkeypatch):
    monkeypatch.setitem(CONSUMER_REGISTRY, "walled", {"allowed_domains": ["finance"], "strict_domains": True})
    r, lst, cnt = _list({}, {"X-Client-ID": "walled"})
    assert r.status_code == 200
    assert lst.call_args.kwargs["domains"] == ["finance"] == cnt.call_args.kwargs["domains"]
    refused, lst, _ = _list({"domain": "general"}, {"X-Client-ID": "walled"})
    assert refused.status_code == 403
    lst.assert_not_called()


def test_artifacts_keep_key_pii_locked_for_the_gui():
    r, lst, _ = _list({})
    assert r.status_code == 200
    assert lst.call_args.kwargs["domains"] is None
    assert lst.call_args.kwargs["exclude_domains"] == ["key_pii"]
    refused, _, _ = _list({"domain": "key_pii"})
    assert refused.status_code == 403


def test_list_artifacts_filters_by_the_wall():
    from app.db.neo4j.artifacts import count_artifacts, list_artifacts

    session = MagicMock()
    session.run.return_value = []
    driver = MagicMock()
    driver.session.return_value.__enter__.return_value = session
    list_artifacts(driver, domains=["finance"], exclude_domains=["key_pii"])
    cypher, params = session.run.call_args.args[0], session.run.call_args.kwargs
    assert "d.name IN $domains" in cypher and "NOT d.name IN $exclude_domains" in cypher
    assert params["domains"] == ["finance"] and params["exclude_domains"] == ["key_pii"]
    session.run.return_value = MagicMock(single=lambda: {"total": 0})
    count_artifacts(driver, domains=[], exclude_domains=None)
    assert "d.name IN $domains" in session.run.call_args.args[0]
