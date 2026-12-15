# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""GET /taxonomy shows owner domains only.

Operational corpora (``anneal_*``, ``boardroom_*``, ``trading``) and the
wiki's client-internal set (``canary_client_domain``, which is not
operational) stay out of the Sources taxonomy. Sub-category counts and tag
usage cover artifacts that belong to an allowed domain.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db.neo4j.wiki import CLIENT_INTERNAL_DOMAINS
from utils.domain_privacy import operational_domains, owner_domains

# Rehydrated names the graph holds. coding and finance are owner domains.
# The other four must not come back from GET /taxonomy.
_SEEDED = (
    "coding",
    "finance",
    "anneal_lessons",
    "boardroom_foundation",
    "canary_client_domain",
    "trading",
)


class _Artifact:
    def __init__(self, artifact_id: str, domain: str, sub_category: str, tags: tuple[str, ...]) -> None:
        self.artifact_id = artifact_id
        self.domain = domain
        self.sub_category = sub_category
        self.tags = tags


class _DomainNode:
    def __init__(self, name: str, description: str, icon: str) -> None:
        self.name = name
        self.description = description
        self.icon = icon


class _FilteringSession:
    """Fake Neo4j session. ``run`` applies ``$domains`` the way the Cypher does.

    A query that omits the parameter is treated as unfiltered, so a
    Python-only drop of domains still fails the response assertions.
    """

    def __init__(self, nodes: list[_DomainNode], artifacts: list[_Artifact]) -> None:
        self.nodes = nodes
        self.artifacts = artifacts
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self) -> _FilteringSession:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def run(self, cypher: str, **params: Any) -> list[dict[str, Any]]:
        self.calls.append((cypher, dict(params)))
        allowed = params.get("domains")
        allowed_set = None if allowed is None else set(allowed)
        if "SubCategory" in cypher:
            return self._subcategories(allowed_set)
        if "(t:Tag)" in cypher or ":Tag" in cypher:
            return self._tags(allowed_set)
        if "(d:Domain)" in cypher:
            return self._domains(allowed_set)
        raise AssertionError(f"unrecognized taxonomy query: {cypher}")

    def _domains(self, allowed: set[str] | None) -> list[dict[str, Any]]:
        rows = []
        for node in self.nodes:
            if allowed is not None and node.name not in allowed:
                continue
            count = sum(1 for art in self.artifacts if art.domain == node.name)
            rows.append(
                {
                    "name": node.name,
                    "description": node.description,
                    "icon": node.icon,
                    "artifact_count": count,
                }
            )
        rows.sort(key=lambda row: row["name"])
        return rows

    def _subcategories(self, allowed: set[str] | None) -> list[dict[str, Any]]:
        counts: dict[tuple[str, str], int] = {}
        for art in self.artifacts:
            if allowed is not None and art.domain not in allowed:
                continue
            key = (art.domain, art.sub_category)
            counts[key] = counts.get(key, 0) + 1
        return [
            {"label": sub, "domain": domain, "artifact_count": count} for (domain, sub), count in sorted(counts.items())
        ]

    def _tags(self, allowed: set[str] | None) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for art in self.artifacts:
            if allowed is not None and art.domain not in allowed:
                continue
            for tag in art.tags:
                counts[tag] = counts.get(tag, 0) + 1
        rows = [{"name": name, "usage_count": count} for name, count in counts.items() if count > 0]
        rows.sort(key=lambda row: (-row["usage_count"], row["name"]))
        return rows[:200]


class _Driver:
    def __init__(self, session: _FilteringSession) -> None:
        self._session = session

    def session(self) -> _FilteringSession:
        return self._session


