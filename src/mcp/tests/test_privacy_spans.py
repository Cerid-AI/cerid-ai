# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The span detector against the estate-spans contract v2: registered values plus a backstop."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from core.privacy import registry
from core.privacy.spans import (
    TOKEN_RE,
    find_spans,
    mask_for_cloud,
    mask_text,
    span_id,
)

# The registry's real state: these tests are about it.
pytestmark = pytest.mark.real_registry

FIXTURE = Path(__file__).parent / "fixtures" / "estate-span-vectors.json"
CANONICAL = Path.home() / "dotfiles" / "docs" / "contracts" / "estate-span-vectors.json"
VECTORS = json.loads(FIXTURE.read_text(encoding="utf-8"))
CASES = VECTORS["cases"]


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    """A registry in a temp DATA_DIR holding the contract's seed values."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    registry.reset_cache()
    for seed in VECTORS["registry_seed"]:
        registry.register([seed["value"]], seed["kind"], source="contract-seed")
    yield tmp_path
    registry.reset_cache()


@pytest.fixture
def identity(seeded):
    """The seed plus a 12-digit ID number, for tests about digit windows."""
    registry.register(["123456789012"], "identity", source="t")
    return seeded


@pytest.fixture
def empty_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    registry.reset_cache()
    yield tmp_path
    registry.reset_cache()


def test_fixture_copy_matches_the_contract():
    if not CANONICAL.exists():
        pytest.skip("the canonical vectors are not on this machine")
    assert FIXTURE.read_bytes() == CANONICAL.read_bytes()


def test_the_vectors_are_version_3_with_a_seed():
    assert VECTORS["version"] == 3 and VECTORS["registry_seed"]


@pytest.mark.parametrize("case", [c for c in CASES if c["spans"]], ids=lambda c: c["name"])
def test_prompt_tokens_carry_the_contract_tails(case, seeded):
    """card, ssn, tax-id and identity keep their last four; pin and secret none."""
    masked = mask_for_cloud(case["text"])
    for span in case["spans"]:
        if span["kind"] in VECTORS["tokens"]:
            assert VECTORS["tokens"][span["kind"]] in masked


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_vector(case, seeded):
    assert [s.as_dict() for s in find_spans(case["text"])] == case["spans"]


@pytest.mark.parametrize("case", [c for c in CASES if c["source"] == "registry"], ids=lambda c: c["name"])
def test_a_registry_case_is_ordinary_without_its_registration(case, empty_registry):
    assert find_spans(case["text"]) == []


def _sid(kind: str, value: str) -> str:
    return span_id(kind, value, "test-span-key")


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_masking_twice_changes_nothing(case, seeded):
    once, _ = mask_text(case["text"], "all", _sid)
    twice, spans = mask_text(once, "all", _sid)
    assert twice == once
    assert spans == []


def test_stored_token_shape(seeded):
    masked, spans = mask_text("My SSN is 123-45-6789 for the form.", "definite", _sid)
    [sp] = spans
    assert (sp.value, sp.last4) == ("123-45-6789", "6789")
    assert sp.token == f"[ssn ••••6789 {sp.span_id}]"
    assert TOKEN_RE.fullmatch(sp.token)
    assert masked == f"My SSN is {sp.token} for the form."


def test_prompt_token_has_no_id(identity):
    assert mask_for_cloud("id 123456789012") == "id [identity ••••9012]"


@pytest.mark.parametrize("kind,value,token", [
    ("ssn", "123-45-6789", "[ssn ••••6789]"),
    ("tax-id", "98-7654321", "[tax-id ••••4321]"),
    ("identity", "AB12345678", "[identity ••••5678]"),  # pragma: allowlist secret
    ("card", "4111111111111111", "[card ••••1111]"),
    # Fewer than 8 digits: no tail, so a short number is not mostly revealed.
    ("tax-id", "12-3456", "[tax-id]"),
    ("identity", "A1234567", "[identity]"),
    ("pin", "48271234", "[pin]"),
    ("secret", "hunter22-very-long-secret", "[secret]"),
])
def test_identifying_numbers_keep_their_last_four_from_eight_digits(kind, value, token):
    from core.privacy.spans import token_for

    assert token_for(kind, value) == token


def test_account_numbers_are_ordinary_and_cannot_be_registered(empty_registry):
    with pytest.raises(ValueError, match="ordinary"):
        registry.register(["123456789012"], "account", source="t")
    assert find_spans("account 123456789012 and routing 021000021") == []


def test_the_migration_removes_registered_account_rows(empty_registry):
    import sqlite3

    registry.register(["123-45-6789"], "ssn", source="t")
    path = empty_registry / "spans.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM registry_meta WHERE name = 'ruling-2026-12-08-accounts-removed'")
        for n in range(5):
            conn.execute("INSERT INTO known_values (hmac, kind, source, added_at, confirmed_by, length) "
                         "VALUES (?, 'account', 'store', 'then', 'finance-last4', 12)", (f"{n:064x}",))
    registry.reset_cache()
    state = registry.known_values()
    assert state.ready and "account" not in state.kinds.values()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM known_values WHERE kind = 'account'").fetchone()[0] == 0
        assert conn.execute("SELECT value FROM registry_meta WHERE name = 'ruling-2026-12-08-accounts-removed'"
                            ).fetchone()[0] == "5"
        assert conn.execute("SELECT count(*) FROM known_values").fetchone()[0] == 1


def test_a_pin_matches_only_beside_a_pin_word(seeded):
    text = "Your PIN is 4827. The invoice we paid last spring came to 4827 dollars in 4827."
    assert [(s.kind, text[s.start:s.end], s.start) for s in find_spans(text)] == [("pin", "4827", 12)]
    assert mask_for_cloud("passcode 4827") == "passcode [pin]"
    assert mask_for_cloud("4827 is the access code") == "[pin] is the access code"
    assert find_spans("the security code" + " " * 30 + "4827") == []
    assert find_spans("PIN 4827-1234") == []  # part of a longer number
    assert find_spans("spine 4827 and pinned 4827") == []


def test_pin_registration_takes_4_to_8_digits(empty_registry):
    out = registry.register(["123", "4827", "12345678", "123456789"], "pin", source="t")
    assert (out.added, out.rejected) == (2, 2)
    assert any("4 to 8" in r for r in out.reasons)


def test_a_registered_pin_is_not_found_by_the_digit_windows(empty_registry):
    registry.register(["482719"], "pin", source="t")
    assert find_spans("order 482719 shipped") == []
    assert [s.kind for s in find_spans("pin 482719")] == ["pin"]


def test_a_secret_never_shows_a_tail(empty_registry):
    masked, spans = mask_text("token ghp_abcdefghijklmnopqrstuvwxyz0123456789 leaked", "definite", _sid)
    assert spans[0].last4 == ""
    assert masked == f"token [secret {spans[0].span_id}] leaked"


def test_registered_value_beside_a_date_is_found(identity):
    text = "paid on 2026-10-10 123456789012 today"
    assert [(s.kind, text[s.start:s.end]) for s in find_spans(text)] == [("identity", "123456789012")]


def test_a_secret_written_as_name_equals_value_is_found(seeded):
    text = "export DB_PASS=hunter22-very-long-secret."
    assert [(s.kind, text[s.start:s.end]) for s in find_spans(text)] == [("secret", "hunter22-very-long-secret")]


def test_same_digits_under_two_kinds_resolve_to_the_first_registered(empty_registry):
    registry.register(["555-11-2222"], "ssn", source="t")
    assert registry.register(["555112222"], "tax-id", source="t").added == 0
    text = "id 555112222"
    assert [s.kind for s in find_spans(text)] == ["ssn"]


def test_a_registered_value_beats_the_card_backstop(empty_registry):
    registry.register(["4111111111111111"], "identity", source="t")
    assert [s.kind for s in find_spans("id 4111 1111 1111 1111")] == ["identity"]


def test_a_registration_invalidates_the_cached_registry(empty_registry):
    assert find_spans("code 77665544332211") == []
    registry.register(["77665544332211"], "identity", source="t")
    assert [s.kind for s in find_spans("code 77665544332211")] == ["identity"]


def test_a_write_from_another_process_is_noticed(empty_registry):
    """The CLI on the host writes the file; the server's cache must see it."""
    import sqlite3

    registry.register(["11223344556677"], "identity", source="t")
    assert find_spans("code 77665544332299") == []
    digest = registry._digest(b"test-span-key", "77665544332299").hex()
    with sqlite3.connect(empty_registry / "spans.sqlite") as conn:
        conn.execute("INSERT INTO known_values (hmac, kind, source, added_at, length) "
                     "VALUES (?, 'identity', 'cli', 'now', 14)", (digest,))
    assert [s.kind for s in find_spans("code 77665544332299")] == ["identity"]


