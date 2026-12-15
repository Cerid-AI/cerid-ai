# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Derived passes never read text they must not: a key_pii artifact feeds no
entity, wiki page or HyPE question, and text stored unmasked (the span store had
no keys) waits, held, until the sweep masks it."""
from __future__ import annotations

from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.processor.jobs.entity_extraction import EntityExtractionJob
from core.privacy.store import derived_blocked, get_span_store, reset_span_store
from tests.test_ingest_span_masking import SSN, TEXT, _ingest

JOB = "app.processor.jobs.entity_extraction.EntityExtractionJob"


class _Collection:
    def __init__(self, rows: dict[str, tuple[str, dict[str, Any]]]) -> None:
        self.rows = rows

    def get(self, limit: int | None = None, offset: int = 0, include: list[str] | None = None,
            where: dict[str, Any] | None = None) -> dict[str, Any]:
        items = [(k, v) for k, v in self.rows.items()
                 if not where or all(v[1].get(f) == want for f, want in where.items())]
        page = items[offset:] if limit is None else items[offset:offset + limit]
        return {"ids": [k for k, _ in page], "documents": [v[0] for _, v in page], "metadatas": [v[1] for _, v in page]}

    def update(self, ids: list[str], documents: list[str] | None = None,
               metadatas: list[dict[str, Any]] | None = None) -> None:
        for i, cid in enumerate(ids):
            doc, meta = self.rows[cid]
            self.rows[cid] = (documents[i] if documents else doc, metadatas[i] if metadatas else meta)


class _Chroma:
    def __init__(self, coll: _Collection) -> None:
        self.coll = coll

    def get_or_create_collection(self, name: str) -> _Collection:
        return self.coll

    def get_collection(self, name: str) -> _Collection:
        raise type("NotFoundError", (Exception,), {})()


@pytest.fixture
def no_span_keys(tmp_path, monkeypatch):
    """A writable span store with no field-encryption key: it cannot keep values."""
    from tests.conftest import _seed_test_registry
    from utils.encryption import reset_encryptor

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CERID_ENCRYPTION_KEY", raising=False)
    reset_encryptor()
    reset_span_store()
    _seed_test_registry()
    yield get_span_store()
    reset_span_store()
    reset_encryptor()


def _ingest_spied(text: str):
    with ExitStack() as stack:
        enq_entity = stack.enter_context(patch("app.processor.jobs.entity_extraction.EntityExtractionJob"))
        enq_hype = stack.enter_context(patch("app.processor.jobs.hype_indexing.HyPEIndexingJob"))
        queue = stack.enter_context(patch("app.db.redis.processor_queue.enqueue_job_if_absent"))
        stack.enter_context(patch.dict("os.environ", {"RETRIEVAL_HYPE_ENABLED": "true",
                                                      "CERID_ENTITY_EXTRACTION_ENABLED": "true"}))
        stack.enter_context(patch("app.services.ingestion.config.ENABLE_CONTEXTUAL_CHUNKS", True))
        contextual = stack.enter_context(patch("core.utils.contextual.contextualize_chunks",
                                               side_effect=lambda chunks, *a, **k: chunks))
        result, docs, enriched, _ = _ingest(text)
    return result, docs, enriched, queue, contextual, enq_entity, enq_hype


def test_unmaskable_spans_hold_every_derived_pass(no_span_keys):
    result, docs, enriched, queue, contextual, _, _ = _ingest_spied(TEXT)
    assert result["status"] == "success"
    assert result["spans"] == {"masked": 0, "candidates": 0, "store": "unavailable", "enrichment": "held"}
    assert any(SSN in d for d in docs)
    assert enriched == []
    contextual.assert_not_called()
    queue.assert_not_called()
    assert no_span_keys.held_enrichment() == [(result["artifact_id"], "general")]
    assert derived_blocked(result["artifact_id"], "general") == "enrichment_pending"


def test_text_without_spans_is_enriched_even_without_keys(no_span_keys):
    result, _, enriched, queue, contextual, _, _ = _ingest_spied("A plain note about the garden fence.")
    assert result["spans"] == {"masked": 0, "candidates": 0, "store": "unavailable"}
    assert enriched
    contextual.assert_called()
    assert queue.called
    assert no_span_keys.held_enrichment() == []


def test_key_pii_is_blocked_for_derived_passes(no_span_keys):
    assert derived_blocked("a1", "key_pii") == "key_pii"
    assert derived_blocked("a1", "KEY PII") == "key_pii"
    assert derived_blocked("a1", "general") == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("domain,held,reason", [("key_pii", False, "key_pii"), ("general", True, "enrichment_pending")])
async def test_the_entity_job_skips_blocked_artifacts(no_span_keys, domain, held, reason):
    if held:
        no_span_keys.hold_enrichment("art", domain)
    with ExitStack() as stack:
        stack.enter_context(patch(f"{JOB}._fetch_domain", return_value=domain))
        chunks = stack.enter_context(patch(f"{JOB}._fetch_chunks", return_value=(["c1"], ["text"], [{}])))
        stack.enter_context(patch("app.deps.get_neo4j", return_value=object()))
        stack.enter_context(patch("app.deps.get_chroma", return_value=object()))
        extract = stack.enter_context(patch(
            "core.agents.entity_extraction.extract_entities_from_text", new=AsyncMock(return_value=[]),
        ))

        async def _noop(_p: float) -> None:
            return None

        result = await EntityExtractionJob(artifact_id="art", tenant_id="t").run(_noop)
    assert result.metadata["skipped"] == reason
    chunks.assert_not_called()
    extract.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("collection,artifact,held", [("domain_key_pii", "a1", False), ("domain_general", "a2", True)])
async def test_hype_skips_blocked_chunks(no_span_keys, monkeypatch, collection, artifact, held):
    from app.services import hype_indexer

    if held:
        no_span_keys.hold_enrichment(artifact, "general")
    monkeypatch.setattr(hype_indexer, "_hype_enabled", lambda: True)
    gen = AsyncMock()
    monkeypatch.setattr("core.retrieval.hype_index.generate_hype_prompts", gen)
    out = await hype_indexer.index_chunk_with_hype(
        "c1", f"SSN {SSN}", collection_name=collection, artifact_id=artifact, chroma=MagicMock(), embed_fn=AsyncMock(),
    )
    assert out["n_prompts"] == 0 and out["skipped"] in ("key_pii", "enrichment_pending")
    gen.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_wiki_reads_no_blocked_artifact(no_span_keys):
    from app.processor.jobs.wiki_refresh import WikiRefreshJob

    no_span_keys.hold_enrichment("held", "general")
    sources = [
        {"artifact_id": "ok", "domain": "general"},
        {"artifact_id": "locked", "domain": "key_pii"},
        {"artifact_id": "held", "domain": "general"},
    ]
    entity = {"name": "Acme", "entity_type": "ORG", "source_artifacts": sources}

    async def _noop(_p: float) -> None:
        return None

    with patch("app.db.neo4j.wiki.get_entity", return_value=entity), \
         patch("app.deps.get_neo4j", return_value=object()), \
         patch("app.deps.get_chroma", return_value=object()), \
         patch("app.processor.jobs.wiki_refresh._forgotten_now", return_value=(frozenset(), frozenset())), \
         patch.object(WikiRefreshJob, "_fetch_entity_chunks", return_value=[]) as fetch:
        await WikiRefreshJob("org:acme")._run_pipeline(_noop)
    assert fetch.call_args.args[1] == ["ok"]


class _Graph:
    """The artifact's current domain and its graph text, as the sweep reads them."""

    def __init__(self, domains: dict[str, str], text: dict[str, dict[str, str]] | None = None) -> None:
        self.domains = domains
        self.text = text or {}

    def session(self) -> _Graph:
        return self

    def __enter__(self) -> _Graph:
        return self

    def __exit__(self, *a: Any) -> bool:
        return False

    def run(self, cypher: str, **p: Any) -> Any:
        if " SET a." in cypher:
            prop = cypher.split(" SET a.")[1].split(" ")[0]
            self.text.setdefault(p["id"], {})[prop] = p["text"]
            return None
        if "BELONGS_TO" in cypher:
            domain = self.domains.get(p["aid"])
            row: Any = {"domain": domain} if domain else None
        else:
            props = self.text.get(p["id"], {})
            row = {k: props.get(k) for k in ("summary", "keywords", "filename", "title")}
        return type("R", (), {"single": lambda _self: row})()


