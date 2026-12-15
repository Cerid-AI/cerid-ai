# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Masking never shifts an identity past the forget registry, and forgetting drops kept spans."""
from __future__ import annotations

import sqlite3

import pytest

from core.privacy.store import mask_for_store
from tests.span_helpers import candidates
from tests.test_ingest_span_masking import SSN, TEXT, _ingest
from tests.test_verified_memory_promotion_integrity import _Chroma, _Collection, _Driver, _promote

CLAIM = {**{
    "status": "verified", "similarity": 0.94, "claim_type": "factual", "nli_entailment": 0.92,
    "source_artifact_id": "art-1", "verification_method": "kb_nli",
}, "claim": f"The operator's SSN on the tax form is {SSN}"}


def _span_rows(store) -> list[tuple[str, str]]:
    return sqlite3.connect(store.path).execute("SELECT span_id, artifact_id FROM span_artifacts").fetchall()


def test_document_forgotten_unmasked_is_refused_once_masked(span_store_env, monkeypatch):
    from app.services.ingestion import _content_hash

    old_id = _content_hash(TEXT)
    monkeypatch.setattr("core.forget.registry.is_forgotten", lambda kind, i: kind == "artifact" and i == old_id)
    result, docs, _, _ = _ingest(TEXT, on_forgotten="skip")
    assert result["status"] == "skipped" and result["reason"] == "forgotten"
    assert result["artifact_id"] == old_id
    assert docs == []
    assert sqlite3.connect(span_store_env.path).execute("SELECT count(*) FROM spans").fetchone()[0] == 0


def test_a_prior_hash_that_was_forgotten_is_refused(span_store_env, monkeypatch):
    monkeypatch.setattr("core.forget.registry.is_forgotten", lambda kind, i: i == "prior-hash")
    result, docs, _, _ = _ingest(TEXT, on_forgotten="skip", prior_hashes=("prior-hash",))
    assert result["status"] == "skipped" and docs == []


def test_explicit_reingest_cancels_the_unmasked_forget(span_store_env, monkeypatch):
    from app.services.ingestion import _content_hash

    old_id = _content_hash(TEXT)
    readds: list[str] = []
    monkeypatch.setattr("core.forget.registry.is_forgotten", lambda kind, i: i == old_id and old_id not in readds)
    monkeypatch.setattr("core.forget.registry.record_readd", lambda kind, i, **k: readds.append(i))
    result, _, _, _ = _ingest(TEXT)
    assert result["status"] == "success" and readds == [old_id]


def test_memory_identity_stays_on_the_claim_and_stored_text_is_masked(span_store_env):
    from core.retrieval.artifact_rows import verified_memory_id

    collection = _Collection()
    seen: list[dict] = []
    counts = _promote(CLAIM, _Chroma(collection), _Driver(), lambda _d, m: seen.append(m) or m["id"])
    assert counts["promoted"] == 1
    assert seen[0]["id"] == verified_memory_id(CLAIM["claim"])
    assert SSN not in seen[0]["text"] and "[ssn ••••6789 s_" in seen[0]["text"]
    assert SSN not in repr(collection.added)
    _, spans = mask_for_store(CLAIM["claim"])
    assert _span_rows(span_store_env) == [(spans[0].span_id, f"memory:{seen[0]['id']}")]


def test_forgotten_memory_with_a_span_is_not_promoted(span_store_env, monkeypatch):
    from core.retrieval.artifact_rows import verified_memory_id

    gone = verified_memory_id(CLAIM["claim"])
    monkeypatch.setattr("core.forget.registry.is_forgotten", lambda kind, i: kind == "memory" and i == gone)
    collection = _Collection()
    counts = _promote(CLAIM, _Chroma(collection), _Driver(), lambda _d, m: m["id"])
    assert counts["skipped_forgotten"] == 1 and not collection.added
    assert _span_rows(span_store_env) == []


def test_existing_memory_with_a_span_is_not_promoted_again(span_store_env):
    driver = _Driver()
    driver.exists = True
    collection = _Collection()
    counts = _promote(CLAIM, _Chroma(collection), driver, lambda _d, m: m["id"])
    assert counts["skipped_duplicate"] == 1 and not collection.added
    assert _span_rows(span_store_env) == []


def test_purge_drops_spans_no_live_owner_holds(span_store_env):
    from app.services.forget.adapters import ProtectedSpanAdapter
    from core.forget.registry import Subject

    _, shared = mask_for_store(f"SSN {SSN}")
    _, own = mask_for_store("EIN 98-7654321")
    span_store_env.record_spans(shared + own, "artifact:gone")
    span_store_env.record_spans(shared, "artifact:live")
    removed = ProtectedSpanAdapter().purge(Subject(kind="artifact", id="gone")).removed
    assert removed == 1
    assert set(span_store_env.values([shared[0].span_id, own[0].span_id])) == {shared[0].span_id}
    assert _span_rows(span_store_env) == [(shared[0].span_id, "artifact:live")]


