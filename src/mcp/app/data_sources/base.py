# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Base class for external data sources."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from abc import ABC, abstractmethod
from collections import deque
from datetime import datetime, timezone
from typing import Any

import config
from config.constants import EXTERNAL_SOURCE_QUERY_TIMEOUT

logger = logging.getLogger("ai-companion.data_sources")

__all__ = [
    "DataSource",
    "DataSourceResult",
    "DataSourceRegistry",
    "result_guid",
    "source_availability",
]


def result_guid(source_name: str, url: str, title: str, content: str) -> str:
    """A stable identity for an external row: the source and its URL, or the
    source, title and content when the row has no URL of its own."""
    basis = (source_name, url) if url else (source_name, title, content)
    return hashlib.sha256("\x1f".join(basis).encode()).hexdigest()


class DataSourceResult:
    """A single result from an external data source."""

    def __init__(
        self,
        title: str,
        content: str,
        source_url: str = "",
        source_name: str = "",
        confidence: float = 0.8,
        metadata: dict[str, Any] | None = None,
        guid: str = "",
    ):
        self.title = title
        self.content = content
        self.source_url = source_url
        self.source_name = source_name
        self.confidence = confidence
        # Provider ids for inbox triage. Absent from to_dict so existing
        # result payloads keep their shape; callers read the attribute.
        self.metadata = dict(metadata or {})
        self.guid = guid or result_guid(source_name, source_url, title, content)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "content": self.content,
            "source_url": self.source_url,
            "source_name": self.source_name,
            "confidence": self.confidence,
            "guid": self.guid,
        }


class DataSource(ABC):
    """Base class for external data sources."""

    name: str = ""
    description: str = ""
    enabled: bool = True
    requires_api_key: bool = False
    api_key_env_var: str = ""
    domains: list[str] = []  # empty = all domains
    # Name of the core.mcp_clients.client_pool connector this source proxies
    # (e.g. "google_workspace", "ms365"). Empty ("") — the default — means
    # this source has no MCP-connector backing, so query_all's breaker check
    # never applies to it.
    mcp_connector_name: str = ""
    # Category names a caller may pass as ``domain`` to select this source
    # even when ``is_relevant`` is false. The source's own ``name`` counts
    # too (see ``explicitly_scoped``). Empty means a KB domain does not
    # override relevance. Membership in ``domains`` is not this set:
    # ``domains`` only decides eligibility inside ``get_enabled_sources``.
    explicit_scopes: frozenset[str] = frozenset()

    @abstractmethod
    async def query(self, query: str, **kwargs) -> list[DataSourceResult]:
        """Query this source. Returns results or empty list on failure."""

    def adapt_query(self, raw_query: str, keywords: list[str]) -> str:
        """Transform a query for this source's API.

        Subclasses override to produce source-optimal query strings.
        Default: join keywords with spaces (current behavior).
        """
        return " ".join(keywords) if keywords else raw_query

    def is_relevant(self, raw_query: str, keywords: list[str]) -> bool:
        """Quick heuristic: is this source likely relevant to this query?

        Subclasses override for domain-specific pre-filtering.
        Default: True (all sources queried — preserves current behavior).
        """
        return True

    def explicitly_scoped(self, domain: str | None) -> bool:
        """True when ``domain`` names this source or one of its categories.

        ``query_all`` then queries the source even if ``is_relevant`` is
        false. A KB domain such as ``general`` or ``finance`` is not a
        selection: it only narrows ``get_enabled_sources``.
        """
        if not domain:
            return False
        return domain == self.name or domain in self.explicit_scopes

    def score_confidence(self, raw_query: str, result: "DataSourceResult") -> float:
        """Adjust result confidence based on query-source fit.

        Subclasses override for source-specific scoring (e.g., boost when
        Wikipedia title matches the query entity, reduce when Wolfram returns
        a non-answer). Default: return the result's original confidence.
        """
        return result.confidence

    def is_configured(self) -> bool:
        """Check if source is properly configured (API key set if required)."""
        if not self.requires_api_key:
            return True
        import os

        return bool(os.getenv(self.api_key_env_var))


_FAILED = -1  # outcome marker: the call raised


def source_availability(source: DataSource, *, configured: bool | None = None) -> dict[str, str | None]:
    """Whether a registered source can be queried right now.

    ``available`` only when it is enabled and configured. An enabled source
    that has no provider is ``unavailable`` with reason ``not configured``:
    the operator left it on, but it cannot run and must not be counted as
    active. A configured source the operator turned off is ``unavailable``
    with reason ``disabled``.
    """
    if configured is None:
        configured = source.is_configured()
    if source.enabled and configured:
        return {"status": "available", "reason": None}
    if not configured:
        return {"status": "unavailable", "reason": "not configured"}
    return {"status": "unavailable", "reason": "disabled"}


