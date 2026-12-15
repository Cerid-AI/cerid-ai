# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Shared fixtures for preservation integration tests.

These tests run against a LIVE Cerid AI stack (localhost:8888 by default).
They are the merge-gate for the consolidation program — each test asserts
one of the 8 capability-preservation invariants defined in
``tasks/2026-04-19-consolidation-program.md``.

Design principles:

1. **Skip, don't fail, when the stack is unreachable.** Running
   ``pytest`` on a developer laptop without docker-compose up should
   skip preservation tests cleanly, not 500. CI's ``preservation`` job
   is the one that MUST have a live stack.
2. **Unique client IDs per test.** Rate-limit buckets are per
   ``X-Client-ID``. Sharing an id between tests poisons Test N when
   Test N-1 exhausts its bucket. Every test fixture below generates a
   fresh id. Pattern copied from the smoke harness fix in v0.84.1.
3. **Teardown is mandatory.** Preservation tests create real data —
   conversations, ingestion artifacts, verification reports. Every
   fixture that produces mutable state cleans up via a finalizer.
4. **No mocking.** These are end-to-end smoke checks. Unit tests
   belong in the parent ``tests/`` directory.
5. **Skips are warn-and-record, not silent.** Use
   ``record_preservation_skip(request, invariant_id, reason)`` instead
   of bare ``pytest.skip()`` in all fixture-level skip paths. This
   emits a ``UserWarning`` and writes a JUnit property so the
   ``lint-no-silent-preservation-skips`` CI job can detect and block
   main-branch builds where any preservation test would have skipped.