def test_the_registry_never_holds_plaintext(empty_registry):
    import sqlite3

    registry.register(["hunter22-very-long-secret"], "secret", source="t")
    raw = (empty_registry / "spans.sqlite").read_bytes()
    assert b"hunter22" not in raw
    rows = sqlite3.connect(empty_registry / "spans.sqlite").execute("SELECT * FROM known_values").fetchall()
    assert "hunter22" not in repr(rows)


@pytest.mark.parametrize("text", [
    "SSN 987-65-4320",
    "routing 021000021",
    "DE89 3704 0044 0532 0130 00",
    "password: hunter22",
    "date of birth March 3, 1984",
    "She lives at 12 Oak Street",
    "Her diagnosis came back fine.",
    "Order 1234567890123 shipped.",  # 13 digits that fail Luhn
])
def test_guesses_are_gone(text, empty_registry):
    assert find_spans(text) == []


@pytest.mark.parametrize("text,value", [
    ("key gho_abcdefghijklmnopqrstuvwxyz0123456789 here", "gho_abcdefghijklmnopqrstuvwxyz0123456789"),  # pragma: allowlist secret
    ("slack xoxb-1234567890-abcdefghij here", "xoxb-1234567890-abcdefghij"),
    ("grok xai-abcdefghijklmnop1234 here", "xai-abcdefghijklmnop1234"),
    ("ASIAABCDEFGHIJKLMNOP rotated", "ASIAABCDEFGHIJKLMNOP"),  # pragma: allowlist secret
])
def test_provider_tokens_are_backstopped(text, value, empty_registry):
    assert [(s.kind, text[s.start:s.end]) for s in find_spans(text)] == [("secret", value)]


