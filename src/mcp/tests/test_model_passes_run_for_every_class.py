# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Entity extraction, HyPE and the wiki summary run for every class and domain
but the read-locked key_pii.

Content decides, never source (estate classification 2026-12-07): the text
these passes read has its key-PII and secret spans masked at ingest, and a
cloud call masks again on egress, so no class skips them. key_pii is the one
domain still read-locked, and entities and wiki pages are read across domains,
so its artifacts feed none (``core.privacy.store.derived_blocked``). The stored
class is still carried through a re-ingest.
"""
from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.processor.jobs.entity_extraction import EntityExtractionJob
from app.processor.jobs.wiki_refresh import WikiRefreshJob
from app.services.ingestion import chunk_text, ingest_content

PID = "a" * 32
JOB = "app.processor.jobs.entity_extraction.EntityExtractionJob"


async def _noop(_pct: float) -> None:
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["general", "personal", "inbox", "calendar"])
async def test_the_entity_job_reads_every_unlocked_domain(domain):
    with ExitStack() as stack:
        stack.enter_context(patch(f"{JOB}._fetch_domain", return_value=domain))
        stack.enter_context(patch(f"{JOB}._fetch_chunks", return_value=(["c1"], ["text"], [{}])))
        stack.enter_context(patch("app.deps.get_neo4j", return_value=object()))
        stack.enter_context(patch("app.deps.get_chroma", return_value=object()))
        extract = stack.enter_context(patch(
            "core.agents.entity_extraction.extract_entities_from_text", new=AsyncMock(return_value=[]),
        ))
        await EntityExtractionJob(artifact_id="art", tenant_id="t").run(_noop)
    extract.assert_awaited_once()


def _ingest(domain: str, **kwargs):
    collection = MagicMock()
    chroma = MagicMock()
    chroma.get_or_create_collection.return_value = collection
    driver = MagicMock()
    driver.session.return_value.__enter__.return_value.run.return_value.single.return_value = None
    with ExitStack() as stack:
        stack.enter_context(patch("app.services.ingestion.get_redis", return_value=MagicMock()))
        stack.enter_context(patch("app.services.ingestion.get_neo4j", return_value=driver))
        stack.enter_context(patch("app.services.ingestion.get_chroma", return_value=chroma))
        graph = stack.enter_context(patch("app.services.ingestion.graph"))
        graph.find_artifact_by_permanode_id.return_value = None
        graph.find_artifact_by_filename.return_value = None
        graph.discover_relationships.return_value = 0
        stack.enter_context(patch("app.services.ingestion.config.ENABLE_CONTEXTUAL_CHUNKS", False))
        stack.enter_context(patch("app.services.ingestion.parent_child_enabled", return_value=False))
        stack.enter_context(patch("app.services.ingestion.chunk_text", wraps=chunk_text))
        hype = stack.enter_context(patch("app.services.ingestion._enqueue_hype_jobs_if_enabled"))
        entities = stack.enter_context(patch("app.services.ingestion._enqueue_entity_extraction_if_enabled"))
        result = ingest_content("bounded text", domain=domain, enrich=False, skip_quality=True, **kwargs)
    assert result["status"] == "success", result
    return hype, entities


@pytest.mark.parametrize(
    "domain,sensitivity",
    [("general", "ordinary"), ("personal", "personal"), ("calendar", "personal"), ("key_pii", "key_pii")],
)
def test_every_admitted_permanode_enqueues_both_passes(domain, sensitivity):
    hype, entities = _ingest(
        domain, permanode_id=PID, sensitivity=sensitivity, decision="admit", reason="kept",
    )
    hype.assert_called_once()
    entities.assert_called_once()


def test_a_gui_ingest_into_key_pii_enqueues_both_passes():
    hype, entities = _ingest("key_pii", metadata={"client_source": "gui"})
    hype.assert_called_once()
    entities.assert_called_once()


def test_the_wiki_summary_text_takes_every_unlocked_domains_chunks(monkeypatch):
    monkeypatch.setattr("config.taxonomy.DOMAINS", ["general", "messages", "key_pii"])
    opened: list[str] = []

    def collection(name: str):
        opened.append(name)
        coll = MagicMock()
        coll.get.return_value = {
            "ids": [f"{name}-ord", f"{name}-pers"],
            "documents": [f"{name} ordinary", f"{name} personal"],
            "metadatas": [{"artifact_id": "a1"}, {"artifact_id": "a2", "sensitivity": "personal"}],
        }
        return coll

    chroma = MagicMock()
    chroma.get_collection.side_effect = collection
    monkeypatch.setattr("core.forget.registry.forgotten_ids", lambda _kind: set())
    texts = WikiRefreshJob._fetch_entity_chunks(chroma, ["a1", "a2"], "x:slug")
    assert opened == ["domain_general", "domain_messages"]
    assert "domain_general personal" in texts and "domain_messages ordinary" in texts
    assert not any("key_pii" in t for t in texts)


@pytest.mark.asyncio
async def test_the_wiki_refresh_reads_every_source_artifact():
    sources = [
        {"artifact_id": "ordinary", "domain": "general", "sensitivity": None},
        {"artifact_id": "reingested-personal", "domain": "general", "sensitivity": "personal"},
        {"artifact_id": "mail", "domain": "inbox", "sensitivity": None},
    ]
    entity = {"name": "Acme Widgets", "entity_type": "ORG", "source_artifacts": sources}
    with patch("app.db.neo4j.wiki.get_entity", return_value=entity), \
         patch("app.deps.get_neo4j", return_value=object()), \
         patch("app.deps.get_chroma", return_value=object()), \
         patch("app.processor.jobs.wiki_refresh._forgotten_now", return_value=(frozenset(), frozenset())), \
         patch.object(WikiRefreshJob, "_fetch_entity_chunks", return_value=[]) as fetch:
        result = await WikiRefreshJob("org:acme")._run_pipeline(_noop)
    assert result["skipped"] == "no_chunks"
    assert fetch.call_args.args[1] == ["ordinary", "reingested-personal", "mail"]


def test_a_reingest_carries_the_class_onto_the_rebuilt_chunks():
    collection = MagicMock()
    chroma = MagicMock()
    chroma.get_or_create_collection.return_value = collection
    driver = MagicMock()
    driver.session.return_value.__enter__.return_value.run.return_value.single.return_value = None
    prev = {
        "id": "old-artifact", "content_hash": "old-hash", "chunk_ids": "[]",
        "permanode_id": PID, "reference_state": "current", "sensitivity": "personal",
    }
    with patch("app.services.ingestion.get_redis", return_value=MagicMock()), \
         patch("app.services.ingestion.get_neo4j", return_value=driver), \
         patch("app.services.ingestion.get_chroma", return_value=chroma), \
         patch("app.services.ingestion.graph") as graph:
        graph.find_artifact_by_filename.return_value = prev
        result = ingest_content(
            "edited personal text", domain="general", metadata={"filename": "note.txt", "sensitivity": "ordinary"},
            enrich=False, skip_quality=True,
        )
    assert result["status"] == "updated"
    metas = collection.upsert.call_args.kwargs["metadatas"]
    assert metas and all(row["sensitivity"] == "personal" for row in metas)


def test_the_reingest_lookup_reads_the_class():
    from app.db.neo4j.artifacts import _REINGEST_FIELDS

    assert "a.sensitivity AS sensitivity" in _REINGEST_FIELDS
