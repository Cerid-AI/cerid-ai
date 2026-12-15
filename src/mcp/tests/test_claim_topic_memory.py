# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""fnd-423c05eafad821971e1c0270: the memories pane must not show the question.

The pane's verified row is ``:Memory.text`` (app.routers.memories.list_memories
via ``_memory_row_to_memory``). That text is the claim
``promote_verified_facts`` stored, and streaming.py builds the claim with
``_resolve_pronouns_heuristic`` before verification. ``extract_memories`` never
sees the question: it asks an LLM for a summary of the response alone, so it
is not the seam that prefixed the question onto a pronoun.

The essay input is the finding's second observed question. The LLM is not
called: conflict search hits an empty fake collection, and the claim text is
the heuristic path's output.
"""
from __future__ import annotations

import asyncio
from typing import Any

from core.agents.hallucination.extraction import (
    _extract_claims_heuristic,
    _resolve_pronouns_heuristic,
    _strip_meta_sentences,
)
from core.agents.hallucination.patterns import is_meta_self_referential
from core.agents.verified_memory import promote_verified_facts

ESSAY_QUESTION = "Write a 400 word essay about vector databases"
# The finding's memory began "Write a 400 word essay about vector databases
# vectors often arise from processes such as embedding". The first sentence is
# that sentence with its leading pronoun put back.
ESSAY_RESPONSE = (
    "It vectors often arise from processes such as embedding text and include an index. "
    "They include vectors that often arise from processes such as embedding text into numbers. "
    "This stores each vector in a collection that contains documents and metadata."
)
OBSERVED_MEMORY = (
    "Write a 400 word essay about vector databases vectors often arise "
    "from processes such as embedding"
)
PRONOUNS = ("It", "They", "This")


def _streaming_heuristic_claims(response: str, question: str) -> list[str]:
    """streaming.py stage 1, the list later promoted as memories."""
    extractable = _strip_meta_sentences(response)
    resolved = _resolve_pronouns_heuristic(
        _extract_claims_heuristic(extractable), extractable, question,
    )
    return [claim for claim in resolved if not is_meta_self_referential(claim)]


class _Collection:
    def __init__(self) -> None:
        self.added: list[dict[str, Any]] = []

    def query(self, **_kw: Any) -> dict[str, Any]:
        return {"ids": [[]], "documents": [[]], "metadatas": [[]], "distances": [[]]}

    def upsert(self, **kw: Any) -> None:
        self.added.append(kw)


class _Chroma:
    def __init__(self, collection: _Collection) -> None:
        self.collection = collection

    def get_or_create_collection(self, name: str) -> _Collection:
        return self.collection


class _Session:
    def __init__(self, runs: list[tuple[str, dict[str, Any]]]) -> None:
        self._runs = runs

    def __enter__(self) -> "_Session":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def run(self, cypher: str, **params: Any) -> "_Session":
        self._runs.append((cypher, params))
        return self

    def single(self) -> Any:
        last = self._runs[-1][0] if self._runs else ""
        if "RETURN count(m) AS n" in last:
            return {"n": 0}
        return None


class _Driver:
    def __init__(self) -> None:
        self.runs: list[tuple[str, dict[str, Any]]] = []

    def session(self) -> _Session:
        return _Session(self.runs)


def _verified(claim: str) -> dict[str, Any]:
    return {
        "claim": claim,
        "status": "verified",
        "similarity": 0.93,
        "claim_type": "factual",
        "nli_entailment": 0.9,
        "source_artifact_id": "doc-sample-knowledge",
        "verification_method": "kb_nli",
    }


def test_the_essay_memory_pane_does_not_contain_the_question():
    """The stored :Memory.text, the recall document, and the pane content."""
    from app.db.neo4j.memory import create_memory_node
    from app.routers.memories import _memory_row_to_memory

    claims = _streaming_heuristic_claims(ESSAY_RESPONSE, ESSAY_QUESTION)
    assert [claim.split(None, 1)[0] for claim in claims] == list(PRONOUNS)

    collection = _Collection()
    driver = _Driver()
    counts = asyncio.run(promote_verified_facts(
        {"conversation_id": "conv-essay", "claims": [_verified(claim) for claim in claims]},
        _Chroma(collection),
        driver,
        create_memory_fn=create_memory_node,
    ))

    assert counts["promoted"] == len(claims), counts
    stored = [
        params["text"]
        for cypher, params in driver.runs
        if "m.text = $text" in cypher
    ]
    recalled = [doc for batch in collection.added for doc in batch["documents"]]
    assert stored == recalled == claims

    for text in stored:
        pane = _memory_row_to_memory({
            "id": "mem-essay",
            "text": text,
            "memory_type": "empirical",
            "created_at": "2026-10-31T00:00:00+00:00",
            "conversation_id": "conv-essay",
        })
        assert pane["content"] == text
        assert ESSAY_QUESTION not in pane["content"]
        assert OBSERVED_MEMORY not in pane["content"]
        assert pane["content"].split(None, 1)[0] in PRONOUNS
