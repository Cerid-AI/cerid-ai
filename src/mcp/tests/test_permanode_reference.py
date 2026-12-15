# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Permanode citation: privileged id, second offer, reference route, path checks."""

from __future__ import annotations

import hashlib
import inspect
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.db.neo4j.artifacts import find_artifact_by_filename
from app.routers.sdk import router
from app.services.ingestion import cite_reference, ingest_content, require_permanode_id, validate_file_path
from config.features import ENABLE_INTELLIGENT_ASSEMBLY
from core.agents.query_agent import FILE_NO_LONGER_CURRENT, _format_chroma_result, assemble_context
from core.retrieval.context_assembler import intelligent_assemble

PID = "a" * 32
OTHER = "b" * 32
HOUSE = "/Users/someone/Documents/secret.txt"
SETTINGS = Path(__file__).resolve().parents[1] / "config" / "settings.py"
ADMIT = {"sensitivity": "ordinary", "decision": "admit", "reason": "kept"}


_CITATION = ("permanode_id", "reference_state", "sensitivity")


def _property_writes(mock_graph: MagicMock) -> list[dict]:
    """Citation fields the graph was given: at create, then by property write."""
    writes = []
    for call in mock_graph.create_artifact.call_args_list:
        if call.kwargs.get("permanode_id"):
            writes.append({k: call.kwargs[k] for k in _CITATION if call.kwargs.get(k)})
    for call in mock_graph.set_artifact_properties.call_args_list:
        props = call.kwargs.get("properties")
        if props is None and len(call.args) >= 3:
            props = call.args[2]
        if isinstance(props, dict):
            writes.append(props)
    return writes


def _graph_ready(mock_graph: MagicMock) -> None:
    mock_graph.find_artifact_by_permanode_id.return_value = None
    mock_graph.find_artifact_by_filename.return_value = None
    mock_graph.create_artifact.return_value = None
    mock_graph.discover_relationships.return_value = 0


def _stores():
    collection = MagicMock()
    chroma = MagicMock()
    chroma.get_or_create_collection.return_value = collection
    driver = MagicMock()
    session = MagicMock()
    driver.session.return_value.__enter__ = MagicMock(return_value=session)
    driver.session.return_value.__exit__ = MagicMock(return_value=False)
    session.run.return_value.single.return_value = None
    return collection, chroma, driver


@contextmanager
def _held(citation: dict | None):
    """The route's artifact lookup, answering ``citation``."""
    app = FastAPI()
    app.include_router(router)
    with patch("app.deps.get_neo4j", return_value=MagicMock()), \
         patch("app.db.neo4j.get_artifact_citation", return_value=citation) as lookup:
        yield TestClient(app), lookup


class TestPermanodePrivilege:
    @patch("app.services.ingestion.get_redis", return_value=MagicMock())
    @patch("app.services.ingestion.get_neo4j")
    @patch("app.services.ingestion.get_chroma")
    def test_metadata_cannot_set_the_id_or_a_household_path(self, mock_chroma, mock_neo4j, mock_redis):
        collection, chroma, driver = _stores()
        mock_chroma.return_value = chroma
        mock_neo4j.return_value = driver
        with patch("app.services.ingestion.graph") as mock_graph:
            _graph_ready(mock_graph)
            result = ingest_content(
                "fresh extracted text",
                domain="general",
                metadata={
                    "permanode_id": OTHER,
                    "source_path": HOUSE,
                    "household_path": HOUSE,
                    "file_path": HOUSE,
                    "path": HOUSE,
                    "reference_state": "gone",
                    "sensitivity": "credential",
                    "claim_id": "9",
                    "cited_at": "2020-01-01T00:00:00Z",
                },
                permanode_id=PID,
                enrich=False,
                skip_quality=True,
                **ADMIT,
            )
        assert result["status"] == "success"
        assert result["artifact_id"] == hashlib.sha256(b"fresh extracted text").hexdigest()
        assert result["artifact_id"] != PID
        writes = _property_writes(mock_graph)
        citation = next(props for props in writes if props.get("permanode_id") == PID)
        assert citation["reference_state"] == "current"
        assert citation["sensitivity"] == "ordinary"
        assert "source_path" not in citation
        assert "household_path" not in citation
        assert "claim_id" not in citation
        blob = str(collection.upsert.call_args.kwargs["metadatas"])
        assert OTHER not in blob
        assert HOUSE not in blob
        assert "credential" not in blob
        assert "ordinary" in blob
        assert PID in blob
        assert "current" in blob

    def test_a_bad_id_is_rejected_before_a_write(self):
        with patch("app.services.ingestion.get_chroma") as chroma, \
             patch("app.services.ingestion.get_neo4j") as neo4j:
            with pytest.raises(ValueError, match="32 lowercase hex"):
                ingest_content("text", domain="general", permanode_id="A" * 32, enrich=False)
        chroma.assert_not_called()
        neo4j.assert_not_called()

    def test_require_permanode_id_accepts_32_lowercase_hex(self):
        assert require_permanode_id(PID) == PID


