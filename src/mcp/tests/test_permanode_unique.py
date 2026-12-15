# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""One artifact per Steward permanode id.

A uniqueness constraint backs the id. The create transaction sets it, so a
racing second create fails before it commits; the ingest then removes its
staged vectors and answers with the artifact that holds the id. Binding an id
to existing text reads and writes in one statement.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from app.db.neo4j.artifacts import _create_artifact_tx, bind_permanode_id, create_artifact
from app.db.neo4j.schema import init_schema
from app.services.ingestion import _bind_new_permanode, ingest_content

PID = "a" * 32
CONFLICT = (
    "{code: Neo.ClientError.Schema.ConstraintValidationFailed} {message: Node(7) already exists "
    "with label `Artifact` and property `permanode_id` = '" + PID + "'}"
)
HELD = {"id": "held-artifact", "filename": "held.txt", "domain": "general", "reference_state": "current"}
ADMIT = {"sensitivity": "ordinary", "decision": "admit", "reason": "kept"}


def _session_driver():
    session = MagicMock()
    driver = MagicMock()
    driver.session.return_value.__enter__.return_value = session
    return driver, session


def test_schema_init_creates_the_permanode_constraint():
    driver, session = _session_driver()
    init_schema(driver)
    statements = [call.args[0] for call in session.run.call_args_list if call.args]
    assert any(
        "CREATE CONSTRAINT artifact_permanode_id_unique IF NOT EXISTS" in s
        and "REQUIRE a.permanode_id IS UNIQUE" in s
        for s in statements
    )


def test_schema_init_goes_on_when_live_duplicates_block_the_constraint():
    driver, session = _session_driver()

    def run(cypher, **_kw):
        if "artifact_permanode_id_unique" in cypher:
            raise RuntimeError("Unable to create Constraint: duplicate permanode_id")
        return MagicMock()

    session.run.side_effect = run
    init_schema(driver)
    assert any("artifact_quality_idx" in c.args[0] for c in session.run.call_args_list)


def test_the_create_transaction_sets_the_id_on_create_and_keeps_one_on_match():
    tx = MagicMock()
    tx.run.return_value.single.return_value = {"id": "art"}
    _create_artifact_tx(
        tx, artifact_id="art", filename="f", domain="general", sub_cat="general", tags_json="[]",
        keywords_json="[]", summary="", chunk_count=1, chunk_ids_json="[]", content_hash="h",
        quality_score=0.5, client_source="cerid-anneal", external_id="", source_kind="",
        writer="cerid-anneal", now="t", permanode_id=PID, reference_state="current", sensitivity="ordinary",
    )
    cypher, params = tx.run.call_args_list[0].args[0], tx.run.call_args_list[0].kwargs
    on_create, on_match = cypher.split("ON MATCH SET")
    assert "a.permanode_id = $permanode_id" in on_create.split("ON CREATE SET")[1]
    assert "a.permanode_id = coalesce(a.permanode_id, $permanode_id)" in on_match
    assert params["permanode_id"] == PID
    assert params["reference_state"] == "current"
    assert params["sensitivity"] == "ordinary"


def test_create_without_an_id_sets_none():
    driver = MagicMock()
    session = driver.session.return_value.__enter__.return_value
    create_artifact(driver, "art", "f", "general", "[]", "", 1, "[]", reference_state="current")
    kwargs = session.execute_write.call_args.kwargs
    assert kwargs["permanode_id"] is None
    assert kwargs["reference_state"] is None
    assert kwargs["sensitivity"] is None


def test_binding_reads_and_writes_in_one_statement():
    driver, session = _session_driver()
    session.run.return_value.single.return_value = {"permanode_id": "b" * 32}
    assert bind_permanode_id(driver, "art", PID) == "b" * 32
    cypher = session.run.call_args.args[0]
    assert "SET a.permanode_id = coalesce(a.permanode_id, $pid)" in cypher
    assert "RETURN a.permanode_id" in cypher
    assert session.run.call_count == 1


def test_a_bind_lost_to_a_racer_keeps_the_racers_id_and_writes_nothing():
    with patch("app.services.ingestion.graph") as graph, \
         patch("app.services.ingestion.get_neo4j", return_value=MagicMock()), \
         patch("app.services.ingestion._stamp_chunk_fields") as stamp:
        graph.get_artifact_citation.return_value = {"id": "art", "domain": "general", "permanode_id": ""}
        graph.bind_permanode_id.return_value = "b" * 32
        assert _bind_new_permanode("art", "general", PID, "ordinary") == "b" * 32
    graph.set_artifact_properties.assert_not_called()
    stamp.assert_not_called()


def _stores():
    collection = MagicMock()
    chroma = MagicMock()
    chroma.get_or_create_collection.return_value = collection
    driver = MagicMock()
    driver.session.return_value.__enter__.return_value.run.return_value.single.return_value = None
    return collection, chroma, driver


def test_a_create_refused_by_the_constraint_rolls_back_and_returns_the_holder():
    collection, chroma, driver = _stores()
    with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
         patch("app.services.ingestion.get_neo4j", return_value=driver), \
         patch("app.services.ingestion.get_chroma", return_value=chroma), \
         patch("app.services.ingestion._rollback_chromadb") as rollback, \
         patch("app.services.ingestion._enqueue_entity_extraction_if_enabled") as entities, \
         patch("app.services.ingestion.graph") as graph:
        graph.find_artifact_by_permanode_id.side_effect = [None, HELD]
        graph.find_artifact_by_filename.return_value = None
        graph.create_artifact.side_effect = RuntimeError(CONFLICT)
        result = ingest_content(
            "racing text", domain="general", metadata={"client_source": "cerid-anneal"},
            permanode_id=PID, enrich=False, skip_quality=True, **ADMIT,
        )
    assert result["status"] == "duplicate"
    assert result["artifact_id"] == "held-artifact"
    assert result["permanode_id"] == PID
    staged = collection.upsert.call_args.kwargs["ids"]
    rollback.assert_called_once_with(staged, "general")
    entities.assert_not_called()
    graph.set_artifact_properties.assert_not_called()


def test_a_bind_refused_by_the_constraint_returns_the_holder():
    collection, chroma, driver = _stores()
    driver.session.return_value.__enter__.return_value.run.return_value.single.return_value = {
        "id": "existing-id", "filename": "existing.txt", "domain": "general",
    }
    with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
         patch("app.services.ingestion.get_neo4j", return_value=driver), \
         patch("app.services.ingestion.get_chroma", return_value=chroma), \
         patch("app.services.ingestion.graph") as graph:
        graph.find_artifact_by_permanode_id.side_effect = [None, HELD]
        graph.get_artifact_citation.return_value = {"id": "existing-id", "domain": "general", "permanode_id": ""}
        graph.bind_permanode_id.side_effect = RuntimeError(CONFLICT)
        result = ingest_content(
            "already stored text", domain="general", metadata={"client_source": "cerid-anneal"},
            permanode_id=PID, enrich=False, skip_quality=True, **ADMIT,
        )
    assert result["status"] == "duplicate"
    assert result["artifact_id"] == "held-artifact"
    graph.set_artifact_properties.assert_not_called()
    collection.upsert.assert_not_called()
