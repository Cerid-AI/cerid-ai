# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""A permanode document is the extracted text. The path is not stored."""

from __future__ import annotations

import io

import pytest

from tests.test_permanode_decision import BODY, PID, _assert_admitted, _open

SENTENCE = "The probe sentence is visible."


@pytest.fixture(autouse=True)
def _pinned_serving_embedder(monkeypatch):
    """Chunk writes are refused unless nomic serves; the code default is not nomic."""
    import config as _config
    from core.utils import embeddings as _emb

    monkeypatch.setattr(_config, "EMBEDDING_MODEL", "nomic-ai/nomic-embed-text-v1.5")
    _emb._reset_serving_version_cache_for_testing()
    yield
    _emb._reset_serving_version_cache_for_testing()


def test_a_text_file_posts_its_text_without_a_path():
    from app.services.document_bytes import ingest_document_bytes

    with _open() as (collection, _chroma, mock_graph, _mock_chroma, _chunked):
        result = ingest_document_bytes(
            "probe.txt",
            SENTENCE.encode(),
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
        )
    _assert_admitted(result, collection, mock_graph, "general", "ordinary", SENTENCE)
    metas = collection.upsert.call_args.kwargs["metadatas"]
    blob = str(metas)
    assert "source_path" not in blob
    assert "/Volumes/" not in blob
    assert "/tmp" not in blob


def test_extract_candidate_metadata_reaches_ingest_content():
    from unittest.mock import patch

    from app.services.document_bytes import ingest_document_bytes

    with patch(
        "app.services.document_bytes.ingest_content",
        return_value={"status": "success", "chunks": 1, "domain": "general"},
    ) as ingest:
        ingest_document_bytes(
            "probe.txt",
            SENTENCE.encode(),
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
            client_source="desktop",
        )
    assert ingest.call_args.kwargs["metadata"] == {
        "filename": "probe.txt",
        "file_type": "txt",
        "client_source": "desktop",
    }


def test_whitespace_posts_nothing():
    from app.services.document_bytes import ingest_document_bytes

    with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
        result = ingest_document_bytes(
            "probe.txt",
            b"  \n\t",
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
        )
    assert result["status"] == "skipped"
    assert result["reason"] == "empty"
    assert result["chunks"] == 0
    collection.upsert.assert_not_called()
    mock_graph.create_artifact.assert_not_called()
    mock_chroma.assert_not_called()
    chunked.assert_not_called()


def test_a_directory_in_the_name_is_refused():
    from app.services.document_bytes import ingest_document_bytes

    with pytest.raises(ValueError, match="basename"):
        ingest_document_bytes(
            "/Volumes/Level_3a/secret.txt",
            SENTENCE.encode(),
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
        )


def test_an_unsupported_extension_is_refused():
    from app.services.document_bytes import ingest_document_bytes

    with pytest.raises(ValueError, match="unsupported"):
        ingest_document_bytes(
            "archive.toast",
            b"\xd0\xcf\x11\xe0",
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
        )


def test_a_docx_posts_the_paragraph_and_not_the_zip():
    import docx

    from app.services.document_bytes import ingest_document_bytes

    document = docx.Document()
    document.add_paragraph(SENTENCE)
    buf = io.BytesIO()
    document.save(buf)
    with _open() as (collection, _chroma, mock_graph, _mock_chroma, _chunked):
        result = ingest_document_bytes(
            "probe.docx",
            buf.getvalue(),
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
        )
    _assert_admitted(result, collection, mock_graph, "general", "ordinary", SENTENCE)
    documents = collection.upsert.call_args.kwargs["documents"]
    assert all("[Content_Types]" not in doc for doc in documents)
    assert all("word/document.xml" not in doc for doc in documents)


def test_an_rtf_file_posts_its_text():
    from app.services.document_bytes import ingest_document_bytes

    data = b"{\\rtf1\\ansi The probe sentence is visible.}"
    with _open() as (collection, _chroma, mock_graph, _mock_chroma, _chunked):
        result = ingest_document_bytes(
            "probe.rtf",
            data,
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
        )
    _assert_admitted(result, collection, mock_graph, "general", "ordinary", SENTENCE)


