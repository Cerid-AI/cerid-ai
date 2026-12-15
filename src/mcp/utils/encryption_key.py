# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Provision and validate ``CERID_ENCRYPTION_KEY`` — standard library only.

Shared by ``scripts/setup.sh`` (run as a script, before any dependency is
installed on the host), the server-side setup wizard
(``app/routers/setup.py``) and the ``/health`` encryption invariant.

A Fernet key is 32 random bytes, URL-safe base64 encoded; ``generate_key``
produces exactly that without importing ``cryptography``, so it works on a
bare host interpreter.

Rules for ``ensure_key_in_env_text`` / ``ensure_key_in_env_file``:
  * a key is written only when the variable is absent or has an empty value;
  * an existing non-empty value is never overwritten, rotated or reformatted
    (even a malformed one — that is for the operator to see and fix);
  * a second run is a no-op.

CLI::

    python encryption_key.py ensure-env /path/to/.env   # prints "created" or "kept"
    python encryption_key.py generate                   # prints a new key
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import sys
from pathlib import Path

ENV_VAR = "CERID_ENCRYPTION_KEY"
_KEY_BYTES = 32

_ASSIGNMENT = re.compile(rf"^\s*(?:export\s+)?{ENV_VAR}\s*=(.*)$")
_QUOTED = re.compile(r"([\"'])(.*)\1", re.DOTALL)


def generate_key() -> str:
    """Return a new valid Fernet key (URL-safe base64 of 32 random bytes)."""
    return base64.urlsafe_b64encode(os.urandom(_KEY_BYTES)).decode("ascii")


def is_valid_key(value: str | bytes | None) -> bool:
    """True when *value* is a key Fernet would accept."""
    if not value:
        return False
    try:
        raw = value.encode("ascii") if isinstance(value, str) else value
        return len(base64.urlsafe_b64decode(raw)) == _KEY_BYTES
    except (ValueError, binascii.Error, UnicodeEncodeError):
        return False


def _unquote(raw: str) -> str:
    value = raw.strip()
    m = _QUOTED.fullmatch(value)
    return m.group(2).strip() if m else value


def env_text_has_key(text: str) -> bool:
    """True when *text* already assigns a non-empty ``CERID_ENCRYPTION_KEY``."""
    for line in text.splitlines():
        m = _ASSIGNMENT.match(line)
        if m and _unquote(m.group(1)):
            return True
    return False


def ensure_key_in_env_text(text: str) -> tuple[str, bool]:
    """Return ``(new_text, changed)`` with a key present in env-file *text*.

    Unchanged when a non-empty value exists. An empty assignment is filled in
    place (every one, as the last assignment wins when the file is loaded); otherwise a line is appended.
    """
    if env_text_has_key(text):
        return text, False
    line_value = f"{ENV_VAR}={generate_key()}\n"
    lines = text.splitlines(keepends=True)
    filled = False
    for i, line in enumerate(lines):
        if _ASSIGNMENT.match(line):
            lines[i] = line_value
            filled = True
    if filled:
        return "".join(lines), True
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(line_value)
    return "".join(lines), True


def ensure_key_in_env_file(path: str | os.PathLike[str]) -> bool:
    """Provision a key in the env file at *path*; True when one was written.

    Written in place (not replaced) — the file may be a single-file bind mount.
    A missing file is created holding only the key.
    """
    p = Path(path)
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    new_text, changed = ensure_key_in_env_text(text)
    if changed:
        p.write_text(new_text, encoding="utf-8")
        try:
            p.chmod(0o600)
        except OSError:
            pass
    return changed


def key_invariant(value: str | None) -> dict:
    """The ``/health`` ``invariants.encryption_key`` block for a key value."""
    if not value:
        return {
            "ok": False,
            "state": "absent",
            "reason": f"{ENV_VAR} is not set: field encryption is off and "
            "per-user API keys, user-state sync files and Chroma chunk summaries "
            "are stored in plaintext",
        }
    if not is_valid_key(value):
        return {
            "ok": False,
            "state": "malformed",
            "reason": f"{ENV_VAR} is set but is not a valid Fernet key "
            "(32 bytes, URL-safe base64): encryption is not operational",
        }
    return {"ok": True, "state": "valid", "reason": "valid Fernet key present"}


def _main(argv: list[str]) -> int:
    cmd, *args = argv or [""]
    if cmd == "ensure-env" and len(args) == 1:
        print("created" if ensure_key_in_env_file(args[0]) else "kept")
        return 0
    if argv == ["generate"]:
        print(generate_key())
        return 0
    print("usage: encryption_key.py ensure-env <env-file> | generate", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