def test_luhn_cards_of_13_to_19_digits(empty_registry):
    assert [s.kind for s in find_spans("card 4222222222222")] == ["card"]  # 13 digits
    assert [s.kind for s in find_spans("card 6011111111111117")] == ["card"]


def test_many_pem_begins_without_end_stay_linear(empty_registry):
    text = "noise -----BEGIN RSA PRIVATE KEY----- word\n" * 10_000  # pragma: allowlist secret
    started = time.monotonic()
    spans = find_spans(text)
    assert time.monotonic() - started < 1
    assert spans and all(s.kind == "secret" for s in spans)


def test_no_size_makes_text_sensitive(empty_registry):
    assert find_spans("ordinary words " * 100_000) == []


@pytest.mark.parametrize("text,found", [
    ("acct 1234/5678/9012 closed", "1234/5678/9012"),
    ("acct (1234)5678-9012 closed", "1234)5678-9012"),
    ("ref 99123456789012 kept", "123456789012"),
    ("on 2026-10-10 123456789012 today", "123456789012"),
])
def test_digit_windows_cross_any_single_separator_and_sit_inside_longer_runs(identity, text, found):
    [span] = find_spans(text)
    assert (span.kind, text[span.start:span.end]) == ("identity", found)


@pytest.mark.parametrize("text", [
    "SECRET=hunter22-very-long-secret",
    "token: 'hunter22-very-long-secret'",
    'pass:"hunter22-very-long-secret"',
    "hunter22-very-long-secret.",
])
def test_a_registered_secret_is_split_out_of_its_surroundings(seeded, text):
    [span] = find_spans(text)
    assert (span.kind, text[span.start:span.end]) == ("secret", "hunter22-very-long-secret")


