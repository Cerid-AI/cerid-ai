# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The protected span store: values encrypted at rest, secrets never kept, audited unmask."""
from __future__ import annotations

import sqlite3

import pytest

from core.privacy import store as span_store
from core.utils import audit_log
from tests.conftest import _seed_test_registry
from tests.span_helpers import candidates


def test_value_is_encrypted_at_rest_and_unmasks(span_store_env):
    masked, spans = span_store.mask_for_store("SSN 123-45-6789 and EIN 98-7654321")
    assert span_store_env.record_spans(spans, "art1", "general") == 2
    raw = sqlite3.connect(span_store_env.path).execute("SELECT value_enc FROM spans").fetchall()
    assert all(r[0].startswith("enc:v1:") for r in raw)
    assert not any("6789" in r[0] for r in raw)
    sid = spans[0].span_id
    assert f"[ssn ••••6789 {sid}]" in masked
    got = span_store.unmask([sid], client="gui", reason="operator asked")
    assert got == {sid: {"kind": "ssn", "value": "123-45-6789", "vault": False}}


def test_secret_keeps_no_value(span_store_env):
    _, spans = span_store.mask_for_store("password: hunter22-very-long-secret")
    span_store_env.record_spans(spans, "art1")
    raw = sqlite3.connect(span_store_env.path).execute("SELECT kind, value_enc FROM spans").fetchall()
    assert raw == [("secret", None)]
    got = span_store.unmask([spans[0].span_id], client="cerid-clara", reason="r")
    assert got[spans[0].span_id] == {"kind": "secret", "value": None, "vault": True}


def test_same_value_same_id_across_artifacts(span_store_env):
    _, a = span_store.mask_for_store("SSN 123-45-6789")
    _, b = span_store.mask_for_store("social security 123 45 6789")
    assert a[0].span_id == b[0].span_id
    span_store_env.record_spans(a, "art1")
    span_store_env.record_spans(b, "art2")
    links = sqlite3.connect(span_store_env.path).execute("SELECT count(*) FROM span_artifacts").fetchone()[0]
    assert links == 2
    assert span_store_env.stats()["definite"]["by_kind"] == {"ssn": 1}


def test_unmask_writes_an_audit_row(span_store_env):
    _, spans = span_store.mask_for_store("SSN 123-45-6789")
    span_store_env.record_spans(spans, "art1")
    span_store.unmask([spans[0].span_id], client="cerid-clara", reason="operator asked for it")
    rows = audit_log.read(limit=10)
    hit = [r for r in rows if r["action"] == "spans.unmask"]
    assert hit and hit[0]["actor"] == "cerid-clara"
    assert hit[0]["detail"] == {"span_ids": [spans[0].span_id], "reason": "operator asked for it"}


def test_unmask_refuses_when_it_cannot_audit(span_store_env, monkeypatch):
    _, spans = span_store.mask_for_store("SSN 123-45-6789")
    span_store_env.record_spans(spans, "art1")

    def broken(*a, **k):
        raise audit_log.AuditLogError("disk full")

    monkeypatch.setattr(audit_log, "record", broken)
    with pytest.raises(audit_log.AuditLogError):
        span_store.unmask([spans[0].span_id], client="gui", reason="r")


def test_candidates_queue_once_with_masked_context(span_store_env):
    text = "She lives at 12 Oak Street. SSN 123-45-6789."
    spans = candidates(text, "12 Oak Street")
    assert span_store_env.record_candidates(text, spans, "art1", "general") == 1
    assert span_store_env.record_candidates(text, spans, "art1", "general") == 0
    [c] = span_store_env.open_candidates(10)
    assert (c.kind, c.value, c.domain) == ("address", "12 Oak Street", "general")
    assert c.context_masked == "She lives at [candidate address]. SSN [ssn ••••6789]."
    span_store_env.close_candidate(c.candidate_id, "ordinary", "script", "undecided")
    assert span_store_env.open_candidates(10) == []
    assert span_store_env.stats()["candidate"]["by_kind"] == {"address": {"ordinary": 1}}


def test_store_needs_both_keys(monkeypatch, tmp_path):
    from utils.encryption import reset_encryptor

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CERID_ENCRYPTION_KEY", raising=False)
    reset_encryptor()
    _seed_test_registry()
    try:
        assert span_store.store_ready() is False
        with pytest.raises(span_store.SpanStoreUnavailable):
            span_store.SpanStore().record_spans(span_store.mask_for_store("SSN 123-45-6789")[1], "a")
    finally:
        reset_encryptor()


def test_boot_refuses_encryption_without_a_span_key(monkeypatch):
    import config.settings

    monkeypatch.setenv("CERID_ENCRYPTION_KEY", "x")
    monkeypatch.setattr(config.settings, "CERID_SPAN_KEY", "")
    monkeypatch.delenv("CERID_SPAN_KEY", raising=False)
    assert "CERID_SPAN_KEY is required" in span_store.span_key_refusal()
    monkeypatch.setenv("CERID_SPAN_KEY", "k")
    assert span_store.span_key_refusal() == ""
    monkeypatch.delenv("CERID_SPAN_KEY")
    monkeypatch.delenv("CERID_ENCRYPTION_KEY")
    assert span_store.span_key_refusal() == ""


