# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Key provisioning, /health invariant and startup warning for field encryption."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from utils import encryption
from utils.encryption_key import (
    ENV_VAR,
    ensure_key_in_env_file,
    ensure_key_in_env_text,
    env_text_has_key,
    generate_key,
    is_valid_key,
    key_invariant,
)

HELPER = Path(__file__).resolve().parents[1] / "utils" / "encryption_key.py"


def _value(path: Path) -> str:
    for line in path.read_text().splitlines():
        if line.startswith(f"{ENV_VAR}="):
            return line.split("=", 1)[1]
    return ""


def test_fresh_env_file_gets_valid_fernet_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text("NEO4J_USER=neo4j\n" f"{ENV_VAR}=\n" "REDIS_PASSWORD=\n")
    assert ensure_key_in_env_file(env) is True
    minted = _value(env)
    assert is_valid_key(minted)
    Fernet(minted.encode())  # real Fernet accepts it
    assert env.read_text().count(ENV_VAR) == 1
    assert "NEO4J_USER=neo4j\n" in env.read_text()


def test_missing_variable_is_appended_without_trailing_newline(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1")
    assert ensure_key_in_env_file(env) is True
    assert env.read_text().startswith("A=1\n")
    assert is_valid_key(_value(env))


def test_missing_file_is_created(tmp_path):
    env = tmp_path / ".env"
    assert ensure_key_in_env_file(env) is True
    assert is_valid_key(_value(env))


def test_existing_key_is_byte_identical(tmp_path):
    env = tmp_path / ".env"
    existing = Fernet.generate_key().decode()
    original = f"# c\nA=1\n{ENV_VAR}={existing}\nB=2\n"
    env.write_text(original)
    assert ensure_key_in_env_file(env) is False
    assert env.read_text() == original


def test_existing_malformed_key_is_not_touched(tmp_path):
    env = tmp_path / ".env"
    bogus = "x" + Fernet.generate_key().decode()[:10]
    original = f"{ENV_VAR}={bogus}\n"
    env.write_text(original)
    assert ensure_key_in_env_file(env) is False
    assert env.read_text() == original


def test_second_run_is_unchanged(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"{ENV_VAR}=\nA=1\n")
    assert ensure_key_in_env_file(env) is True
    after_first = env.read_bytes()
    assert ensure_key_in_env_file(env) is False
    assert env.read_bytes() == after_first


def test_commented_line_does_not_count_as_a_key():
    text = f"# {ENV_VAR}=something\n"
    new_text, changed = ensure_key_in_env_text(text)
    assert changed and text in new_text
    assert is_valid_key(new_text.splitlines()[-1].split("=", 1)[1])


def test_cli_ensure_env_reports_created_then_kept(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"{ENV_VAR}=\n")
    cmd = [sys.executable, str(HELPER), "ensure-env", str(env)]
    first = subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert first.stdout.strip() == "created"
    snapshot = env.read_bytes()
    second = subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert second.stdout.strip() == "kept"
    assert env.read_bytes() == snapshot


def test_invariant_unhealthy_when_absent():
    inv = key_invariant("")
    assert inv["ok"] is False and inv["state"] == "absent"
    assert ENV_VAR in inv["reason"]
    assert key_invariant(None)["state"] == "absent"


def test_invariant_unhealthy_when_malformed():
    inv = key_invariant("not-a-fernet-key")
    assert inv["ok"] is False and inv["state"] == "malformed"


def test_invariant_healthy_when_valid():
    inv = key_invariant(Fernet.generate_key().decode())
    assert inv["ok"] is True and inv["state"] == "valid"


def test_health_payload_carries_invariant_without_lowering_status(monkeypatch):
    from app.routers import health

    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setattr(health, "health_check", lambda: {"status": "healthy", "services": {}})
    monkeypatch.setattr(health, "_invariants_snapshot", lambda: {"healthy_invariants": True})
    payload = health._build_health_payload()
    assert payload["invariants"]["encryption_key"]["state"] == "absent"
    assert payload["invariants"]["healthy_invariants"] is True
    assert payload["status"] == "healthy"

    monkeypatch.setenv(ENV_VAR, Fernet.generate_key().decode())
    payload = health._build_health_payload()
    assert payload["invariants"]["encryption_key"]["ok"] is True


def test_startup_warning_when_key_absent(monkeypatch, caplog):
    monkeypatch.delenv(ENV_VAR, raising=False)
    with caplog.at_level(logging.WARNING, logger="ai-companion.encryption"):
        assert encryption.warn_if_key_missing() is True
    rec = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert rec and ENV_VAR in rec[0].getMessage()
    assert "plaintext" in rec[0].getMessage()


def test_no_startup_warning_when_key_present(monkeypatch, caplog):
    monkeypatch.setenv(ENV_VAR, Fernet.generate_key().decode())
    with caplog.at_level(logging.WARNING, logger="ai-companion.encryption"):
        assert encryption.warn_if_key_missing() is False
    assert not caplog.records


@pytest.mark.parametrize("has_key", [False, True])
def test_wizard_provisions_only_when_absent(tmp_path, monkeypatch, has_key):
    import asyncio

    from app.routers import setup

    env = tmp_path / ".env"
    existing = Fernet.generate_key().decode()
    env.write_text(f"{ENV_VAR}={existing}\n" if has_key else f"{ENV_VAR}=\n")
    monkeypatch.setattr(setup, "_ENV_FILE", env)
    monkeypatch.setattr(setup, "_is_configured", lambda: False)
    monkeypatch.delenv(ENV_VAR, raising=False)
    # configure() copies the non-key updates into os.environ. setenv records
    # the prior state for undo; delenv of an absent var records nothing, so
    # the value configure writes would leak into later tests.
    monkeypatch.setenv("CERID_LIGHTWEIGHT", "")

    async def _noop() -> None:
        return None

    monkeypatch.setattr(setup, "_post_configure_warmup", _noop)

    async def _run():
        req = setup.ConfigureRequest(lightweight_mode=True)
        resp = await setup.configure(req)
        await asyncio.sleep(0)  # let the scheduled warmup task finish
        return resp

    resp = asyncio.run(_run())
    assert resp.success, resp.error
    if has_key:
        assert _value(env) == existing
    else:
        assert is_valid_key(_value(env))
    # File only: the process env (and so the singleton encryptor) is untouched.
    assert ENV_VAR not in os.environ


# --- helper CLI run as a subprocess, plus wiring guards -----------------------

_HELPER = Path(__file__).resolve().parents[1] / "utils" / "encryption_key.py"
_REPO = Path(__file__).resolve().parents[3]


def _run_ensure(env_path):
    proc = subprocess.run(
        [sys.executable, str(_HELPER), "ensure-env", str(env_path)],
        capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def test_subprocess_ensure_env_missing_file(tmp_path):
    target = tmp_path / ".env"
    assert _run_ensure(target) == "created"
    assert env_text_has_key(target.read_text())


def test_subprocess_ensure_env_empty_assignment(tmp_path):
    target = tmp_path / ".env"
    target.write_text("A=1\nCERID_ENCRYPTION_KEY=\nB=2\n")
    assert _run_ensure(target) == "created"
    text = target.read_text()
    assert env_text_has_key(text)
    assert text.startswith("A=1\n") and text.endswith("B=2\n")


def test_subprocess_ensure_env_existing_key_is_kept(tmp_path):
    target = tmp_path / ".env"
    target.write_text("A=1\nCERID_ENCRYPTION_KEY=" + generate_key() + "\n")
    before = target.read_bytes()
    assert _run_ensure(target) == "kept"
    assert target.read_bytes() == before


def test_subprocess_ensure_env_twice_second_is_kept(tmp_path):
    target = tmp_path / ".env"
    assert _run_ensure(target) == "created"
    after_first = target.read_bytes()
    assert _run_ensure(target) == "kept"
    assert target.read_bytes() == after_first


@pytest.mark.parametrize("script", ["scripts/setup.sh", "scripts/start-cerid.sh"])
def test_install_scripts_reference_the_helper(script):
    text = (_REPO / script).read_text()
    assert "encryption_key.py" in text
    assert "ensure-env" in text


# ---------------------------------------------------------------------------
# Parametrised line-format matrix, run against the Python helper (in process
# and CLI) and the shell fallback. Fixtures are built from runtime keys.
# ---------------------------------------------------------------------------
SHELL_LIB = Path(__file__).resolve().parents[3] / "scripts" / "lib" / "encryption-key.sh"

# (id, builder(existing) -> text, present)
_CASES = [
    ("double-quoted", lambda k: f'A=1\n{ENV_VAR}="{k}"\nB=2\n', True),
    ("single-quoted", lambda k: f"A=1\n{ENV_VAR}='{k}'\nB=2\n", True),
    ("exported", lambda k: f"export {ENV_VAR}={k}\n", True),
    ("spaces-around-eq", lambda k: f"  {ENV_VAR}  =  {k}\n", True),
    ("inline-comment", lambda k: f"{ENV_VAR}={k} # note\n", True),
    ("trailing-ws", lambda k: f"{ENV_VAR}={k}   \t\n", True),
    ("commented-only", lambda k: f"# {ENV_VAR}={k}\nA=1\n", False),
    ("empty", lambda k: f"A=1\n{ENV_VAR}=\nB=2\n", False),
    ("empty-quoted-dq", lambda k: f'{ENV_VAR}=""\n', False),
    ("empty-quoted-sq", lambda k: f"{ENV_VAR}=''\n", False),
    ("exported-empty-spaced", lambda k: f"export {ENV_VAR} = \n", False),
    ("two-empty", lambda k: f"{ENV_VAR}=\nA=1\n{ENV_VAR}=\n", False),
    ("no-assignment", lambda k: "A=1\nB=2\n", False),
    ("missing-file", None, False),
]
_IDS = [c[0] for c in _CASES]


def _effective_values(text: str) -> list[str]:
    """Values of every non-comment assignment line, quotes stripped."""
    import re

    out = []
    for line in text.splitlines():
        m = re.match(rf"^\s*(?:export\s+)?{ENV_VAR}\s*=(.*)$", line)
        if m:
            v = m.group(1).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1].strip()
            out.append(v)
    return out


def _run_python_inproc(path: Path) -> None:
    ensure_key_in_env_file(path)


def _run_python_cli(path: Path) -> None:
    subprocess.run([sys.executable, str(HELPER), "ensure-env", str(path)],
                   check=True, capture_output=True, text=True)


def _run_shell(path: Path) -> None:
    if shutil.which("openssl") is None or shutil.which("bash") is None:
        pytest.skip("openssl/bash not on PATH")
    subprocess.run(
        ["bash", "-c", f'. "{SHELL_LIB}" && cerid_ensure_encryption_key "$1"', "_", str(path)],
        check=True, capture_output=True, text=True,
    )


_RUNNERS = {
    "python-inproc": _run_python_inproc,
    "python-cli": _run_python_cli,
    "shell": _run_shell,
}


@pytest.mark.parametrize("runner", list(_RUNNERS))
@pytest.mark.parametrize("name,build,present", _CASES, ids=_IDS)
def test_line_format_matrix(tmp_path, runner, name, build, present):
    env = tmp_path / ".env"
    existing = generate_key()
    if build is not None:
        env.write_text(build(existing))
    before = env.read_bytes() if env.exists() else None

    _RUNNERS[runner](env)

    if present:
        assert env.read_bytes() == before  # untouched, byte for byte
        return

    after = env.read_text()
    values = _effective_values(after)
    assert values, "no assignment written"
    for v in values:
        assert is_valid_key(v)
        Fernet(v.encode())  # cryptography accepts it
    # The last assignment is what a loader sees; with fill-all they are equal.
    assert len(set(values)) == 1
    if before:
        assert existing not in after or name == "commented-only"
        assert f"# {ENV_VAR}={existing}" in after if name == "commented-only" else True

    snapshot = env.read_bytes()
    _RUNNERS[runner](env)  # second run is a no-op
    assert env.read_bytes() == snapshot
