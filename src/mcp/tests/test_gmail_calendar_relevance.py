# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Unscoped query_all must not search Gmail or Google Calendar for every question.

The fan-out logged ``query_all: querying ... gmail, google_calendar`` for
domain=None on questions that were not about mail. PubChem, Open Library and
exchange rates already decline those questions in is_relevant. These tests
pin the same gate for the two connectors, and the exception: a domain that
names the source or its category still reaches it.
"""
from __future__ import annotations

import logging
import secrets
from typing import Any

import pytest

from app.data_sources.base import DataSource, DataSourceRegistry
from app.data_sources.duckduckgo import DuckDuckGoSource
from app.data_sources.finance import ExchangeRatesSource
from app.data_sources.openlibrary import OpenLibrarySource
from app.data_sources.pubchem import PubChemSource
from app.data_sources.wikipedia import WikipediaSource
from core.mcp_clients.client_pool import reset_pool_for_tests
from core.utils.circuit_breaker import get_breaker
from plugins.gmail.data_source import GmailDataSource
from plugins.google_calendar.data_source import GoogleCalendarDataSource

_ETHANOL = "What is the boiling point of ethanol?"
_MOBY = "Who wrote Moby Dick?"
_MAIL = "Did Sarah email me about the invoice?"
_MEETINGS = "What meetings do I have tomorrow?"

# Selection of the five public sources for the questions above, with
# DuckDuckGo turned on. Its class default is off; is_relevant is still the
# base implementation (always true). Nothing in this file changes those five.
_PUBLIC = {
    _ETHANOL: {"wikipedia", "duckduckgo", "pubchem"},
    _MOBY: {"wikipedia", "duckduckgo", "openlibrary"},
    _MAIL: {"wikipedia", "duckduckgo"},
    _MEETINGS: {"wikipedia", "duckduckgo"},
}


def _allow_connectors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configured connectors, with secrets minted here rather than written down."""
    monkeypatch.setenv("CERID_CONNECTORS_BEARER", secrets.token_urlsafe(16))
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", secrets.token_urlsafe(16))
    monkeypatch.setenv(
        "USER_GOOGLE_EMAIL",
        f"{secrets.token_hex(4)}@example.com",
    )


def _sources() -> list[DataSource]:
    duckduckgo = DuckDuckGoSource()
    duckduckgo.enabled = True
    return [
        WikipediaSource(),
        duckduckgo,
        PubChemSource(),
        OpenLibrarySource(),
        ExchangeRatesSource(),
        GmailDataSource(),
        GoogleCalendarDataSource(),
    ]


async def _queried(query: str, domain: str | None) -> list[str]:
    """Names of sources whose query() ran. No network: query is a spy."""
    reset_pool_for_tests()
    seen: list[str] = []
    registry = DataSourceRegistry()
    for source in _sources():
        name = source.name

        async def _query(q: str, _name: str = name, **kwargs: Any) -> list[Any]:
            seen.append(_name)
            return []

        source.query = _query  # type: ignore[method-assign]
        get_breaker(f"datasource-{name}").reset()
        registry.register(source)
    await registry.query_all(query, domain=domain, raw_query=query, keywords=[])
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [_ETHANOL, _MOBY])
async def test_unrelated_questions_skip_both_connectors(
    query: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_connectors(monkeypatch)
    seen = set(await _queried(query, domain=None))
    assert "gmail" not in seen
    assert "google_calendar" not in seen
    assert seen == _PUBLIC[query]


@pytest.mark.asyncio
async def test_mail_question_reaches_gmail(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_connectors(monkeypatch)
    seen = set(await _queried(_MAIL, domain=None))
    assert "gmail" in seen
    assert "google_calendar" not in seen
    assert seen == _PUBLIC[_MAIL] | {"gmail"}


@pytest.mark.asyncio
async def test_scheduling_question_reaches_google_calendar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_connectors(monkeypatch)
    seen = set(await _queried(_MEETINGS, domain=None))
    assert "google_calendar" in seen
    assert "gmail" not in seen
    assert seen == _PUBLIC[_MEETINGS] | {"google_calendar"}


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["gmail", "email", "mail", "inbox"])
async def test_explicit_mail_scope_reaches_gmail_for_unrelated_text(
    domain: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_connectors(monkeypatch)
    seen = await _queried(_ETHANOL, domain=domain)
    assert "gmail" in seen
    assert "google_calendar" not in seen


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["google_calendar", "calendar"])
async def test_explicit_calendar_scope_reaches_calendar_for_unrelated_text(
    domain: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_connectors(monkeypatch)
    seen = await _queried(_ETHANOL, domain=domain)
    assert "google_calendar" in seen
    assert "gmail" not in seen


@pytest.mark.asyncio
async def test_finance_domain_does_not_bypass_exchange_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A KB domain is not an explicit source selection.

    exchange_rates.domains includes finance, and that only decides
    eligibility. is_relevant still declines a chemistry question.
    """
    _allow_connectors(monkeypatch)
    seen = set(await _queried(_ETHANOL, domain="finance"))
    assert "exchange_rates" not in seen
    assert "gmail" not in seen
    assert "google_calendar" not in seen
    assert "wikipedia" in seen
    assert "pubchem" in seen


@pytest.mark.asyncio
async def test_unscoped_ethanol_log_omits_the_mailbox(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _allow_connectors(monkeypatch)
    with caplog.at_level(logging.INFO, logger="ai-companion.data_sources"):
        await _queried(_ETHANOL, domain=None)
    querying = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("query_all: querying")
    ]
    assert len(querying) == 1
    assert "domain=None" in querying[0]
    assert "gmail" not in querying[0]
    assert "google_calendar" not in querying[0]
    assert "wikipedia" in querying[0]
    assert "duckduckgo" in querying[0]
