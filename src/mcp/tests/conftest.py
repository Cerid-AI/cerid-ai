# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Shared test fixtures and dependency stubs for cerid-ai tests."""

import contextlib
import os
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

# onnxruntime's event uploader thread can outlive static teardown and abort the
# run at exit (libc++ recursive_mutex) after every test has passed.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
# A fixed span-id key, so span ids in assertions are reproducible.
os.environ.setdefault("CERID_SPAN_KEY", "test-span-key")

# Add src/mcp to path so imports work
sys.path.insert(0, str(Path(__file__).parent.parent))


@pytest.fixture(autouse=True)
def _isolate_tombstone_log(tmp_path, monkeypatch):
    """Keep delete tests from appending to the operator's tombstone log."""
    import config

    monkeypatch.setattr(config, "TOMBSTONE_LOG_PATH", str(tmp_path / "tombstones.jsonl"))


@pytest.fixture(autouse=True)
def _isolate_model_catalog_snapshot(tmp_path, monkeypatch):
    """The boot validation and the weekly model job write the catalog snapshot
    that every OpenRouter call resolves through; keep tests off the real one."""
    import config

    monkeypatch.setattr(config, "MODEL_CATALOG_SNAPSHOT_PATH", str(tmp_path / "openrouter_catalog.json"))


@pytest.fixture(autouse=True)
def _isolate_forget_registry(tmp_path, monkeypatch):
    """The write barrier reads the forget registry on hot paths; without this,
    any test reaching it would read (or append to) the operator's sync dir."""
    from core.forget import registry

    monkeypatch.setattr(registry, "_REGISTRY", registry.Registry(tmp_path / "forget", "test"))


@pytest.fixture(autouse=True)
def _isolate_collection_count_cache(monkeypatch):
    """The query agent caches each collection's document count for a TTL, and
    an empty count makes retrieval skip that collection. A test that queried a
    double whose count() is 0 left real domains skipped for every later test
    in the run, so each test starts with an empty cache."""
    query_agent = sys.modules.get("core.agents.query_agent")
    if query_agent is not None:
        monkeypatch.setattr(query_agent, "_collection_count_cache", {})


@pytest.fixture(autouse=True)
def _declare_loopback_bind(monkeypatch):
    """A test process serves nothing on the network; say so.

    ``app.middleware.auth`` refuses to build an unauthenticated app inside a
    container that has declared no ``CERID_BIND_ADDR``, because a container
    cannot see its own publish mapping. CI runs this suite in a container, so
    without a declaration every test that builds the middleware stack answers
    500. Tests of the boundary itself set or delete the variable explicitly.
    """
    import os

    if "CERID_BIND_ADDR" not in os.environ:
        monkeypatch.setenv("CERID_BIND_ADDR", "127.0.0.1")


@pytest.fixture(autouse=True)
def _pinned_serving_embedder(monkeypatch):
    """Chunk writes are refused unless nomic serves; the code default is not nomic.

    Tests that write chunks use fakes and are not about the guard. A test that
    is about the guard sets ``EMBEDDING_MODEL`` itself.
    """
    import config as _config
    from core.utils import embeddings as _emb

    monkeypatch.setattr(_config, "EMBEDDING_MODEL", "nomic-ai/nomic-embed-text-v1.5")
    _emb._reset_serving_version_cache_for_testing()
    yield
    _emb._reset_serving_version_cache_for_testing()


# ---------------------------------------------------------------------------
# Stub heavy native dependencies before any test module imports
# ---------------------------------------------------------------------------

def _ensure_stub(name, stub_module):
    """Register a stub module only if the real one isn't importable."""
    try:
        __import__(name)
    except ImportError:
        sys.modules[name] = stub_module