class TestSecondOffer:
    @patch("app.services.ingestion.get_redis", return_value=MagicMock())
    @patch("app.services.ingestion.get_neo4j")
    @patch("app.services.ingestion.get_chroma")
    def test_same_id_returns_the_held_artifact_including_gone(self, mock_chroma, mock_neo4j, mock_redis):
        collection, chroma, driver = _stores()
        mock_chroma.return_value = chroma
        mock_neo4j.return_value = driver
        with patch("app.services.ingestion.graph") as mock_graph, \
             patch("app.services.ingestion.note_source_path") as note:
            mock_graph.find_artifact_by_permanode_id.return_value = {
                "id": "art-held",
                "filename": "note.txt",
                "domain": "general",
                "content_hash": "old",
                "reference_state": "gone",
            }
            result = ingest_content(
                "different extracted text",
                domain="general",
                metadata={"source_path": HOUSE, "filename": "moved.txt"},
                source_path="/archive/moved.txt",
                permanode_id=PID,
                enrich=False,
                skip_quality=True,
            )
        assert result["status"] == "duplicate"
        assert result["artifact_id"] == "art-held"
        assert result["permanode_id"] == PID
        assert result["chunks"] == 0
        collection.upsert.assert_not_called()
        mock_graph.set_artifact_properties.assert_not_called()
        note.assert_not_called()
        chroma.get_or_create_collection.assert_not_called()

    def test_the_lookup_includes_a_gone_reference(self):
        from app.db.neo4j.artifacts import find_artifact_by_permanode_id

        body = inspect.getsource(find_artifact_by_permanode_id).split('"""', 2)[-1]
        assert "WHERE" not in body

    @patch("app.services.ingestion.get_redis", return_value=MagicMock())
    @patch("app.services.ingestion.get_neo4j")
    @patch("app.services.ingestion.get_chroma")
    def test_same_text_keeps_the_id_already_stored(self, mock_chroma, mock_neo4j, mock_redis):
        collection, chroma, driver = _stores()
        mock_chroma.return_value = chroma
        mock_neo4j.return_value = driver
        driver.session.return_value.__enter__.return_value.run.return_value.single.return_value = {
            "id": "existing-id",
            "filename": "existing.txt",
            "domain": "general",
        }
        with patch("app.services.ingestion.graph") as mock_graph, \
             patch("app.services.ingestion.note_source_path") as note:
            mock_graph.find_artifact_by_permanode_id.return_value = None
            mock_graph.get_artifact_citation.return_value = {
                "id": "existing-id",
                "domain": "general",
                "permanode_id": OTHER,
                "reference_state": "current",
            }
            result = ingest_content(
                "already stored text",
                domain="general",
                metadata={"source_path": HOUSE},
                source_path=HOUSE,
                permanode_id=PID,
                enrich=False,
                skip_quality=True,
                **ADMIT,
            )
        assert result["status"] == "duplicate"
        assert result["artifact_id"] == "existing-id"
        assert result["permanode_id"] == OTHER
        assert result["chunks"] == 0
        mock_graph.set_artifact_properties.assert_not_called()
        collection.upsert.assert_not_called()
        collection.delete.assert_not_called()
        note.assert_not_called()

    @patch("app.services.ingestion.get_redis", return_value=MagicMock())
    @patch("app.services.ingestion.get_neo4j")
    @patch("app.services.ingestion.get_chroma")
    def test_first_offer_onto_existing_text_stores_the_id_without_a_path(self, mock_chroma, mock_neo4j, mock_redis):
        collection, chroma, driver = _stores()
        collection.get.return_value = {
            "ids": ["c1"],
            "metadatas": [{"artifact_id": "existing-id"}],
            "embeddings": [[0.1, 0.2]],
        }
        mock_chroma.return_value = chroma
        mock_neo4j.return_value = driver
        driver.session.return_value.__enter__.return_value.run.return_value.single.return_value = {
            "id": "existing-id",
            "filename": "existing.txt",
            "domain": "general",
        }
        with patch("app.services.ingestion.graph") as mock_graph, \
             patch("app.services.ingestion.note_source_path") as note:
            mock_graph.find_artifact_by_permanode_id.return_value = None
            mock_graph.get_artifact_citation.return_value = {
                "id": "existing-id",
                "domain": "general",
                "permanode_id": "",
                "reference_state": "",
            }
            mock_graph.bind_permanode_id.return_value = PID
            result = ingest_content(
                "already stored text",
                domain="general",
                metadata={"source_path": HOUSE},
                source_path=HOUSE,
                permanode_id=PID,
                enrich=False,
                skip_quality=True,
                **ADMIT,
            )
        assert result == {
            "status": "duplicate",
            "artifact_id": "existing-id",
            "domain": "general",
            "chunks": 0,
            "timestamp": result["timestamp"],
            "duplicate_of": "existing.txt",
            "permanode_id": PID,
            "spans": result["spans"],
        }
        assert _property_writes(mock_graph) == [{
            "permanode_id": PID,
            "reference_state": "current",
            "sensitivity": "ordinary",
        }]
        collection.upsert.assert_not_called()
        collection.delete.assert_not_called()
        assert collection.update.call_args.kwargs["embeddings"] == [[0.1, 0.2]]
        note.assert_not_called()


