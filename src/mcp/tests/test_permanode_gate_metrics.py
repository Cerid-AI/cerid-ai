# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Decision-gate skips are counted by reason and shown on /health."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.observability.permanode_gate import REASONS, record_skip, skip_counts, skip_reason
from app.services.ingestion import ingest_content

PID = "a" * 32


class _Redis:
    def __init__(self) -> None:
        self.hash: dict[str, int] = {}

    def hincrby(self, key: str, field: str, amount: int) -> int:
        self.hash[field] = self.hash.get(field, 0) + amount
        return self.hash[field]

    def hgetall(self, key: str) -> dict[bytes, bytes]:
        return {k.encode(): str(v).encode() for k, v in self.hash.items()}


@pytest.mark.parametrize(
    "kwargs,reason",
    [
        ({"content": "text", "domain": "general", "sensitivity": "ordinary", "decision": "skip", "reason": "r"},
         "refused_decision"),
        ({"content": "text", "domain": "general", "sensitivity": "ordinary", "decision": "admit", "reason": ""},
         "missing_reason"),
        ({"content": "", "domain": "general", "sensitivity": "ordinary", "decision": "admit", "reason": "r"},
         "empty_body"),
        ({"content": "text", "domain": "personal", "sensitivity": "ordinary", "decision": "admit", "reason": "r"},
         "class_domain_mismatch"),
        ({"content": "text", "domain": "general", "sensitivity": "credential", "decision": "admit", "reason": "r"},
         "credential"),
    ],
)
def test_each_refusal_is_counted_under_its_reason(kwargs, reason):
    redis = _Redis()
    content = kwargs.pop("content")
    with patch("app.services.ingestion.get_redis", return_value=redis), \
         patch("app.services.ingestion.get_neo4j", return_value=MagicMock()), \
         patch("app.services.ingestion.graph") as graph:
        graph.find_artifact_by_permanode_id.return_value = None
        result = ingest_content(content, permanode_id=PID, enrich=False, skip_quality=True, **kwargs)
    assert result["status"] == "skipped"
    assert redis.hash == {reason: 1}
    counts = skip_counts(redis)
    assert set(counts) == set(REASONS)
    assert counts[reason] == 1
    assert sum(counts.values()) == 1


def test_refusal_codes_map_to_counter_reasons():
    assert skip_reason("decision", None) == "refused_decision"
    assert skip_reason("class", "personal") == "class_domain_mismatch"


def test_an_unreachable_redis_neither_fails_the_ingest_nor_reads_as_zero():
    def down():
        raise ConnectionError("redis down")

    record_skip(down, "decision", None)
    broken = MagicMock()
    broken.hgetall.side_effect = ConnectionError("redis down")
    assert skip_counts(broken) == {"error": "unavailable"}


def test_health_reports_the_counts(monkeypatch):
    from app.routers import health

    redis = _Redis()
    redis.hincrby("k", "credential", 2)
    monkeypatch.setattr(health, "get_redis", lambda: redis)
    body = health.health_check()
    assert body["permanode_gate_skips"]["credential"] == 2
    assert body["permanode_gate_skips"]["refused_decision"] == 0