def test_registration_rejects_secrets_the_tokenizer_cannot_yield(empty_registry):
    out = registry.register(["short", "has a space in it", "inner=equals=sign", "fine-secret-value"], "secret",
                            source="t")
    assert (out.added, out.rejected) == (1, 3)
    assert any("8 characters" in r for r in out.reasons) and any("split" in r for r in out.reasons)


def test_a_registry_span_never_cancels_a_longer_backstop_span(empty_registry):
    registry.register(["111111111111"], "identity", source="t")
    text = "card 4111 1111 1111 1111 on file"
    [span] = find_spans(text)
    assert (span.kind, text[span.start:span.end]) == ("identity", "4111 1111 1111 1111")
    registry.register(["b3BlbnNzaC1rZXktdjEAAAAA"], "secret", source="t")
    pem = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----"  # pragma: allowlist secret
    assert [(s.kind, s.start, s.end) for s in find_spans(pem)] == [("secret", 0, len(pem))]


def test_an_unusable_registry_says_why(tmp_path, monkeypatch, caplog):
    import logging

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    registry.reset_cache()
    caplog.set_level(logging.ERROR, logger="ai-companion.span_registry")
    assert registry.known_values().ready is False  # no file
    registry.register(["123-45-6789"], "ssn", source="t")
    assert registry.known_values().ready is True
    monkeypatch.setenv("CERID_SPAN_KEY", "another-key")
    state = registry.known_values()
    assert state.ready is False and "does not match" in state.reason
    assert find_spans("SSN 123-45-6789") == []
    with pytest.raises(ValueError):
        registry.register(["987-65-4321"], "ssn", source="t")
    monkeypatch.delenv("CERID_SPAN_KEY")
    assert "not set" in registry.known_values().reason
    assert sum("span registry unavailable" in r.getMessage() for r in caplog.records) == 3
    registry.reset_cache()


def test_two_separators_in_a_row_end_a_digit_chain(identity):
    assert find_spans("acct (1234)/5678-9012 closed") == []


def test_scan_counts_candidates_and_hits(seeded):
    from core.privacy.spans import scan_spans

    out = scan_spans("SSN 123-45-6789 and order 555123999 and build abcdefgh12345678")
    assert out.hits == 1 and out.candidates >= 3


def test_a_numeric_value_registered_without_a_length_is_still_masked(empty_registry):
    """A row from before the length column must not be skipped: that would fail open."""
    import sqlite3

    registry.register(["11223344556677"], "identity", source="t")
    digest = registry._digest(b"test-span-key", "123456789").hex()
    with sqlite3.connect(empty_registry / "spans.sqlite") as conn:
        conn.execute("INSERT INTO known_values (hmac, kind, source, added_at) VALUES (?, 'ssn', 'legacy', 'then')",
                     (digest,))
    state = registry.known_values()
    assert state.ready and state.legacy_rows == 1
    assert [s.kind for s in find_spans("SSN 123-45-6789 on file")] == ["ssn"]


@pytest.mark.parametrize("text,found,kind", [
    ("SSN123456789 on the form", "123456789", "ssn"),
    ("ref id123456789012x closed", "123456789012", "identity"),
    ("id:123-45-6789z", "123-45-6789", "ssn"),
    ("EIN98-7654321abc", "98-7654321", "tax-id"),
])
def test_a_registered_value_written_against_letters_is_found(identity, text, found, kind):
    [span] = find_spans(text)
    assert (span.kind, text[span.start:span.end]) == (kind, found)