def pytest_configure(config):
    """Stub heavy dependencies not available on the test host."""

    # tiktoken
    _tiktoken = ModuleType("tiktoken")

    class _FakeEncoding:
        def encode(self, text):
            return text.split()

    _tiktoken.get_encoding = lambda name: _FakeEncoding()
    _ensure_stub("tiktoken", _tiktoken)

    # httpx
    _httpx = ModuleType("httpx")

    class _AsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, *args, **kwargs):
            return MagicMock()

    _httpx.AsyncClient = _AsyncClient
    _ensure_stub("httpx", _httpx)

    # spacy
    _spacy = ModuleType("spacy")
    _spacy.load = MagicMock(side_effect=OSError("stub"))
    _ensure_stub("spacy", _spacy)

    # chromadb (with submodules)
    _chromadb = ModuleType("chromadb")
    _chromadb.HttpClient = MagicMock
    _chromadb_config = ModuleType("chromadb.config")
    _chromadb_config.Settings = MagicMock
    _chromadb.config = _chromadb_config
    _ensure_stub("chromadb", _chromadb)
    _ensure_stub("chromadb.config", _chromadb_config)

    # neo4j
    _neo4j = ModuleType("neo4j")
    _neo4j.GraphDatabase = MagicMock()
    _ensure_stub("neo4j", _neo4j)

    # redis
    _redis_mod = ModuleType("redis")
    _redis_mod.Redis = MagicMock
    _ensure_stub("redis", _redis_mod)

    # pdfplumber
    _ensure_stub("pdfplumber", ModuleType("pdfplumber"))

    # openpyxl
    _ensure_stub("openpyxl", ModuleType("openpyxl"))

    # pandas
    _ensure_stub("pandas", ModuleType("pandas"))

    # docx
    _ensure_stub("docx", ModuleType("docx"))

    # apscheduler (for scheduler.py)
    _apscheduler = ModuleType("apscheduler")
    _apscheduler_schedulers = ModuleType("apscheduler.schedulers")
    _apscheduler_asyncio = ModuleType("apscheduler.schedulers.asyncio")
    _apscheduler_asyncio.AsyncIOScheduler = MagicMock
    _apscheduler_triggers = ModuleType("apscheduler.triggers")
    _apscheduler_cron = ModuleType("apscheduler.triggers.cron")
    _cron_trigger = MagicMock()
    _cron_trigger.from_crontab = MagicMock(return_value=MagicMock())
    _apscheduler_cron.CronTrigger = _cron_trigger
    _apscheduler.schedulers = _apscheduler_schedulers
    _apscheduler_schedulers.asyncio = _apscheduler_asyncio
    _apscheduler.triggers = _apscheduler_triggers
    _apscheduler_triggers.cron = _apscheduler_cron
    _ensure_stub("apscheduler", _apscheduler)
    _ensure_stub("apscheduler.schedulers", _apscheduler_schedulers)
    _ensure_stub("apscheduler.schedulers.asyncio", _apscheduler_asyncio)
    _ensure_stub("apscheduler.triggers", _apscheduler_triggers)
    _ensure_stub("apscheduler.triggers.cron", _apscheduler_cron)


