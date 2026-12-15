# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""A domain that names Gmail or Google Calendar reaches that connector.

The keyword gates stay narrow: ordinary questions still skip both sources.
``query_all`` also keeps a source when ``domain`` is its name or one of its
categories, which is how a caller asks for the mailbox or the calendar when
the text itself would not pass ``is_relevant``. A KB domain does not.

Connectors are fakes. ``query`` records the source name and returns nothing,
so nothing here touches the network or a credential store.
"""
from __future__ import annotations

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
_HAMLET = "What is the plot of Hamlet?"
_HISTORY = "What happened in 1066?"
_CODE = "Is this Python function reentrant?"
_FLIGHTS = "Cheap flights to Paris"
_MAIL = "Did Sarah email me about the invoice?"
_MEETINGS = "What meetings do I have tomorrow?"

# Unscoped questions. Main's mail gate matches message, thread, and
# "from <Name>", and its calendar gate matches today, so these wordings
# stay outside both. The other five sources keep the selection main already
# makes, with DuckDuckGo turned on so its always-true is_relevant is
# visible. Its class default is off. This file does not change those five.
_UNSCOPED = (_ETHANOL, _MOBY, _HAMLET, _HISTORY, _CODE, _FLIGHTS)
_PUBLIC = {
    _ETHANOL: {"wikipedia", "duckduckgo", "pubchem"},
    _MOBY: {"wikipedia", "duckduckgo", "openlibrary"},
    _HAMLET: {"wikipedia", "duckduckgo"},
    _HISTORY: {"wikipedia", "duckduckgo"},
    _CODE: {"wikipedia", "duckduckgo"},
    _FLIGHTS: {"wikipedia", "duckduckgo"},
    _MAIL: {"wikipedia", "duckduckgo"},
    _MEETINGS: {"wikipedia", "duckduckgo"},
}


def _allow_connectors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configured connectors. The values are minted here, not written down."""
    monkeypatch.setenv("CERID_CONNECTORS_BEARER", secrets.token_urlsafe(16))
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", secrets.token_urlsafe(16))
    monkeypatch.setenv("USER_GOOGLE_EMAIL", f"{secrets.token_hex(4)}@example.com")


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


async def _queried(query: str, domain: str | None) -> set[str]:
    """Names of sources whose query() ran."""
    reset_pool_for_tests()
    seen: list[str] = []
    registry = DataSourceRegistry()
    try:
        for source in _sources():
            name = source.name

            async def _query(q: str, _name: str = name, **kwargs: Any) -> list[Any]:
                seen.append(_name)
                return []

            source.query = _query  # type: ignore[method-assign]
            get_breaker(f"datasource-{name}").reset()
            registry.register(source)
        await registry.query_all(query, domain=domain, raw_query=query, keywords=[])
        return set(seen)
    finally:
        reset_pool_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", _UNSCOPED)
async def test_unscoped_questions_skip_both_connectors(
    query: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_connectors(monkeypatch)
    seen = await _queried(query, domain=None)
    assert "gmail" not in seen
    assert "google_calendar" not in seen
    assert seen == _PUBLIC[query]


@pytest.mark.asyncio
async def test_mail_question_reaches_gmail(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_connectors(monkeypatch)
    seen = await _queried(_MAIL, domain=None)
    assert seen == _PUBLIC[_MAIL] | {"gmail"}


@pytest.mark.asyncio
async def test_meetings_question_reaches_google_calendar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_connectors(monkeypatch)
    seen = await _queried(_MEETINGS, domain=None)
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
@pytest.mark.parametrize("domain", ["calendar", "google_calendar"])
async def test_explicit_calendar_scope_reaches_calendar_for_unrelated_text(
    domain: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_connectors(monkeypatch)
    seen = await _queried(_ETHANOL, domain=domain)
    assert "google_calendar" in seen
    assert "gmail" not in seen


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["finance", "general"])
@pytest.mark.parametrize("query", _UNSCOPED)
async def test_kb_domain_does_not_override_is_relevant(
    domain: str, query: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """finance and general are KB domains, not a request for a connector.

    exchange_rates is eligible under finance and still declines a question
    that is not about a currency. gmail and google_calendar stay eligible
    under every domain (their ``domains`` list is empty) and still decline
    a question their keyword gate does not match.
    """
    _allow_connectors(monkeypatch)
    seen = await _queried(query, domain=domain)
    assert "gmail" not in seen
    assert "google_calendar" not in seen
    assert "exchange_rates" not in seen
    assert "wikipedia" in seen
    assert "duckduckgo" in seen
    if query == _ETHANOL:
        assert "pubchem" in seen
    else:
        assert "pubchem" not in seen
    # Open Library's domain list is books, research, and education. A KB
    # domain outside that list drops it before is_relevant, including the
    # Moby Dick question that would otherwise reach it.
    assert "openlibrary" not in seen