"""
from __future__ import annotations

import contextlib
import os
import uuid
import warnings
from collections.abc import Iterator
from typing import NoReturn

import pytest

# All preservation tests carry this marker so CI can target them alone.
pytestmark = pytest.mark.preservation


def pytest_collection_modifyitems(config, items):
    """Auto-tag every test in this package with the preservation marker."""
    _marker = pytest.mark.preservation
    for item in items:
        if "tests/integration/" in str(item.fspath):
            item.add_marker(_marker)


MCP_BASE = os.environ.get("CERID_PRESERVATION_MCP", "http://127.0.0.1:8888")
NEO4J_URI_DEFAULT = "bolt://ai-companion-neo4j:7687"
_SKIP_REASON_STACK = (
    f"Cerid stack not reachable at {MCP_BASE} — "
    "preservation tests require a running stack (scripts/start-cerid.sh)."
)


def record_preservation_skip(
    request: pytest.FixtureRequest,
    invariant_id: str,
    reason: str,
) -> NoReturn:
    """Emit a warning and record a JUnit property, then skip the test.

    Returns ``NoReturn`` because it always raises through ``pytest.skip()``.
    That is not cosmetic: bare ``pytest.skip()`` is typed ``NoReturn``, so
    callers get type narrowing after the skip branch ("this is not None
    below"). Declaring ``-> None`` silently discarded that narrowing and
    introduced a union-attr error at every converted call site. It was
    invisible because pyproject excludes tests/ from mypy.

    Use this instead of bare ``pytest.skip()`` in any fixture-level code
    that skips a preservation test due to a missing environment variable
    or unreachable service.  This gives downstream tooling (specifically
    ``scripts/lint-no-silent-preservation-skips.py``) a structured record
    of which invariants were skipped and why.

    Parameters
    ----------
    request:
        The ``pytest.FixtureRequest`` for the calling test.
    invariant_id:
        Short label, e.g. ``"I3"``, ``"I6"``, ``"I8"``, or ``"stack"``.
    reason:
        Human-readable explanation of why the test was skipped.  Will
        appear in the warning message and the JUnit XML output.
    """
    message = f"preservation_skip: {invariant_id}: {reason}"
    warnings.warn(message, UserWarning, stacklevel=2)
    # ``request.node`` is the pytest Session when this helper is invoked from
    # a session-scoped fixture (e.g. ``neo4j_driver``); ``Session.user_properties``
    # was only added in pytest 8.4. Guard so older pytest versions still skip
    # cleanly — the warning above is the primary structured record either way.
    user_properties = getattr(request.node, "user_properties", None)
    if user_properties is not None:
        user_properties.append(("preservation_skipped", message))
    pytest.skip(reason)


def feature_entitled_and_loaded(flag: str) -> bool:
    """True when ``/health`` reports ``flag`` as live on this stack.

    Live means ``entitled`` is exactly ``True`` and either ``loaded`` is
    exactly ``True``, or the entry has no ``loaded`` key and
    ``implementation`` is ``"desktop"``. ``/health`` writes that field from
    ``NON_PLUGIN_IMPLEMENTATIONS`` and never sets ``loaded`` for those flags
    (``app/routers/health.py``). ``reminders_eventkit`` is ``"desktop"``, so
    a missing helper on an entitled stack is a failure, not a skip.

    A flag with ``loaded`` False, or with ``entitled`` anything other than
    ``True``, is not live. A down stack, a non-object payload, or any other
    value is not entitlement, so the caller records a skip.
    """
    try:
        import httpx

        response = httpx.get(f"{MCP_BASE}/health", timeout=5.0)
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error

        log_swallowed_error("tests.integration.conftest.feature_entitled_and_loaded", exc)
        return False
    if response.status_code != 200:
        return False
    try:
        body = response.json()
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error

        log_swallowed_error("tests.integration.conftest.feature_entitled_and_loaded", exc)
        return False
    if not isinstance(body, dict):
        return False
    pro_features = body.get("pro_features")
    if not isinstance(pro_features, dict):
        return False
    catalog = pro_features.get("features")
    if not isinstance(catalog, dict):
        return False
    entry = catalog.get(flag)
    if not isinstance(entry, dict):
        return False
    if entry.get("entitled") is not True:
        return False
    if entry.get("loaded") is True:
        return True
    # Desktop flags omit ``loaded``. health.py sets
    # ``entry["implementation"] = declared or "unknown"`` (the else branch of
    # ``_pro_feature_health``); for reminders_eventkit ``declared`` is the
    # string ``"desktop"``. A present ``loaded`` key, even False, stays a skip.
    return "loaded" not in entry and entry.get("implementation") == "desktop"


def require_preservation_ready(
    request: pytest.FixtureRequest,
    flag: str,
    invariant_id: str,
    reason: str,
) -> NoReturn:
    """Fail when ``/health`` says ``flag`` is live; otherwise record a skip.

    Live is ``feature_entitled_and_loaded``: entitled and loaded, or an
    entitled desktop flag whose health entry has no ``loaded`` key. A
    missing helper or fixture is a real gap on that stack. A machine that
    does not entitle the feature, or a plugin flag that is not loaded,
    records the usual preservation skip.
    """
    if feature_entitled_and_loaded(flag):
        pytest.fail(
            f"{invariant_id}: {reason} (pro feature {flag} is entitled and live)"
        )
    record_preservation_skip(request, invariant_id, reason)


@pytest.fixture(scope="session")
def mcp_base() -> str:
    return MCP_BASE


@pytest.fixture(scope="session")
def stack_reachable(mcp_base: str) -> bool:
    """Probe the stack once per session. Skips all preservation tests
    cleanly when the stack is down, rather than dumping 500s on every
    test."""
    try:
        import httpx
        r = httpx.get(f"{mcp_base}/health", timeout=5.0)
        return r.status_code == 200
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('tests.integration.conftest', exc)
        return False


# Fixtures that actually open a connection to the stack at test scope. Kept
# deliberately narrow: ``mcp_base`` and ``stack_reachable`` appear in *every*
# test's closure because the session-scoped autouse orphan sweep depends on
# them, so treating those as evidence of live use would re-gate everything and
# silently undo this fix.
LIVE_STACK_FIXTURES = frozenset({
    "http_client",
    "http_headers",
    "neo4j_driver",
    "cleanup_ids",
})


def uses_live_stack(request: pytest.FixtureRequest) -> bool:
    """True when this test needs a running stack.

    Two ways to qualify:

    * it resolves a live-stack fixture — ``request.fixturenames`` includes
      transitive dependencies, so requesting ``http_client`` counts even though
      ``mcp_base`` is never named directly; or
    * it is explicitly marked ``@pytest.mark.live_stack``.

    The marker exists because some tests reach the stack *without* a fixture —
    they drive a router that calls ``get_redis()`` / ``get_neo4j()`` internally,
    so no fixture name reveals the dependency. Fixture-shape inference cannot
    see those, and on 2026-07-31 three of them turned CI's stackless ``test``
    job red the moment this gate stopped skipping everything by directory.
    If a test needs the stack, say so with the marker.
    """
    if request.node.get_closest_marker("live_stack") is not None:
        return True
    return bool(LIVE_STACK_FIXTURES & set(request.fixturenames))


@pytest.fixture(autouse=True)
def _gate_on_stack(request: pytest.FixtureRequest) -> None:
    """Skip on an unreachable stack — but only for tests that need one.

    This package auto-marks every test as ``preservation``, and until
    2026-07-30 it also gated every one of them on the stack probe. Of the 239
    tests here, only ~66 resolve a live-stack fixture; the other ~173 are fully
    mocked and were being skipped for the absence of something they never touch.
    That cost real coverage in every stackless run (``make ci-local``, a laptop,
    a fork PR) and inflated "254 live gates" into a number roughly 3.5x the live
    reality. Mocked tests now run everywhere; live tests still skip cleanly.
    """
    if not uses_live_stack(request):
        return
    if not request.getfixturevalue("stack_reachable"):
        record_preservation_skip(request, "stack", _SKIP_REASON_STACK)


@pytest.fixture
def client_id(request: pytest.FixtureRequest) -> str:
    """Unique per-test ``X-Client-ID``. Tests that deliberately probe
    rate limits should request ``client_id_gui`` instead."""
    tag = request.node.name.replace("_", "-")[:20]
    return f"preservation-{tag}-{uuid.uuid4().hex[:6]}"


@pytest.fixture
def client_id_gui() -> str:
    """Opt-in to the shared ``gui`` bucket for rate-limit-sensitive tests."""
    return "gui"


@pytest.fixture
def http_headers(client_id: str) -> dict:
    headers: dict = {"X-Client-ID": client_id, "Content-Type": "application/json"}
    api_key = os.getenv("CERID_API_KEY")
    if api_key:
        headers["X-API-Key"] = api_key
    return headers


@pytest.fixture
def http_client(mcp_base: str, http_headers: dict):
    import httpx
    with httpx.Client(base_url=mcp_base, headers=http_headers, timeout=60.0) as c:
        yield c


@pytest.fixture(scope="session")
def neo4j_driver(request: pytest.FixtureRequest):
    """Session-level Neo4j driver for tests that need to assert graph state.

    Uses localhost when running from the host venv, container DNS when
    running inside the MCP container. Skips the test if neo4j isn't
    reachable — not all invariants need graph access.

    Uses ``record_preservation_skip`` for the NEO4J_PASSWORD-missing case
    so the skip is recorded in JUnit and surfaced as a warning.  The
    driver-unreachable case uses a bare skip (infrastructure, not env
    config) but that path is not reached in standard CI.
    """
    try:
        from neo4j import GraphDatabase
    except ImportError:
        pytest.skip("neo4j driver not installed — graph assertions unavailable")

    in_docker = os.path.exists("/.dockerenv")
    uri = os.environ.get("NEO4J_URI", NEO4J_URI_DEFAULT)
    if not in_docker and uri == NEO4J_URI_DEFAULT:
        uri = "bolt://127.0.0.1:7687"

    user = os.environ.get("NEO4J_USER", "neo4j")
    password = os.environ.get("NEO4J_PASSWORD", "")
    if not password:
        record_preservation_skip(
            request,
            "I3",
            "missing NEO4J_PASSWORD — neo4j graph assertions require this env var",
        )

    try:
        driver = GraphDatabase.driver(uri, auth=(user, password))
        with driver.session() as s:
            s.run("RETURN 1").single()
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('tests.integration.conftest', exc)
        pytest.skip(f"neo4j unreachable ({exc}) — graph assertions unavailable")
    yield driver
    driver.close()


def _direct_orphan_sweep() -> None:
    """Run the m0002 predicate directly against Neo4j. Safe — only
    deletes :VerificationReport nodes with ZERO provenance (no edges,
    no source_urls, no verification_methods)."""
    with contextlib.suppress(Exception):  # best-effort orphan sweep in test session setup
        import os

        from neo4j import GraphDatabase
        in_docker = os.path.exists("/.dockerenv")
        uri = os.environ.get("NEO4J_URI", NEO4J_URI_DEFAULT)
        if not in_docker and uri == NEO4J_URI_DEFAULT:
            uri = "bolt://127.0.0.1:7687"
        password = os.environ.get("NEO4J_PASSWORD", "")
        if not password:
            return
        driver = GraphDatabase.driver(
            uri, auth=(os.environ.get("NEO4J_USER", "neo4j"), password)
        )
        try:
            with driver.session() as s:
                s.run(
                    """
                    MATCH (r:VerificationReport)
                    WHERE NOT (r)-[:VERIFIED|EXTRACTED_FROM]->()
                      AND (r.source_urls IS NULL OR size(r.source_urls) = 0)
                      AND (r.verification_methods IS NULL OR size(r.verification_methods) = 0)
                    DETACH DELETE r
                    """
                )
        finally:
            driver.close()


@pytest.fixture(scope="session", autouse=True)
def _sweep_orphan_verification_reports(stack_reachable: bool) -> Iterator[None]:
    """Run the m0002 cleanup at session START AND END.

    Start: scrubs any stray orphans from prior test runs or manual
    probes so I1/I3 assertions start from a clean state. Without
    this, a session run several hours after a dev did a manual
    /agent/hallucination call would fail I1 for reasons unrelated
    to the preservation contract.

    End: leaves the graph clean for the next developer session.

    This does NOT mask real bugs: the m0002 predicate requires ALL
    THREE provenance channels empty. Any test that leaks a fully-
    populated report (edges OR source_urls OR verification_methods)
    still surfaces as an I1 failure — the sweep only touches nodes
    that were stubs in the first place."""
    if stack_reachable:
        _direct_orphan_sweep()
    yield
    if stack_reachable:
        _direct_orphan_sweep()


_CLEANUP_ROUTES = {
    # A plain DELETE moves to the trash for 30 days; test data is purged now.
    "conversation": "/user-state/conversations/{id}?permanent=true",
    "artifact": "/admin/artifacts/{id}",
}


def _warn_cleanup_leak(kind: str, _id: str, why: str) -> None:
    warnings.warn(
        f"preservation_cleanup_leak: {kind} {_id} was not removed: {why}",
        UserWarning,
        stacklevel=2,
    )


@pytest.fixture
def cleanup_ids(http_headers: dict) -> Iterator[list[tuple[str, str]]]:
    """Accumulator for ``(kind, id)`` tuples that the test creates and
    needs to clean up in teardown. Example:

        def test_foo(http_client, cleanup_ids):
            r = http_client.post("/user-state/conversations", json={...})
            cleanup_ids.append(("conversation", r.json()["id"]))

    After the test, known kinds are deleted through ``_CLEANUP_ROUTES`` with
    the same headers ``http_client`` sends. Cleanup never fails the test, but
    an id it could not remove — refused, unreachable, or an unknown kind —
    raises a ``preservation_cleanup_leak`` warning naming it."""
    accumulator: list[tuple[str, str]] = []
    yield accumulator
    import httpx
    for kind, _id in accumulator:
        route = _CLEANUP_ROUTES.get(kind)
        if route is None:
            _warn_cleanup_leak(kind, _id, "no delete route for this kind in _CLEANUP_ROUTES")
            continue
        path = route.format(id=_id)
        try:
            r = httpx.delete(f"{MCP_BASE}{path}", headers=http_headers, timeout=5.0)
        except httpx.HTTPError as exc:
            _warn_cleanup_leak(kind, _id, f"DELETE {path} raised {type(exc).__name__}: {exc}")
            continue
        # 404: the test already deleted it, which is the cleanup we wanted.
        if not r.is_success and r.status_code != 404:
            _warn_cleanup_leak(kind, _id, f"DELETE {path} answered HTTP {r.status_code}")
