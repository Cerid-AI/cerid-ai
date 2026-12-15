# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Permanode decision-gate skips, counted by reason and shown on ``/health``.

Every refusal the ingest gate makes (``app.services.ingestion._permanode_refusal``)
adds one to a Redis hash, so a run of refusals for one reason is visible
without reading logs. Best-effort: a Redis outage never fails an ingest, and
a counter that cannot be read is reported as unavailable, never as zero.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from core.utils.swallowed import log_swallowed_error

_KEY = "cerid:metrics:permanode_gate:skips"

REASONS = ("refused_decision", "missing_reason", "empty_body", "class_domain_mismatch", "credential")

# The gate's own refusal codes, which the ingest response keeps.
_BY_REFUSAL = {
    "decision": "refused_decision",
    "reason": "missing_reason",
    "body": "empty_body",
    "class": "class_domain_mismatch",
}


def skip_reason(refusal: str, sensitivity: str | None) -> str:
    """The counter for a gate refusal. A credential is never admitted, so it
    is counted apart from an ordinary class and domain mismatch."""
    if refusal == "class" and sensitivity == "credential":
        return "credential"
    return _BY_REFUSAL.get(refusal, refusal)


def record_skip(get_redis: Callable[[], Any], refusal: str, sensitivity: str | None) -> None:
    """``get_redis`` is called inside the guard: an unreachable Redis is a
    missed count, not a failed ingest."""
    try:
        get_redis().hincrby(_KEY, skip_reason(refusal, sensitivity), 1)
    except Exception as exc:  # noqa: BLE001 — counting must never fail an ingest
        log_swallowed_error("app.observability.permanode_gate.record", exc)


def skip_counts(redis: Any) -> dict[str, Any]:
    """Every reason with its count since the counter began."""
    try:
        raw = redis.hgetall(_KEY) or {}
    except Exception as exc:  # noqa: BLE001 — unreadable is reported, not zeroed
        log_swallowed_error("app.observability.permanode_gate.read", exc)
        return {"error": "unavailable"}
    counts = {str(k.decode() if isinstance(k, bytes) else k): int(v) for k, v in raw.items()}
    return {reason: counts.get(reason, 0) for reason in REASONS}