def test_registered_digits_inside_a_provider_token_leave_it_a_secret(seeded):
    text = "token ghp_abcdefghijklmnopqrstuvwxyz0123456789 leaked"  # pragma: allowlist secret
    [span] = find_spans(text)
    assert (span.kind, text[span.start:span.end]) == ("secret", "ghp_abcdefghijklmnopqrstuvwxyz0123456789")  # pragma: allowlist secret


@pytest.mark.parametrize("text,card", [
    ("Card 4111 1111 1111 1111 exp", "4111 1111 1111 1111"),
    ("Card 4111-1111-1111-1111 exp", "4111-1111-1111-1111"),
    ("Amex 3782 822463 10005 on file", "3782 822463 10005"),
    ("Amex 3782-822463-10005 on file", "3782-822463-10005"),
    ("Card 4111.1111.1111.1111 exp", "4111.1111.1111.1111"),
    ("Card 4111/1111/1111/1111 exp", "4111/1111/1111/1111"),
    ("Card 4111\t1111\t1111\t1111 exp", "4111\t1111\t1111\t1111"),
    ("Amex 3782.822463.10005 on file", "3782.822463.10005"),
    ("Amex 3782/822463/10005 on file", "3782/822463/10005"),
    ("visa 4222222222222 (13)", "4222222222222"),
    ("discover 6011000990139424 ok", "6011000990139424"),
    ("19 digits 4000000000000000006 ok", "4000000000000000006"),
    # Beside other digits: an expiry, a CVV, a count.
    ("4111 1111 1111 1111 12/27", "4111 1111 1111 1111"),
    ("item 1/4111111111111111 billed", "4111111111111111"),
    ("2 4111-1111-1111-1111 123", "4111-1111-1111-1111"),
    ("x 378282246310005.", "378282246310005"),
    # A whole chain of 13 to 19 Luhn-valid digits is a card whatever its separators.
    ("4111 1111-1111 1111 on file", "4111 1111-1111 1111"),
])
def test_every_genuine_card_form_is_backstopped(text, card, empty_registry):
    spans = find_spans(text)
    assert [(s.kind, text[s.start:s.end]) for s in spans] == [("card", card)]


@pytest.mark.parametrize("text", [
    "Card 4111 1111 1111 1112 exp",  # fails Luhn
    "order 1234567890123 shipped",
    # Decimal fractions that happen to pass Luhn (the live store held ten, 2026-12-08).
    "score 0.4111111111111111, then",
    "ratio 1.378282246310005 here",
    "pi-ish 3.4111111111111111.",
    "4111 1111.1111 1111",  # no uniform separator
])
def test_non_cards_are_not_backstopped(text, empty_registry):
    assert find_spans(text) == []


def test_a_pin_and_another_kind_with_the_same_digits_both_match(empty_registry):
    """PINs hash as pin: + digits: neither lookup hides the other."""
    registry.register(["482719"], "pin", source="t")
    registry.register(["482719"], "dob", source="t")
    assert [s.kind for s in find_spans("born 482719 ok")] == ["dob"]
    assert [s.kind for s in find_spans("pin 482719")] == ["pin"]
    state = registry.known_values()
    assert state.kind_of("482719") == "dob" and state.is_pin("482719")


def test_pin_rows_from_before_the_namespace_are_dropped(empty_registry):
    import sqlite3

    registry.register(["4827"], "pin", source="t")
    path = empty_registry / "spans.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM registry_meta WHERE name = 'pin-namespace-2026-12-08'")
        conn.execute("INSERT INTO known_values (hmac, kind, source, added_at, length) "
                     "VALUES (?, 'pin', 'old', 'then', 4)", (registry._digest(b"test-span-key", "1234").hex(),))
    registry.reset_cache()
    assert registry.known_values().pin_lengths == frozenset()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM registry_meta WHERE name = 'pin-namespace-2026-12-08'").fetchone()[0] == "2"