class TestReferenceRoute:
    def test_cite_reference_sets_the_three_fields_and_does_not_forget(self):
        collection = MagicMock()
        collection.get.return_value = {
            "ids": ["c1"],
            "metadatas": [{"artifact_id": "art", "reference_state": "current"}],
            "embeddings": [[0.1, 0.2]],
            "documents": ["extracted text"],
        }
        chroma = MagicMock()
        chroma.get_or_create_collection.return_value = collection
        with patch("app.services.ingestion.graph") as mock_graph, \
             patch("app.services.ingestion.get_neo4j", return_value=MagicMock()), \
             patch("app.services.ingestion.get_chroma", return_value=chroma), \
             patch("app.services.forget.engine.forget_permanently") as forget:
            mock_graph.get_artifact_citation.return_value = {
                "id": "art",
                "domain": "general",
                "permanode_id": PID,
                "reference_state": "current",
            }
            result = cite_reference(
                "art",
                reference_state="gone",
                claim_id="42",
                cited_at="2026-12-04T15:00:00+00:00",
            )
        assert result == {
            "artifact_id": "art",
            "reference_state": "gone",
            "claim_id": "42",
            "cited_at": "2026-12-04T15:00:00+00:00",
            "permanode_id": PID,
        }
        props = _property_writes(mock_graph)[0]
        assert props == {
            "reference_state": "gone",
            "claim_id": "42",
            "cited_at": "2026-12-04T15:00:00+00:00",
        }
        assert "source_path" not in props
        collection.delete.assert_not_called()
        collection.upsert.assert_not_called()
        update = collection.update.call_args.kwargs
        assert update["ids"] == ["c1"]
        assert update["embeddings"] == [[0.1, 0.2]]
        assert update["metadatas"][0]["reference_state"] == "gone"
        assert update["metadatas"][0]["claim_id"] == "42"
        assert "documents" not in update
        forget.assert_not_called()

    def test_an_omitted_time_is_recorded(self):
        with patch("app.services.ingestion.graph") as mock_graph, \
             patch("app.services.ingestion.get_neo4j", return_value=MagicMock()), \
             patch("app.services.ingestion.get_chroma") as chroma, \
             patch("app.services.ingestion.utcnow_iso", return_value="2026-12-04T00:00:00Z"):
            mock_graph.get_artifact_citation.return_value = {
                "id": "art", "domain": "", "permanode_id": "", "reference_state": "current",
            }
            result = cite_reference("art", reference_state="gone", claim_id="7")
        assert result["cited_at"] == "2026-12-04T00:00:00Z"
        chroma.assert_not_called()

    def test_a_missing_artifact_is_not_found(self):
        with patch("app.services.ingestion.graph") as mock_graph, \
             patch("app.services.ingestion.get_neo4j", return_value=MagicMock()):
            mock_graph.get_artifact_citation.return_value = None
            with pytest.raises(LookupError):
                cite_reference("missing", reference_state="gone", claim_id="1")
        mock_graph.set_artifact_properties.assert_not_called()

    def test_the_route_and_the_service_do_not_call_forget(self):
        from app.routers import sdk

        assert "forget_permanently" not in inspect.getsource(sdk.sdk_cite_reference)
        assert "forget_permanently" not in inspect.getsource(cite_reference)

    def test_only_cerid_anneal_may_cite(self):
        body = {"reference_state": "gone", "claim_id": "42", "cited_at": "2026-12-04T15:00:00Z"}
        with _held(None) as (client, lookup), \
             patch("app.routers.sdk.cite_reference") as cite, \
             patch("app.services.forget.engine.forget_permanently") as forget:
            denied = client.post("/sdk/v1/artifacts/art/reference", json=body, headers={"x-client-id": "gui"})
            missing = client.post(
                "/sdk/v1/artifacts/art/reference",
                json=body,
                headers={"x-client-id": "cerid-anneal"},
            )
        assert denied.status_code == 403
        assert missing.status_code == 404
        lookup.assert_called_once()
        cite.assert_not_called()
        forget.assert_not_called()

    def test_cerid_anneal_posts_the_citation(self):
        cited = {
            "artifact_id": "art",
            "reference_state": "gone",
            "claim_id": "42",
            "cited_at": "2026-12-04T15:00:00Z",
            "permanode_id": PID,
        }
        with _held({"id": "art", "domain": "general", "permanode_id": PID}) as (client, _lookup), \
             patch("app.routers.sdk.cite_reference", return_value=cited) as cite:
            resp = client.post(
                "/sdk/v1/artifacts/art/reference",
                json={"reference_state": "gone", "claim_id": 42},
                headers={"x-client-id": "cerid-anneal"},
            )
        assert resp.status_code == 200
        assert resp.json()["reference_state"] == "gone"
        assert resp.json()["claim_id"] == "42"
        assert cite.call_args.kwargs["claim_id"] == "42"
        assert cite.call_args.kwargs["reference_state"] == "gone"

    def test_current_is_not_a_citation(self):
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        resp = client.post(
            "/sdk/v1/artifacts/art/reference",
            json={"reference_state": "current", "claim_id": "1"},
            headers={"x-client-id": "cerid-anneal"},
        )
        assert resp.status_code == 422

    def test_an_artifact_outside_the_writable_domains_is_403(self):
        with _held({"id": "art", "domain": "trading", "permanode_id": PID}) as (client, _lookup), \
             patch("app.routers.sdk.cite_reference") as cite:
            resp = client.post(
                "/sdk/v1/artifacts/art/reference",
                json={"reference_state": "gone", "claim_id": "1"},
                headers={"x-client-id": "cerid-anneal"},
            )
        assert resp.status_code == 403
        assert resp.json()["detail"]["retrieval_reason"] == "consumer_domain_restricted"
        cite.assert_not_called()

    def test_an_artifact_without_a_permanode_id_is_409(self):
        with _held({"id": "art", "domain": "general", "permanode_id": ""}) as (client, _lookup), \
             patch("app.routers.sdk.cite_reference") as cite:
            resp = client.post(
                "/sdk/v1/artifacts/art/reference",
                json={"reference_state": "gone", "claim_id": "1"},
                headers={"x-client-id": "cerid-anneal"},
            )
        assert resp.status_code == 409
        cite.assert_not_called()

    def test_a_key_pii_artifact_with_an_id_is_cited(self):
        """key_pii is write-only for cerid-anneal: it may cite what it cannot read."""
        cited = {
            "artifact_id": "art", "reference_state": "gone", "claim_id": "1",
            "cited_at": "2026-12-05T00:00:00Z", "permanode_id": PID,
        }
        with _held({"id": "art", "domain": "key_pii", "permanode_id": PID}) as (client, _lookup), \
             patch("app.routers.sdk.cite_reference", return_value=cited) as cite:
            resp = client.post(
                "/sdk/v1/artifacts/art/reference",
                json={"reference_state": "gone", "claim_id": "1"},
                headers={"x-client-id": "cerid-anneal"},
            )
        assert resp.status_code == 200, resp.text
        cite.assert_called_once()


