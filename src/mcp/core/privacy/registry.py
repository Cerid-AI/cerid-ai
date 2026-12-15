# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The known-value registry (estate classification, "What is masked", 2026-12-08).

A span is masked because its value is known, not because it looks like one.
The registry holds HMAC-SHA256(``CERID_SPAN_KEY``, normalized value) with a
kind, a source and who confirmed it; it never holds plaintext (an entry the
operator adds through the API keeps only the last four its token would show,
so the Deck can list it). Numeric kinds
normalize to their digits (and record how many, so the detector hashes only
windows of a registered length); a secret is matched exactly, trimmed.

An unusable registry (no key, no registry file, or a key the registry was not
built with) is a system fault, not "can't tell": :func:`known_values` says so
in ``ready``/``reason``, and the callers keep text off the cloud, hold derived
passes and refuse to mask until it is fixed.

The detector reads the registry through :func:`known_values`, cached in memory
and re-read when the registry's files change (a registration here, or the host
CLI writing the same file).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import sqlite3
import threading
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from core.privacy.spans import _DIGITS_MAX as DIGITS_MAX
from core.privacy.spans import _DIGITS_MIN as DIGITS_MIN
from core.privacy.spans import _luhn, yields_whole_token
from core.utils.time import utcnow_iso

logger = logging.getLogger("ai-companion.span_registry")