def _failure_label(exc: BaseException) -> str:
    """The exception type and HTTP status, never its message: an httpx message
    carries the request URL, and with it API keys sent as query parameters
    (Wolfram's appid) and the user's query text."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return f"{type(exc).__name__} {status}" if status else type(exc).__name__


class DataSourceRegistry:
    """Registry of all available data sources."""

    # Per-source (unix time, result count) of recent queries; bounded so a
    # busy source cannot grow it past what source_health() ever reads.
    _OUTCOME_HISTORY = 200

    def __init__(self) -> None:
        self._sources: dict[str, DataSource] = {}
        self._outcomes: dict[str, deque[tuple[float, int]]] = {}
        self._last_error: dict[str, str] = {}

    def register(self, source: DataSource) -> None:
        self._sources[source.name] = source

    def _record_outcome(self, name: str, result_count: int) -> None:
        history = self._outcomes.setdefault(name, deque(maxlen=self._OUTCOME_HISTORY))
        history.append((time.time(), result_count))

    def _record_failure(self, name: str, exc: BaseException) -> None:
        """A call that raised: kept apart from one that answered nothing."""
        self._record_outcome(name, _FAILED)
        self._last_error[name] = _failure_label(exc)

    def source_health(self, name: str) -> dict[str, Any]:
        """Did this source answer anything lately?

        ``degraded`` once the last ``DATA_SOURCE_DEAD_CALLS`` calls inside
        ``DATA_SOURCE_DEAD_WINDOW_S`` all answered nothing or failed;
        ``unknown`` until it has been asked at all. A source raises on a
        transport or parse failure, so ``failed_calls`` and ``last_error``
        separate a broken source from one that is merely quiet.
        """
        cutoff = time.time() - config.DATA_SOURCE_DEAD_WINDOW_S
        recent = [(ts, n) for ts, n in self._outcomes.get(name, ()) if ts >= cutoff]
        failed = sum(1 for _, n in recent if n == _FAILED)
        zero = sum(1 for _, n in recent if n <= 0)
        answered = [ts for ts, n in recent if n > 0]
        if not recent:
            status = "unknown"
        elif zero == len(recent) and zero >= config.DATA_SOURCE_DEAD_CALLS:
            status = "degraded"
        else:
            status = "healthy"
        return {
            "status": status,
            "calls_in_window": len(recent),
            "zero_result_calls": zero - failed,
            "failed_calls": failed,
            "last_error": self._last_error.get(name) if failed else None,
            "last_results_at": (
                datetime.fromtimestamp(max(answered), tz=timezone.utc).isoformat() if answered else None
            ),
        }

    def get(self, name: str) -> DataSource | None:
        """Look up a registered source by name. Returns None if absent.

        Used by plugins that need to consult a specific source (e.g., the
        meeting-capture calendar_stitch helper looking for a registered
        calendar connector).
        """
        return self._sources.get(name)

    def get_enabled_sources(self, domain: str | None = None) -> list[DataSource]:
        """Get all enabled and configured sources, optionally filtered by domain.

        None while the egress rule refuses: every source sends the query to a
        third party (Wikipedia, DuckDuckGo, a web search engine, an MCP connector
        to Google or Microsoft), so under local-only none of them is usable.
        """
        from core.routing.egress import cloud_egress_refused

        if cloud_egress_refused():
            return []
        # ``domain`` is None or "" when the caller did not scope the query.
        # A source's domains list must not exclude it in that case; query_all
        # then asks is_relevant. A set domain keeps this gate (an empty
        # domains list still means every domain).
        return [
            s
            for s in self._sources.values()
            if s.enabled and s.is_configured() and (not domain or not s.domains or domain in s.domains)
        ]

    def has_enabled_sources(self) -> bool:
        return bool(self.get_enabled_sources())

    async def query_all(
        self,
        query: str,
        domain: str | None = None,
        timeout: float = EXTERNAL_SOURCE_QUERY_TIMEOUT,
        *,
        raw_query: str | None = None,
        keywords: list[str] | None = None,
    ) -> list[dict]:
        """Query all enabled sources and return merged results.

        Each source query is wrapped in a circuit breaker (``datasource-{name}``)
        and an ``asyncio.wait_for`` timeout to prevent slow sources from blocking
        the entire pipeline.

        When ``raw_query`` and ``keywords`` are provided, each source's
        ``adapt_query()`` produces a source-optimised query string and
        ``is_relevant()`` can skip irrelevant sources entirely.  If omitted,
        ``query`` is passed through unchanged (backward-compatible).

        ``domain`` equal to a source name, or listed in that source's
        ``explicit_scopes``, selects the source even when the text is not
        relevant. Other domain values stay a KB-domain filter.
        """
        from core.mcp_clients.client_pool import get_pool
        from core.utils.circuit_breaker import CircuitOpenError, get_breaker

        # Enabled but missing a provider: one line per query, source names
        # only. The query text and any API key stay out of the log.
        unavailable = sorted(s.name for s in self._sources.values() if s.enabled and not s.is_configured())
        if unavailable:
            logger.info("query_all: unavailable sources: %s", unavailable)

        sources = self.get_enabled_sources(domain)
        if not sources:
            logger.info(
                "query_all: no enabled sources (domain=%s, registered=%d, enabled=%d, configured=%d)",
                domain,
                len(self._sources),
                sum(1 for s in self._sources.values() if s.enabled),
                sum(1 for s in self._sources.values() if s.enabled and s.is_configured()),
            )
            return []

        # Pre-filter: skip sources that declare themselves irrelevant.
        # Always call is_relevant — it receives both raw_query and keywords
        # so sources like Wolfram can check the raw query for math intent
        # even when keyword extraction produced an empty list.
        # An explicit scope (the source name, or a category it claims) wins
        # over that heuristic: the caller asked for the source.
        _rq = raw_query or query
        _kw = keywords or []
        relevant = [
            s for s in sources
            if s.explicitly_scoped(domain) or s.is_relevant(_rq, _kw)
        ]
        skipped = len(sources) - len(relevant)
        if skipped:
            logger.info(
                "query_all: %d/%d sources skipped by is_relevant (domain=%s)",
                skipped,
                len(sources),
                domain,
            )
        sources = relevant
        if not sources:
            return []

        # Skip sources whose MCP connector breaker is OPEN — no MCP call, no
        # per-query WARNING. The breaker itself already logged once when it
        # opened (core.mcp_clients.client_pool); repeating that on every
        # subsequent query is exactly the log storm this closes (gmail +
        # google_calendar sat OPEN for days, 160 failed calls/day x 3
        # warnings each). Counts as "returned 0 results", same as today.
        pool = get_pool()
        breaker_open = [s for s in sources if s.mcp_connector_name and pool.is_open(s.mcp_connector_name)]
        if breaker_open:
            sources = [s for s in sources if s not in breaker_open]
        if not sources:
            return []

        logger.info(
            "query_all: querying %d sources for domain=%s: %s",
            len(sources),
            domain,
            [s.name for s in sources],
        )

        async def _guarded_query(source: DataSource) -> list[DataSourceResult]:
            # Always call adapt_query — it decides whether to use raw or keywords
            adapted = source.adapt_query(_rq, _kw)
            breaker = get_breaker(f"datasource-{source.name}")
            try:
                results = await breaker.call(
                    lambda _q=adapted: asyncio.wait_for(source.query(_q), timeout=timeout),
                )
                logger.info("Data source %s returned %d results", source.name, len(results))
                self._record_outcome(source.name, len(results))
                return results
            except CircuitOpenError:
                logger.warning("Data source %s circuit OPEN — skipping (breaker tripped)", source.name)
                self._record_outcome(source.name, 0)
                return []
            except asyncio.TimeoutError as exc:
                logger.warning("Data source %s timed out after %.1fs", source.name, timeout)
                self._record_failure(source.name, exc)
                return []

        tasks = [_guarded_query(s) for s in sources]
        results_lists = await asyncio.gather(*tasks, return_exceptions=True)

        # Phase I — Custom Smart RAG. Fetch the active weight map ONCE
        # (saves one Redis hgetall per result). is_active() short-circuits
        # when the Pro flag is off or no weights configured — common path
        # for free-tier users stays zero-cost.
        weights: dict[str, float] = {}
        try:
            from utils.rag_weights import is_active as _smart_rag_active

            if _smart_rag_active():
                from utils.rag_weights import get_weights as _get_weights

                weights = _get_weights()
        except ImportError:
            pass

        merged = []
        for i, result_or_exc in enumerate(results_lists):
            if isinstance(result_or_exc, list):
                source = sources[i]
                # Pre-compute the per-source multiplier so we apply it
                # once per result rather than re-resolving the map per row.
                source_weight = weights.get(source.name, 1.0) if weights else 1.0
                for r in result_or_exc:
                    r.confidence = source.score_confidence(_rq, r)
                    if abs(source_weight - 1.0) > 1e-9:
                        r.confidence = max(0.0, min(1.0, r.confidence * source_weight))
                    merged.append(r.to_dict())
            else:
                logger.warning("Data source %s query failed: %s", sources[i].name, _failure_label(result_or_exc))
                self._record_failure(sources[i].name, result_or_exc)
        if weights:
            logger.debug("query_all: applied Custom Smart RAG weights to %d sources", len(weights))
        logger.info("query_all: merged %d results from %d sources", len(merged), len(sources))
        return merged

    def list_sources(self) -> list[dict]:
        """List all registered sources with their status.

        ``enabled`` and ``configured`` stay as separate booleans.
        ``availability`` is the value a client should count: ``available``
        only when the source can run, ``unavailable`` with reason
        ``not configured`` when it is on but has no provider.
        """
        listed = []
        for source in self._sources.values():
            configured = source.is_configured()
            listed.append(
                {
                    "name": source.name,
                    "description": source.description,
                    "enabled": source.enabled,
                    "configured": configured,
                    "requires_api_key": source.requires_api_key,
                    "api_key_env_var": source.api_key_env_var,
                    "domains": source.domains,
                    "availability": source_availability(source, configured=configured),
                    "health": self.source_health(source.name),
                }
            )
        return listed


# Module-level singleton
registry = DataSourceRegistry()