class TestCitationStillRetrieves:
    def test_a_gone_reference_is_cited_and_still_returned(self):
        gone = {
            "content": "extracted text",
            "relevance": 0.9,
            "artifact_id": "a",
            "filename": "n",
            "domain": "general",
            "chunk_index": 0,
            "reference_state": "gone",
        }
        current = {**gone, "artifact_id": "b", "content": "still here", "reference_state": "current"}
        context, sources, _ = assemble_context([gone, current], max_chars=10000)
        by_id = {row["artifact_id"]: row for row in sources}
        assert set(by_id) == {"a", "b"}
        assert by_id["a"]["citation"] == FILE_NO_LONGER_CURRENT
        assert "citation" not in by_id["b"]
        assert FILE_NO_LONGER_CURRENT in context
        assert "extracted text" in context

    def test_intelligent_assembly_cites_a_gone_reference_with_the_flag_on(self):
        assert ENABLE_INTELLIGENT_ASSEMBLY is True
        gone = {
            "content": "extracted text",
            "relevance": 0.9,
            "artifact_id": "a",
            "filename": "n",
            "domain": "general",
            "chunk_index": 0,
            "reference_state": "gone",
            "history": [{"valid_to": "2026-01-01", "value": "an earlier wording"}],
        }
        current = {**gone, "artifact_id": "b", "content": "still here", "reference_state": "current", "history": []}
        context, sources, _ = intelligent_assemble(
            [gone, current], "extracted text still here", max_chars=10000,
        )
        by_id = {row["artifact_id"]: row for row in sources}
        assert set(by_id) == {"a", "b"}
        assert by_id["a"]["citation"] == FILE_NO_LONGER_CURRENT
        assert by_id["a"]["content"].endswith(FILE_NO_LONGER_CURRENT)
        assert "citation" not in by_id["b"]
        assert not str(by_id["b"]["content"]).endswith(FILE_NO_LONGER_CURRENT)
        assert FILE_NO_LONGER_CURRENT in context
        assert "extracted text" in context
        assert "Earlier versions" in context
        assert context.index("Earlier versions") < context.index(FILE_NO_LONGER_CURRENT)

    def test_format_projects_the_state_out_of_custom_metadata(self):
        result = _format_chroma_result(
            content="extracted text",
            relevance=0.9,
            chunk_id="c1",
            domain="general",
            metadata={
                "artifact_id": "a",
                "reference_state": "gone",
                "permanode_id": PID,
                "kind": "note",
            },
        )
        assert result["reference_state"] == "gone"
        assert result["permanode_id"] == PID
        assert "reference_state" not in result["metadata"]
        assert "permanode_id" not in result["metadata"]
        assert result["metadata"]["kind"] == "note"


