"""Single source of truth for /agent/query and /query response shapes.

Invariants:
    * ``results`` is always ``flatten(source_breakdown.{kb,memory,external})``.
    * ``sources`` mirrors ``results`` (legacy alias for GUI compatibility).
    * Calling ``mark_degraded`` never drops already-collected results.
    * ``confidence`` is recomputed from the current result pool.
    * E1 CR-032: write-only ``source_status`` / ``low_confidence`` /
      ``reranker_status`` / ``domains_no_results`` / ``kb_bypassed`` are not
      part of the public envelope (``degraded_reason`` remains UI-facing).

Lives in ``core/`` (not ``app/``) so that ``core.agents.query_agent`` can
emit the degraded-path envelope without violating the
``core must not import app`` import-linter contract.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

SourceStatus = Literal["ok", "timeout", "disabled", "error"]


@dataclass
class SourceItem:
    content: str
    relevance: float
    artifact_id: str
    filename: str
    source_type: Literal["kb", "memory", "external"]
    domain: str = ""
    chunk_id: str = ""
    collection: str = ""
    source_url: str = ""
    source_name: str = ""
    # An external row's stable identity (ExternalEvidence.guid). KB rows are
    # identified by artifact_id and chunk_id and carry none.
    guid: str = ""
    # An external row's provenance dates: when Cerid fetched it, and when the
    # source says it was published (empty when the source gives none).
    fetched_at: str = ""
    published_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "content": self.content,
            "relevance": self.relevance,
            "artifact_id": self.artifact_id,
            "filename": self.filename,
            "source_type": self.source_type,
            "domain": self.domain,
            "chunk_id": self.chunk_id,
            "collection": self.collection,
            "source_url": self.source_url,
            "source_name": self.source_name,
        }
        if self.guid:
            out["guid"] = self.guid
        if self.fetched_at:
            out["fetched_at"] = self.fetched_at
        if self.published_at:
            out["published_at"] = self.published_at
        return out


@dataclass
class QueryEnvelope:
    kb: list[SourceItem] = field(default_factory=list)
    memory: list[SourceItem] = field(default_factory=list)
    external: list[SourceItem] = field(default_factory=list)
    kb_status: SourceStatus = "ok"
    memory_status: SourceStatus = "ok"
    external_status: SourceStatus = "ok"
    context: str = ""
    answer: str = ""
    strategy: str = "default"
    budget_exceeded: bool = False
    budget_seconds: float = 0.0
    degraded_reason: str = ""
    token_budget_used: int = 0  # characters; renamed "context_char_count" in Wave 2
    graph_results: int = 0
    # Informational keys the envelope does not model (domains_searched,
    # surface_route, _timings, execution_time_ms, rag_mode, …) — carried
    # through a from_legacy_result → to_dict round trip verbatim. Before
    # this field existed, the CRAG external merge rebuilt the envelope and
    # silently DROPPED them, so every low-confidence /agent/query response
    # reported domains_searched=[] even after searching every domain
    # (kb-idle-zero / UX-07 diagnosis).
    extras: dict[str, Any] = field(default_factory=dict)

    def mark_degraded(self, *, budget_seconds: float, reason: str) -> None:
        self.budget_exceeded = True
        self.budget_seconds = budget_seconds
        self.degraded_reason = reason
        self.strategy = "degraded_budget_exhausted"
        # Any bucket that produced zero results AND wasn't explicitly marked
        # disabled/error is treated as timeout for the status field.
        for bucket, status_attr in (("kb", "kb_status"), ("memory", "memory_status"), ("external", "external_status")):
            if not getattr(self, bucket) and getattr(self, status_attr) == "ok":
                setattr(self, status_attr, "timeout")

    def merge_external(self, items: list[SourceItem]) -> None:
        """Append late-arriving external results and upgrade status to 'ok'."""
        if not items:
            return
        self.external.extend(items)
        self.external_status = "ok"

    def _confidence(self) -> float:
        all_items = self.kb + self.memory + self.external
        if not all_items:
            return 0.0
        return round(sum(i.relevance for i in all_items) / len(all_items), 4)

    def to_dict(self) -> dict[str, Any]:
        flat = [i.to_dict() for i in (self.kb + self.memory + self.external)]
        # Internal kb/memory/external status fields still drive mark_degraded;
        # they are not serialized (E1 CR-032).
        # Extras first so a stray extra can never shadow an envelope-owned key.
        return {
            **self.extras,
            "results": flat,
            "sources": flat,
            "source_breakdown": {
                "kb": [i.to_dict() for i in self.kb],
                "memory": [i.to_dict() for i in self.memory],
                "external": [i.to_dict() for i in self.external],
            },
            "context": self.context,
            "answer": self.answer,
            "strategy": self.strategy,
            "total_results": len(flat),
            "confidence": self._confidence(),
            "budget_exceeded": self.budget_exceeded,
            "budget_seconds": self.budget_seconds,
            "degraded_reason": self.degraded_reason,
            "timestamp": datetime.now(UTC).isoformat(),
            "token_budget_used": self.token_budget_used,
            "graph_results": self.graph_results,
        }

    @classmethod
    def from_legacy_result(cls, result: dict[str, Any]) -> "QueryEnvelope":
        """Reconstruct envelope from an already-assembled result dict.

        Idempotent for a dict that ``to_dict`` produced. It rebuilds the
        kb/memory/external lists ONLY from ``source_breakdown``, so a dict that
        carries rows without one — the shape ``agent_query`` returns — would
        come back empty. That silent total loss was F104; refuse instead.
        """
        if not result.get("source_breakdown") and (result.get("results") or result.get("sources")):
            raise ValueError(
                "from_legacy_result needs source_breakdown to rebuild kb/memory/"
                "external; this dict has rows but no breakdown, so rebuilding it "
                "would drop every one of them (F104). Append to the dict instead."
            )
        sb = result.get("source_breakdown") or {}
        ss = result.get("source_status") or {}

        def _items(key: str) -> list[SourceItem]:
            return [
                SourceItem(**{k: v for k, v in s.items() if k in SourceItem.__dataclass_fields__})
                for s in sb.get(key, [])
            ]

        # Every key the envelope does not own is an informational passthrough
        # (domains_searched, surface_route, _timings, …) — keep it so the
        # round trip is lossless. "timestamp" regenerates on to_dict;
        # "source_status"/"results"/"sources" are re-derived.
        _owned = {
            "results", "sources", "source_breakdown", "context", "answer",
            "strategy", "total_results", "confidence", "budget_exceeded",
            "budget_seconds", "degraded_reason", "timestamp",
            "token_budget_used", "graph_results", "source_status",
        }
        extras = {k: v for k, v in result.items() if k not in _owned}

        env = cls(
            kb=_items("kb"),
            memory=_items("memory"),
            external=_items("external"),
            kb_status=ss.get("kb", "ok"),
            memory_status=ss.get("memory", "ok"),
            external_status=ss.get("external", "ok"),
            context=result.get("context", ""),
            answer=result.get("answer", ""),
            strategy=result.get("strategy", "default"),
            budget_exceeded=bool(result.get("budget_exceeded", False)),
            budget_seconds=float(result.get("budget_seconds", 0.0)),
            degraded_reason=result.get("degraded_reason", ""),
            token_budget_used=int(result.get("token_budget_used", 0)),
            graph_results=int(result.get("graph_results", 0)),
            extras=extras,
        )
        return env
