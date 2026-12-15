# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Questions check freshness on the web; one holding a key-PII span stays local.

Live probe: "What is the latest stable release of Python?" was answered from a
2023 fact, because "latest" was not a freshness signal. A question that holds a
definite key-PII or secret span (a registered SSN or ID number, a card, a secret)
never goes out as asked: only a related public fact may leave, with the span
removed. First-person words, amounts, dates, phones and emails are ordinary
(estate classification 2026-12-07). The local model and the external registry are faked; the
gate, the rewrite rules and the CRAG path are real.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from core.agents import crag
from core.agents.external_query import external_query_for, freshness_intent

# Masking matches registered values: the fake ones these tests mask are seeded.
pytestmark = pytest.mark.usefixtures("span_registry")

STALE = (datetime.now(timezone.utc) - timedelta(days=125)).isoformat()


@pytest.mark.parametrize(("query", "days"), [
    ("What is the latest stable release of Python?", 7),
    ("current population of Tokyo", 7),
    ("What happened in AI news this week?", 7),
    ("what is my current 401k balance", 7),
    ("what did we decide this week about the garden", 7),
    ("current status of SSN 123-45-6789", None),
    ("how does photosynthesis work", None),
])
def test_freshness_is_asked_of_general_questions_only(query, days):
    assert freshness_intent(query) == days


def _strong_but_stale() -> dict:
    row = {"content": "Python 3.12 was released in October 2023", "relevance": 0.95,
           "rerank_score": 0.97, "artifact_id": "a1", "ingested_at": STALE}
    return {"results": [row]}


def test_a_stale_answer_to_a_latest_question_goes_to_the_web():
    assert crag.crag_wants_external(_strong_but_stale(), "What is the latest stable release of Python?", 0.6)


def test_a_stale_answer_to_a_current_question_holding_a_span_stays_local():
    assert not crag.crag_wants_external(_strong_but_stale(), "current Python version for SSN 123-45-6789", 0.6)


def test_a_first_person_current_question_goes_to_the_web():
    assert crag.crag_wants_external(_strong_but_stale(), "what is my current Python version at work", 0.6)


@pytest.mark.asyncio
async def test_a_general_question_goes_out_as_asked():
    assert await external_query_for("latest stable release of Python") == "latest stable release of Python"


@pytest.mark.asyncio
@pytest.mark.parametrize(("rewrite", "sent"), [
    ("VTSAX share price", "VTSAX share price"),
    ('"VTSAX price for my $12,400 balance, SSN 123-45-6789"', "VTSAX price for my $12,400 balance, SSN"),
    ("call 415 555 0199 about the VTSAX fee", "call 415 555 0199 about the VTSAX fee"),
    ("VTSAX for SSN 123-45-6789", "VTSAX for SSN"),
    ("NONE", None),
    ("", None),
])
async def test_a_personal_question_goes_out_only_as_a_public_fact(rewrite, sent):
    with patch("core.utils.internal_llm.call_internal_llm", new=AsyncMock(return_value=rewrite)) as llm:
        out = await external_query_for("what is my current VTSAX balance for SSN 123-45-6789?")

    assert out == sent
    assert llm.await_args.kwargs["stage"] == "external_query_generalize"


@pytest.mark.asyncio
async def test_no_local_rewrite_means_nothing_goes_out():
    with patch("core.utils.internal_llm.call_internal_llm",
               new=AsyncMock(side_effect=RuntimeError("runs only on a local provider"))):
        assert await external_query_for("how much do I owe on the loan for SSN 123-45-6789") is None


def test_the_rewrite_never_leaves_the_machine():
    from config.stage_profiles import PRIVATE_LOCAL_STAGES

    assert "external_query_generalize" in PRIVATE_LOCAL_STAGES


@pytest.mark.asyncio
@pytest.mark.parametrize(("rewrite", "queried"), [("VTSAX share price", True), ("NONE", False)])
async def test_crag_sends_only_the_rewrite(rewrite, queried):
    registry = AsyncMock()
    registry.query_all = AsyncMock(return_value=[])
    personal = "what is my VTSAX balance worth today for SSN 123-45-6789"
    with (
        patch.object(crag, "_external_registry", registry),
        patch.object(crag, "_search_term_extractor", lambda q: q),
        patch("core.utils.internal_llm.call_internal_llm", new=AsyncMock(return_value=rewrite)),
    ):
        await crag.augment_external_crag({"results": []}, personal, None, 0.6)

    if queried:
        assert registry.query_all.await_args.args[0] == "VTSAX share price"
    else:
        registry.query_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_smart_mode_sends_only_the_rewrite_as_the_raw_query():
    from app.agents.retrieval_orchestrator import _query_external_sources

    with (
        patch("app.data_sources.registry.query_all", new=AsyncMock(return_value=[])) as query_all,
        patch("core.utils.internal_llm.call_internal_llm", new=AsyncMock(return_value="VTSAX share price")),
    ):
        await _query_external_sources("what is my VTSAX balance for SSN 123-45-6789")

    assert query_all.await_args.kwargs["raw_query"] == "VTSAX share price"
    assert "6789" not in query_all.await_args.args[0]


