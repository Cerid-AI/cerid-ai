# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Query results and sources carry repo_sig, importance and ts when the chunk has them."""
from __future__ import annotations

from core.agents.query_agent import _format_chroma_result, assemble_context


def _hit(metadata: dict) -> dict:
    return _format_chroma_result(
        content="lesson text", relevance=0.8, chunk_id="a1_c0", domain="anneal_lessons",
        metadata={"artifact_id": "a1", "filename": "lesson.md", **metadata},
    )


def test_ranking_fields_reach_results_and_sources():
    hit = _hit({"repo_sig": "cerid-ai-internal", "importance": 0.8, "ts": "2026-12-07T10:00:00Z"})
    assert (hit["repo_sig"], hit["importance"], hit["ts"]) == ("cerid-ai-internal", 0.8, "2026-12-07T10:00:00Z")
    _, sources, _ = assemble_context([hit])
    assert sources[0]["repo_sig"] == "cerid-ai-internal"
    assert sources[0]["importance"] == 0.8
    assert sources[0]["ts"] == "2026-12-07T10:00:00Z"


def test_absent_fields_stay_absent():
    hit = _hit({"repo_sig": ""})
    assert not {"repo_sig", "importance", "ts"} & set(hit)
    _, sources, _ = assemble_context([hit])
    assert not {"repo_sig", "importance", "ts"} & set(sources[0])