class TestNewPermanodeDoesNotReingest:
    def test_a_new_id_with_new_text_is_a_new_artifact(self):
        collection, chroma, driver = _stores()
        prev = {
            "id": "old-artifact",
            "content_hash": "old-hash",
            "chunk_ids": "[]",
            "permanode_id": OTHER,
            "reference_state": "gone",
            "claim_id": "7",
            "cited_at": "2026-12-01T00:00:00+00:00",
        }
        with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
             patch("app.services.ingestion.get_neo4j", return_value=driver), \
             patch("app.services.ingestion.get_chroma", return_value=chroma), \
             patch("app.services.ingestion.graph") as mock_graph:
            _graph_ready(mock_graph)
            mock_graph.find_artifact_by_external_id.return_value = prev
            mock_graph.find_artifact_by_source_path.return_value = prev
            mock_graph.find_artifact_by_filename.return_value = prev
            result = ingest_content(
                "new extracted text",
                domain="general",
                metadata={
                    "filename": "note.txt",
                    "external_id": "ext-1",
                    "source_kind": "archive",
                },
                source_path="/archive/coding/note.txt",
                permanode_id=PID,
                enrich=False,
                skip_quality=True,
                **ADMIT,
            )
        assert result["status"] == "success"
        mock_graph.find_artifact_by_external_id.assert_not_called()
        mock_graph.find_artifact_by_source_path.assert_not_called()
        mock_graph.find_artifact_by_filename.assert_not_called()
        mock_graph.update_artifact.assert_not_called()
        mock_graph.create_artifact.assert_called_once()
        stored = [props for props in _property_writes(mock_graph) if props.get("permanode_id") == PID]
        assert stored
        assert stored[0]["reference_state"] == "current"
        assert stored[0]["sensitivity"] == "ordinary"
        metas = collection.upsert.call_args.kwargs["metadatas"]
        assert metas
        assert all(
            row["permanode_id"] == PID
            and row["reference_state"] == "current"
            and row["sensitivity"] == "ordinary"
            for row in metas
        )

    def test_reingest_copies_the_citation_onto_new_chunks(self):
        collection, chroma, driver = _stores()
        prev = {
            "id": "old-artifact",
            "content_hash": "old-hash",
            "chunk_ids": "[]",
            "permanode_id": PID,
            "reference_state": "gone",
            "claim_id": "7",
            "cited_at": "2026-12-01T00:00:00+00:00",
        }
        with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
             patch("app.services.ingestion.get_neo4j", return_value=driver), \
             patch("app.services.ingestion.get_chroma", return_value=chroma), \
             patch("app.services.ingestion.graph") as mock_graph:
            mock_graph.find_artifact_by_filename.return_value = prev
            mock_graph.update_artifact.return_value = None
            result = ingest_content(
                "edited extracted text",
                domain="general",
                metadata={"filename": "note.txt"},
                enrich=False,
                skip_quality=True,
            )
        assert result["status"] == "updated"
        assert result["artifact_id"] == "old-artifact"
        mock_graph.create_artifact.assert_not_called()
        metas = collection.upsert.call_args.kwargs["metadatas"]
        assert metas
        for row in metas:
            assert row["permanode_id"] == PID
            assert row["reference_state"] == "gone"
            assert row["claim_id"] == "7"
            assert row["cited_at"] == "2026-12-01T00:00:00+00:00"
        assert "edited extracted text" in collection.upsert.call_args.kwargs["documents"][0]

    def test_filename_lookup_returns_the_citation_fields(self):
        fields = {
            "id": "old",
            "content_hash": "h",
            "chunk_ids": "[]",
            "version": 1,
            "versions": "[]",
            "ingested_at": "t",
            "source_path": None,
            "permanode_id": PID,
            "reference_state": "gone",
            "claim_id": "7",
            "cited_at": "2026-12-04T00:00:00+00:00",
        }
        record = MagicMock()
        record.get = lambda key, default=None: fields.get(key, default)
        session = MagicMock()
        session.run.return_value.single.return_value = record
        driver = MagicMock()
        driver.session.return_value.__enter__.return_value = session
        found = find_artifact_by_filename(driver, "note.txt", "general")
        assert found["permanode_id"] == PID
        assert found["reference_state"] == "gone"
        assert found["claim_id"] == "7"
        assert found["cited_at"] == "2026-12-04T00:00:00+00:00"
        assert "a.reference_state AS reference_state" in session.run.call_args.args[0]