# Pre-import the real ``core.agents.hallucination`` package at conftest load
# (before any test module is collected) so test_self_rag's "stub if not already
# imported" guard skips — otherwise it would install a bare, submodule-less stub
# into sys.modules that leaks into later tests patching
# ``core.agents.hallucination.verification`` / ``.streaming``. (Exposed when
# surface-biased retrieval became default-ON and shifted import timing.)
with contextlib.suppress(Exception):  # real hallucination package may be unavailable in some envs
    import core.agents.hallucination  # noqa: F401


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_llm_client():
    """Reset the shared LLM httpx.AsyncClient singleton between tests.

    Without this, _get_client() caches a client from the first test,
    preventing subsequent tests' patches from taking effect.  Also clears
    the claim_cache L1 in-memory cache to prevent cross-test leakage.
    Sets a dummy OPENROUTER_API_KEY so LLM calls reach the mocked
    httpx.AsyncClient rather than short-circuiting on the missing-key
    RuntimeError.
    """
    import os

    import core.utils.llm_client as _llm_mod
    from core.utils.circuit_breaker import _BREAKER_REGISTRY
    from core.utils.claim_cache import clear_l1_cache

    # Ensure LLM calls use the direct OpenRouter path (mockable via httpx.AsyncClient)
    old_key = os.environ.get("OPENROUTER_API_KEY")
    os.environ["OPENROUTER_API_KEY"] = "test-dummy-key"  # pragma: allowlist secret

    # Also reset internal_llm client + bf-f3 pacing state (a simulated
    # timeout in one test would otherwise arm the shared cooldown and slow
    # every later local-LLM call in the process).
    with contextlib.suppress(Exception):  # best-effort internal_llm client reset
        import core.utils.internal_llm as _internal_llm_mod
        _internal_llm_mod._ollama_client = None
        _internal_llm_mod._reset_pacing_state()

    _llm_mod._client = None
    clear_l1_cache()
    # GA P0.5: surface-bias retrieval is now default-ON, so the C2 wiki-fetcher
    # registry must be reset between tests — a fetcher leaked from one test would
    # otherwise inject wiki results into later compiled_summary queries.
    with contextlib.suppress(Exception):  # best-effort wiki-fetcher registry reset
        from core.agents.query_agent import set_wiki_page_fetcher
        set_wiki_page_fetcher(None)
    # Private mode holds the last level it successfully read, so an unreachable
    # Redis keeps enforcing rather than silently failing open (see
    # app/services/private_mode.py). That is a process-lifetime cache, which is
    # right in production — the level lives in Redis, so if Redis is down nobody
    # can have changed it — but across tests it launders one case's level into
    # the next: a test that enabled private mode left later tests getting 403s
    # from endpoints they expected to reach.
    with contextlib.suppress(Exception):  # best-effort private-mode cache reset
        import app.services.private_mode as _pm_mod
        _pm_mod._last_known_level = 0
    # Reset every registered circuit breaker so state cannot leak between
    # tests. A fixed list of names missed the datasource-* breakers: once a
    # failing source raised, its breaker opened and later tests silently lost
    # that source's rows.
    for breaker in list(_BREAKER_REGISTRY.values()):
        breaker.reset()
    yield
    _llm_mod._client = None
    clear_l1_cache()
    # Restore original API key state
    if old_key is None:
        os.environ.pop("OPENROUTER_API_KEY", None)
    else:
        os.environ["OPENROUTER_API_KEY"] = old_key


@pytest.fixture(autouse=True)
def _isolate_host_settings_file(monkeypatch, tmp_path):
    """Keep PATCH /settings tests from writing the real per-machine file.

    A provider saved there by one test would be restored by any later test
    that runs the startup hydration.
    """
    import config

    monkeypatch.setattr(config, "HOST_SETTINGS_PATH", str(tmp_path / "host_settings.json"))


@pytest.fixture(autouse=True)
def _no_stored_plugin_choices(monkeypatch):
    """Keep the plugin loader from reading a real Redis.

    The loader reads the enable/disable choices stored by the plugin
    endpoints. Left alone it would reach whatever Redis the machine running
    the suite can see, or pay the connection retries when it can see none.
    Tests of the stored choices install their own store.
    """
    import plugins

    store = MagicMock()
    store.mget.side_effect = lambda keys: [None] * len(keys)
    monkeypatch.setattr(plugins, "_get_redis", lambda: store)


@pytest.fixture(autouse=True)
def _isolate_local_model_resolution():
    """Reset the local-chat-model resolver cache around every test.

    ``core.utils.internal_llm`` caches the gateway's served-model list (and
    the model name resolved from it) in a process-global singleton with a
    300s TTL, shared by every test in the process. The containerised CI test
    job runs on a self-hosted runner that can genuinely reach a quenchforge
    gateway at ``host.docker.internal:11434`` — so any single test elsewhere
    in the suite that resolves a "/"-bearing model against that real gateway
    (even one that mocks its OWN ``_get_ollama_client``/``httpx.get``, since
    a warm cache short-circuits before either is ever called) leaves that
    real served list cached for up to 5 minutes, silently deciding later
    tests' fallback instead of their own local wiring. That cross-test
    leakage — not a live call from within the affected test itself — is
    what made ``test_local_dispatch_ignores_openrouter_tier_id`` flaky in CI:
    it got a cached real "qwen2.5-7b-instruct-q4_k_m" instead of the
    configured "llama3.2:3b". Resetting before and after every test makes
    resolution start cold each time, so a test's own fetch wiring (or the
    absence of it) is what decides the outcome, never a neighbour's.
    """
    import core.utils.internal_llm as _internal_llm_mod

    _internal_llm_mod.reset_effective_local_model_cache()
    yield
    _internal_llm_mod.reset_effective_local_model_cache()


