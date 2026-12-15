# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Ingest masks definite spans before anything chunks, embeds, enriches or indexes."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from tests.test_ingest_atomicity import _make_collection_mock, _make_neo4j_mock

SSN = "123-45-6789"
TEXT = f"Note for the file. My SSN is {SSN}. She lives at 12 Oak Street now."


def _ingest(text: str, **kw):
    from app.services.ingestion import ingest_content

    collection = _make_collection_mock()
    docs: list[str] = []
    real_upsert = collection.upsert.side_effect

    def upsert(ids, documents, metadatas, **rest):
        docs.extend(documents)
        return real_upsert(ids, documents, metadatas)

    collection.upsert.side_effect = upsert
    driver, _ = _make_neo4j_mock()
    seen_by_enrichment: list[str] = []
    with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
         patch("app.services.ingestion.get_neo4j", return_value=driver), \
         patch("app.services.ingestion.get_chroma") as chroma, \
         patch("app.services.ingestion.graph") as graph, \
         patch("app.services.ingestion.ai_categorize",
               side_effect=lambda text, *a, **k: seen_by_enrichment.append(text) or {}):
        chroma.return_value.get_or_create_collection.return_value = collection
        graph.find_artifact_by_filename.return_value = None
        graph.find_artifact_by_external_id.return_value = None
        graph.find_artifact_by_source_path.return_value = None
        graph.create_artifact.return_value = None
        graph.discover_relationships.return_value = 0
        graph.add_writer.return_value = True
        result = ingest_content(text, domain="general", metadata={"filename": "n.txt"}, skip_quality=True, **kw)
        return result, docs, seen_by_enrichment, graph


def test_stored_chunks_carry_tokens_not_values(span_store_env):
    result, docs, enriched, graph = _ingest(TEXT)
    assert result["status"] == "success"
    assert docs and all(SSN not in d for d in docs)
    assert any("[ssn ••••6789 s_" in d for d in docs)
    assert enriched and all(SSN not in t for t in enriched)
    assert SSN not in repr(graph.create_artifact.call_args)
    # The detector proposes no candidates: the address is ordinary.
    assert result["spans"] == {"masked": 1, "candidates": 0}
    assert span_store_env.open_candidates() == []
    assert span_store_env.stats()["definite"]["by_kind"] == {"ssn": 1}


def test_pre_chunked_text_is_masked(span_store_env):
    chunks = [{"text": f"SSN {SSN}", "metadata": {}}, {"text": "plain", "metadata": {}}]
    result, docs, _, _ = _ingest(f"SSN {SSN} plain", pre_chunked=chunks)
    assert result["status"] == "success"
    assert docs and all(SSN not in d for d in docs)


def test_value_is_kept_before_the_text_is_written(span_store_env):
    import sqlite3

    from core.privacy.store import stored_span_id

    def fail(*a, **k):
        raise RuntimeError("chroma down")

    with patch("app.services.ingestion._ingest_content", side_effect=fail):
        try:
            _ingest(TEXT)
        except RuntimeError:
            pass
    rows = sqlite3.connect(span_store_env.path).execute("SELECT span_id FROM spans").fetchall()
    assert rows == [(stored_span_id("ssn", SSN),)]


def test_without_a_store_nothing_is_masked_and_the_response_says_so(monkeypatch, tmp_path):
    from core.privacy.store import reset_span_store
    from tests.conftest import _seed_test_registry
    from utils.encryption import reset_encryptor

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CERID_ENCRYPTION_KEY", raising=False)
    reset_encryptor()
    reset_span_store()
    _seed_test_registry()
    try:
        result, _, _, _ = _ingest(TEXT)
    finally:
        reset_span_store()
        reset_encryptor()
    assert result["spans"] == {"masked": 0, "candidates": 0, "store": "unavailable", "enrichment": "held"}


def test_text_bearing_metadata_is_masked(span_store_env):
    from app.services.ingestion import ingest_content

    collection = _make_collection_mock()
    metas: list[dict] = []
    real_upsert = collection.upsert.side_effect

    def upsert(ids, documents, metadatas, **rest):
        metas.extend(metadatas)
        return real_upsert(ids, documents, metadatas)

    collection.upsert.side_effect = upsert
    driver, _ = _make_neo4j_mock()
    meta = {"filename": f"ssn-{SSN}.txt", "title": f"Form for {SSN}", "subject": "EIN 98-7654321",
            "summary": "card 4111 1111 1111 1111", "tags": "keep"}
    with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
         patch("app.services.ingestion.get_neo4j", return_value=driver), \
         patch("app.services.ingestion.get_chroma") as chroma, \
         patch("app.services.ingestion.graph") as graph, \
         patch("app.services.ingestion.ai_categorize", return_value={}):
        chroma.return_value.get_or_create_collection.return_value = collection
        graph.find_artifact_by_filename.return_value = None
        graph.find_artifact_by_external_id.return_value = None
        graph.find_artifact_by_source_path.return_value = None
        graph.add_writer.return_value = True
        graph.discover_relationships.return_value = 0
        result = ingest_content("plain body", domain="general", metadata=meta, skip_quality=True)
    assert result["status"] == "success"
    assert result["spans"]["masked"] == 3  # distinct values: the SSN appears twice
    stored = repr(metas) + repr(graph.create_artifact.call_args)
    for value in (SSN, "98-7654321", "4111 1111 1111 1111"):
        assert value not in stored
    assert metas and metas[0]["filename"].startswith("ssn-[ssn ••••6789 s_")
    assert "keep" in stored