class TestUnchangedPaths:
    def test_validate_file_path_still_rejects_a_household_path(self, tmp_path):
        archive = tmp_path / "archive"
        archive.mkdir()
        inside = archive / "coding" / "note.txt"
        inside.parent.mkdir()
        inside.write_text("text")
        with patch("config.ARCHIVE_PATH", str(archive)):
            assert validate_file_path(str(inside)) == inside.resolve()
            with pytest.raises(ValueError, match="outside the allowed archive"):
                validate_file_path(HOUSE)

    def test_source_path_parameter_is_still_what_is_stored(self):
        collection, chroma, driver = _stores()
        archive_path = "/archive/coding/note.txt"
        with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
             patch("app.services.ingestion.get_neo4j", return_value=driver), \
             patch("app.services.ingestion.get_chroma", return_value=chroma), \
             patch("app.services.ingestion.graph") as mock_graph:
            _graph_ready(mock_graph)
            ingest_content(
                "archive text",
                domain="general",
                metadata={"source_path": HOUSE},
                source_path=archive_path,
                enrich=False,
                skip_quality=True,
            )
        stored = [props["source_path"] for props in _property_writes(mock_graph) if "source_path" in props]
        assert stored == [archive_path]
        blob = str(collection.upsert.call_args.kwargs["metadatas"])
        assert archive_path in blob
        assert HOUSE not in blob

    def test_storage_mode_archive_path_and_email_poll_defaults_stay(self):
        text = SETTINGS.read_text()
        assert 'STORAGE_MODE = os.getenv("CERID_STORAGE_MODE", "extract_only")' in text
        assert 'ARCHIVE_PATH = os.getenv("ARCHIVE_PATH", "/archive")' in text
        assert 'SCHEDULE_EMAIL_POLL = os.getenv("SCHEDULE_EMAIL_POLL", "*/15 * * * *")' in text