@pytest.fixture
def sweep_env(no_span_keys, monkeypatch):
    hype, entity = MagicMock(), MagicMock()
    monkeypatch.setattr("app.services.ingestion._enqueue_hype_jobs_if_enabled", hype)
    monkeypatch.setattr("app.services.ingestion._enqueue_entity_extraction_if_enabled", entity)
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: None)
    for mod in ("core.retrieval.bm25", "core.retrieval.sparse_index"):
        monkeypatch.setattr(f"{mod}.remove_chunks", lambda d, ids: 0)
        monkeypatch.setattr(f"{mod}.index_chunks", lambda d, ids, texts, tenant_id=None: 0)
    return no_span_keys, hype, entity


def _keys_on(monkeypatch) -> None:
    from cryptography.fernet import Fernet

    from utils.encryption import reset_encryptor

    monkeypatch.setenv("CERID_ENCRYPTION_KEY", Fernet.generate_key().decode())
    reset_encryptor()


def test_the_sweep_waits_for_keys_then_masks_and_releases(sweep_env, monkeypatch):
    from app.services.span_rewrite import release_held_enrichment

    store, hype, entity = sweep_env
    store.hold_enrichment("a1", "general")
    coll = _Collection({"a1_c0": (f"My SSN is {SSN}.", {"artifact_id": "a1", "derived_held": "true",
                                                        "title": f"Form {SSN}"}),
                        "a2_c0": (f"Other SSN {SSN}.", {"artifact_id": "a2"})})
    chroma = _Chroma(coll)
    graph = _Graph({"a1": "general"}, {"a1": {"filename": f"ssn-{SSN}.txt", "summary": f"SSN {SSN}"}})
    flushed: list[Any] = []
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: flushed.append(k))

    assert release_held_enrichment(chroma, graph) == {"released": 0, "held": 1, "receipts": 0}
    assert SSN in coll.rows["a1_c0"][0]
    hype.assert_not_called()

    _keys_on(monkeypatch)
    assert release_held_enrichment(chroma, graph) == {"released": 1, "held": 0, "receipts": 0}
    assert SSN not in coll.rows["a1_c0"][0] and "[ssn ••••6789 s_" in coll.rows["a1_c0"][0]
    assert coll.rows["a1_c0"][1]["derived_held"] == "false"
    assert SSN not in coll.rows["a1_c0"][1]["title"]
    assert SSN not in repr(graph.text["a1"]) and graph.text["a1"]["filename"].startswith("ssn-[ssn ")
    assert flushed and flushed[-1]["domain"] == "general"
    assert coll.rows["a2_c0"][0] == f"Other SSN {SSN}."
    assert store.held_enrichment() == []
    assert hype.call_args.kwargs["chunk_ids"] == ["a1_c0"]
    entity.assert_called_once_with(artifact_id="a1")