def test_many_candidates_record_in_linear_time(span_store_env):
    import time

    from core.privacy.spans import MaskedSpan

    text = "".join(f"She lives at {i} Oak Street; SSN 123-45-6789. " for i in range(5000))
    spans, start = [], 0
    for i in range(5000):
        value = f"{i} Oak Street"
        start = text.index(value, start)
        spans.append(MaskedSpan("address", start, start + len(value), "candidate", value, "", "", "[address]"))
        start += len(value)
    started = time.monotonic()
    added = span_store_env.record_candidates(text, spans, "art1", "general")
    assert time.monotonic() - started < 2
    assert added == 5000
    first = span_store_env.open_candidates(1)[0]
    assert "[candidate address]" in first.context_masked
    assert "123-45-6789" not in first.context_masked


def test_a_candidates_table_from_before_kinds_is_migrated(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    from utils.encryption import reset_encryptor

    monkeypatch.setenv("CERID_ENCRYPTION_KEY", Fernet.generate_key().decode())
    reset_encryptor()
    path = tmp_path / "spans.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE candidates (candidate_id TEXT PRIMARY KEY, artifact_id TEXT NOT NULL, "
            "domain TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, value_key TEXT NOT NULL, value_enc TEXT NOT NULL, "
            "context_masked TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL, "
            "settled_at TEXT NOT NULL DEFAULT '', settled_by TEXT NOT NULL DEFAULT '', "
            "reason TEXT NOT NULL DEFAULT '', UNIQUE (artifact_id, value_key))",
        )
        conn.execute("INSERT INTO candidates (candidate_id, artifact_id, kind, value_key, value_enc, "
                     "context_masked, created_at) VALUES ('c_1', 'a1', 'address', 'k', 'v', 'ctx', 'now')")
    store = span_store.SpanStore(path)
    try:
        rows = sqlite3.connect(path).execute("SELECT candidate_id, owner_kind FROM candidates").fetchall()
        assert rows == [("c_1", "artifact")]
        store.forget_owner("artifact", "a1")
        assert sqlite3.connect(path).execute("SELECT count(*) FROM candidates").fetchone()[0] == 0
    finally:
        reset_encryptor()


def _legacy_candidates(path, rows):
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE candidates (candidate_id TEXT PRIMARY KEY, artifact_id TEXT NOT NULL, "
            "domain TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, value_key TEXT NOT NULL, value_enc TEXT NOT NULL, "
            "context_masked TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL, "
            "settled_at TEXT NOT NULL DEFAULT '', settled_by TEXT NOT NULL DEFAULT '', "
            "reason TEXT NOT NULL DEFAULT '', UNIQUE (artifact_id, value_key))",
        )
        for cid, owner, domain in rows:
            conn.execute("INSERT INTO candidates (candidate_id, artifact_id, domain, kind, value_key, value_enc, "
                         "context_masked, created_at) VALUES (?, ?, ?, 'address', ?, 'v', 'ctx', 'now')",
                         (cid, owner, domain, cid))


def test_legacy_candidates_are_classified_by_the_migration(tmp_path):
    path = tmp_path / "spans.sqlite"
    _legacy_candidates(path, [("c_1", "mem-1", "conversations"), ("c_2", "art-1", "general")])
    store = span_store.SpanStore(path)
    owners = {"mem-1": "memory", "art-1": "artifact"}
    span_store.migrate_bare_owner_keys(store, lambda oid, dom: owners[oid])
    rows = sorted(sqlite3.connect(path).execute("SELECT candidate_id, owner_kind, owner_classified FROM candidates"))
    assert rows == [("c_1", "memory", 1), ("c_2", "artifact", 1)]
    store.forget_owner("memory", "mem-1")
    assert [r[0] for r in sqlite3.connect(path).execute("SELECT candidate_id FROM candidates")] == ["c_2"]


@pytest.mark.parametrize("kind", ["memory", "conversation"])
def test_forget_drops_an_unclassified_legacy_candidate(tmp_path, kind):
    path = tmp_path / "spans.sqlite"
    _legacy_candidates(path, [("c_1", "same-id", "conversations")])
    store = span_store.SpanStore(path)
    store.forget_owner(kind, "same-id")
    assert sqlite3.connect(path).execute("SELECT count(*) FROM candidates").fetchone()[0] == 0


def test_forgetting_a_memory_keeps_a_classified_artifacts_candidate(tmp_path):
    path = tmp_path / "spans.sqlite"
    _legacy_candidates(path, [("c_1", "same-id", "general")])
    store = span_store.SpanStore(path)
    span_store.migrate_bare_owner_keys(store, lambda oid, dom: "artifact")
    store.forget_owner("memory", "same-id")
    assert sqlite3.connect(path).execute("SELECT count(*) FROM candidates").fetchone()[0] == 1