class TestSdkIngestPrivilege:
    def test_only_cerid_anneal_forwards_the_id(self):
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        body = {
            "content": "extracted",
            "domain": "anneal_lessons",
            "permanode_id": PID,
            "metadata": {"permanode_id": OTHER, "source_path": HOUSE, "title": "note"},
        }
        with patch("app.routers.sdk.ingest_content", return_value={"status": "ok"}) as ingest:
            anneal = client.post("/sdk/v1/ingest", json=body, headers={"x-client-id": "cerid-anneal"})
            finance = client.post(
                "/sdk/v1/ingest",
                json={**body, "domain": "finance"},
                headers={"x-client-id": "cerid-finance"},
            )
        assert anneal.status_code == 200
        assert finance.status_code == 403
        assert ingest.call_count == 1
        anneal_call = ingest.call_args_list[0].kwargs
        assert anneal_call["permanode_id"] == PID
        assert "permanode_id" not in anneal_call["metadata"]
        assert "source_path" not in anneal_call["metadata"]
        assert anneal_call["metadata"]["title"] == "note"

    def test_a_bad_id_from_cerid_anneal_is_422(self):
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        with patch("app.routers.sdk.ingest_content") as ingest:
            resp = client.post(
                "/sdk/v1/ingest",
                json={"content": "extracted", "domain": "anneal_lessons", "permanode_id": "not-an-id"},
                headers={"x-client-id": "cerid-anneal"},
            )
        assert resp.status_code == 422
        ingest.assert_not_called()
