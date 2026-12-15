# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The backfill: a dry run counts and writes nothing; --apply masks in place, once."""
from __future__ import annotations

import copy
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.mask_existing_spans import main, mask_existing, stored_domains

# Masking matches registered values: the fake ones these tests mask are seeded.
pytestmark = pytest.mark.usefixtures("span_registry")

SSN = "123-45-6789"


class _Collection:
    def __init__(self, rows: dict[str, tuple[str, dict[str, Any]]]) -> None:
        self.rows = rows
        self.updates = 0

    def get(self, limit: int, offset: int, include: list[str], where: dict[str, Any] | None = None) -> dict[str, Any]:
        items = list(self.rows.items())[offset:offset + limit]
        return {"ids": [k for k, _ in items], "documents": [v[0] for _, v in items],
                "metadatas": [v[1] for _, v in items]}

    def update(self, ids: list[str], documents: list[str], metadatas: list[dict[str, Any]]) -> None:
        self.updates += 1
        for cid, doc, meta in zip(ids, documents, metadatas, strict=True):
            self.rows[cid] = (doc, meta)


class _Chroma:
    def __init__(self) -> None:
        self.colls = {
            "domain_general": _Collection({
                "a1_c0": (f"My SSN is {SSN}.", {"artifact_id": "a1"}),
                "a1_c1": ("She lives at 12 Oak Street.", {"artifact_id": "a1"}),
                "a2_c0": ("Nothing sensitive.", {"artifact_id": "a2"}),
            }),
            "domain_messages": _Collection({"m1_c0": ("EIN 98-7654321", {"artifact_id": "m1"})}),
            "domain_messages_hype": _Collection({"m1_c0_hype_0": ("what is EIN 98-7654321?", {"source_artifact_id": "m1"})}),
        }

    def list_collections(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=n) for n in self.colls]

    def get_or_create_collection(self, name: str) -> _Collection:
        return self.colls[name]

    def get_collection(self, name: str) -> _Collection:
        if name not in self.colls:
            raise type("NotFoundError", (Exception,), {})()
        return self.colls[name]


class _Session:
    def __init__(self, graph: dict[str, dict[str, str]]) -> None:
        self.graph = graph

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *a: Any) -> bool:
        return False

    def run(self, cypher: str, **p: Any) -> list[dict[str, Any]]:
        label = "Memory" if ":Memory" in cypher else "Artifact"
        prop = "text" if label == "Memory" else ("summary" if "summary" in cypher else "keywords")
        if cypher.startswith("MATCH (n:") and " SET " in cypher:
            self.graph[label][p["id"]] = p["text"]
            return []
        if prop == "keywords":
            return []
        rows = sorted(self.graph[label].items())[p["skip"]:p["skip"] + p["limit"]]
        return [{"id": i, "text": t} for i, t in rows]


class _Driver:
    def __init__(self) -> None:
        self.graph = {"Artifact": {"a1": f"Summary with SSN {SSN}"}, "Memory": {"mem1": "plain memory"}}

    def session(self) -> _Session:
        return _Session(self.graph)


@pytest.fixture
def stores(monkeypatch):
    for mod in ("core.retrieval.bm25", "core.retrieval.sparse_index"):
        monkeypatch.setattr(f"{mod}.remove_chunks", lambda d, ids: 0)
        monkeypatch.setattr(f"{mod}.index_chunks", lambda d, ids, texts, tenant_id=None: 0)
    return _Chroma(), _Driver()


def test_stored_domains_skip_hype_companions(stores):
    chroma, _ = stores
    assert stored_domains(chroma) == ["general", "messages"]


def test_dry_run_counts_and_writes_nothing(stores):
    chroma, driver = stores
    before = copy.deepcopy({n: c.rows for n, c in chroma.colls.items()}), copy.deepcopy(driver.graph)
    report = mask_existing(chroma, driver, apply=False)
    assert report["domains"]["general"] == {"chunks_scanned": 3, "chunks_changed": 1, "by_kind": {"ssn": 1}, "errors": 0}
    assert report["domains"]["messages"]["chunks_changed"] == 2
    assert report["domains"]["messages"]["by_kind"] == {"tax-id": 2}
    assert report["graph"]["changed"] == 1
    assert ({n: c.rows for n, c in chroma.colls.items()}, driver.graph) == before
    assert all(c.updates == 0 for c in chroma.colls.values())


