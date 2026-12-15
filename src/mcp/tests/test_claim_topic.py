# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""A claim topic is a named subject, not the user's question.

fnd-423c05eafad821971e1c0270: the two questions below were substituted for a
leading It/They/This, so the claim began with the question.
"""

from unittest.mock import AsyncMock, patch

import pytest

from core.agents.hallucination.extraction import (
    _extract_claims_heuristic,
    _extract_topic_from_heading,
    _resolve_pronouns_heuristic,
    _strip_meta_sentences,
    extract_claims,
)

# The finding's two inputs. Each response sentence starts with It, They, or This
# and is one the heuristic extractor keeps. The first ChromaDB sentence is the
# one that became "…Answer in two senten provides capabilities…". The essay's
# first sentence is the one that became "…vector databases vectors often arise…".
CHROMA_QUESTION = (
    "What does the sample knowledge document say about ChromaDB? Answer in two sentences."
)
ESSAY_QUESTION = "Write a 400 word essay about vector databases"
CHROMA_RESPONSE = (
    "It provides capabilities for high-performance similarity search over stored embeddings. "
    "They include an index that supports approximate nearest neighbor lookup at scale. "
    "This stores vectors in collections that contain documents and metadata fields."
)
ESSAY_RESPONSE = (
    "It vectors often arise from processes such as embedding text and include an index. "
    "They include vectors that often arise from processes such as embedding text into numbers. "
    "This stores each vector in a collection that contains documents and metadata."
)
OBSERVED = (
    (CHROMA_QUESTION, CHROMA_RESPONSE),
    (ESSAY_QUESTION, ESSAY_RESPONSE),
)
PRONOUNS = ("It", "They", "This")
# What the pre-fix fallback stored: the question, cut at 80 characters.
_OLD_TOPIC_CAP = 80
EIFFEL_QUESTION = "Tell me about the Eiffel Tower"
EIFFEL_RESPONSE = "It was completed in 1889 and stands 330 meters tall in Paris."


def _heuristic_claim_path(response: str, question: str) -> list[str]:
    """The claim list both callers resolve, before later filters.

    extraction.py (~938) and streaming.py (~707) strip meta sentences, take
    ``_extract_claims_heuristic``, then call ``_resolve_pronouns_heuristic``.
    """
    extractable = _strip_meta_sentences(response)
    return _resolve_pronouns_heuristic(
        _extract_claims_heuristic(extractable), extractable, question,
    )


def _old_topic(question: str) -> str:
    return question.strip().rstrip("?!.")[:_OLD_TOPIC_CAP]


def _keeps_the_pronoun(question: str, claims: list[str]) -> None:
    assert [claim.split(None, 1)[0] for claim in claims] == list(PRONOUNS)
    topic = _old_topic(question)
    for claim in claims:
        assert question not in claim
        assert topic not in claim


def test_a_known_prefix_returns_the_remainder():
    assert _extract_topic_from_heading("", "Tell me about the Eiffel Tower") == "the Eiffel Tower"
    assert _extract_topic_from_heading("", "What is Python?") == "Python"
    assert _extract_topic_from_heading("", "What are tensors?") == "tensors"


def test_an_empty_remainder_is_not_a_topic():
    assert _extract_topic_from_heading("# Heading", "What is ?") is None


def test_an_unprefixed_question_uses_a_heading_and_not_the_question():
    text = "intro\n## Billing rules\nThe invoice is due Friday this week."
    assert _extract_topic_from_heading(text, "how much does it cost") == "Billing rules"


def test_an_unprefixed_question_without_a_heading_is_not_a_topic():
    text = "The invoice is due on Friday this week."
    assert _extract_topic_from_heading(text, "how much does it cost") is None


def test_without_a_query_the_heading_wins_over_a_body_line():
    text = "short\n# A long heading about bridges\nThis sentence is definitely long enough."
    assert _extract_topic_from_heading(text, None) == "A long heading about bridges"


def test_without_a_query_or_heading_the_first_significant_line_is_kept():
    text = "short\nThis sentence is definitely long enough to name a topic."
    assert (
        _extract_topic_from_heading(text, None)
        == "This sentence is definitely long enough to name a topic."
    )


@pytest.mark.parametrize(
    ("question", "response"),
    OBSERVED,
    ids=("chromadb-document", "vector-essay"),
)
def test_an_observed_question_does_not_replace_a_leading_pronoun(question, response):
    """fnd-423c05eafad821971e1c0270. The resolver and the heuristic claim path
    both return the three sentences with It, They, and This still in front."""
    extractable = _strip_meta_sentences(response)
    raw = _extract_claims_heuristic(extractable)
    resolved = _resolve_pronouns_heuristic(raw, extractable, question)
    path = _heuristic_claim_path(response, question)

    _keeps_the_pronoun(question, resolved)
    _keeps_the_pronoun(question, path)
    assert resolved == raw == path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "response"),
    OBSERVED,
    ids=("chromadb-document", "vector-essay"),
)
async def test_extract_claims_does_not_return_the_question(question, response):
    """The public heuristic fallback must not hand the question back as a claim.

    The LLM extractor is mocked empty so the heuristic path runs. A claim that
    still starts with a pronoun is dropped by the subject filter; substituting
    the question is what used to make that claim look like it had a subject.
    """
    with patch(
        "core.agents.hallucination.extraction._extract_claims_llm",
        new_callable=AsyncMock,
        return_value=[],
    ) as llm:
        claims, method = await extract_claims(response, user_query=question)

    assert llm.await_count == 1
    # Nothing comes back carrying the question. The subject filter drops a
    # claim that is still only a pronoun; the sibling test checks that the
    # resolver kept that pronoun instead of writing the question in.
    assert method == "none"
    assert claims == []


def test_a_prefixed_question_still_replaces_a_leading_it():
    """'Tell me about the Eiffel Tower' is a known prefix, so It is still replaced."""
    extractable = _strip_meta_sentences(EIFFEL_RESPONSE)
    raw = _extract_claims_heuristic(extractable)
    resolved = _resolve_pronouns_heuristic(raw, extractable, EIFFEL_QUESTION)
    path = _heuristic_claim_path(EIFFEL_RESPONSE, EIFFEL_QUESTION)

    assert raw and raw[0].startswith("It ")
    assert resolved == path
    assert len(resolved) == 1
    assert resolved[0].startswith("the Eiffel Tower")
    assert not resolved[0].startswith("It")
    assert EIFFEL_QUESTION not in resolved[0]


@pytest.mark.asyncio
async def test_extract_claims_still_substitutes_a_prefixed_topic():
    with patch(
        "core.agents.hallucination.extraction._extract_claims_llm",
        new_callable=AsyncMock,
        return_value=[],
    ):
        claims, method = await extract_claims(EIFFEL_RESPONSE, user_query=EIFFEL_QUESTION)

    assert method == "heuristic"
    assert len(claims) == 1
    assert claims[0].startswith("the Eiffel Tower")
    assert not claims[0].startswith("It")
