#!/usr/bin/env python3
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Known-value registry intake, run on the host with the repo .venv.

Reads CERID_SPAN_KEY (and CERID_ENCRYPTION_KEY, DATA_DIR) from the repo .env
and writes DATA_DIR/spans.sqlite, the file the container reads (a relative
DATA_DIR is under src/mcp, as in the container). The registry holds keyed
hashes only; no value is printed or written.

    span_registry.py add --kind card             # values on stdin, one per line
    span_registry.py scan-env FILE [FILE...]      # KEY=VALUE files, .age decrypted with age -d
    span_registry.py propose-from-store --last4-file FILE
    span_registry.py confirm SPAN_ID [SPAN_ID...]
    span_registry.py list
    span_registry.py init                         # an empty registry under the current key

Until the registry exists under the current CERID_SPAN_KEY, Cerid treats it as
a fault: nothing goes to a cloud model and derived passes are held.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / "src" / "mcp"
AGE_KEY = Path.home() / ".config" / "cerid" / "age-key.txt"

_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASS|PAT|CREDENTIAL|AUTH", re.IGNORECASE)
_SECRET_MIN = 12
_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_QUOTED = re.compile(r"""^(["'])(.*)\1$""", re.DOTALL)
_NOT_SECRET = re.compile(r"^(?:[a-z][a-z0-9+.-]*://\S*|[~./]\S*/\S*|/\S*|[+-]?\d+(?:\.\d+)?|true|false|yes|no|on|off)$",
                         re.IGNORECASE)
_LAST4 = re.compile(r"\b(\d{4})\b")


def _load_env(env_file: Path) -> None:
    """``env_file`` into os.environ (values already exported win), then the MCP tree on sys.path."""
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            m = _ASSIGNMENT.match(line)
            if not m:
                continue
            raw = m.group(2).strip()
            quoted = _QUOTED.match(raw)
            os.environ.setdefault(m.group(1), quoted.group(2) if quoted else raw)
    data_dir = Path(os.environ.get("DATA_DIR", "data"))
    os.environ["DATA_DIR"] = str(data_dir if data_dir.is_absolute() else MCP / data_dir)
    sys.path.insert(0, str(MCP))


def _env_pairs(text: str) -> Iterable[tuple[str, str]]:
    for line in text.splitlines():
        m = _ASSIGNMENT.match(line)
        if not m:
            continue
        raw = m.group(2).strip()
        quoted = _QUOTED.match(raw)
        value = quoted.group(2) if quoted else raw.split(" #", 1)[0].strip()
        yield m.group(1), value


def secret_values(text: str) -> list[str]:
    """Values worth registering from KEY=VALUE text: a secret-named key, 12 or
    more characters, not a URL, a path, a number or a boolean."""
    return [
        value for name, value in _env_pairs(text)
        if _SECRET_NAME.search(name) and len(value) >= _SECRET_MIN and not _NOT_SECRET.match(value)
    ]


def _read_env_file(path: Path) -> str:
    if path.suffix == ".age":
        out = subprocess.run(  # noqa: S603 — fixed argv, no shell
            ["age", "-d", "-i", str(AGE_KEY), str(path)], check=True, capture_output=True, text=True,
        )
        return out.stdout
    return path.read_text(encoding="utf-8")


def cmd_add(kind: str) -> int:
    from core.privacy.registry import register

    values = [line.strip() for line in sys.stdin if line.strip()]
    out = register(values, kind, source="operator-intake", confirmed_by="operator")
    print(f"read {len(values)}, registered {out.added} new {kind} value(s)")
    _report_rejected(out)
    return 0


def _report_rejected(out: Any) -> None:
    if out.rejected:
        print(f"rejected {out.rejected} value(s) that could never match: {'; '.join(out.reasons)}")


def cmd_scan_env(files: list[str]) -> int:
    from core.privacy.registry import register

    total = 0
    for name in files:
        values = secret_values(_read_env_file(Path(name)))
        out = register(values, "secret", source=f"env:{Path(name).name}")
        total += out.added
        print(f"{Path(name).name}: {len(values)} secret value(s), {out.added} new")
        _report_rejected(out)
    print(f"registered {total} new secret value(s)")
    return 0


def _stored(kinds: frozenset[str]) -> list[tuple[str, str, str]]:
    """``(span_id, kind, value)`` of stored spans of these kinds, decrypted in memory."""
    import sqlite3

    from core.privacy.store import get_span_store

    store = get_span_store()
    with sqlite3.connect(store.path) as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT span_id FROM spans WHERE kind IN (%s) AND value_enc IS NOT NULL" % ",".join("?" * len(kinds)),  # noqa: S608
            sorted(kinds))]
    held = store.values(ids)
    return [(sid, row["kind"], row["value"]) for sid, row in held.items() if isinstance(row.get("value"), str)]


