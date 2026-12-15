# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Limits on the masking service, which would otherwise answer "is this value
registered?" for any guess (a registry membership oracle).

Each caller may have at most ``REQUEST_CANDIDATES`` distinct normalized
registry candidates per request and ``MINUTE_CANDIDATES`` per minute; past
either, the request is refused (HTTP 429) and the candidates still count. Text made mostly of
candidates, and many of them, is enumeration-shaped and refused (HTTP 422). A
caller whose registered hits pass ``HIT_ALERT`` in a minute is flagged on
``/health`` and in the log.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque

from core.privacy.spans import candidate_profile

logger = logging.getLogger("ai-companion.span_mask_guard")

REQUEST_CANDIDATES = 2_000
MINUTE_CANDIDATES = 20_000
DAY_CANDIDATES = 200_000
HIT_ALERT = 20
ENUMERATION_SHARE = 0.6
ENUMERATION_COUNT = 50
_WINDOW_S = 60.0
_DAY_S = 86_400.0

_lock = threading.Lock()
_seen: dict[str, deque[tuple[float, int, int]]] = {}
_alerted: dict[str, float] = {}
_day: dict[str, deque[tuple[float, int]]] = {}


class MaskQuotaExceeded(Exception):
    pass


def enumeration_shaped(text: str) -> bool:
    """More than 60% of the text is candidates, and there are more than 50 of them."""
    count, chars = candidate_profile(text)
    return count > ENUMERATION_COUNT and bool(text) and chars / len(text) > ENUMERATION_SHARE


def _recent(client: str, now: float) -> deque[tuple[float, int, int]]:
    rows = _seen.setdefault(client, deque())
    while rows and now - rows[0][0] > _WINDOW_S:
        rows.popleft()
    return rows


def admit(client: str, candidates: int, hits: int) -> None:
    """Record one request's candidates and hits, then refuse it when over a cap."""
    now = time.monotonic()
    with _lock:
        rows = _recent(client, now)
        rows.append((now, candidates, hits))
        minute_candidates = sum(c for _, c, _ in rows)
        minute_hits = sum(h for _, _, h in rows)
        day = _day.setdefault(client, deque())
        while day and now - day[0][0] > _DAY_S:
            day.popleft()
        day.append((now, candidates))
        day_candidates = sum(c for _, c in day)
        if minute_hits > HIT_ALERT and now - _alerted.get(client, -_WINDOW_S) >= _WINDOW_S:
            _alerted[client] = now
            logger.warning("span mask: %s matched %d registered values in a minute", client, minute_hits)
    if candidates > REQUEST_CANDIDATES:
        raise MaskQuotaExceeded(f"{candidates} distinct registry candidates in one request (limit {REQUEST_CANDIDATES})")
    if minute_candidates > MINUTE_CANDIDATES:
        raise MaskQuotaExceeded(f"{minute_candidates} distinct registry candidates in a minute (limit {MINUTE_CANDIDATES})")
    if day_candidates > DAY_CANDIDATES:
        raise MaskQuotaExceeded(f"{day_candidates} distinct registry candidates in a day (limit {DAY_CANDIDATES})")


def alerts() -> dict[str, int]:
    """Callers whose registered hits passed the alert level in the last minute."""
    now = time.monotonic()
    with _lock:
        out = {}
        for client in list(_seen):
            hits = sum(h for _, _, h in _recent(client, now))
            if hits > HIT_ALERT:
                out[client] = hits
        return out


def reset() -> None:
    with _lock:
        _seen.clear()
        _alerted.clear()
        _day.clear()