# Account numbers are ordinary (operator ruling 2026-12-08): not a registry kind.
NUMERIC_KINDS: frozenset[str] = frozenset({"ssn", "identity", "tax-id", "card", "dob", "pin"})
REGISTRY_KINDS: frozenset[str] = NUMERIC_KINDS | {"secret"}
SECRET_MIN = 8
PIN_MIN, PIN_MAX = 4, 8
# Digit counts a registered value of each numeric kind may have: the shape check
# shared by the host CLI and the operator API.
DIGIT_BOUNDS: dict[str, tuple[int, int]] = {
    "ssn": (9, 9),
    "tax-id": (9, 9),
    "identity": (6, 19),
    "card": (13, 19),
    "dob": (6, 8),
    "pin": (PIN_MIN, PIN_MAX),
}
OPERATOR_SOURCE = "operator"
_ACCOUNTS_REMOVED = "ruling-2026-12-08-accounts-removed"
_PIN_NAMESPACE = "pin-namespace-2026-12-08"
_CHECK_INPUT = b"cerid-span-registry-check"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS known_values (
    hmac TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    confirmed_by TEXT NOT NULL DEFAULT '',
    length INTEGER,
    last4 TEXT
);
CREATE TABLE IF NOT EXISTS registry_meta (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def normalize(kind: str, value: str) -> str:
    """Digits for a numeric kind; a secret exactly as written, trimmed."""
    if kind == "account":
        raise ValueError("account numbers are ordinary (operator ruling 2026-12-08); they are not registered")
    if kind not in REGISTRY_KINDS:
        raise ValueError(f"not a registry kind: {kind!r}")
    if kind in NUMERIC_KINDS:
        return "".join(ch for ch in value if ch.isdigit())
    return value.strip()


def _span_key() -> str:
    # The environment, as config.settings reads it, without importing settings:
    # the host CLI uses this module outside the server.
    return os.getenv("CERID_SPAN_KEY", "")


def default_path() -> Path:
    return Path(os.getenv("DATA_DIR", "data")) / "spans.sqlite"


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(known_values)")}
    if "length" not in columns:
        conn.execute("ALTER TABLE known_values ADD COLUMN length INTEGER")
    if "last4" not in columns:
        conn.execute("ALTER TABLE known_values ADD COLUMN last4 TEXT")
    if conn.execute("SELECT 1 FROM registry_meta WHERE name = ?", (_ACCOUNTS_REMOVED,)).fetchone() is None:
        removed = conn.execute("DELETE FROM known_values WHERE kind = 'account'").rowcount
        conn.execute("INSERT INTO registry_meta (name, value) VALUES (?, ?)", (_ACCOUNTS_REMOVED, str(removed)))
        conn.commit()
        if removed:
            logger.info("span registry: removed %d account row(s); account numbers are ordinary", removed)
    if conn.execute("SELECT 1 FROM registry_meta WHERE name = ?", (_PIN_NAMESPACE,)).fetchone() is None:
        # A keyed hash cannot be re-keyed without the value: PIN rows hashed
        # before the pin namespace are removed and must be registered again.
        dropped = conn.execute("DELETE FROM known_values WHERE kind = 'pin'").rowcount
        conn.execute("INSERT INTO registry_meta (name, value) VALUES (?, ?)", (_PIN_NAMESPACE, str(dropped)))
        conn.commit()
        if dropped:
            logger.warning("span registry: removed %d PIN row(s) hashed before the pin namespace; "
                           "register them again with span_registry.py add --kind pin", dropped)
    return conn


def _digest(key: bytes, normalized: str) -> bytes:
    return hmac.digest(key, normalized.encode("utf-8"), hashlib.sha256)


def _pin_input(digits: str) -> str:
    # PINs hash in their own namespace: the same digits as an SSN or card are a
    # different row, and neither lookup can see the other.
    return f"pin:{digits}"


def _check_value(key: str) -> str:
    return hmac.new(key.encode("utf-8"), _CHECK_INPUT, hashlib.sha256).hexdigest()


@dataclass
class KnownValues:
    """The registry as the detector reads it."""

    key: str
    kinds: dict[bytes, str] = field(default_factory=dict)
    digit_lengths: frozenset[int] = frozenset()
    has_secrets: bool = False
    ready: bool = False
    reason: str = ""
    legacy_rows: int = 0
    pin_lengths: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        self._key = self.key.encode("utf-8")

    def kind_of(self, normalized: str) -> str | None:
        """The registered kind of a normalized candidate, or None. PINs live
        under their own hash input and are never answered here."""
        if not self.kinds or not normalized:
            return None
        return self.kinds.get(_digest(self._key, normalized))

    def is_pin(self, digits: str) -> bool:
        """Whether ``digits`` is a registered PIN (hashed as ``pin:`` + digits)."""
        return bool(self.pin_lengths) and self.kinds.get(_digest(self._key, _pin_input(digits))) == "pin"


class RegistryUnavailable(RuntimeError):
    """The registry cannot say what is known: hold the write, never store it half-masked."""


_cache_lock = threading.Lock()
_cache: dict[str, tuple[tuple[object, ...], KnownValues]] = {}
_last_reason: dict[str, str] = {}


def _stamp(path: Path) -> tuple[object, ...]:
    """Cheap change marker: the db and WAL modification times and sizes."""
    out: list[object] = []
    for p in (path, path.with_name(path.name + "-wal")):
        try:
            st = p.stat()
            out.extend((st.st_mtime_ns, st.st_size))
        except OSError:
            out.extend((0, 0))
    return tuple(out)


def _fault(path: Path, key: str, reason: str) -> KnownValues:
    if _last_reason.get(str(path)) != reason:
        _last_reason[str(path)] = reason
        logger.error("span registry unavailable (%s): cloud egress stays local, derived passes are held, "
                     "and /sdk/v1/spans/mask answers 503 until it is fixed", reason)
    return KnownValues(key, ready=False, reason=reason)


def known_values(path: Path | None = None) -> KnownValues:
    """The registry, cached until it changes; ``ready`` False with a ``reason`` when unusable."""
    key = _span_key()
    path = path or default_path()
    if not key:
        return _fault(path, key, "CERID_SPAN_KEY is not set")
    if not path.exists():
        return _fault(path, key, f"no registry at {path}")
    stamp = (key, *_stamp(path))
    cached = _cache.get(str(path))
    if cached is not None and cached[0] == stamp:
        return cached[1]
    with _cache_lock, closing(_connect(path)) as conn:
        check = conn.execute("SELECT value FROM registry_meta WHERE name = 'key_check'").fetchone()
        rows = [r for r in conn.execute("SELECT hmac, kind, length FROM known_values") if r[1] in REGISTRY_KINDS]
    if check is None:
        values = _fault(path, key, "the registry has no key check; initialise it with scripts/span_registry.py init")
    elif not hmac.compare_digest(check[0], _check_value(key)):
        values = _fault(path, key, "CERID_SPAN_KEY does not match the key the registry was built with")
    else:
        _last_reason.pop(str(path), None)
        # A numeric row from before the length column has no length; skipping it
        # would fail open, so its presence makes the detector try every length.
        windowed = NUMERIC_KINDS - {"pin"}
        legacy = sum(1 for _, k, n in rows if k in windowed and not n)
        if legacy and _last_reason.get(f"{path}:legacy") != str(legacy):
            _last_reason[f"{path}:legacy"] = str(legacy)
            logger.warning("span registry: %d numeric row(s) have no length; every length from %d to %d is checked",
                           legacy, DIGITS_MIN, DIGITS_MAX)
        values = KnownValues(
            key,
            kinds={bytes.fromhex(h): k for h, k, _ in rows},
            digit_lengths=(frozenset(range(DIGITS_MIN, DIGITS_MAX + 1)) if legacy
                           else frozenset(n for _, k, n in rows if k in windowed and n)),
            pin_lengths=frozenset(n for _, k, n in rows if k == "pin" and n),
            has_secrets=any(k == "secret" for _, k, _ in rows),
            ready=True,
            legacy_rows=legacy,
        )
    _cache[str(path)] = (stamp, values)
    return values


def registry_ready() -> bool:
    return known_values().ready


def reset_cache() -> None:
    _cache.clear()
    _last_reason.clear()


@dataclass(frozen=True)
class Registered:
    added: int
    rejected: int
    reasons: tuple[str, ...] = ()


def _ensure_key_check(conn: sqlite3.Connection, key: str) -> None:
    row = conn.execute("SELECT value FROM registry_meta WHERE name = 'key_check'").fetchone()
    if row is None:
        conn.execute("INSERT INTO registry_meta (name, value) VALUES ('key_check', ?)", (_check_value(key),))
    elif not hmac.compare_digest(row[0], _check_value(key)):
        raise ValueError("CERID_SPAN_KEY does not match the key the registry was built with")


def initialise(path: Path | None = None) -> None:
    """Create the registry (empty) under the current key."""
    key = _span_key()
    if not key:
        raise ValueError("the registry needs CERID_SPAN_KEY")
    with closing(_connect(path or default_path())) as conn, conn:
        _ensure_key_check(conn, key)
    reset_cache()


def shape_problem(kind: str, normal: str) -> str:
    """Why a normalized value of ``kind`` could never be a real one, or "".
    Never quotes the value."""
    if not normal:
        return "holds no digits" if kind in NUMERIC_KINDS else "is empty"
    if kind == "secret":
        if len(normal) < SECRET_MIN:
            return "shorter than 8 characters"
        if not yields_whole_token(normal):
            return "the tokenizer would split it (it holds a space, quote, colon or inner '=')"
        return ""
    low, high = DIGIT_BOUNDS[kind]
    if not low <= len(normal) <= high:
        noun = {"pin": "a PIN", "ssn": "an SSN", "tax-id": "a tax ID", "card": "a card number",
                "identity": "an ID number", "dob": "a date of birth"}[kind]
        return f"{noun} has {low} digits" if low == high else f"{noun} has {low} to {high} digits"
    if kind == "card" and not _luhn(normal):
        return "a card number fails the card checksum"
    return ""


def _hash_input(kind: str, normal: str) -> str:
    return _pin_input(normal) if kind == "pin" else normal


def register(
    values: Iterable[str],
    kind: str,
    *,
    source: str,
    confirmed_by: str = "",
    path: Path | None = None,
) -> Registered:
    """Register values of one kind. Plaintext is hashed in memory and never
    written. Same digits under two kinds keep the FIRST registration (the
    hash is over the normalized value alone, so a second kind is ignored),
    except a PIN, which hashes as ``pin:`` + digits and so stands beside
    another kind with the same digits.
    A value that fails :func:`shape_problem` (a secret the tokenizer would not
    yield whole, a PIN outside 4 to 8 digits, an SSN that is not 9 digits, a
    card that fails Luhn, ...) could never match and is rejected and counted.
    ``account`` is no kind (account numbers are ordinary)."""
    key = _span_key()
    if not key:
        raise ValueError("registering needs CERID_SPAN_KEY")
    keyb = key.encode("utf-8")
    now = utcnow_iso()
    rows: dict[bytes, int | None] = {}
    rejected: list[str] = []
    for value in values:
        normal = normalize(kind, value)
        problem = shape_problem(kind, normal)
        if problem:
            rejected.append(problem)
            continue
        rows[_digest(keyb, _hash_input(kind, normal))] = len(normal) if kind in NUMERIC_KINDS else None
    added = 0
    with closing(_connect(path or default_path())) as conn, conn:
        _ensure_key_check(conn, key)
        for digest in sorted(rows):
            added += conn.execute(
                "INSERT OR IGNORE INTO known_values (hmac, kind, source, added_at, confirmed_by, length) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (digest.hex(), kind, source, now, confirmed_by, rows[digest]),
            ).rowcount
    reset_cache()
    return Registered(added, len(rejected), tuple(sorted(set(rejected))))


def counts(path: Path | None = None) -> list[tuple[str, str, int]]:
    """``(kind, source, count)`` rows: what the registry holds, never a value."""
    p = path or default_path()
    if not p.exists():
        return []
    with closing(_connect(p)) as conn:
        return [(k, s, n) for k, s, n in conn.execute(
            "SELECT kind, source, count(*) FROM known_values GROUP BY kind, source ORDER BY kind, source")]


class ShapeError(ValueError):
    """A value that could never be a real one of its kind; the message never quotes it."""


@dataclass(frozen=True)
class OperatorResult:
    changed: bool
    last4: str


def checked(kind: str, value: str) -> tuple[str, str]:
    """The normalized value and the tail its token shows, after the shape check."""
    from core.privacy.spans import last4

    normal = normalize(kind, value)
    problem = shape_problem(kind, normal)
    if problem:
        raise ShapeError(problem)
    return normal, last4(kind, normal)


def operator_add(kind: str, value: str, *, client: str, path: Path | None = None) -> OperatorResult:
    """Register one value the operator entered. ``changed`` False: it was
    already registered (under this or, for the same digits, an earlier kind).
    Raises ``ShapeError`` for a bad shape and ``ValueError`` when the registry
    cannot be written (no key, or a key it was not built with)."""
    key = _span_key()
    if not key:
        raise ValueError("registering needs CERID_SPAN_KEY")
    normal, tail = checked(kind, value)
    digest = _digest(key.encode("utf-8"), _hash_input(kind, normal)).hex()
    with closing(_connect(path or default_path())) as conn, conn:
        _ensure_key_check(conn, key)
        added = conn.execute(
            "INSERT OR IGNORE INTO known_values (hmac, kind, source, added_at, confirmed_by, length, last4) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (digest, kind, OPERATOR_SOURCE, utcnow_iso(), client, len(normal) if kind in NUMERIC_KINDS else None,
             tail or None),
        ).rowcount
    reset_cache()
    return OperatorResult(bool(added), tail)


