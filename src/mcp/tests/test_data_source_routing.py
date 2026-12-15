# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""domain=None lets each source's is_relevant decide, and an enabled source
with no provider is unavailable.

The registry already skips the domains list when no domain is given
(``get_enabled_sources``). These tests pin that on the sources
``app.data_sources`` actually registers, with the network stubbed out.
"""

from __future__ import annotations

import logging

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.data_sources.base import DataSourceRegistry
from app.data_sources.web_search_source import WebSearchDataSource
from app.data_sources.wikipedia import WikipediaSource
from core.utils.circuit_breaker import get_breaker

_CAFFEINE = "What is the molecular formula of caffeine?"
_EXCHANGE = "What is the USD to EUR exchange rate?"
_BOOK = "Who wrote the novel Middlemarch?"
_UNRELATED = "How do I fix a squeaky door hinge?"
_SPECIALISTS = frozenset({"pubchem", "openlibrary", "exchange_rates"})


def _forbid_http(self, *args, **kwargs):
    raise AssertionError("data-source routing test opened an HTTP client")


def _registered_registry(monkeypatch) -> tuple[DataSourceRegistry, list[str]]:
    """Fresh copies of the sources ``app.data_sources`` registers.

    Query methods record the source name and return nothing, so the test
    sees who ``query_all`` selected without a live HTTP call.
    """
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    monkeypatch.delenv("WOLFRAM_APP_ID", raising=False)
    monkeypatch.delenv("CERID_EMAIL_IMAP_HOST", raising=False)
    monkeypatch.setattr("core.routing.egress.cloud_egress_refused", lambda: "")
    monkeypatch.setattr(httpx.AsyncClient, "__init__", _forbid_http)

    from app.data_sources import registry as live

    reg = DataSourceRegistry()
    called: list[str] = []

    async def record(self, query: str, **kwargs):
        called.append(self.name)
        return []

    for source in live._sources.values():
        cls = type(source)
        if not cls.__module__.startswith("app.data_sources."):
            continue
        fresh = cls()
        fresh.query = record.__get__(fresh, cls)
        reg.register(fresh)
        get_breaker(f"datasource-{fresh.name}").reset()
    return reg, called


async def _queried(monkeypatch, question: str, *, domain: str | None) -> tuple[set[str], set[str]]:
    reg, called = _registered_registry(monkeypatch)
    await reg.query_all(question, domain=domain, raw_query=question, keywords=question.split())
    eligible = {s.name for s in reg.get_enabled_sources(domain)}
    return set(called), eligible


@pytest.mark.asyncio
async def test_domain_none_caffeine_question_queries_pubchem(monkeypatch):
    called, eligible = await _queried(monkeypatch, _CAFFEINE, domain=None)

    assert "pubchem" in eligible
    assert "pubchem" in called
    assert "openlibrary" not in called
    assert "exchange_rates" not in called


@pytest.mark.asyncio
async def test_domain_none_exchange_rate_question_queries_exchange_rates(monkeypatch):
    called, eligible = await _queried(monkeypatch, _EXCHANGE, domain=None)

    assert "exchange_rates" in eligible
    assert "exchange_rates" in called
    assert "pubchem" not in called
    assert "openlibrary" not in called


@pytest.mark.asyncio
async def test_domain_none_book_question_queries_openlibrary(monkeypatch):
    called, eligible = await _queried(monkeypatch, _BOOK, domain=None)

    assert "openlibrary" in eligible
    assert "openlibrary" in called
    assert "pubchem" not in called
    assert "exchange_rates" not in called


@pytest.mark.asyncio
async def test_domain_none_unrelated_question_does_not_query_specialist_sources(monkeypatch):
    called, eligible = await _queried(monkeypatch, _UNRELATED, domain=None)

    assert _SPECIALISTS <= eligible
    assert called.isdisjoint(_SPECIALISTS)
    assert called < eligible


@pytest.mark.asyncio
async def test_set_domain_still_excludes_sources_outside_that_domain(monkeypatch):
    """A set domain keeps the gate. ``general`` is not books or finance."""
    called, eligible = await _queried(monkeypatch, _BOOK, domain="general")

    assert "openlibrary" not in eligible
    assert "exchange_rates" not in eligible
    assert "openlibrary" not in called
    assert "exchange_rates" not in called


def _unset_web_search_provider(monkeypatch) -> None:
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("SEARXNG_URL", raising=False)


def test_list_sources_marks_enabled_unconfigured_source_unavailable(monkeypatch):
    _unset_web_search_provider(monkeypatch)
    reg = DataSourceRegistry()
    web = WebSearchDataSource()
    web.enabled = True
    reg.register(web)
    wiki = WikipediaSource()
    reg.register(wiki)
    disabled = WikipediaSource()
    disabled.name = "wiki_off"
    disabled.enabled = False
    reg.register(disabled)

    by_name = {s["name"]: s for s in reg.list_sources()}

    assert by_name["web_search"]["enabled"] is True
    assert by_name["web_search"]["configured"] is False
    assert by_name["web_search"]["availability"] == {
        "status": "unavailable",
        "reason": "not configured",
    }
    for key in (
        "name",
        "description",
        "enabled",
        "configured",
        "requires_api_key",
        "api_key_env_var",
        "domains",
        "health",
    ):
        assert key in by_name["web_search"]
    assert by_name["wikipedia"]["availability"] == {"status": "available", "reason": None}
    assert by_name["wiki_off"]["enabled"] is False
    assert by_name["wiki_off"]["configured"] is True
    assert by_name["wiki_off"]["availability"] == {"status": "unavailable", "reason": "disabled"}


def test_data_sources_endpoint_marks_web_search_unavailable_when_unconfigured(monkeypatch):
    _unset_web_search_provider(monkeypatch)
    import app.data_sources as ds
    from app.routers.data_sources import router

    reg = DataSourceRegistry()
    web = WebSearchDataSource()
    web.enabled = True
    reg.register(web)
    reg.register(WikipediaSource())
    monkeypatch.setattr(ds, "registry", reg)
    monkeypatch.setattr(ds, "_get_redis_client", lambda: None)

    app = FastAPI()
    app.include_router(router)
    body = TestClient(app).get("/data-sources").json()

    assert body["total"] == 2
    web_row = next(s for s in body["sources"] if s["name"] == "web_search")
    assert web_row["enabled"] is True
    assert web_row["configured"] is False
    assert web_row["requires_api_key"] is False
    assert web_row["availability"] == {"status": "unavailable", "reason": "not configured"}
    wiki_row = next(s for s in body["sources"] if s["name"] == "wikipedia")
    assert wiki_row["availability"] == {"status": "available", "reason": None}
    active = [s["name"] for s in body["sources"] if s["availability"]["status"] == "available"]
    assert active == ["wikipedia"]


@pytest.mark.asyncio
async def test_query_all_logs_enabled_unconfigured_sources_as_unavailable(monkeypatch, caplog):
    _unset_web_search_provider(monkeypatch)
    monkeypatch.setattr("core.routing.egress.cloud_egress_refused", lambda: "")
    reg = DataSourceRegistry()
    web = WebSearchDataSource()
    web.enabled = True
    assert web.is_configured() is False
    reg.register(web)
    wiki = WikipediaSource()

    async def query(self, query: str, **kwargs):
        return []

    wiki.query = query.__get__(wiki, WikipediaSource)
    reg.register(wiki)
    get_breaker("datasource-wikipedia").reset()
    get_breaker("datasource-web_search").reset()

    with caplog.at_level(logging.INFO, logger="ai-companion.data_sources"):
        await reg.query_all(_CAFFEINE, domain=None, raw_query=_CAFFEINE, keywords=["caffeine"])

    hits = [r for r in caplog.records if "unavailable sources" in r.getMessage()]
    assert len(hits) == 1
    assert hits[0].levelno == logging.INFO
    message = hits[0].getMessage()
    assert message == "query_all: unavailable sources: ['web_search']"
    assert _CAFFEINE not in message
    assert "TAVILY" not in message
    assert "SEARXNG" not in message
    assert "caffeine" not in message