@pytest.mark.real_registry
def test_the_sweep_waits_while_the_registry_is_unusable(sweep_env, monkeypatch):
    from app.services.span_rewrite import release_held_enrichment
    from core.privacy import registry

    store, hype, _ = sweep_env
    store.hold_enrichment("a1", "general")
    coll = _Collection({"a1_c0": (f"My SSN is {SSN}.", {"artifact_id": "a1", "derived_held": "true"})})
    _keys_on(monkeypatch)
    monkeypatch.setenv("CERID_SPAN_KEY", "a-key-the-registry-was-not-built-with")
    registry.reset_cache()
    assert release_held_enrichment(_Chroma(coll), _Graph({"a1": "general"}, {})) == {"released": 0, "held": 1, "receipts": 0}
    assert SSN in coll.rows["a1_c0"][0]
    hype.assert_not_called()
    registry.reset_cache()


def test_the_sweep_follows_a_recategorized_artifact(sweep_env, monkeypatch):
    from app.services.span_rewrite import release_held_enrichment

    store, _, _ = sweep_env
    store.hold_enrichment("a1", "general")
    moved = _Collection({"a1_c0": (f"SSN {SSN}", {"artifact_id": "a1", "derived_held": "true"})})
    seen: list[str] = []

    class _ByName(_Chroma):
        def get_or_create_collection(self, name: str) -> _Collection:
            seen.append(name)
            return self.coll if name == "domain_finance" else _Collection({})

    _keys_on(monkeypatch)
    assert release_held_enrichment(_ByName(moved), _Graph({"a1": "finance"})) == {"released": 1, "held": 0, "receipts": 0}
    assert SSN not in moved.rows["a1_c0"][0]
    assert "domain_general" not in seen