def _held_by(span_id: str) -> str:
    import sqlite3

    from core.privacy.store import get_span_store

    with sqlite3.connect(get_span_store().path) as conn:
        owners = [r[0] for r in conn.execute(
            "SELECT artifact_id FROM span_artifacts WHERE span_id = ? LIMIT 3", (span_id,))]
    return ", ".join(owners) or "(no owner)"


def cmd_propose(last4_file: str) -> int:
    from core.privacy.registry import register
    from core.privacy.spans import last4

    known_tails = set(_LAST4.findall(Path(last4_file).read_text(encoding="utf-8")))
    # Account numbers are ordinary (operator ruling 2026-12-08): cards only.
    stored = _stored(frozenset({"card"}))
    confirmed: dict[str, list[str]] = {}
    pending: list[tuple[str, str, str]] = []
    for sid, kind, value in stored:
        tail = last4(kind, value) or "".join(ch for ch in value if ch.isdigit())[-4:]
        if tail in known_tails:
            confirmed.setdefault(kind, []).append(value)
        else:
            pending.append((sid, kind, tail))
    added = sum(register(values, kind, source="store", confirmed_by="finance-last4").added
                for kind, values in confirmed.items())
    print(f"{sum(len(v) for v in confirmed.values())} value(s) match a Finance last four; {added} new")
    if pending:
        print("Not confirmed (span_id  kind  last4  held by):")
        for sid, kind, tail in pending:
            print(f"  {sid}  {kind}  ••••{tail}  {_held_by(sid)}")
        print("Confirm real ones with: span_registry.py confirm SPAN_ID ...")
    return 0


def cmd_confirm(span_ids: list[str]) -> int:
    from core.privacy.registry import NUMERIC_KINDS, register
    from core.privacy.store import get_span_store

    held = get_span_store().values(span_ids)
    by_kind: dict[str, list[str]] = {}
    for sid in span_ids:
        row = held.get(sid)
        if row and row.get("kind") == "account":
            print(f"  {sid}: an account number, which is ordinary; not registered")
            continue
        if not row or not isinstance(row.get("value"), str) or row["kind"] not in NUMERIC_KINDS:
            print(f"  {sid}: no stored value to confirm")
            continue
        by_kind.setdefault(row["kind"], []).append(row["value"])
    added = sum(register(v, k, source="store", confirmed_by="operator").added for k, v in by_kind.items())
    print(f"registered {added} new value(s)")
    return 0


def cmd_init() -> int:
    from core.privacy.registry import initialise

    initialise()
    print("registry ready under the current CERID_SPAN_KEY")
    return 0


def cmd_list() -> int:
    from core.privacy.registry import counts, known_values

    rows = counts()
    if not rows:
        print("the registry is empty")
    for kind, source, n in rows:
        print(f"{kind:10} {source:28} {n}")
    state = known_values()
    if state.legacy_rows:
        print(f"legacy_rows {state.legacy_rows}: numeric values with no length; every length is checked")
    return 0


def main(argv: list[str] | None = None, env_file: Path = ROOT / ".env") -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add", help="register values read from stdin, one per line")
    add.add_argument("--kind", required=True, choices=["ssn", "identity", "tax-id", "card", "dob", "pin", "secret"],
                     help="account numbers are ordinary and not registered (operator ruling 2026-12-08)")
    scan = sub.add_parser("scan-env", help="register secret values from KEY=VALUE files")
    scan.add_argument("files", nargs="+")
    prop = sub.add_parser("propose-from-store", help="confirm stored card values against Finance's last four")
    prop.add_argument("--last4-file", required=True)
    conf = sub.add_parser("confirm", help="register stored values by span id")
    conf.add_argument("span_ids", nargs="+")
    sub.add_parser("list", help="kinds, sources and counts")
    sub.add_parser("init", help="create the registry (empty) under the current key")
    args = parser.parse_args(argv)
    _load_env(env_file)
    if not os.environ.get("CERID_SPAN_KEY"):
        parser.error("CERID_SPAN_KEY is not set (repo .env)")
    if args.cmd == "add":
        return cmd_add(args.kind)
    if args.cmd == "scan-env":
        return cmd_scan_env(args.files)
    if args.cmd == "propose-from-store":
        return cmd_propose(args.last4_file)
    if args.cmd == "confirm":
        return cmd_confirm(args.span_ids)
    if args.cmd == "init":
        return cmd_init()
    return cmd_list()


if __name__ == "__main__":
    raise SystemExit(main())
