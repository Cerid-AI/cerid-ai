# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""What a query may send to external sources (ruled 2026-10-10, narrowed 2026-12-07).

A question goes out as asked, and "latest" or "current" in it means a stale
KB answer should be checked on the web. A question holding a definite key-PII
or secret span (``core.privacy.spans``: a registered SSN, ID number or PIN, a card number,
a tax ID, a date of birth, a password) stays local: when the knowledge base
is too weak to answer it, it goes out only as a query for a related public
fact, rewritten by a local model, with every such span removed. If no public
fact would help, nothing goes out.

First-person words, amounts, dates, names, phone numbers, email addresses and
bare digit runs are ordinary (``~/dotfiles/docs/estate-classification.md``):
they do not make a question personal.
"""
from __future__ import annotations

import re
from typing import Any

import config
from core.privacy.spans import TOKEN_RE, find_spans, mask_text
from core.utils.swallowed import log_swallowed_error
from core.utils.temporal import parse_temporal_intent

GENERALIZE_STAGE = "external_query_generalize"

_FRESHNESS = re.compile(
    r"\b(?:latest|current(?:ly)?|newest|most\s+recent|up[- ]to[- ]date|right\s+now|these\s+days)\b",
    re.IGNORECASE,
)
_MAX_WORDS = 12

_GENERALIZE_PROMPT = (
    "The user asked a question about their own data. Write a short web search query "
    "for a PUBLIC fact that would help answer it accurately, such as a current price, "
    "rate, rule, release or definition. The query must contain no personal identifiers: "
    "no contact details (email, phone, address), amounts or balances, account, card, "
    "reference or ID numbers, or dates of their own events. Names may stay when they help. "
    "If no public fact would help, reply NONE. "
    "Reply with the query alone.\n"
    "Examples:\n"
    "what is my VTSAX balance worth today -> VTSAX share price\n"
    "how much tax do I owe on my salary this year -> federal income tax brackets\n"
    "what did we decide about the garden project -> NONE"
)


_GENERALIZE_CLAIM_PROMPT = (
    "The statement is about the user's own data. Write a short web search query for a "
    "PUBLIC fact that would help check it, such as a current price, rate, rule, release or "
    "definition. The query must contain no personal identifiers: no contact details "
    "(email, phone, address), amounts or balances, account, card, reference or ID numbers, "
    "or dates of their own events. Names may stay when they help. If no public fact would "
    "help, reply NONE. Reply with the query alone."
)


def is_personal_query(query: str, known: Any = None) -> bool:
    """Whether *query* holds a definite key-PII or secret span; nothing else counts.
    An unusable span registry cannot say, so every query counts as personal: it
    leaves only as a local rewrite that passes the same test, which then fails,
    so nothing leaves until the registry is fixed (as chat and cloud egress)."""
    from core.privacy.registry import known_values

    known = known if known is not None else known_values()
    if not known.ready:
        return True
    return any(span.certainty == "definite" for span in find_spans(query or "", known))


def freshness_intent(query: str) -> int | None:
    """Days a KB answer stays fresh enough for *query*, or None when freshness is not asked about.

    A time phrase ("this week", "recently") holds any general question to its
    window, hard or soft alike: freshness here judges the KB answer and drops no
    rows. "latest" or "current" hold it to the staleness floor. A question
    holding a key-PII span has none: it does not go to the web as asked.
    """
    if is_personal_query(query):
        return None
    intent = parse_temporal_intent(query)
    if intent is not None:
        return intent.days
    if _FRESHNESS.search(query or ""):
        return int(getattr(config, "CRAG_STALENESS_WINDOW_DAYS", 7))
    return None


def _clean(text: str) -> str:
    lines = (text or "").strip().splitlines()
    line = lines[0].strip().strip("\"'`") if lines else ""
    if not line or line.upper().rstrip(".").startswith("NONE"):
        return ""
    from core.privacy.registry import known_values

    known = known_values()
    if not known.ready:
        return ""
    line = " ".join(TOKEN_RE.sub(" ", mask_text(line, known=known)[0]).split()[:_MAX_WORDS])
    # The same test that sends a general question out as asked: a rewrite that
    # still reads as personal does not leave.
    return "" if is_personal_query(line, known) else line


async def _public_fact_query(text: str, prompt: str) -> str | None:
    try:
        from core.utils.internal_llm import call_internal_llm

        rewrite = await call_internal_llm(
            [{"role": "system", "content": prompt}, {"role": "user", "content": text}],
            stage=GENERALIZE_STAGE,
            temperature=0.0,
            max_tokens=40,
            interactive=True,
        )
    except Exception as exc:  # noqa: BLE001 — no local rewrite means nothing goes out
        log_swallowed_error(f"{__name__}.generalize", exc)
        return None
    return _clean(rewrite) or None


async def external_query_for(query: str) -> str | None:
    """The text that may leave the host for *query*: itself, a public-fact rewrite, or None."""
    if not is_personal_query(query):
        return query
    return await _public_fact_query(query, _GENERALIZE_PROMPT)


def is_personal_claim(claim: str) -> bool:
    return is_personal_query(claim)


async def external_query_for_claim(claim: str) -> str | None:
    """What a web or data-source check of *claim* may send: the claim, a public-fact query, or None.

    Verification checks an answer's claims against the web. A claim holding a
    key-PII span follows the same rule as such a question.
    """
    if not is_personal_claim(claim):
        return claim
    return await _public_fact_query(claim, _GENERALIZE_CLAIM_PROMPT)