@pytest.fixture
def mock_neo4j():
    """Mock Neo4j driver with session context manager."""
    driver = MagicMock()
    session = MagicMock()
    driver.session.return_value.__enter__ = MagicMock(return_value=session)
    driver.session.return_value.__exit__ = MagicMock(return_value=False)
    return driver, session


@pytest.fixture
def mock_chroma():
    """Mock ChromaDB client."""
    client = MagicMock()
    collection = MagicMock()
    client.get_or_create_collection.return_value = collection
    client.get_collection.return_value = collection
    return client, collection


@pytest.fixture
def mock_redis():
    """Mock Redis client."""
    return MagicMock()


@pytest.fixture
def unresolvable_swift_helper(monkeypatch):
    """Make a plugin's ``_resolve_helper_path()`` report "no helper built".

    Constructing an Apple data source with ``helper_path=None`` falls through
    to ``_resolve_helper_path()``, whose last fallback is the developer's
    ``packages/desktop/swift/build/<helper>``. So "is_configured() is False
    when no helper is present" was really asserting that the developer had not
    built the Swift helpers.

    Nobody had, because they could not: the swift ``Makefile``'s per-helper
    recipe guessed each binary name by lowercasing the directory
    (``CeridEventKit`` -> ``cerideventkit``, actually ``ceridek``) and its
    ``||`` fallback computed the identical string, so ``make`` failed on the
    first target. Only ``make universal``, which reads the product name out of
    ``Package.swift``, ever worked — and that path runs only in CI. Fixing the
    Makefile turned five of these tests red at once.

    Usage::

        def test_x(unresolvable_swift_helper):
            unresolvable_swift_helper(module_under_test)
    """

    def _apply(module) -> None:
        monkeypatch.setattr(module, "_resolve_helper_path", lambda: None)

    return _apply


@pytest.fixture(autouse=True)
def _span_registry_assumed_ready(request, monkeypatch):
    """An unusable span registry is a system fault that keeps text off the cloud
    and holds derived passes. Tests not about the registry run as if it were
    usable; a test marked ``real_registry`` sees the real state."""
    if request.node.get_closest_marker("real_registry"):
        return
    from core.privacy import registry

    real = registry.known_values

    def usable(path=None):
        state = real(path)
        return state if state.ready else registry.KnownValues(state.key or "test-span-key", ready=True)

    monkeypatch.setattr(registry, "known_values", usable)


@pytest.fixture
def span_store_env(tmp_path, monkeypatch):
    """A protected span store in a temp DATA_DIR, with a field-encryption key."""
    from cryptography.fernet import Fernet

    from core.privacy.store import get_span_store, reset_span_store
    from utils.encryption import reset_encryptor

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CERID_ENCRYPTION_KEY", Fernet.generate_key().decode())
    reset_encryptor()
    reset_span_store()
    _seed_test_registry()
    yield get_span_store()
    reset_span_store()
    reset_encryptor()
    from core.privacy.registry import reset_cache

    reset_cache()


# Fake values the span tests mask: masking matches registered values only.
TEST_REGISTRY = (
    ("ssn", "123-45-6789"),
    ("tax-id", "98-7654321"),
    ("secret", "hunter22-very-long-secret"),
    ("dob", "1990-01-02"),
    ("pin", "4827"),
)


def _seed_test_registry() -> None:
    from core.privacy.registry import register, reset_cache

    reset_cache()
    for kind, value in TEST_REGISTRY:
        register([value], kind, source="test")


@pytest.fixture
def span_registry(tmp_path, monkeypatch):
    """A temp DATA_DIR whose registry holds ``TEST_REGISTRY`` (no span store keys)."""
    from core.privacy.registry import reset_cache

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    _seed_test_registry()
    yield tmp_path
    reset_cache()
