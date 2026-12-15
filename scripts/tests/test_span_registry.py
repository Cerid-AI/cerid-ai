# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The host registry intake: values go in as keyed hashes and are never echoed."""
from __future__ import annotations

import importlib.util
import io
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("span_registry", ROOT / "scripts" / "span_registry.py")
assert SPEC and SPEC.loader
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)

SECRET = "sk-live-abcdefghijklmnop12345"  # pragma: allowlist secret
CARD = "4417-0032-9911-4457"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """An env file naming a temp DATA_DIR and a span key; nothing from the repo .env."""
    from cryptography.fernet import Fernet

    for name in ("CERID_SPAN_KEY", "DATA_DIR", "CERID_ENCRYPTION_KEY"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / "test.env"
    env_file.write_text(
        f"CERID_SPAN_KEY=cli-test-key\nDATA_DIR={tmp_path / 'data'}\n"
        f"CERID_ENCRYPTION_KEY={Fernet.generate_key().decode()}\n",
        encoding="utf-8",
    )
    yield env_file
    sys.modules.pop("core.privacy.store", None)
    from core.privacy.registry import reset_cache

    reset_cache()


def _run(env_file: Path, argv: list[str], capsys, stdin: str = "", monkeypatch=None) -> str:
    if monkeypatch is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    assert cli.main(argv, env_file=env_file) == 0
    return capsys.readouterr().out


def _rows(env_file: Path) -> list[tuple]:
    data = Path(env_file.read_text().split("DATA_DIR=")[1].splitlines()[0])
    return sqlite3.connect(data / "spans.sqlite").execute("SELECT kind, source, confirmed_by FROM known_values").fetchall()


def test_add_reads_stdin_never_echoes_and_hashes(env, capsys, monkeypatch):
    out = _run(env, ["add", "--kind", "card"], capsys, f"{CARD}\n\n{CARD}\n", monkeypatch)
    assert CARD not in out and "4417" not in out
    assert "registered 1 new card" in out
    assert _rows(env) == [("card", "operator-intake", "operator")]
    data = Path(env.read_text().split("DATA_DIR=")[1].splitlines()[0])
    assert b"4417" not in (data / "spans.sqlite").read_bytes()


def test_secret_values_keep_only_secret_looking_values():
    text = "\n".join([
        f"OPENROUTER_API_KEY={SECRET}",
        'GITHUB_PAT="ghp_abcdefghijklmnopqrstuvwxyz0123456789"',  # pragma: allowlist secret
        "DB_PASSWORD=short",
        "AUTH_URL=https://example.org/oauth/token",
        "SECRET_DIR=/Users/someone/secrets/here",
        "TOKEN_TTL=86400000000000",
        "AUTH_ENABLED=true",
        "LOG_LEVEL=debug-verbose-mode",
        "# COMMENT_TOKEN=not-an-assignment-really",
    ])
    assert cli.secret_values(text) == [SECRET, "ghp_abcdefghijklmnopqrstuvwxyz0123456789"]  # pragma: allowlist secret


def test_scan_env_registers_secrets_from_plain_and_age_files(env, capsys, monkeypatch, tmp_path):
    plain = tmp_path / "a.env"
    plain.write_text(f"API_KEY={SECRET}\nHOST=example.org\n", encoding="utf-8")
    sealed = tmp_path / "b.env.age"
    sealed.write_bytes(b"ciphertext")

    def fake_age(argv, **kw):
        assert argv[:2] == ["age", "-d"] and argv[-1] == str(sealed)
        return type("R", (), {"stdout": "SERVICE_TOKEN=tok-abcdefghijklmnopqrstuvwxyz\n"})()  # pragma: allowlist secret

    monkeypatch.setattr(cli.subprocess, "run", fake_age)
    out = _run(env, ["scan-env", str(plain), str(sealed)], capsys)
    assert SECRET not in out and "tok-abcdef" not in out
    assert "registered 2 new secret" in out
    assert sorted(_rows(env)) == [("secret", "env:a.env", ""), ("secret", "env:b.env.age", "")]


def _store_values(env: Path, values: list[tuple[str, str]]) -> dict[str, str]:
    """Spans the store already holds, as ingest would have kept them."""
    cli._load_env(env)
    from core.privacy.spans import MaskedSpan, last4, token_for
    from core.privacy.store import get_span_store, reset_span_store, stored_span_id
    from utils.encryption import reset_encryptor

    reset_encryptor()
    reset_span_store()
    ids: dict[str, str] = {}
    for kind, value in values:
        sid = stored_span_id(kind, value)
        get_span_store().record_spans(
            [MaskedSpan(kind, 0, len(value), "definite", value, last4(kind, value), sid, token_for(kind, value, sid))],
            "artifact:a1", "general")
        ids[value] = sid
    return ids


def test_propose_confirms_finance_last4_and_lists_the_rest_masked(env, capsys, tmp_path):
    ids = _store_values(env, [("card", "1111222233334444"), ("card", "5555666677778884"),
                              ("account", "9999000011114444")])
    last4 = tmp_path / "last4.txt"
    last4.write_text("Checking ••••4444\nSavings 0000\n", encoding="utf-8")
    out = _run(env, ["propose-from-store", "--last4-file", str(last4)], capsys)
    assert "1 value(s) match a Finance last four; 1 new" in out
    assert ids["5555666677778884"] in out and "••••8884" in out
    assert "5555666677778884" not in out and "1111222233334444" not in out
    assert _rows(env) == [("card", "store", "finance-last4")]
    assert ids["9999000011114444"] not in out  # account numbers are ordinary: never offered


def test_confirm_registers_stored_values_by_span_id(env, capsys):
    ids = _store_values(env, [("card", "5555666677778884"), ("account", "9999000011114444")])
    out = _run(env, ["confirm", ids["5555666677778884"], ids["9999000011114444"], "s_ffffffffffffffff"], capsys)
    assert "an account number, which is ordinary" in out
    assert "registered 1 new" in out and "s_ffffffffffffffff: no stored value" in out
    assert _rows(env) == [("card", "store", "operator")]


def test_list_prints_counts_only(env, capsys, monkeypatch):
    _run(env, ["add", "--kind", "ssn"], capsys, "123-45-6789\n", monkeypatch)
    out = _run(env, ["list"], capsys)
    assert "ssn" in out and "operator-intake" in out and "1" in out
    assert "6789" not in out


def test_a_missing_span_key_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("CERID_SPAN_KEY", raising=False)
    empty = tmp_path / "empty.env"
    empty.write_text(f"DATA_DIR={tmp_path}\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        cli.main(["list"], env_file=empty)


def test_init_creates_an_empty_ready_registry(env, capsys, monkeypatch):
    out = _run(env, ["init"], capsys)
    assert "registry ready" in out
    from core.privacy.registry import known_values, reset_cache

    reset_cache()
    assert known_values().ready is True


def test_add_reports_secrets_that_could_never_match(env, capsys, monkeypatch):
    out = _run(env, ["add", "--kind", "secret"], capsys, "short\nhas a space inside\nfine-secret-value\n", monkeypatch)
    assert "registered 1 new secret" in out and "rejected 2" in out
    assert "short" not in out.replace("shorter", "")


def test_account_is_not_a_kind_and_a_pin_is(env, capsys, monkeypatch):
    with pytest.raises(SystemExit):
        cli.main(["add", "--kind", "account"], env_file=env)
    capsys.readouterr()
    out = _run(env, ["add", "--kind", "pin"], capsys, "4827\n123\n", monkeypatch)
    assert "registered 1 new pin" in out and "rejected 1" in out and "4827" not in out


def test_add_applies_the_shared_shape_bounds(env, capsys, monkeypatch):
    out = _run(env, ["add", "--kind", "ssn"], capsys, "123-45-6789\n12345\n", monkeypatch)
    assert "registered 1 new ssn" in out and "rejected 1" in out and "an SSN has 9 digits" in out
    assert "12345" not in out and "6789" not in out
