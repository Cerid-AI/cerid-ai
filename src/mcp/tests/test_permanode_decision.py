# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Decision gate: a permanode ingest is chunked only on admit.

The gate reads the posted decision, class, reason, body, and domain. It does
not rewrite the domain, parse the reason, call a model, or store an id it
refused.
"""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.routers.sdk import router
from app.services.ingestion import _permanode_refusal, chunk_text, ingest_content

PID = "a" * 32
OTHER = "b" * 32
HOUSE = "/Users/someone/Documents/secret.txt"
BODY = "bounded text"


@pytest.fixture(autouse=True)
def _pinned_serving_embedder(monkeypatch):
    """Chunk writes are refused unless nomic serves; the code default is not nomic."""
    import config as _config
    from core.utils import embeddings as _emb

    monkeypatch.setattr(_config, "EMBEDDING_MODEL", "nomic-ai/nomic-embed-text-v1.5")
    _emb._reset_serving_version_cache_for_testing()
    yield
    _emb._reset_serving_version_cache_for_testing()


ADMIT = [
    ("ordinary", "general"),
    ("personal", "personal"),
    ("personal", "calendar"),
    ("personal", "inbox"),
    ("key_pii", "key_pii"),
]
OUTSIDE = [
    ("ordinary", "personal"),
    ("ordinary", "calendar"),
    ("ordinary", "inbox"),
    ("ordinary", "key_pii"),
    ("ordinary", "anneal_lessons"),
    ("personal", "general"),
    ("personal", "key_pii"),
    ("key_pii", "inbox"),
    ("key_pii", "personal"),
    ("key_pii", "general"),
]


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


def _graph_ready(mock_graph: MagicMock) -> None:
    mock_graph.find_artifact_by_permanode_id.return_value = None
    mock_graph.find_artifact_by_filename.return_value = None
    mock_graph.create_artifact.return_value = None
    mock_graph.discover_relationships.return_value = 0


def _track(mock_graph: MagicMock) -> dict[str, dict]:
    """Return an id only after a property write stored it."""
    held: dict[str, dict] = {}

    def _find(*args, **kwargs):
        pid = kwargs.get("permanode_id")
        if pid is None:
            pid = args[1] if len(args) > 1 else args[0]
        return held.get(pid)

    def _set(*args, **kwargs):
        properties = kwargs.get("properties")
        artifact_id = kwargs.get("artifact_id")
        if properties is None and len(args) >= 3:
            artifact_id = args[1]
            properties = args[2]
        pid = (properties or {}).get("permanode_id")
        if pid:
            held[pid] = {
                "id": artifact_id,
                "filename": "note",
                "domain": "general",
                "reference_state": (properties or {}).get("reference_state") or "current",
            }

    def _create(*args, **kwargs):
        if kwargs.get("permanode_id"):
            _set(artifact_id=kwargs["artifact_id"], properties={
                k: kwargs[k] for k in _CITATION if kwargs.get(k)
            })
        return kwargs.get("artifact_id")

    mock_graph.find_artifact_by_permanode_id.side_effect = _find
    mock_graph.set_artifact_properties.side_effect = _set
    mock_graph.create_artifact.side_effect = _create
    return held


@contextmanager
def _open():
    collection, chroma, driver = _stores()
    with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
         patch("app.services.ingestion.get_neo4j", return_value=driver), \
         patch("app.services.ingestion.get_chroma", return_value=chroma) as mock_chroma, \
         patch("app.services.ingestion.graph") as mock_graph, \
         patch("app.services.ingestion.config.ENABLE_CONTEXTUAL_CHUNKS", False), \
         patch("app.services.ingestion.parent_child_enabled", return_value=False), \
         patch("app.services.ingestion.chunk_text", wraps=chunk_text) as chunked:
        _graph_ready(mock_graph)
        yield collection, chroma, mock_graph, mock_chroma, chunked


def _assert_refused(result, collection, mock_graph, mock_chroma, chunked, code: str) -> None:
    assert result["status"] == "skipped"
    assert result["reason"] == code
    assert result["chunks"] == 0
    assert "permanode_id" not in result
    assert "artifact_id" not in result
    collection.upsert.assert_not_called()
    mock_graph.create_artifact.assert_not_called()
    mock_graph.set_artifact_properties.assert_not_called()
    mock_chroma.assert_not_called()
    chunked.assert_not_called()


def _assert_admitted(result, collection, mock_graph, domain: str, sensitivity: str, body: str) -> None:
    assert result["status"] == "success"
    assert result["domain"] == domain
    assert result["chunks"] >= 1
    documents = collection.upsert.call_args.kwargs["documents"]
    assert any(body in doc for doc in documents)
    metas = collection.upsert.call_args.kwargs["metadatas"]
    assert metas
    assert all(
        row["domain"] == domain
        and row["sensitivity"] == sensitivity
        and row["permanode_id"] == PID
        for row in metas
    )
    stored = [props for props in _property_writes(mock_graph) if props.get("permanode_id") == PID]
    assert stored
    assert stored[0]["sensitivity"] == sensitivity
    assert stored[0]["reference_state"] == "current"
    blob = str(metas) + str(stored)
    assert HOUSE not in blob
    assert "credential" not in blob


class TestAdmit:
    @pytest.mark.parametrize("sensitivity,domain", ADMIT)
    def test_admit_writes_a_chunk_and_the_posted_class(self, sensitivity, domain):
        with _open() as (collection, _chroma, mock_graph, _mock_chroma, chunked):
            result = ingest_content(
                BODY,
                domain=domain,
                permanode_id=PID,
                sensitivity=sensitivity,
                decision="admit",
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
        _assert_admitted(result, collection, mock_graph, domain, sensitivity, BODY)
        chunked.assert_called()


class TestRefusal:
    @pytest.mark.parametrize("decision", [None, "skip", "defer"])
    def test_a_missing_or_other_decision_stores_nothing(self, decision):
        with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
            result = ingest_content(
                BODY,
                domain="general",
                permanode_id=PID,
                sensitivity="ordinary",
                decision=decision,
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
        _assert_refused(result, collection, mock_graph, mock_chroma, chunked, "decision")

    @pytest.mark.parametrize("reason", ["", None])
    def test_an_empty_reason_stores_nothing(self, reason):
        with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
            result = ingest_content(
                BODY,
                domain="general",
                permanode_id=PID,
                sensitivity="ordinary",
                decision="admit",
                reason=reason,
                enrich=False,
                skip_quality=True,
            )
        _assert_refused(result, collection, mock_graph, mock_chroma, chunked, "reason")

    def test_an_empty_body_stores_nothing(self):
        with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
            result = ingest_content(
                "",
                domain="general",
                permanode_id=PID,
                sensitivity="ordinary",
                decision="admit",
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
        _assert_refused(result, collection, mock_graph, mock_chroma, chunked, "body")

    @pytest.mark.parametrize("domain", ["general", "key_pii"])
    def test_class_credential_stores_nothing(self, domain):
        with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
            result = ingest_content(
                BODY,
                domain=domain,
                permanode_id=PID,
                sensitivity="credential",
                decision="admit",
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
        _assert_refused(result, collection, mock_graph, mock_chroma, chunked, "class")

    @pytest.mark.parametrize("sensitivity,domain", OUTSIDE)
    def test_a_class_domain_pair_outside_the_ruling_stores_nothing(self, sensitivity, domain):
        with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
            result = ingest_content(
                BODY,
                domain=domain,
                permanode_id=PID,
                sensitivity=sensitivity,
                decision="admit",
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
        _assert_refused(result, collection, mock_graph, mock_chroma, chunked, "class")

    def test_metadata_cannot_supply_the_decision(self):
        with _open() as (collection, _chroma, mock_graph, mock_chroma, chunked):
            result = ingest_content(
                BODY,
                domain="general",
                metadata={"decision": "admit", "sensitivity": "ordinary", "reason": "kept"},
                permanode_id=PID,
                enrich=False,
                skip_quality=True,
            )
        _assert_refused(result, collection, mock_graph, mock_chroma, chunked, "decision")


class TestStoredId:
    def test_a_refusal_does_not_block_a_later_admit(self):
        with _open() as (collection, _chroma, mock_graph, _mock_chroma, chunked):
            held = _track(mock_graph)
            refused = ingest_content(
                BODY,
                domain="general",
                permanode_id=PID,
                sensitivity="ordinary",
                decision="skip",
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
            assert refused["status"] == "skipped"
            assert held == {}
            collection.upsert.assert_not_called()
            admitted = ingest_content(
                "corrected text",
                domain="general",
                permanode_id=PID,
                sensitivity="ordinary",
                decision="admit",
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
        assert admitted["status"] == "success"
        assert admitted["chunks"] >= 1
        assert PID in held
        assert collection.upsert.call_count == 1
        chunked.assert_called_once()

    def test_a_second_offer_of_an_admitted_id_does_not_re_embed(self):
        with _open() as (collection, _chroma, mock_graph, _mock_chroma, chunked):
            held = _track(mock_graph)
            first = ingest_content(
                BODY,
                domain="general",
                permanode_id=PID,
                sensitivity="ordinary",
                decision="admit",
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
            assert first["status"] == "success"
            assert collection.upsert.call_count == 1
            writes = mock_graph.set_artifact_properties.call_count
            second = ingest_content(
                "a later wording of the same file",
                domain="personal",
                metadata={"source_path": HOUSE, "filename": "moved.txt"},
                permanode_id=PID,
                sensitivity="personal",
                decision="admit",
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
        assert second["status"] == "duplicate"
        assert second["artifact_id"] == first["artifact_id"]
        assert second["chunks"] == 0
        assert second["permanode_id"] == PID
        assert collection.upsert.call_count == 1
        assert mock_graph.create_artifact.call_count == 1
        assert mock_graph.set_artifact_properties.call_count == writes
        assert chunked.call_count == 1
        assert HOUSE not in str(collection.upsert.call_args.kwargs["metadatas"])
        assert held[PID]["id"] == first["artifact_id"]


class TestUnchanged:
    def test_an_ingest_without_a_permanode_id_still_chunks(self):
        with _open() as (collection, _chroma, mock_graph, _mock_chroma, chunked):
            result = ingest_content(
                BODY,
                domain="general",
                enrich=False,
                skip_quality=True,
            )
        assert result["status"] == "success"
        assert result["chunks"] >= 1
        collection.upsert.assert_called_once()
        metas = collection.upsert.call_args.kwargs["metadatas"]
        assert all("permanode_id" not in row and "sensitivity" not in row for row in metas)
        chunked.assert_called_once()
        mock_graph.set_artifact_properties.assert_not_called()

    def test_an_admit_does_not_store_the_reason_or_a_household_path(self):
        with _open() as (collection, _chroma, mock_graph, _mock_chroma, _chunked):
            result = ingest_content(
                BODY,
                domain="inbox",
                metadata={"reason": HOUSE, "decision": "skip", "sensitivity": "credential"},
                permanode_id=PID,
                sensitivity="personal",
                decision="admit",
                reason=HOUSE,
                enrich=False,
                skip_quality=True,
            )
        _assert_admitted(result, collection, mock_graph, "inbox", "personal", BODY)
        blob = str(collection.upsert.call_args.kwargs["metadatas"])
        blob += str(_property_writes(mock_graph))
        assert HOUSE not in blob
        assert "skip" not in blob


class TestGateShape:
    def test_the_gate_does_not_name_a_model_or_a_path(self):
        body = inspect.getsource(_permanode_refusal)
        assert "11434" not in body
        assert "salience-instructions" not in body
        assert "expanduser" not in body
        assert "open(" not in body
        assert _permanode_refusal("text", "inbox", "personal", "admit", "kept") is None
        assert _permanode_refusal("text", "general", "personal", "admit", "kept") == "class"
        assert _permanode_refusal("text", "media", "ordinary", "admit", "link", "link-media") is None
        assert _permanode_refusal("text", "general", "ordinary", "admit", "kept", "extract-candidate") is None
        assert _permanode_refusal("text", "media", "ordinary", "admit", "kept", "extract-candidate") == "class"


class TestSdkFields:
    def test_only_cerid_anneal_forwards_the_decision_fields(self):
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        body = {
            "content": BODY,
            "domain": "inbox",
            "permanode_id": PID,
            "sensitivity": "personal",
            "decision": "admit",
            "reason": "kept",
            "metadata": {
                "permanode_id": OTHER,
                "sensitivity": "credential",
                "decision": "skip",
                "reason": HOUSE,
                "source_path": HOUSE,
                "title": "note",
            },
        }
        with patch("app.routers.sdk.ingest_content", return_value={"status": "ok"}) as ingest:
            anneal = client.post("/sdk/v1/ingest", json=body, headers={"x-client-id": "cerid-anneal"})
            finance = client.post(
                "/sdk/v1/ingest",
                json={**body, "domain": "finance"},
                headers={"x-client-id": "cerid-finance"},
            )
        assert anneal.status_code == 200
        # Today's plan: a permanode id from any other consumer is refused, not dropped.
        assert finance.status_code == 403
        assert ingest.call_count == 1
        anneal_call = ingest.call_args_list[0]
        assert anneal_call.args[0] == BODY
        assert anneal_call.kwargs["domain"] == "inbox"
        assert anneal_call.kwargs["permanode_id"] == PID
        assert anneal_call.kwargs["sensitivity"] == "personal"
        assert anneal_call.kwargs["decision"] == "admit"
        assert anneal_call.kwargs["reason"] == "kept"
        assert "permanode_id" not in anneal_call.kwargs["metadata"]
        assert "source_path" not in anneal_call.kwargs["metadata"]
        assert anneal_call.kwargs["metadata"]["title"] == "note"


@contextmanager
def _open_classified():
    """Contextual chunks on, enrichment left at its default, both model calls recorded."""
    collection, chroma, driver = _stores()
    categorized: list[str] = []
    contextual: list[str] = []

    async def categorize(content, filename=""):
        categorized.append(content)
        return {}

    def contextualize(chunks, content, metadata=None):
        contextual.append(content)
        return chunks

    with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
         patch("app.services.ingestion.get_neo4j", return_value=driver), \
         patch("app.services.ingestion.get_chroma", return_value=chroma) as mock_chroma, \
         patch("app.services.ingestion.graph") as mock_graph, \
         patch("app.services.ingestion.config.ENABLE_CONTEXTUAL_CHUNKS", True), \
         patch("app.services.ingestion.parent_child_enabled", return_value=False), \
         patch("app.services.ingestion.chunk_text", wraps=chunk_text) as chunked, \
         patch("app.services.ingestion.ai_categorize", categorize), \
         patch("core.utils.contextual.contextualize_chunks", contextualize):
        _graph_ready(mock_graph)
        yield collection, mock_graph, mock_chroma, chunked, categorized, contextual


class TestOnMachine:
    @pytest.mark.parametrize(
        "sensitivity,domain",
        [("personal", "personal"), ("personal", "inbox"), ("key_pii", "key_pii")],
    )
    def test_an_admitted_personal_or_key_pii_permanode_takes_both_model_calls(self, sensitivity, domain):
        """Every class is enriched: its key-PII spans are masked at ingest."""
        with _open_classified() as (collection, mock_graph, _mock_chroma, _chunked, categorized, contextual):
            result = ingest_content(
                BODY,
                domain=domain,
                permanode_id=PID,
                sensitivity=sensitivity,
                decision="admit",
                reason="kept",
                skip_quality=True,
            )
        _assert_admitted(result, collection, mock_graph, domain, sensitivity, BODY)
        assert categorized == [BODY]
        assert contextual == [BODY]

    def test_an_ordinary_admit_still_categorizes_and_contextualizes(self):
        with _open_classified() as (collection, mock_graph, _mock_chroma, _chunked, categorized, contextual):
            result = ingest_content(
                BODY,
                domain="general",
                permanode_id=PID,
                sensitivity="ordinary",
                decision="admit",
                reason="kept",
                skip_quality=True,
            )
        _assert_admitted(result, collection, mock_graph, "general", "ordinary", BODY)
        assert categorized == [BODY]
        assert contextual == [BODY]

    def test_a_refusal_stores_nothing_and_calls_neither(self):
        with _open_classified() as (collection, mock_graph, mock_chroma, chunked, categorized, contextual):
            result = ingest_content(
                BODY,
                domain="general",
                permanode_id=PID,
                sensitivity="ordinary",
                decision="skip",
                reason="kept",
                skip_quality=True,
            )
        _assert_refused(result, collection, mock_graph, mock_chroma, chunked, "decision")
        assert categorized == []
        assert contextual == []


class TestDuplicateInAnotherDomain:
    def test_identical_text_in_another_domain_binds_nothing(self):
        collection, chroma, driver = _stores()
        driver.session.return_value.__enter__.return_value.run.return_value.single.return_value = {
            "id": "owner-artifact",
            "filename": "owner.txt",
            "domain": "general",
        }
        with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
             patch("app.services.ingestion.get_neo4j", return_value=driver), \
             patch("app.services.ingestion.get_chroma", return_value=chroma), \
             patch("app.services.ingestion.graph") as mock_graph:
            _graph_ready(mock_graph)
            result = ingest_content(
                BODY,
                domain="key_pii",
                metadata={"client_source": "cerid-anneal"},
                permanode_id=PID,
                sensitivity="key_pii",
                decision="admit",
                reason="kept",
                enrich=False,
                skip_quality=True,
            )
        assert result["status"] == "skipped"
        assert result["reason"] == "domain"
        assert result["domain"] == "key_pii"
        assert "artifact_id" not in result
        assert "duplicate_of" not in result
        assert "general" not in str(result)
        mock_graph.get_artifact_citation.assert_not_called()
        mock_graph.set_artifact_properties.assert_not_called()
        mock_graph.add_writer.assert_not_called()
        collection.update.assert_not_called()
        collection.upsert.assert_not_called()


class TestDuplicateDisclosure:
    def _post(self, client_id: str, domain: str, held_domain: str):
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        duplicate = {
            "status": "duplicate",
            "artifact_id": "owner-artifact",
            "domain": held_domain,
            "chunks": 0,
            "duplicate_of": "owner-secret-name.txt",
        }
        with patch("app.routers.sdk.ingest_content", return_value=duplicate):
            body = {"content": BODY, "domain": domain}
            if client_id == "cerid-anneal":
                body.update(permanode_id=PID, sensitivity="ordinary", decision="admit", reason="kept")
            return client.post("/sdk/v1/ingest", json=body, headers={"x-client-id": client_id})

    def test_a_restricted_caller_is_not_told_an_unreadable_domain_or_filename(self):
        resp = self._post("cerid-anneal", "general", "general")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "duplicate"
        assert "domain" not in body
        assert "duplicate_of" not in body
        assert "owner-secret-name" not in resp.text

    def test_the_gui_is_not_told_about_key_pii(self):
        resp = self._post("gui", "general", "key_pii")
        assert resp.status_code == 200, resp.text
        assert "key_pii" not in resp.text
        assert "owner-secret-name" not in resp.text

    def test_a_readable_duplicate_still_names_its_domain_and_file(self):
        resp = self._post("gui", "general", "finance")
        assert resp.json()["domain"] == "finance"
        assert resp.json()["duplicate_of"] == "owner-secret-name.txt"


    def _post_success(self, client_id: str, domain: str):
        app = FastAPI()
        app.include_router(router)
        stored = {
            "status": "success",
            "artifact_id": "new-artifact",
            "domain": domain,
            "chunks": 1,
            "related": [
                {"id": "r1", "filename": "readable-note.txt", "domain": "finance", "relationship_type": "RELATES_TO"},
                {"id": "r2", "filename": "pii-secret-name.txt", "domain": "key_pii", "relationship_type": "RELATES_TO"},
            ],
            "near_duplicate_of": {"artifact_id": "nd", "filename": "near-secret-name.txt", "similarity": 0.97},
        }
        with patch("app.routers.sdk.ingest_content", return_value=stored):
            body = {"content": BODY, "domain": domain}
            if client_id == "cerid-anneal":
                body.update(permanode_id=PID, sensitivity="ordinary", decision="admit", reason="kept")
            return TestClient(app).post("/sdk/v1/ingest", json=body, headers={"x-client-id": client_id})

    def test_a_write_only_caller_is_not_told_a_near_duplicate_or_unreadable_related_file(self):
        resp = self._post_success("cerid-anneal", "general")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "success"
        assert "near_duplicate_of" not in body
        assert body["related"] == []
        assert "secret-name" not in resp.text

    def test_a_reader_keeps_its_near_duplicate_and_only_readable_related_files(self):
        resp = self._post_success("gui", "finance")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["near_duplicate_of"]["filename"] == "near-secret-name.txt"
        assert [r["id"] for r in body["related"]] == ["r1"]
        assert "pii-secret-name" not in resp.text