def test_apply_masks_in_place_keeps_values_and_is_idempotent(stores, span_store_env, monkeypatch):
    chroma, driver = stores
    flushed: list[Any] = []
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: flushed.append(k["domain"]))
    mask_existing(chroma, driver, apply=True)
    assert sorted(flushed, key=str) == sorted(["general", "messages", None], key=str)
    general = chroma.colls["domain_general"].rows
    assert SSN not in general["a1_c0"][0] and "[ssn ••••6789 s_" in general["a1_c0"][0]
    assert "98-7654321" not in chroma.colls["domain_messages_hype"].rows["m1_c0_hype_0"][0]
    assert SSN not in driver.graph["Artifact"]["a1"]
    held = sqlite3.connect(span_store_env.path).execute(
        "SELECT kind, count(*) FROM spans GROUP BY kind ORDER BY kind").fetchall()
    assert held == [("ssn", 1), ("tax-id", 1)]
    links = {r[0] for r in sqlite3.connect(span_store_env.path).execute("SELECT artifact_id FROM span_artifacts")}
    assert links == {"artifact:a1", "artifact:m1"}
    assert span_store_env.open_candidates() == []
    flushed.clear()
    again = mask_existing(chroma, driver, apply=True)
    assert flushed == []
    assert all(d["chunks_changed"] == 0 for d in again["domains"].values())
    assert again["graph"]["changed"] == 0


def test_apply_needs_a_backup_flag():
    with pytest.raises(SystemExit):
        main(["--apply"])


def test_apply_needs_the_span_store(stores, monkeypatch):
    from utils.encryption import reset_encryptor

    chroma, driver = stores
    monkeypatch.delenv("CERID_ENCRYPTION_KEY", raising=False)
    reset_encryptor()
    try:
        with pytest.raises(SystemExit):
            mask_existing(chroma, driver, apply=True)
    finally:
        reset_encryptor()
    assert all(c.updates == 0 for c in chroma.colls.values())


def test_remask_restores_a_date_an_older_detector_took_for_an_account_and_keeps_real_spans(stores, span_store_env, monkeypatch):
    from core.privacy.spans import MaskedSpan, token_for
    from core.privacy.store import mask_for_store, stored_span_id

    chroma, driver = stores
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: None)
    audited: list[Any] = []
    monkeypatch.setattr("core.utils.audit_log.record", lambda *a, **k: audited.append(k.get("detail")))
    date = "2026-10-10"
    sid = stored_span_id("account", date)
    span_store_env.record_spans([MaskedSpan("account", 0, 0, "definite", date, "1010", sid, token_for("account", date, sid))], "artifact:g1", "general")
    real, _ = mask_for_store("EIN 98-7654321")
    span_store_env.record_spans(mask_for_store("EIN 98-7654321")[1], "artifact:g1", "general")
    chroma.colls["domain_general"].rows["g1_c0"] = (
        f"Verified on the corrected account, VERIFIED LIVE {token_for('account', date, sid)}; {real}",
        {"artifact_id": "g1"},
    )
    report = mask_existing(chroma, driver, apply=True, remask=True)
    text = chroma.colls["domain_general"].rows["g1_c0"][0]
    assert f"VERIFIED LIVE {date}" in text
    assert real in text and "98-7654321" not in text
    unmasks = [d for d in audited if "reason" in d]
    assert unmasks and all(d["reason"].startswith("remask") for d in unmasks)
    left = [{"span_id": sid, "kind": "account", "last4": "1010", "owner": "artifact:g1"}]
    assert report["left_unmasked"] == left
    assert left[0] in audited and date not in repr(report["left_unmasked"])


def test_remask_restores_only_tokens_the_store_records_for_that_owner(stores, span_store_env, monkeypatch):
    from core.privacy.spans import MaskedSpan, token_for
    from core.privacy.store import stored_span_id

    chroma, driver = stores
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: None)
    date = "2026-10-10"
    sid = stored_span_id("account", date)
    span_store_env.record_spans([MaskedSpan("account", 0, 0, "definite", date, "1010", sid, token_for("account", date, sid))], "artifact:other", "general")
    token = token_for("account", date, sid)
    chroma.colls["domain_general"].rows["g2_c0"] = (f"copied token {token} here", {"artifact_id": "g2"})
    report = mask_existing(chroma, driver, apply=True, remask=True)
    assert chroma.colls["domain_general"].rows["g2_c0"][0] == f"copied token {token} here"
    assert report["left_unmasked"] == []


def test_a_remask_dry_run_counts_only_real_changes(stores, span_store_env, monkeypatch):
    """Stored tokens that the current detector would write again are not changes."""
    from core.privacy.store import mask_for_store

    chroma, driver = stores
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: None)
    mask_existing(chroma, driver, apply=True)
    real, spans = mask_for_store("EIN 98-7654321")
    span_store_env.record_spans(spans, "artifact:g3", "general")
    chroma.colls["domain_general"].rows["g3_c0"] = (real, {"artifact_id": "g3"})
    report = mask_existing(chroma, driver, apply=False, remask=True)
    assert report["domains"]["general"]["chunks_changed"] == 0
    assert report["graph"]["changed"] == 0