def test_purging_one_kind_leaves_another_kinds_spans_with_the_same_id(span_store_env):
    from app.services.forget.adapters import ProtectedSpanAdapter
    from core.forget.registry import Subject

    _, as_memory = mask_for_store(f"SSN {SSN}")
    span_store_env.record_spans(as_memory, "memory:same-id")
    assert ProtectedSpanAdapter().purge(Subject(kind="artifact", id="same-id")).removed == 0
    assert ProtectedSpanAdapter().purge(Subject(kind="memory", id="same-id")).removed == 1


def _bare_link(store, span_id: str, owner: str, domain: str) -> None:
    import sqlite3

    with sqlite3.connect(store.path) as conn:
        conn.execute("INSERT INTO span_artifacts (span_id, artifact_id, domain) VALUES (?, ?, ?)",
                     (span_id, owner, domain))


def test_bare_owner_keys_migrate_by_what_owns_them(span_store_env):
    from core.privacy.store import migrate_bare_owner_keys

    _, spans = mask_for_store(f"SSN {SSN} EIN 98-7654321")
    span_store_env.record_spans(spans, "")
    _bare_link(span_store_env, spans[0].span_id, "mem-1", "conversations")
    _bare_link(span_store_env, spans[1].span_id, "art-1", "general")
    owners = {"mem-1": "memory", "art-1": "artifact"}
    assert migrate_bare_owner_keys(span_store_env, lambda oid, dom: owners[oid]) == 2
    assert sorted(_span_rows(span_store_env)) == sorted(
        [(spans[0].span_id, "memory:mem-1"), (spans[1].span_id, "artifact:art-1")])


def test_a_migrated_bare_memory_span_is_purged_with_its_memory(span_store_env):
    from app.services.forget.adapters import ProtectedSpanAdapter
    from core.forget.registry import Subject
    from core.privacy.store import migrate_bare_owner_keys

    _, spans = mask_for_store(f"SSN {SSN}")
    span_store_env.record_spans(spans, "")
    _bare_link(span_store_env, spans[0].span_id, "mem-2", "conversations")
    migrate_bare_owner_keys(span_store_env, lambda oid, dom: "memory")
    assert ProtectedSpanAdapter().purge(Subject(kind="artifact", id="mem-2")).removed == 0
    assert ProtectedSpanAdapter().purge(Subject(kind="memory", id="mem-2")).removed == 1


@pytest.mark.parametrize("legacy", ["mem-3", "artifact:mem-3"])
def test_forget_matches_legacy_keys_for_a_memory(span_store_env, legacy):
    from app.services.forget.adapters import ProtectedSpanAdapter
    from core.forget.registry import Subject

    _, spans = mask_for_store(f"SSN {SSN}")
    span_store_env.record_spans(spans, "")
    _bare_link(span_store_env, spans[0].span_id, legacy, "conversations")
    assert ProtectedSpanAdapter().purge(Subject(kind="memory", id="mem-3")).removed == 1


@pytest.mark.parametrize("kind", ["artifact", "memory", "conversation"])
def test_forgetting_an_owner_deletes_its_candidates_only(span_store_env, kind):
    from app.services.forget.adapters import ProtectedSpanAdapter
    from core.forget.registry import Subject

    text = "She lives at 12 Oak Street now."
    found = candidates(text, "12 Oak Street")
    span_store_env.record_candidates(text, found, f"{kind}:shared-id", "general")
    other = {"artifact": "memory", "memory": "conversation", "conversation": "artifact"}[kind]
    span_store_env.record_candidates(text, found, f"{other}:shared-id", "general")
    ProtectedSpanAdapter().purge(Subject(kind=kind, id="shared-id"))
    assert [c.owner_kind for c in span_store_env.open_candidates()] == [other]


def test_classify_owner_finds_a_memory_a_conversation_or_an_artifact(tmp_path):
    from app.services.span_rewrite import classify_owner
    from app.sync.user_state import write_conversation

    write_conversation(str(tmp_path), {"id": "conv-1", "messages": []})

    class _Driver:
        def session(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def run(self, cypher, **p):
            found = p["id"] == "mem-1"
            return type("R", (), {"single": lambda _s: {"n": 1} if found else None})()

    classify = classify_owner(_Driver(), str(tmp_path))
    assert classify("mem-1", "conversations") == "memory"
    assert classify("conv-1", "conversations") == "conversation"
    assert classify("art-1", "general") == "artifact"
    assert classify("art-2", "conversations") == "artifact"
