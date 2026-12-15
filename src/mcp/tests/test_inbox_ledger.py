# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Inbox ledger schema and the open-proposal rule."""
from __future__ import annotations

from pathlib import Path

import pytest

from app.inbox.ledger import InboxLedger


def test_account_roundtrip_defaults_folder_sort_off(tmp_path: Path):
    ledger = InboxLedger(tmp_path / "inbox.sqlite")
    ledger.upsert_account(provider="gmail", address="a@example.com", display_name="A")
    account = ledger.get_account("gmail", "a@example.com")
    assert account is not None
    assert account["folder_sort"] is False
    assert account["included"] is True
    assert "utilities" not in account
    assert account["auto_apply"] == []
    assert account["consent"] == "readonly"
    assert account["removed"] is False
    assert account["last_apply"] == ""
    assert account["last_rejection"] == ""


def test_new_proposal_supersedes_the_open_one(tmp_path: Path):
    ledger = InboxLedger(tmp_path / "inbox.sqlite")
    first = ledger.propose(
        account_address="a@example.com",
        source="gmail",
        provider_thread_id="t1",
        category="promo",
        utility="none",
        action="archive",
        band="local-small",
    )
    second = ledger.propose(
        account_address="a@example.com",
        source="gmail",
        provider_thread_id="t1",
        category="actionable",
        utility="correspondence",
        action="keep",
        band="local-chat",
    )
    assert ledger.get_decision(first)["status"] == "superseded"
    assert ledger.open_proposal("gmail", "t1")["id"] == second
    assert ledger.get_decision(second)["created"]