@pytest.mark.real_registry
def test_an_unusable_registry_stops_the_backfill(stores, tmp_path, monkeypatch):
    from core.privacy import registry

    chroma, driver = stores
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "none"))
    registry.reset_cache()
    with pytest.raises(SystemExit):
        mask_existing(chroma, driver, apply=False)
    registry.reset_cache()


def test_remask_restores_stored_account_tokens_and_the_dry_run_counts_them(stores, span_store_env, monkeypatch):
    """Account numbers are ordinary (2026-12-08): a stored account token goes back to its value."""
    from core.privacy.spans import MaskedSpan, token_for
    from core.privacy.store import stored_span_id

    chroma, driver = stores
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: None)
    acct = "4417003291"
    sid = stored_span_id("account", acct)
    span_store_env.record_spans([MaskedSpan("account", 0, 0, "definite", acct, "3291", sid, token_for("account", acct, sid))],
                                "artifact:g4", "general")
    token = f"[account ••••3291 {sid}]"
    chroma.colls["domain_general"].rows["g4_c0"] = (f"Paid from account {token} today", {"artifact_id": "g4"})
    dry = mask_existing(chroma, driver, apply=False, remask=True)
    assert dry["domains"]["general"]["chunks_changed"] >= 1
    assert chroma.colls["domain_general"].rows["g4_c0"][0] == f"Paid from account {token} today"
    report = mask_existing(chroma, driver, apply=True, remask=True)
    assert chroma.colls["domain_general"].rows["g4_c0"][0] == f"Paid from account {acct} today"
    assert {"span_id": sid, "kind": "account", "last4": "3291", "owner": "artifact:g4"} in report["left_unmasked"]


def test_a_restored_value_inside_a_wider_new_span_is_not_reported_unmasked(stores, span_store_env, monkeypatch):
    from core.privacy.spans import MaskedSpan, token_for
    from core.privacy.store import stored_span_id

    chroma, driver = stores
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: None)
    part = "4111 1111 1111"
    sid = stored_span_id("card", part)
    span_store_env.record_spans([MaskedSpan("card", 0, 0, "definite", part, "1111", sid, token_for("card", part, sid))],
                                "artifact:g5", "general")
    chroma.colls["domain_general"].rows["g5_c0"] = (f"card {token_for('card', part, sid)} 1111 on file", {"artifact_id": "g5"})
    report = mask_existing(chroma, driver, apply=False, remask=True)
    assert all(r["span_id"] != sid for r in report["left_unmasked"])


@pytest.mark.parametrize("card", [
    "4111 1111 1111 1111", "4111-1111-1111-1111", "4111.1111.1111.1111", "4111/1111/1111/1111",
    "4111\t1111\t1111\t1111", "3782 822463 10005", "3782-822463-10005", "3782.822463.10005",
    "4111111111111111", "378282246310005",
])
def test_a_stored_card_token_re_masks_to_a_card_in_every_form(stores, span_store_env, monkeypatch, card):
    from core.privacy.spans import MaskedSpan, token_for
    from core.privacy.store import stored_span_id

    chroma, driver = stores
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: None)
    sid = stored_span_id("card", card)
    span_store_env.record_spans([MaskedSpan("card", 0, 0, "definite", card, card[-4:], sid, token_for("card", card, sid))],
                                "artifact:c1", "general")
    chroma.colls["domain_general"].rows["c1_c0"] = (f"Paid by card {token_for('card', card, sid)} 12/27.", {"artifact_id": "c1"})
    report = mask_existing(chroma, driver, apply=True, remask=True)
    text = chroma.colls["domain_general"].rows["c1_c0"][0]
    assert card not in text and "[card " in text
    assert report["left_unmasked"] == []


def test_the_remasker_never_restores_a_pin_token(stores, span_store_env, monkeypatch):
    from core.privacy.spans import MaskedSpan, token_for
    from core.privacy.store import stored_span_id

    chroma, driver = stores
    monkeypatch.setattr("app.services.content_lifecycle.invalidate_caches", lambda **k: None)
    sid = stored_span_id("pin", "9911")
    token = token_for("pin", "9911", sid)
    span_store_env.record_spans([MaskedSpan("pin", 0, 0, "definite", "9911", "", sid, token)], "artifact:p1", "general")
    chroma.colls["domain_general"].rows["p1_c0"] = (f"door code {token} set", {"artifact_id": "p1"})
    unmasked: list[Any] = []
    real_unmask = __import__("core.privacy.store", fromlist=["unmask"]).unmask
    monkeypatch.setattr("core.privacy.store.unmask", lambda ids, **k: unmasked.extend(ids) or real_unmask(ids, **k))
    mask_existing(chroma, driver, apply=True, remask=True)
    assert chroma.colls["domain_general"].rows["p1_c0"][0] == f"door code {token} set"
    assert sid not in unmasked