@pytest.mark.parametrize("graph_domains", [{}, {"a1": "general"}])
def test_the_sweep_keeps_the_hold_when_it_read_nothing(sweep_env, monkeypatch, graph_domains):
    from app.services.span_rewrite import release_held_enrichment

    store, hype, _ = sweep_env
    store.hold_enrichment("a1", "general")
    _keys_on(monkeypatch)
    out = release_held_enrichment(_Chroma(_Collection({})), _Graph(graph_domains))
    assert out == {"released": 0, "held": 1, "receipts": 0}
    assert store.held_enrichment() == [("a1", "general")]
    hype.assert_not_called()


def test_the_sweep_keeps_the_hold_when_a_write_fails(sweep_env, monkeypatch):
    from app.services.span_rewrite import release_held_enrichment

    store, _, _ = sweep_env
    store.hold_enrichment("a1", "general")
    coll = _Collection({"a1_c0": (f"SSN {SSN}", {"artifact_id": "a1"})})

    def broken(*a: Any, **k: Any) -> None:
        raise RuntimeError("chroma down")

    coll.update = broken  # type: ignore[method-assign]
    _keys_on(monkeypatch)
    assert release_held_enrichment(_Chroma(coll), _Graph({"a1": "general"}))["released"] == 0
    assert store.held_enrichment() == [("a1", "general")]


def test_the_sweep_keeps_the_hold_while_graph_text_reads_dirty(sweep_env, monkeypatch):
    """A graph write that does not take leaves a span: the re-scan sees it and keeps the hold."""
    from app.services.span_rewrite import release_held_enrichment

    store, hype, _ = sweep_env
    store.hold_enrichment("a1", "general")
    coll = _Collection({"a1_c0": ("clean text", {"artifact_id": "a1"})})

    class _Stuck(_Graph):
        def run(self, cypher: str, **p: Any) -> Any:
            if " SET a." in cypher:
                return None
            return super().run(cypher, **p)

    _keys_on(monkeypatch)
    out = release_held_enrichment(_Chroma(coll), _Stuck({"a1": "general"}, {"a1": {"title": f"SSN {SSN}"}}))
    assert out == {"released": 0, "held": 1, "receipts": 0}
    hype.assert_not_called()


def test_recategorize_moves_the_hold(no_span_keys):
    no_span_keys.hold_enrichment("a1", "general")
    no_span_keys.move_hold("a1", "finance")
    assert no_span_keys.held_enrichment() == [("a1", "finance")]


