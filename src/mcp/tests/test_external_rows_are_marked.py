# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Web rows say they are web rows, with their URL and dates; and a question
holding a key-PII span never reaches a search engine as written."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from core.agents import crag

# Masking matches registered values: the fake ones these tests mask are seeded.
pytestmark = pytest.mark.usefixtures("span_registry")

SSN = "123-45-6789"


def _registry(rows: list[dict]) -> AsyncMock:
    registry = AsyncMock()
    registry.query_all = AsyncMock(return_value=rows)
    return registry


async def _augment(query: str, rows: list[dict], rewrite: str | None = None) -> tuple[dict, AsyncMock]:
    registry = _registry(rows)
    with (
        patch.object(crag, "_external_registry", registry),
        patch.object(crag, "_search_term_extractor", lambda q: q),
        patch.object(crag, "crag_wants_external", lambda *a: True),
        patch.object(crag, "judge_external", new=AsyncMock(side_effect=lambda q, r: r)),
        patch("core.utils.internal_llm.call_internal_llm", new=AsyncMock(return_value=rewrite)),
    ):
        out = await crag.augment_external_crag({"results": [], "sources": []}, query, None, 0.6)
    return out, registry


@pytest.mark.asyncio
async def test_web_rows_carry_type_url_and_dates():
    rows = [{"title": "Python 3.13", "content": "Python 3.13 was released in October 2024.",
             "url": "https://example.org/py313", "source_name": "web", "confidence": 0.9,
             "published_date": "2024-10-07"}]
    out, _ = await _augment("latest stable release of Python", rows)
    [row] = [r for r in out["sources"] if r.get("source_type") == "external"]
    assert row["source_url"] == "https://example.org/py313"
    assert row["published_at"] == "2024-10-07"
    assert row["fetched_at"].startswith("20")
    assert out["source_breakdown"]["external"] and not out["source_breakdown"]["kb"]


@pytest.mark.asyncio
async def test_a_question_with_a_key_pii_span_goes_out_only_rewritten():
    out, registry = await _augment(f"tax rules for SSN {SSN} holders", [], rewrite=f"tax rules SSN {SSN}")
    sent = registry.query_all.await_args.kwargs["raw_query"]
    assert SSN not in sent and sent == "tax rules SSN"


@pytest.mark.asyncio
async def test_a_first_person_question_goes_out_as_asked():
    _, registry = await _augment("what is my current 401k contribution limit", [])
    assert registry.query_all.await_args.kwargs["raw_query"] == "what is my current 401k contribution limit"

