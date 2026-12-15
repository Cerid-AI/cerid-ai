# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Fact nodes must keep an inbound (:Entity)-[:HAS_FACT]-> edge.

The in-memory graph implements DETACH DELETE the way Neo4j does: the
entity and its edges go away, and the :Fact node stays. A delete or
merge query leaves an orphan unless it cascades exclusive facts or
re-points HAS_FACT first. Import creates an orphan when it MERGEs a
:Fact and the subjects list is empty. None of this opens a driver.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

_OPS_PURGE = Path(__file__).resolve().parents[1] / "opsrun" / "purge_junk_entities.py"


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def single(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class Graph:
    """Entities, facts, and the two fact edges the orphan probe cares about."""

    def __init__(self) -> None:
        self.entities: dict[str, dict[str, Any]] = {}
        self.facts: dict[str, dict[str, Any]] = {}
        self.has_fact: set[tuple[str, str]] = set()
        self.fact_object: set[tuple[str, str]] = set()
        self.artifacts: set[str] = set()
        self.fact_delete_count: dict[str, int] = {}

    def add_entity(self, canonical_id: str, **props: Any) -> None:
        self.entities[canonical_id] = {"canonical_id": canonical_id, **props}

    def add_fact(self, uid: str, **props: Any) -> None:
        self.facts[uid] = {"uid": uid, **props}

    def orphans(self) -> list[str]:
        linked = {uid for _entity, uid in self.has_fact}
        return sorted(uid for uid in self.facts if uid not in linked)


class Driver:
    def __init__(self, graph: Graph) -> None:
        self.graph = graph
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def session(self) -> "_Session":
        return _Session(self)


class _Session:
    def __init__(self, driver: Driver) -> None:
        self._driver = driver
        self._graph = driver.graph

    def __enter__(self) -> "_Session":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def run(self, cypher: str, **params: Any) -> _Result:
        self._driver.calls.append((cypher, params))
        graph = self._graph

        if "RETURN count(a) AS n" in cypher and "Artifact" in cypher:
            found = 1 if params.get("id") in graph.artifacts else 0
            return _Result([{"n": found}])

        if "RETURN e.canonical_id" in cypher:
            return _Result([
                {
                    "canonical_id": ent["canonical_id"],
                    "name": ent.get("name"),
                    "updated_at": ent.get("updated_at"),
                }
                for ent in graph.entities.values()
            ])

        if "MATCH (a:Artifact)" in cypher and "RETURN a.id" in cypher:
            return _Result([])

        if "DETACH DELETE" in cypher and "$ids" in cypher:
            return _Result([{"n": self._delete_entities(cypher, list(params.get("ids") or []))}])

        if "DETACH DELETE loser" in cypher:
            self._delete_entity_edges(params.get("loser_id"))
            return _Result([])

        if "MERGE (survivor)-[:HAS_FACT]->" in cypher:
            self._repoint_has_fact(cypher, params)
            return _Result([])

        if "MERGE (fact)-[:FACT_OBJECT]->" in cypher:
            self._repoint_fact_object(cypher, params)
            return _Result([])

        if "MERGE (f:Fact" in cypher:
            return self._import_fact(cypher, params)

        if (
            "WHERE NOT (f)<-[:HAS_FACT]-()" in cypher
            and "MERGE" in cypher
            and "$subject_id" in cypher
        ):
            return self._relink_orphan(params)

        if "WHERE NOT (f)<-[:HAS_FACT]-()" in cypher and "DETACH DELETE" in cypher:
            return self._delete_orphan(params)

        if "WHERE NOT (f)<-[:HAS_FACT]-()" in cypher and "RETURN" in cypher:
            return _Result(self._orphan_rows())

        if "MERGE (e:Entity {canonical_id: $canonical_id})" in cypher:
            cid = params["canonical_id"]
            graph.entities.setdefault(cid, {"canonical_id": cid, "name": params.get("name")})
            return _Result([])

        return _Result([])

    def _delete_entity_edges(self, canonical_id: str | None) -> None:
        if not canonical_id:
            return
        graph = self._graph
        graph.has_fact = {(e, f) for e, f in graph.has_fact if e != canonical_id}
        graph.fact_object = {(f, e) for f, e in graph.fact_object if e != canonical_id}
        graph.entities.pop(canonical_id, None)

    def _delete_entities(self, cypher: str, ids: list[str]) -> int:
        """Plain DETACH DELETE leaves facts behind.

        A query that names HAS_FACT and guards with NOT EXISTS deletes
        only facts whose every HAS_FACT owner is in this batch. A query
        that deletes linked facts without that guard deletes every fact
        the batch pointed at, including ones a keeper still owns.
        """
        graph = self._graph
        id_set = set(ids)
        exclusive = "HAS_FACT" in cypher and "NOT EXISTS" in cypher
        delete_linked = "HAS_FACT" in cypher and "DETACH DELETE x" in cypher
        distinct = "collect(DISTINCT f)" in cypher
        doomed: dict[str, int] = {}
        if delete_linked:
            for uid in graph.facts:
                owners = {entity for entity, fact in graph.has_fact if fact == uid}
                if not owners or owners.isdisjoint(id_set):
                    continue
                if exclusive and not owners <= id_set:
                    continue
                doomed[uid] = len(owners & id_set)
        deleted = 0
        for cid in ids:
            if cid not in graph.entities:
                continue
            self._delete_entity_edges(cid)
            deleted += 1
        for uid in doomed:
            # Without DISTINCT, each owner row in the batch deletes the fact.
            graph.fact_delete_count[uid] = graph.fact_delete_count.get(uid, 0) + (
                1 if distinct else doomed[uid]
            )
            graph.facts.pop(uid, None)
            graph.has_fact = {(e, f) for e, f in graph.has_fact if f != uid}
            graph.fact_object = {(f, e) for f, e in graph.fact_object if f != uid}
        return deleted

    def _repoint_has_fact(self, cypher: str, params: dict[str, Any]) -> None:
        loser = params.get("loser_id")
        survivor = params.get("survivor_id")
        if not loser or not survivor:
            return
        graph = self._graph
        graph.entities.setdefault(survivor, {"canonical_id": survivor})
        moved = [uid for entity, uid in graph.has_fact if entity == loser]
        graph.has_fact = {(e, f) for e, f in graph.has_fact if e != loser}
        for uid in moved:
            graph.has_fact.add((survivor, uid))
            if "subject_id" in cypher and uid in graph.facts:
                graph.facts[uid]["subject_id"] = survivor

    def _repoint_fact_object(self, cypher: str, params: dict[str, Any]) -> None:
        loser = params.get("loser_id")
        survivor = params.get("survivor_id")
        if not loser or not survivor:
            return
        graph = self._graph
        graph.entities.setdefault(survivor, {"canonical_id": survivor})
        moved = [uid for uid, entity in graph.fact_object if entity == loser]
        graph.fact_object = {(f, e) for f, e in graph.fact_object if e != loser}
        for uid in moved:
            graph.fact_object.add((uid, survivor))
            if "object_id" in cypher and uid in graph.facts:
                graph.facts[uid]["object_id"] = survivor

    def _import_fact(self, cypher: str, params: dict[str, Any]) -> _Result:
        props = dict(params.get("props") or {})
        subjects = [s for s in (params.get("subjects") or []) if s]
        if "props.subject_id" in cypher:
            if subjects:
                linked = subjects
            elif props.get("subject_id"):
                linked = [props["subject_id"]]
            else:
                return _Result([])
        else:
            linked = subjects
        uid = params["uid"]
        self._graph.facts[uid] = {"uid": uid, **props}
        for sid in linked:
            self._graph.entities.setdefault(sid, {"canonical_id": sid})
            self._graph.has_fact.add((sid, uid))
        return _Result([])

    def _orphan_rows(self) -> list[dict[str, Any]]:
        rows = []
        for uid in self._graph.orphans():
            fact = self._graph.facts[uid]
            rows.append({
                "uid": uid,
                "subject_id": fact.get("subject_id"),
                "fact_key": fact.get("fact_key"),
                "value": fact.get("value"),
            })
        return rows

    def _relink_orphan(self, params: dict[str, Any]) -> _Result:
        uid = params.get("uid")
        subject_id = params.get("subject_id")
        graph = self._graph
        if uid not in graph.orphans():
            return _Result([])
        if not subject_id or subject_id not in graph.entities:
            return _Result([])
        graph.has_fact.add((subject_id, uid))
        graph.facts[uid]["subject_id"] = subject_id
        return _Result([{"uid": uid}])

    def _delete_orphan(self, params: dict[str, Any]) -> _Result:
        uid = params.get("uid")
        graph = self._graph
        if uid not in graph.orphans():
            return _Result([{"n": 0}])
        graph.facts.pop(uid, None)
        graph.fact_object = {(f, e) for f, e in graph.fact_object if f != uid}
        return _Result([{"n": 1}])


def _load_ops_purge():
    spec = importlib.util.spec_from_file_location("opsrun_purge_junk_entities", _OPS_PURGE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _residue_graph() -> tuple[Graph, str, str, str]:
    graph = Graph()
    victim = "org:e2e-marker-fact-orphan"
    keeper = "person:keeper"
    graph.add_entity(victim, name="e2e-marker-fact-orphan", updated_at="2020-01-01T00:00:00+00:00")
    graph.add_entity(keeper, name="Keeper", updated_at="2020-01-01T00:00:00+00:00")
    graph.add_fact("fact-exclusive", subject_id=victim, fact_key="city", value="Paris")
    graph.add_fact("fact-shared", subject_id=victim, fact_key="role", value="guide")
    graph.has_fact.add((victim, "fact-exclusive"))
    graph.has_fact.add((victim, "fact-shared"))
    graph.has_fact.add((keeper, "fact-shared"))
    return graph, victim, keeper, "fact-shared"


def test_sweep_test_residue_does_not_orphan_facts():
    """Weekly kb hygiene DETACH DELETEs residue entities. An exclusive fact
    must disappear with its entity; a fact another entity still owns must stay."""
    from app.services.kb_hygiene import sweep_test_residue

    graph, victim, keeper, shared = _residue_graph()
    summary = sweep_test_residue(Driver(graph), apply=True)

    assert summary["entities_purged"] == 1
    assert victim not in graph.entities
    assert graph.orphans() == []
    assert shared in graph.facts
    assert (keeper, shared) in graph.has_fact


def test_purge_junk_entities_does_not_orphan_facts():
    graph, victim, keeper, shared = _residue_graph()
    deleted = _load_ops_purge().delete_junk_entities(Driver(graph), [victim])

    assert deleted == 1
    assert victim not in graph.entities
    assert graph.orphans() == []
    assert shared in graph.facts
    assert (keeper, shared) in graph.has_fact


def _load_top_level_purge():
    from tests._helpers import repo_root

    root = repo_root()
    path = root / "scripts" / "purge_junk_entities.py" if root else None
    if path is None or not path.exists():
        import pytest

        pytest.skip("scripts/purge_junk_entities.py not reachable from this env")
    spec = importlib.util.spec_from_file_location("toplevel_purge_junk_entities", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_top_level_purge_script_does_not_orphan_facts():
    graph, victim, keeper, shared = _residue_graph()
    deleted = _load_top_level_purge().delete_junk_entities(Driver(graph), [victim])

    assert deleted == 1
    assert victim not in graph.entities
    assert graph.orphans() == []
    assert "fact-exclusive" not in graph.facts
    assert shared in graph.facts
    assert (keeper, shared) in graph.has_fact


def test_cascading_delete_removes_fact_owned_by_two_batch_entities_once():
    from app.db.neo4j.facts import delete_entities_cascading_facts

    graph = Graph()
    graph.add_entity("org:junk-a", name="a")
    graph.add_entity("org:junk-b", name="b")
    graph.add_fact("fact-both", fact_key="k", value="v")
    graph.has_fact.add(("org:junk-a", "fact-both"))
    graph.has_fact.add(("org:junk-b", "fact-both"))

    deleted = delete_entities_cascading_facts(
        Driver(graph).session(), ["org:junk-a", "org:junk-b"],
    )

    assert deleted == 2
    assert graph.entities == {}
    assert graph.orphans() == []
    assert "fact-both" not in graph.facts
    assert graph.fact_delete_count == {"fact-both": 1}


def test_structural_merge_does_not_orphan_facts():
    """Alias merge re-points MENTIONS and then DETACH DELETEs the loser.
    HAS_FACT and FACT_OBJECT have to move onto the survivor in that same
    sequence, or the fact is left with no inbound HAS_FACT."""
    from scripts.merge_entity_aliases import _merge_cluster

    graph = Graph()
    survivor = "person:ada-lovelace"
    loser = "person:ada-l"
    graph.add_entity(survivor, name="Ada Lovelace")
    graph.add_entity(loser, name="Ada L")
    graph.add_fact("fact-ada", subject_id=loser, object_id=loser, fact_key="born", value="London")
    graph.has_fact.add((loser, "fact-ada"))
    graph.fact_object.add(("fact-ada", loser))

    _merge_cluster(
        Driver(graph),
        survivor,
        "Ada Lovelace",
        "PERSON",
        [
            {"canonical_id": survivor},
            {"canonical_id": loser},
        ],
    )

    assert loser not in graph.entities
    assert graph.orphans() == []
    assert (survivor, "fact-ada") in graph.has_fact
    assert graph.facts["fact-ada"]["subject_id"] == survivor
    assert ("fact-ada", survivor) in graph.fact_object
    assert graph.facts["fact-ada"]["object_id"] == survivor


def test_import_without_subjects_does_not_orphan_facts(tmp_path, monkeypatch):
    """A fact row whose subjects list is empty still MERGEs :Fact today.
    subject_id on the props must link it; a row with neither must write nothing."""
    import app.sync.import_ as import_mod
    from app.sync._helpers import FACTS_JSONL, NEO4J_SUBDIR

    monkeypatch.setattr(import_mod, "_is_forgotten_artifact", lambda _aid: False)
    out = tmp_path / NEO4J_SUBDIR
    out.mkdir()
    rows = [
        {
            "props": {
                "uid": "u-listed",
                "source_artifact_id": "src-1",
                "subject_id": "person:listed",
                "fact_key": "city",
                "value": "Denver",
            },
            "subjects": ["person:listed"],
            "objects": [],
        },
        {
            "props": {
                "uid": "u-prop",
                "source_artifact_id": "src-1",
                "subject_id": "person:from-prop",
                "fact_key": "city",
                "value": "Boulder",
            },
            "subjects": [],
            "objects": [],
        },
        {
            "props": {
                "uid": "u-unlinked",
                "source_artifact_id": "src-1",
                "fact_key": "city",
                "value": "Nowhere",
            },
            "subjects": [],
            "objects": [],
        },
    ]
    (out / FACTS_JSONL).write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    graph = Graph()
    graph.artifacts.add("src-1")
    result = import_mod.import_facts(
        Driver(graph), sync_dir=str(tmp_path), applied={"src-1"},
    )

    assert result["facts_merged"] == 3
    assert graph.orphans() == []
    assert ("person:listed", "u-listed") in graph.has_fact
    assert ("person:from-prop", "u-prop") in graph.has_fact
    assert "u-unlinked" not in graph.facts


def _health_client(monkeypatch, snapshot: dict[str, Any]) -> TestClient:
    import app.routers.health as health
    from core.utils import inference_health

    health._health_payload_cache.value = {}
    health._health_payload_cache.updated_at = 0.0
    inference_health.reset()

    driver_mock_holder: dict[str, Any] = {}

    def _service():
        from unittest.mock import MagicMock
        driver = MagicMock()
        session = MagicMock()
        driver.session.return_value.__enter__ = MagicMock(return_value=session)
        driver.session.return_value.__exit__ = MagicMock(return_value=False)
        session.run.return_value.single.return_value = {"orphans": 0}
        driver_mock_holder["driver"] = driver
        return driver

    monkeypatch.setattr("app.routers.health.get_neo4j", _service)
    monkeypatch.setattr("app.routers.health.get_chroma", _service)
    monkeypatch.setattr("app.routers.health.get_redis", _service)
    monkeypatch.setattr(
        "app.startup.invariants.get_invariants_snapshot",
        lambda: dict(snapshot),
    )
    app = FastAPI()
    app.include_router(health.router)
    return TestClient(app)


def test_health_fact_orphans_warns_and_degrades(monkeypatch):
    """fact_orphans > 0 is a warning and a degraded status. It does not
    change healthy_invariants, so /health stays HTTP 200."""
    from app.startup.invariants import healthy_from
    from core.utils import nli
    from scripts.cleanup_fact_orphans import APPLY_COMMAND

    snapshot = {
        "healthy_invariants": True,
        "nli_model_loaded": True,
        "fact_orphans": 4,
        "computed_at": "2026-09-06T00:00:00+00:00",
    }
    assert healthy_from(snapshot) is True

    prior = getattr(nli, "_MODEL_LOADED", False)
    nli._MODEL_LOADED = True
    try:
        response = _health_client(monkeypatch, snapshot).get("/health")
    finally:
        nli._MODEL_LOADED = prior

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "degraded"
    assert data["invariants"]["healthy_invariants"] is True
    assert data["invariants"]["fact_orphans"] == 4
    warnings = data["invariants"]["invariant_warnings"]
    assert warnings == [{
        "code": "fact_orphans",
        "count": 4,
        "cleanup": APPLY_COMMAND,
    }]


def test_health_fact_orphans_zero_stays_healthy(monkeypatch):
    from core.utils import nli

    snapshot = {
        "healthy_invariants": True,
        "nli_model_loaded": True,
        "fact_orphans": 0,
        "computed_at": "2026-09-06T00:00:00+00:00",
    }
    prior = getattr(nli, "_MODEL_LOADED", False)
    nli._MODEL_LOADED = True
    try:
        response = _health_client(monkeypatch, snapshot).get("/health")
    finally:
        nli._MODEL_LOADED = prior

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["invariants"]["healthy_invariants"] is True
    assert data["invariants"]["invariant_warnings"] == []


def test_run_invariants_warns_on_fact_orphans_without_gating():
    from unittest.mock import MagicMock

    from app.startup.invariants import fact_orphan_warnings, healthy_from, run_invariants
    from core.utils import nli

    assert fact_orphan_warnings(0) == []
    assert fact_orphan_warnings(-1) == []
    assert healthy_from({"nli_model_loaded": True, "fact_orphans": 4}) is True

    neo4j = MagicMock()
    neo4j.session().__enter__().run.return_value.single.return_value = {"orphans": 4}
    prior = getattr(nli, "_MODEL_LOADED", False)
    nli._MODEL_LOADED = True
    try:
        snap = run_invariants(MagicMock(), MagicMock(), neo4j)
    finally:
        nli._MODEL_LOADED = prior

    assert snap["fact_orphans"] == 4
    assert snap["healthy_invariants"] is True
    assert snap["invariant_warnings"][0]["code"] == "fact_orphans"
    assert snap["invariant_warnings"][0]["count"] == 4


def _cleanup_graph() -> Graph:
    graph = Graph()
    graph.add_entity("person:ada", name="Ada")
    graph.add_fact("f-relink", subject_id="person:ada", fact_key="city", value="London")
    graph.add_fact("f-gone", subject_id="person:missing", fact_key="city", value="Atlantis")
    graph.add_fact("f-nosub", fact_key="city", value="unnamed")
    graph.add_fact("f-kept", subject_id="person:ada", fact_key="role", value="analyst")
    graph.has_fact.add(("person:ada", "f-kept"))
    return graph


def test_cleanup_dry_run_lists_orphans_and_deletes_nothing():
    from scripts.cleanup_fact_orphans import cleanup_fact_orphans

    graph = _cleanup_graph()
    driver = Driver(graph)
    report = cleanup_fact_orphans(driver)

    assert report["dry_run"] is True
    assert report["orphan_count"] == 3
    by_uid = {row["uid"]: row for row in report["sample"]}
    assert set(by_uid) == {"f-relink", "f-gone", "f-nosub"}
    assert by_uid["f-relink"]["subject_id"] == "person:ada"
    assert by_uid["f-relink"]["fact_key"] == "city"
    assert report["relinked"] == 0
    assert report["deleted"] == 0
    assert all("DETACH DELETE" not in cypher for cypher, _params in driver.calls)
    assert graph.orphans() == ["f-gone", "f-nosub", "f-relink"]
    assert "f-kept" in graph.facts


def test_cleanup_apply_relinks_or_deletes_only_orphans():
    from scripts.cleanup_fact_orphans import cleanup_fact_orphans

    graph = _cleanup_graph()
    report = cleanup_fact_orphans(Driver(graph), apply=True)

    assert report["dry_run"] is False
    assert report["orphan_count"] == 3
    assert report["relinked"] == 1
    assert report["deleted"] == 2
    assert graph.orphans() == []
    assert ("person:ada", "f-relink") in graph.has_fact
    assert "f-gone" not in graph.facts
    assert "f-nosub" not in graph.facts
    assert "f-kept" in graph.facts
    assert ("person:ada", "f-kept") in graph.has_fact
    assert "person:missing" not in graph.entities


def test_cleanup_cli_defaults_to_dry_run(monkeypatch, capsys):
    from scripts import cleanup_fact_orphans as mod

    graph = _cleanup_graph()
    driver = Driver(graph)
    monkeypatch.setattr("app.deps.get_neo4j", lambda: driver)

    assert mod.main([]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["dry_run"] is True
    assert listed["orphan_count"] == 3
    assert graph.orphans() == ["f-gone", "f-nosub", "f-relink"]

    assert mod.main(["--apply"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["dry_run"] is False
    assert applied["deleted"] == 2
    assert applied["relinked"] == 1
    assert graph.orphans() == []
    assert "f-kept" in graph.facts