def _seed() -> _FilteringSession:
    nodes = [
        _DomainNode("coding", "Code", "code"),
        _DomainNode("finance", "Money", "dollar-sign"),
        _DomainNode("anneal_lessons", "Lessons", "file"),
        _DomainNode("boardroom_foundation", "Boardroom", "file"),
        _DomainNode("canary_client_domain", "Canary", "file"),
        _DomainNode("trading", "Trading book", "file"),
    ]
    artifacts = [
        _Artifact("c1", "coding", "python", ("coding-only",)),
        _Artifact("c2", "coding", "python", ("coding-only", "shared-topic")),
        _Artifact("c3", "coding", "general", ()),
        _Artifact("f1", "finance", "tax", ("finance-only",)),
        _Artifact("f2", "finance", "tax", ("finance-only",)),
        _Artifact("a1", "anneal_lessons", "lessons", ("anneal-only",)),
        _Artifact("a2", "anneal_lessons", "lessons", ("anneal-only", "shared-topic")),
        _Artifact("b1", "boardroom_foundation", "meetings", ("boardroom-only",)),
        _Artifact("k1", "canary_client_domain", "client", ("canary-only",)),
        _Artifact("t1", "trading", "orders", ("trading-only",)),
    ]
    return _FilteringSession(nodes, artifacts)


@pytest.fixture
def _rehydrated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Boot-shaped config: the hidden domains sit in ``config.DOMAINS``.

    ``canary_client_domain`` is rehydrated but not granted to a consumer, so
    ``owner_domains()`` still lists it. The other three are operational.
    """
    import config
    import config.settings

    domains = list(config.DOMAINS)
    for name in _SEEDED:
        if name not in domains:
            domains.append(name)
    monkeypatch.setattr(config, "DOMAINS", domains)
    monkeypatch.setitem(
        config.settings.CONSUMER_REGISTRY,
        "taxonomy-owner-scope-probe",
        {
            "allowed_domains": ["anneal_lessons", "boardroom_foundation", "trading"],
            "strict_domains": True,
        },
    )


def test_get_taxonomy_returns_only_owner_domains(_rehydrated: None) -> None:
    # canary is the gap operational_domains() does not cover.
    assert "canary_client_domain" in owner_domains()
    assert "canary_client_domain" not in operational_domains()
    assert "canary_client_domain" in CLIENT_INTERNAL_DOMAINS
    assert "trading" in operational_domains()
    assert "anneal_lessons" in operational_domains()
    assert "boardroom_foundation" in operational_domains()
    assert "trading" not in CLIENT_INTERNAL_DOMAINS

    expected = [name for name in owner_domains() if name not in CLIENT_INTERNAL_DOMAINS]
    assert "coding" in expected
    assert "finance" in expected
    assert "canary_client_domain" not in expected
    for hidden in ("anneal_lessons", "boardroom_foundation", "trading"):
        assert hidden not in expected

    session = _seed()
    driver = _Driver(session)

    from app.routers.taxonomy import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    with patch("app.routers.taxonomy.get_neo4j", return_value=driver):
        response = client.get("/taxonomy")

    assert response.status_code == 200
    body = response.json()

    assert len(session.calls) == 3
    domain_cypher, domain_params = session.calls[0]
    sub_cypher, sub_params = session.calls[1]
    tag_cypher, tag_params = session.calls[2]
    assert "WHERE d.name IN $domains" in domain_cypher
    assert "BELONGS_TO" in domain_cypher
    assert "WHERE d.name IN $domains" in sub_cypher
    assert "SubCategory" in sub_cypher
    assert "TAGGED_WITH" in tag_cypher
    assert "BELONGS_TO" in tag_cypher
    assert "WHERE d.name IN $domains" in tag_cypher
    assert "LIMIT 200" in tag_cypher
    assert domain_params["domains"] == expected
    assert sub_params["domains"] == expected
    assert tag_params["domains"] == expected

    assert set(body["domains"]) == {"coding", "finance"}
    assert body["domains"]["coding"]["artifact_count"] == 3
    assert body["domains"]["finance"]["artifact_count"] == 2

    coding_subs = {row["name"]: row["artifact_count"] for row in body["domains"]["coding"]["sub_categories"]}
    finance_subs = {row["name"]: row["artifact_count"] for row in body["domains"]["finance"]["sub_categories"]}
    assert coding_subs == {"general": 1, "python": 2}
    assert finance_subs == {"tax": 2}

    tags = {row["name"]: row["usage_count"] for row in body["tags"]}
    assert tags["coding-only"] == 2
    assert tags["finance-only"] == 2
    # One owner artifact and one operational artifact share this tag.
    assert tags["shared-topic"] == 1
    for hidden_tag in ("anneal-only", "boardroom-only", "canary-only", "trading-only"):
        assert hidden_tag not in tags