@pytest.mark.parametrize(("query", "personal"), [
    # Account numbers are ordinary (operator ruling 2026-12-08).
    ("balance of account 4417-0032", False),
    ("my SSN is 123-45-6789, can I retire", True),
    ("date of birth 1990-01-02, when can I retire", True),
    ("is card 4111 1111 1111 1111 still valid", True),
    # Ordinary: the words of a person, contact details, amounts and dates.
    ("what is my current 401k balance", False),
    ("draft a reply to sarah@acme.com about the invoice", False),
    ("is $12,400 enough for the down payment", False),
    ("call 415 555 0199 back", False),
    ("born 01/02/1990, when can I retire", False),
    ("forward this to sarah at acme dot com", False),
    ("order 555123999 shipped", False),
    ("tell me the latest stable release of Python", False),
    ("can you explain the Python 3.12 release notes", False),
    ("what changed in the 2024 tax brackets", False),
    ("best 4k monitor for photo editing", False),
    # A name is not private (ruled 2026-10-11); only PII is.
    ("what did Sarah Chen say about the Acme merger", False),
])
def test_a_question_is_personal_only_by_a_key_pii_span(query, personal):
    from core.agents.external_query import is_personal_query

    assert is_personal_query(query) is personal


def test_a_question_addressed_to_the_assistant_still_asks_about_freshness():
    assert freshness_intent("tell me the latest stable release of Python") == 7


@pytest.mark.parametrize("rewrite", [
    "VTSAX price per share",
    "call 415 555 0199 about the VTSAX fee",
    "email sarah@acme.com the VTSAX fund page",
    "12,400 dollars of VTSAX",
])
def test_nothing_the_detector_flags_survives_the_rewrite(rewrite):
    """The detector and the cleaner disagreed: a spaced phone number marked a
    question personal but survived the cleaner, so the rewrite could carry it."""
    from core.agents.external_query import _clean, is_personal_query

    out = _clean(rewrite)
    assert out and not is_personal_query(out)


@pytest.mark.parametrize(("text", "personal"), [
    ("transfer to acct.44170032", False),
    ("balance of account 4417.0032", False),
    ("SSN 123.45.6789 on file", True),
    ("appointment on 01.02.1990", False),
    ("call 415.555.0199 back", False),
])
def test_dotted_numbers_are_private_only_when_registered(text, personal):
    from core.agents.external_query import is_personal_query

    assert is_personal_query(text) is personal


@pytest.mark.asyncio
async def test_a_general_claim_with_a_decimal_goes_out_as_asked():
    """'180.16 g/mol' is not a key-PII span: no rewrite, no local model call."""
    from core.agents.external_query import external_query_for

    with patch("core.utils.internal_llm.call_internal_llm", new=AsyncMock()) as llm:
        out = await external_query_for("Aspirin has a molecular weight of 180.16 g/mol")

    assert out == "Aspirin has a molecular weight of 180.16 g/mol"
    llm.assert_not_awaited()


def _rows(*specs) -> dict:
    return {"results": [
        {"content": c, "relevance": 0.9, "rerank_score": ce, "artifact_id": c,
         "ingested_at": (datetime.now(timezone.utc) - timedelta(days=age)).isoformat()}
        for c, ce, age in specs
    ]}


def test_freshness_is_judged_on_the_rows_that_answer():
    """Live: a July docs pack answered "the latest stable release of Python"
    while an unrelated row from yesterday made the whole result look fresh."""
    q = "What is the latest stable release of Python?"

    assert crag.crag_wants_external(_rows(("python docs", 0.85, 91), ("unrelated", 0.0, 1)), q, 0.6)
    assert not crag.crag_wants_external(_rows(("python docs", 0.85, 2), ("unrelated", 0.0, 90)), q, 0.6)


@pytest.mark.real_registry
@pytest.mark.asyncio
async def test_an_unusable_registry_sends_nothing_to_the_web(tmp_path, monkeypatch):
    """No registry, no way to tell a known value: no question leaves, not even a rewrite."""
    from core.privacy import registry

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "none"))
    registry.reset_cache()
    with patch("core.utils.internal_llm.call_internal_llm", new=AsyncMock(return_value="VTSAX share price")):
        assert await external_query_for("latest stable release of Python") is None
    assert freshness_intent("latest stable release of Python") is None
    registry.reset_cache()


@pytest.mark.real_registry
@pytest.mark.parametrize("state", ["missing", "mismatched"])
def test_an_unusable_registry_makes_every_query_personal_and_every_rewrite_empty(tmp_path, monkeypatch, state):
    from core.agents.external_query import _clean, is_personal_query
    from core.privacy import registry

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "own"))
    if state == "mismatched":
        registry.register(["123-45-6789"], "ssn", source="t")
        monkeypatch.setenv("CERID_SPAN_KEY", "another-key")
    registry.reset_cache()
    assert is_personal_query("latest stable release of Python") is True
    assert _clean("VTSAX share price") == ""
    registry.reset_cache()
