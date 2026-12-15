# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""External relevance follows the query, and the envelope reports the fetch.

Open Exchange Rates returns one row at confidence 0.9. Discounted by
``EXTERNAL_SOURCE_RELEVANCE_DISCOUNT`` (0.6) that is 0.54, and the cross-encoder
used to return before scoring a batch of one, so every query kept 0.54. The
blend, the orchestrator and the manual CRAG path are real; the model is a
deterministic stub and the fetch is a delayed fake. No network.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

import config
from config.constants import EXTERNAL_SOURCE_RELEVANCE_DISCOUNT
from core.agents import crag

RATE = "The USD exchange rate against the euro moved today."
BOIL = "The boiling point of ethanol is 78.3 degrees."
FX_QUERY = "usd exchange rate"
BOIL_QUERY = "ethanol boiling point"
HIGH = 1.0
LOW = 0.2
CONFIDENCE = 0.9

_ROWS = [
    {"content": BOIL, "confidence": CONFIDENCE, "source_url": "https://example.test/ethanol",
     "source_name": "Wikipedia", "title": "Ethanol"},
    {"content": RATE, "confidence": CONFIDENCE, "source_url": "https://example.test/fx",
     "source_name": "Open Exchange Rates", "title": "Currency Exchange Rates"},
]
_ONE = [_ROWS[1]]


def _ce(query: str, docs: list[str]) -> list[float]:
    tokens = [t for t in query.lower().split() if len(t) > 3]
    scores = []
    for doc in docs:
        text = doc.lower()
        scores.append(HIGH if any(t in text for t in tokens) else LOW)
    return scores


def _cross_encoder():
    return (
        patch("core.retrieval.reranker._score_pairs", _ce),
        patch("config.RERANK_MODE", "cross_encoder"),
        patch("config.ENABLE_CASCADE_RERANK", False),
        patch("core.agents.query_agent._maybe_rerank_via_quenchforge", new=AsyncMock(return_value=None)),
        patch("core.agents.query_agent._maybe_rerank_via_sidecar", new=AsyncMock(return_value=None)),
    )


def _blended(ce: float, confidence: float = CONFIDENCE) -> float:
    base = round(confidence * EXTERNAL_SOURCE_RELEVANCE_DISCOUNT, 3)
    return round(config.RERANK_CE_WEIGHT * ce + config.RERANK_ORIGINAL_WEIGHT * base, 4)


def _flat(confidence: float = CONFIDENCE) -> float:
    return round(confidence * EXTERNAL_SOURCE_RELEVANCE_DISCOUNT, 3)


async def _smart(query: str, rows: list[dict], fetch=None) -> dict:
    from app.agents.retrieval_orchestrator import orchestrated_query

    if fetch is None:
        fetch = AsyncMock(return_value=[dict(r) for r in rows])
    a, b, c, d, e = _cross_encoder()
    with a, b, c, d, e, patch(
        "app.agents.retrieval_orchestrator._query_external_sources", new=fetch,
    ):
        return await orchestrated_query(
            query, rag_mode="smart", chroma_client=None, redis_client=None, neo4j_driver=None,
            context_sources={"kb": False, "memory": False, "external": True},
        )


def _by_content(result: dict) -> dict[str, float]:
    return {r["content"]: r["relevance"] for r in result["source_breakdown"]["external"]}


@pytest.mark.asyncio
async def test_two_queries_score_the_same_external_rows_differently():
    fx = _by_content(await _smart(FX_QUERY, _ROWS))
    boil = _by_content(await _smart(BOIL_QUERY, _ROWS))

    assert fx[RATE] == _blended(HIGH)
    assert fx[BOIL] == _blended(LOW)
    assert boil[RATE] == _blended(LOW)
    assert boil[BOIL] == _blended(HIGH)
    assert fx[RATE] != boil[RATE]
    assert fx[RATE] != _flat() and boil[RATE] != _flat()


@pytest.mark.asyncio
async def test_a_relevant_external_row_ranks_above_an_irrelevant_one():
    # The off-topic row is fetched first. Rank is the orchestrator's, after the
    # real blend, not a sort the test applies itself.
    external = (await _smart(FX_QUERY, _ROWS))["source_breakdown"]["external"]

    assert [r["content"] for r in external] == [RATE, BOIL]
    assert external[0]["relevance"] > external[1]["relevance"]


@pytest.mark.asyncio
async def test_one_external_row_is_not_stuck_at_the_source_constant():
    fx = _by_content(await _smart(FX_QUERY, _ONE))
    boil = _by_content(await _smart(BOIL_QUERY, _ONE))

    assert fx[RATE] == _blended(HIGH)
    assert boil[RATE] == _blended(LOW)
    assert fx[RATE] != boil[RATE]
    assert _flat() not in (fx[RATE], boil[RATE])


@pytest.mark.asyncio
async def test_external_results_report_the_fetch_time_and_strategy():
    async def delayed_fetch(**_kwargs):
        await asyncio.sleep(0.05)
        return [dict(r) for r in _ONE]

    result = await _smart(FX_QUERY, _ONE, fetch=delayed_fetch)

    assert result["source_breakdown"]["external"]
    # The sleep is inside the fake fetch. A clock that starts after the await
    # measures only the stubbed judge, which is well under this bound.
    assert result["_timings"]["external_ms"] >= 40
    assert result["strategy"] == "external"
    assert result["strategy"] != "disabled"


@pytest.mark.asyncio
async def test_strategy_stays_disabled_when_nothing_ran():
    from app.agents.retrieval_orchestrator import orchestrated_query

    result = await orchestrated_query(
        FX_QUERY, rag_mode="smart", chroma_client=None, redis_client=None, neo4j_driver=None,
        context_sources={"kb": False, "memory": False, "external": False},
    )

    assert result["results"] == []
    assert result["strategy"] == "disabled"


@pytest.mark.asyncio
async def test_manual_path_blends_the_same_single_row():
    registry = AsyncMock()
    registry.query_all = AsyncMock(return_value=[dict(r) for r in _ONE])
    a, b, c, d, e = _cross_encoder()
    with a, b, c, d, e, patch.object(crag, "_external_registry", registry), \
            patch.object(crag, "_search_term_extractor", lambda q: q):
        manual = await crag.augment_external_crag({"results": [], "sources": []}, FX_QUERY, None, 0.6)
    smart = _by_content(await _smart(FX_QUERY, _ONE))

    assert manual["results"][0]["relevance"] == smart[RATE] == _blended(HIGH)