def test_a_derived_pass_mid_ingest_refuses_the_artifact(no_span_keys):
    """Between the chunk write and the end of ingest, the hold already stands
    and the chunks carry the flag."""
    seen: dict[str, Any] = {}

    def at_write(metas: list[dict[str, Any]]) -> None:
        aid = metas[0]["artifact_id"]
        seen["blocked"] = derived_blocked(aid, "general")
        seen["flags"] = {m.get("derived_held") for m in metas}

    with patch("tests.test_ingest_span_masking._make_collection_mock") as make:
        from tests.test_ingest_atomicity import _make_collection_mock as real_make

        def build() -> Any:
            coll = real_make()
            inner = coll.upsert.side_effect

            def upsert(ids, documents, metadatas, **rest):
                at_write(metadatas)
                return inner(ids, documents, metadatas)

            coll.upsert.side_effect = upsert
            return coll

        make.side_effect = build
        result, _, _, _ = _ingest(TEXT)
    assert result["status"] == "success"
    assert seen == {"blocked": "enrichment_pending", "flags": {"true"}}


def test_a_hold_that_cannot_be_written_fails_the_ingest(no_span_keys, monkeypatch):
    def broken(*a: Any, **k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(type(no_span_keys), "hold_enrichment", broken)
    with pytest.raises(OSError):
        _ingest(TEXT)


@pytest.mark.asyncio
async def test_the_entity_job_refuses_flagged_rows(no_span_keys):
    with ExitStack() as stack:
        stack.enter_context(patch(f"{JOB}._fetch_domain", return_value="general"))
        stack.enter_context(patch(f"{JOB}._fetch_chunks",
                                  return_value=(["c1"], ["text"], [{"derived_held": "true"}])))
        stack.enter_context(patch("app.deps.get_neo4j", return_value=object()))
        stack.enter_context(patch("app.deps.get_chroma", return_value=object()))
        extract = stack.enter_context(patch(
            "core.agents.entity_extraction.extract_entities_from_text", new=AsyncMock(return_value=[]),
        ))

        async def _noop(_p: float) -> None:
            return None

        result = await EntityExtractionJob(artifact_id="art", tenant_id="t").run(_noop)
    assert result.metadata["skipped"] == "enrichment_pending"
    extract.assert_not_called()


def test_health_reports_the_span_store(no_span_keys):
    from app.routers.health import _spans_health

    no_span_keys.hold_enrichment("a1", "general")
    assert _spans_health() == {"store_ready": False, "registry_ready": True, "enrichment_pending": 1,
                               "mask_hit_alerts": {}}


@pytest.mark.real_registry
def test_an_unusable_registry_holds_every_derived_pass(span_store_env, monkeypatch):
    """The store can keep values, but the registry cannot say what to mask."""
    from core.privacy import registry

    monkeypatch.setenv("CERID_SPAN_KEY", "a-key-the-registry-was-not-built-with")
    registry.reset_cache()
    result, _, enriched, queue, contextual, _, _ = _ingest_spied("A plain note about the garden fence.")
    assert result["spans"]["enrichment"] == "held"
    assert enriched == [] and not queue.called
    contextual.assert_not_called()
    assert span_store_env.held_enrichment() == [(result["artifact_id"], "general")]


@pytest.mark.real_registry
def test_health_reports_legacy_registry_rows(span_store_env):
    import sqlite3

    from app.routers.health import _spans_health
    from core.privacy import registry

    digest = registry._digest(b"test-span-key", "98765432").hex()
    with sqlite3.connect(span_store_env.path.parent / "spans.sqlite") as conn:
        conn.execute("INSERT INTO known_values (hmac, kind, source, added_at) VALUES (?, 'identity', 'legacy', 'then')",
                     (digest,))
    out = _spans_health()
    assert out["registry_ready"] is True and out["registry_legacy_rows"] == 1