def test_migrate_adds_account_columns_on_an_existing_file(tmp_path: Path):
    import sqlite3

    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE accounts (
            provider TEXT NOT NULL,
            address TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            included INTEGER NOT NULL DEFAULT 1,
            folder_sort INTEGER NOT NULL DEFAULT 0,
            auto_apply TEXT NOT NULL DEFAULT '[]',
            utilities TEXT NOT NULL DEFAULT '["correspondence","financial"]',
            consent TEXT NOT NULL DEFAULT 'readonly',
            PRIMARY KEY (provider, address)
        )
        """,
    )
    conn.execute("INSERT INTO accounts (provider, address) VALUES ('gmail', 'a@example.com')")
    conn.commit()
    conn.close()

    ledger = InboxLedger(path)
    account = ledger.get_account("gmail", "a@example.com")
    assert account is not None
    assert account["removed"] is False
    assert "utilities" not in account
    assert account["last_read"] == ""
    assert account["included"] is True


def test_receipt_text_masks_cards_and_keeps_payee_amount_and_account_number(tmp_path: Path, span_store_env):
    import json
    import sqlite3

    ledger = InboxLedger(tmp_path / "inbox.sqlite")
    decision = ledger.propose(
        account_address="a@example.com", source="gmail", provider_thread_id="t9",
        category="financial", utility="bill", action="keep", band="local-small",
        subject="Acme Power bill $84.20 for account 550012340987",
        classification_reason="Statement for card 4111 1111 1111 1111 from Acme Power",
        draft_body="Tax ID 98-7654321 on the reply.",
    )
    raw = json.dumps(json.loads(sqlite3.connect(tmp_path / "inbox.sqlite").execute(
        "SELECT receipt_json FROM decisions WHERE id=?", (decision,)).fetchone()[0]), ensure_ascii=False)
    assert "4111 1111 1111 1111" not in raw and "[card ••••1111 s_" in raw
    # Account numbers are ordinary (operator ruling 2026-12-08).
    assert "account 550012340987" in raw
    assert "Acme Power" in raw and "$84.20" in raw
    # The draft is the reply the apply step writes: it is kept as written.
    assert "Tax ID 98-7654321 on the reply." in raw
    ledger.record(decision, status="applied", receipt={"subject": "EIN 98-7654321", "moved": True})
    after = json.loads(ledger.get_decision(decision)["receipt_json"])
    assert after["subject"].startswith("EIN [tax-id ••••4321 s_") and after["moved"] is True


def test_financial_card_keeps_payee_amount_and_account_number(span_store_env):
    from core.agents.inbox_triage import TriagedThread, _financial_card
    from core.privacy.store import mask_for_store

    thread = TriagedThread.__new__(TriagedThread)
    thread.participants = []
    thread.subject = "Your statement for account 550012340987"
    thread.thread_id = "t1"
    card = _financial_card(thread, "From: billing@acmepower.com\nAmount due $84.20 on 2026-12-01\n")
    masked, _ = mask_for_store(card)
    assert "billing@acmepower.com" in masked and "84.20" in masked
    assert "550012340987" in masked and "[account" not in masked


@pytest.mark.real_registry
def test_receipt_text_is_held_while_the_registry_is_unusable_and_released_by_the_sweep(
    tmp_path: Path, span_store_env, monkeypatch,
):
    import json
    import os
    import sqlite3

    from app.services.span_rewrite import release_held_enrichment
    from core.privacy import registry

    key = os.environ["CERID_SPAN_KEY"]
    monkeypatch.setenv("CERID_SPAN_KEY", "a-key-the-registry-was-not-built-with")
    registry.reset_cache()
    ledger = InboxLedger(tmp_path / "inbox.sqlite")
    decision = ledger.propose(
        account_address="a@example.com", source="gmail", provider_thread_id="t1",
        category="financial", utility="bill", action="keep", band="local-small",
        subject="Acme Power bill $84.20 for EIN 98-7654321",
    )
    db = sqlite3.connect(tmp_path / "inbox.sqlite")
    assert "subject" not in json.loads(ledger.get_decision(decision)["receipt_json"])
    assert db.execute("SELECT count(*) FROM held_receipt_text").fetchone()[0] == 1
    for name in ("inbox.sqlite", "inbox.sqlite-wal"):
        if (tmp_path / name).exists():
            assert b"98-7654321" not in (tmp_path / name).read_bytes()
    assert ledger.release_held_receipts() == 0  # still unusable: nothing moves

    monkeypatch.setenv("CERID_SPAN_KEY", key)
    registry.reset_cache()
    assert release_held_enrichment(None, None)["receipts"] == 1
    subject = json.loads(ledger.get_decision(decision)["receipt_json"])["subject"]
    assert subject.startswith("Acme Power bill $84.20 for EIN [tax-id ••••4321 s_")
    assert db.execute("SELECT count(*) FROM held_receipt_text").fetchone()[0] == 0
    registry.reset_cache()


@pytest.mark.real_registry
def test_a_new_receipt_replaces_held_text(tmp_path: Path, span_store_env, monkeypatch):
    import sqlite3

    from core.privacy import registry

    monkeypatch.setenv("CERID_SPAN_KEY", "a-key-the-registry-was-not-built-with")
    registry.reset_cache()
    ledger = InboxLedger(tmp_path / "inbox.sqlite")
    decision = ledger.propose(
        account_address="a@example.com", source="gmail", provider_thread_id="t2",
        category="financial", utility="bill", action="keep", band="local-small", subject="EIN 98-7654321",
    )
    ledger.record(decision, status="applied", receipt={"moved": True})
    assert sqlite3.connect(tmp_path / "inbox.sqlite").execute("SELECT count(*) FROM held_receipt_text").fetchone()[0] == 0
    registry.reset_cache()


@pytest.mark.real_registry
def test_mask_and_keep_refuses_on_an_unusable_registry(span_store_env, monkeypatch):
    from core.privacy import registry
    from core.privacy.store import mask_and_keep

    monkeypatch.setenv("CERID_SPAN_KEY", "a-key-the-registry-was-not-built-with")
    registry.reset_cache()
    with pytest.raises(registry.RegistryUnavailable):
        mask_and_keep("EIN 98-7654321", domain="inbox")
    registry.reset_cache()