def operator_remove(kind: str, value: str, *, path: Path | None = None) -> OperatorResult:
    """Delete the row for this value and kind, whatever its source."""
    key = _span_key()
    if not key:
        raise ValueError("removing needs CERID_SPAN_KEY")
    normal, tail = checked(kind, value)
    digest = _digest(key.encode("utf-8"), _hash_input(kind, normal)).hex()
    p = path or default_path()
    if not p.exists():
        return OperatorResult(False, tail)
    with closing(_connect(p)) as conn, conn:
        _ensure_key_check(conn, key)
        removed = conn.execute("DELETE FROM known_values WHERE hmac = ? AND kind = ?", (digest, kind)).rowcount
    reset_cache()
    return OperatorResult(bool(removed), tail)


def operator_entries(path: Path | None = None) -> list[dict[str, str]]:
    """Entries the operator added through the API: kind, the tail a token shows
    (when it shows one) and when. Never a hash or a value."""
    p = path or default_path()
    if not p.exists():
        return []
    with closing(_connect(p)) as conn:
        rows = conn.execute(
            "SELECT kind, last4, added_at FROM known_values WHERE source = ? ORDER BY added_at, kind",
            (OPERATOR_SOURCE,),
        ).fetchall()
    return [{"kind": k, **({"last4": t} if t else {}), "source": OPERATOR_SOURCE, "added_at": a} for k, t, a in rows]