def test_an_eml_posts_the_message_body():
    from app.services.document_bytes import ingest_document_bytes

    data = (
        b"From: a@b.test\r\nSubject: probe\r\nTo: c@d.test\r\n"
        b"\r\nThe probe sentence is visible.\r\n"
    )
    with _open() as (collection, _chroma, mock_graph, _mock_chroma, _chunked):
        result = ingest_document_bytes(
            "probe.eml",
            data,
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
        )
    _assert_admitted(result, collection, mock_graph, "general", "ordinary", SENTENCE)


def test_a_document_without_a_verdict_is_refused():
    from app.services.document_bytes import ingest_document_bytes

    with pytest.raises(ValueError, match="verdict"):
        ingest_document_bytes(
            "probe.txt",
            SENTENCE.encode(),
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="",
        )


def test_catalog_only_stores_nothing():
    from app.services.document_bytes import ingest_document_bytes

    with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
        result = ingest_document_bytes(
            "probe.epub",
            b"book text that must not be stored",
            domain="general",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="catalog-only",
        )
    assert result["status"] == "skipped"
    assert result["reason"] == "verdict"
    collection.upsert.assert_not_called()
    mock_graph.create_artifact.assert_not_called()
    mock_chroma.assert_not_called()
    chunked.assert_not_called()


def test_link_media_stores_the_permanode_and_not_the_package():
    from app.services.document_bytes import ingest_document_bytes

    with _open() as (collection, _chroma, mock_graph, _mock_chroma, _chunked):
        result = ingest_document_bytes(
            "package.epub",
            b"book text that must not be stored",
            domain="media",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="link-media",
            verdict="link-media",
            title="A title",
        )
    _assert_admitted(result, collection, mock_graph, "media", "ordinary", f"permanode {PID}")
    documents = collection.upsert.call_args.kwargs["documents"]
    assert all("book text" not in doc for doc in documents)
    assert all("package.epub" not in doc for doc in documents)
    assert any("A title" in doc for doc in documents)


def test_ordinary_media_without_link_media_is_refused():
    from app.services.document_bytes import ingest_document_bytes

    with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
        result = ingest_document_bytes(
            "probe.txt",
            SENTENCE.encode(),
            domain="media",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
        )
    assert result["status"] == "skipped"
    assert result["reason"] == "class"
    collection.upsert.assert_not_called()
    mock_graph.create_artifact.assert_not_called()
    mock_chroma.assert_not_called()
    chunked.assert_not_called()


def test_ordinary_inbox_is_still_refused():
    from app.services.document_bytes import ingest_document_bytes

    with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
        result = ingest_document_bytes(
            "probe.txt",
            BODY.encode(),
            domain="inbox",
            permanode_id=PID,
            sensitivity="ordinary",
            decision="admit",
            reason="probe",
            verdict="extract-candidate",
        )
    assert result["status"] == "skipped"
    assert result["reason"] == "class"
    collection.upsert.assert_not_called()
    mock_graph.create_artifact.assert_not_called()
    mock_chroma.assert_not_called()
    chunked.assert_not_called()


def test_a_duplicate_in_an_unreadable_domain_is_not_named():
    from unittest.mock import patch

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.routers.sdk import router

    app = FastAPI()
    app.include_router(router)
    duplicate = {
        "status": "duplicate",
        "artifact_id": "owner-artifact",
        "domain": "general",
        "chunks": 0,
        "duplicate_of": "owner-secret-name.txt",
    }
    with patch("app.services.document_bytes.ingest_document_bytes", return_value=duplicate):
        resp = TestClient(app).post(
            "/sdk/v1/ingest/document",
            files={"file": ("probe.txt", io.BytesIO(SENTENCE.encode()), "text/plain")},
            data={
                "domain": "general",
                "permanode_id": PID,
                "sensitivity": "ordinary",
                "decision": "admit",
                "reason": "kept",
            },
            headers={"x-client-id": "cerid-anneal"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "duplicate"
    assert "domain" not in body
    assert "duplicate_of" not in body
    assert "owner-secret-name" not in resp.text
