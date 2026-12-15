# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Pin the wiki_freshness drift fix.

Observed live: ``unresolved_contradictions`` stayed up and summary coverage
fell, because (a) the resolver and /health used different "unresolved"
predicates, (b) the lint ran weekly, (c) its backfill used a stricter
mention threshold than /health's "active", and (d) a contradiction whose
refresh could not run (junk, human-edit protected, skipped, failing) stayed
"unresolved" forever with no recorded reason.
"""
from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest

sys.modules.setdefault("deps", MagicMock())

import config  # noqa: E402
from app import scheduler as sched  # noqa: E402
from app.routers import health  # noqa: E402


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def __iter__(self):
        return iter(self._rows)

    def single(self):
        return self._rows[0] if self._rows else None


class _FakeSession:
    """Routes each Cypher query to a handler and records (query, params)."""

    def __init__(self, handler, calls):
        self._handler = handler
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, query, **params):
        self._calls.append((query, params))
        return _Result(self._handler(query, params))


def _driver(handler):
    calls: list[tuple[str, dict]] = []
    driver = MagicMock()
    driver.session.side_effect = lambda: _FakeSession(handler, calls)
    return driver, calls


def _log(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr(sched, "_log_execution", lambda *a, **k: calls.append(a))
    return calls


async def _run_lint(driver, enqueue, mark):
    with patch("app.deps.get_neo4j", return_value=driver), \
         patch("app.processor.subscribers.wiki_refresh.enqueue_refresh", enqueue), \
         patch("app.db.neo4j.wiki.mark_needs_human", mark):
        await sched._run_wiki_drift_lint()


def _contradiction_query(calls):
    return next(q for q, _ in calls if "HAS_CONTRADICTION" in q)


def _gap(calls):
    return next((q, p) for q, p in calls if "e.summary IS NULL" in q and "HAS_CONTRADICTION" not in q)


# ---------------------------------------------------------------------------
# 1. One shared "unresolved" predicate
# ---------------------------------------------------------------------------

class TestSharedUnresolvedPredicate:
    def test_predicate_is_finding_newer_than_summary(self):
        from app.db.neo4j.wiki import UNRESOLVED_CONTRADICTION_PREDICATE as pred

        assert "e.summary_updated_at < f.detected_at" in pred
        assert "e.summary IS NULL" in pred

    @pytest.mark.asyncio
    async def test_resolver_uses_the_shared_predicate_and_picks_the_entity(self, monkeypatch):
        from app.db.neo4j.wiki import UNRESOLVED_CONTRADICTION_PREDICATE as pred

        _log(monkeypatch)

        def handler(query, params):
            if "HAS_CONTRADICTION" in query:
                return [{"slug": "person:ada", "name": "Ada", "latest_finding_at": "2026-11-01T00:00:00+00:00"}]
            return []

        driver, calls = _driver(handler)
        enqueue = MagicMock(return_value=True)
        await _run_lint(driver, enqueue, MagicMock())

        query = _contradiction_query(calls)
        assert pred in query
        assert "$cutoff" not in query  # the old fixed-24h-cutoff predicate is gone
        enqueue.assert_any_call("person:ada", force=True, origin="sweep")

    def test_health_uses_the_same_predicate(self):
        from app.db.neo4j.wiki import UNRESOLVED_CONTRADICTION_PREDICATE as pred

        driver, calls = _driver(lambda q, p: _health_rows(q, []))
        health._wiki_freshness_snapshot(driver)
        assert pred in _contradiction_query(calls)

    def test_default_cadence_is_at_least_daily(self):
        assert config.SCHEDULE_WIKI_DRIFT_LINT.split()[-1] in ("*", "?")  # not weekly


# ---------------------------------------------------------------------------
# 2. Terminal outcome with a stored reason
# ---------------------------------------------------------------------------

class TestNeedsHumanTerminalOutcome:
    @pytest.mark.asyncio
    async def test_unrefreshable_entities_are_parked_with_reasons_not_enqueued(self, monkeypatch):
        log_calls = _log(monkeypatch)
        far_future = "2999-01-01T00:00:00+00:00"

        def handler(query, params):
            if "HAS_CONTRADICTION" not in query:
                return []
            return [
                {"slug": "x:junk", "name": "euc-jp", "latest_finding_at": "2026-10-01"},
                {"slug": "x:edited", "name": "Grace Hopper", "edited_by": "user",
                 "summary_updated_at": far_future, "latest_finding_at": "2026-10-01"},
                {"slug": "x:failing", "name": "Alan Turing", "failures": config.WIKI_REFRESH_MAX_FAILURES,
                 "latest_finding_at": "2026-10-01"},
                {"slug": "x:skipped", "name": "Edsger Dijkstra", "attempted_at": "2026-10-02",
                 "attempt_reason": "insufficient_excerpts", "latest_finding_at": "2026-10-01"},
                {"slug": "x:ok", "name": "Barbara Liskov", "latest_finding_at": "2026-10-01"},
            ]

        driver, _ = _driver(handler)
        enqueue = MagicMock(return_value=True)
        mark = MagicMock()
        with patch(
            "app.processor.subscribers.wiki_refresh.is_junk_name_for_enqueue",
            side_effect=lambda n: n == "euc-jp",
        ):
            await _run_lint(driver, enqueue, mark)

        parked = {c.args[1]: c.args[2] for c in mark.call_args_list}
        assert parked == {
            "x:junk": "junk_entity_name",
            "x:edited": "human_edit_protected",
            "x:failing": "refresh_failed",
            "x:skipped": "refresh_skipped:insufficient_excerpts",
        }
        enqueue.assert_called_once_with("x:ok", force=True, origin="sweep")
        assert "needs_human=4" in log_calls[-1][3]

    def test_a_summary_write_clears_the_parked_state(self):
        from app.db.neo4j.wiki import write_entity_summary

        driver, calls = _driver(lambda q, p: [])
        write_entity_summary(driver, "x:ok", "text", "2026-11-01T00:00:00+00:00")
        query = calls[0][0]
        assert "e.wiki_needs_human_reason = NULL" in query
        assert "e.wiki_needs_human_at     = NULL" in query

    @pytest.mark.asyncio
    async def test_job_records_the_skip_reason(self):
        from app.processor.jobs.wiki_refresh import WikiRefreshJob

        job = WikiRefreshJob("x:slug", origin="sweep")
        mark = MagicMock()
        with patch("app.db.neo4j.wiki.mark_summary_attempt", mark), \
             patch("app.deps.get_neo4j", return_value=MagicMock()):
            await job._mark_attempt("insufficient_excerpts")
        assert mark.call_args.args[3] == "insufficient_excerpts"


# ---------------------------------------------------------------------------
# 3. Backfill covers every active entity at /health's threshold
# ---------------------------------------------------------------------------

class TestBackfillCoversActiveEntities:
    def test_one_active_threshold_shared_by_health_and_lint(self):
        assert config.WIKI_ACTIVE_MIN_MENTIONS == 5

    @pytest.mark.asyncio
    async def test_entity_with_five_to_nine_mentions_and_no_summary_is_selected(self, monkeypatch):
        log_calls = _log(monkeypatch)
        entities = [
            {"slug": "x:seven", "mention_count": 7, "summary": None},
            {"slug": "x:four", "mention_count": 4, "summary": None},
            {"slug": "x:done", "mention_count": 9, "summary": "has one"},
        ]

        def handler(query, params):
            if "HAS_CONTRADICTION" in query:
                return []
            return [
                {"slug": e["slug"]}
                for e in entities
                if e["summary"] is None and e["mention_count"] >= params["threshold"]
            ]

        driver, calls = _driver(handler)
        enqueue = MagicMock(return_value=True)
        await _run_lint(driver, enqueue, MagicMock())

        enqueue.assert_called_once_with("x:seven", force=False, origin="sweep")
        query, params = _gap(calls)
        assert params["threshold"] == config.WIKI_ACTIVE_MIN_MENTIONS
        assert params["lim"] == config.WIKI_BACKFILL_LIMIT
        assert "exists((:Artifact)-[:MENTIONS]->(e))" in query
        assert "summary_attempted_at" in query  # skip backoff keeps it bounded
        detail = log_calls[-1][3]
        assert "picked=1" in detail and "enqueued=1" in detail and "failed=0" in detail


# ---------------------------------------------------------------------------
# 4. /health exposes the target and needs-human fields
# ---------------------------------------------------------------------------

_GAP_ROWS = [
    {"bucket": "no_source", "reason": None, "n": 40},
    {"bucket": "backoff", "reason": "insufficient_excerpts", "n": 30},
    {"bucket": "backoff", "reason": "no_chunks", "n": 5},
    {"bucket": "backoff", "reason": "unknown", "n": 2},
    {"bucket": "eligible", "reason": None, "n": 7},
]


def _health_rows(query, contradiction_rows):
    if "'no_source'" in query:
        return _GAP_ROWS
    if "HAS_CONTRADICTION" in query:
        return contradiction_rows
    if "KnowledgeLog" in query:
        return [{"c": 0}]
    return [{"total": 10836, "with_summary": 3437, "active": 592, "active_with_summary": 287}]


class TestHealthPayload:
    def test_target_and_needs_human_fields(self):
        rows = [
            {"reason": None, "needs_human": False},
            {"reason": "junk_entity_name", "needs_human": True},
            {"reason": "junk_entity_name", "needs_human": True},
            {"reason": "human_edit_protected", "needs_human": True},
        ]
        driver, _ = _driver(lambda q, p: _health_rows(q, rows))
        snap = health._wiki_freshness_snapshot(driver)

        assert snap["unresolved_contradictions"] == 1
        assert snap["contradictions_needing_human"] == 3
        assert snap["contradictions_needing_human_by_reason"] == {
            "junk_entity_name": 2,
            "human_edit_protected": 1,
        }
        assert snap["summarised_scope"] == "mention_count>=5"
        assert snap["coverage_target"]["min_mentions"] == 5
        assert "deliberately" in snap["coverage_note"]
        assert snap["active_coverage_pct"] == 48.5


# ---------------------------------------------------------------------------
# 5. Backfill coverage fixes (fnd-3ab29494, fnd-8a3e9e14)
# ---------------------------------------------------------------------------

class TestReasonlessStampIsNotParked:
    def test_stamp_without_reason_forces_a_refresh(self):
        row = {"name": "Ada", "attempted_at": "2026-10-02", "attempt_reason": None,
               "latest_finding_at": "2026-10-01"}
        assert sched._classify_contradiction_row(row, "2026-01-01", 3) is None

    def test_stamp_with_reason_is_still_parked(self):
        row = {"name": "Ada", "attempted_at": "2026-10-02", "attempt_reason": "no_chunks",
               "latest_finding_at": "2026-10-01"}
        assert sched._classify_contradiction_row(row, "2026-01-01", 3) == "refresh_skipped:no_chunks"


class TestHealthGapBreakdown:
    def test_breakdown_counts_no_source_and_backoff_by_reason(self):
        driver, calls = _driver(lambda q, p: _health_rows(q, []))
        snap = health._wiki_freshness_snapshot(driver)
        assert snap["active_without_summary"] == {
            "no_source": 40,
            "backoff": 37,
            "backoff_by_reason": {"insufficient_excerpts": 30, "no_chunks": 5, "unknown": 2},
            "eligible": 7,
        }
        assert sum(1 for q, _ in calls if "'no_source'" in q) == 1  # one aggregate query


class TestMinMentionsEnvOverrideIgnored:
    @pytest.mark.asyncio
    async def test_env_override_does_not_change_threshold(self, monkeypatch):
        _log(monkeypatch)
        monkeypatch.setenv("WIKI_DRIFT_LINT_MIN_MENTIONS", "99")
        driver, calls = _driver(lambda q, p: [])
        await _run_lint(driver, MagicMock(return_value=True), MagicMock())
        _, params = _gap(calls)
        assert params["threshold"] == config.WIKI_ACTIVE_MIN_MENTIONS


class TestDetailLineHasPerReasonCounts:
    @pytest.mark.asyncio
    async def test_detail_reports_breakdown(self, monkeypatch):
        log_calls = _log(monkeypatch)

        def handler(q, p):
            if "'no_source'" in q:
                return _GAP_ROWS
            return []

        driver, _ = _driver(handler)
        await _run_lint(driver, MagicMock(return_value=True), MagicMock())
        detail = log_calls[-1][3]
        assert "no_source=40" in detail and "backoff=37" in detail and "eligible=7" in detail
        assert "insufficient_excerpts:30" in detail


class TestSweepEnqueueNotDropped:
    def _enqueue(self, origin, *, junk=False):
        from app.processor.subscribers import wiki_refresh as sub

        redis = MagicMock()
        redis.set.return_value = False  # debounce key already held
        enq = MagicMock(return_value="job-1")
        stamp = MagicMock()
        with patch("app.deps.get_redis", return_value=redis), \
             patch.object(sub, "_is_junk_entity_for_enqueue", return_value=junk), \
             patch("app.db.neo4j.wiki.mark_summary_attempt", stamp), \
             patch("app.deps.get_neo4j", return_value=MagicMock()), \
             patch("app.db.redis.processor_queue.enqueue_job_if_absent", enq):
            return sub.enqueue_refresh("x:slug", origin=origin), enq, stamp

    def test_sweep_origin_ignores_the_debounce(self):
        result, enq, _ = self._enqueue("sweep")
        assert result is True and enq.called

    def test_live_origin_is_still_debounced(self):
        result, enq, _ = self._enqueue("live")
        assert result is False and not enq.called

    def test_sweep_junk_drop_stamps_an_attempt(self):
        result, _, stamp = self._enqueue("sweep", junk=True)
        assert result is False
        assert stamp.call_args.args[1] == "x:slug"
        assert stamp.call_args.args[3] == "junk_entity_name"

    def test_live_junk_drop_does_not_stamp(self):
        _, _, stamp = self._enqueue("live", junk=True)
        stamp.assert_not_called()
