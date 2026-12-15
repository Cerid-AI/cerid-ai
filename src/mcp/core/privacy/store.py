# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The protected span store and the candidate review queue (estate-spans contract).

A definite span's value is Fernet-encrypted here (``utils.encryption``) and the
corpus keeps only its mask token. A ``secret`` keeps no value: it stays in its
vault. Candidates wait here, with their masked context, until the review ladder
settles them. Unmask and settle write rows to the hash-chained audit log, and
an unmask that cannot be audited is refused.
"""
from __future__ import annotations

import bisect
import os
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.privacy.spans import MaskedSpan, mask_text, span_id
from core.utils.time import utcnow_iso

_SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (
    span_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    value_enc TEXT,
    last4 TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
-- artifact_id holds the owner key, ``<kind>:<id>`` (owner_key).
CREATE TABLE IF NOT EXISTS span_artifacts (
    span_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (span_id, artifact_id)
);
CREATE INDEX IF NOT EXISTS span_artifacts_artifact ON span_artifacts(artifact_id);
-- artifact_id is the owner's id and owner_kind its kind (owner_key).
CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    artifact_id TEXT NOT NULL,
    owner_kind TEXT NOT NULL DEFAULT 'artifact',
    -- 0 for a row from before kinds, whose owner_kind is a guess until classified.
    owner_classified INTEGER NOT NULL DEFAULT 1,
    domain TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    value_key TEXT NOT NULL,
    value_enc TEXT NOT NULL,
    context_masked TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    settled_at TEXT NOT NULL DEFAULT '',
    settled_by TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    UNIQUE (owner_kind, artifact_id, value_key)
);
CREATE INDEX IF NOT EXISTS candidates_state ON candidates(state, created_at);
CREATE TABLE IF NOT EXISTS enrichment_pending (
    artifact_id TEXT PRIMARY KEY,
    domain TEXT NOT NULL DEFAULT '',
    queued_at TEXT NOT NULL
);
"""

VERDICTS = frozenset({"mask", "ordinary"})
OWNER_KINDS = ("artifact", "memory", "conversation")


def owner_key(kind: str, owner_id: str) -> str:
    """The key a span's owner is linked under, so purging one kind of owner can
    never drop another kind's spans that happen to share an id."""
    if kind not in OWNER_KINDS:
        raise ValueError(f"unknown span owner kind {kind!r}")
    return f"{kind}:{owner_id}"


def _qualified(owner: str) -> str:
    """A bare owner id is an artifact's (every caller passes an ``owner_key``)."""
    if not owner or owner.startswith(tuple(f"{k}:" for k in OWNER_KINDS)):
        return owner
    return owner_key("artifact", owner)


def split_owner(owner: str) -> tuple[str, str]:
    """``(kind, id)`` of an ``owner_key``; a bare id is an artifact's."""
    kind, _, rest = _qualified(owner).partition(":")
    return kind, rest
SETTLERS = frozenset({"script", "local", "overlord"})


class SpanStoreUnavailable(RuntimeError):
    """No span key or no field-encryption key: values cannot be protected."""


class CandidateNotFound(LookupError):
    pass


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    artifact_id: str
    domain: str
    kind: str
    value: str
    context_masked: str
    state: str
    owner_kind: str = "artifact"


def _span_key() -> str:
    import config.settings

    return config.settings.CERID_SPAN_KEY or os.getenv("CERID_SPAN_KEY", "")


def _encryptor() -> Any:
    from utils.encryption import get_encryptor

    return get_encryptor()


def store_ready() -> bool:
    """Whether ingest can mask: a value it masks must be kept, encrypted."""
    return bool(_span_key()) and _encryptor() is not None


def span_key_refusal() -> str:
    """Why boot must refuse, or "". A stack with field encryption on is the
    production profile: there ingest masks, and every masked value needs an id."""
    if os.getenv("CERID_ENCRYPTION_KEY", "") and not _span_key():
        return (
            "CERID_SPAN_KEY is required when CERID_ENCRYPTION_KEY is set: ingest masks "
            "key-PII spans and keys their ids with it. Generate one with: "
            "python -c \"import secrets; print(secrets.token_hex(32))\""
        )
    return ""


def stored_span_id(kind: str, value: str) -> str:
    key = _span_key()
    if not key:
        raise SpanStoreUnavailable("CERID_SPAN_KEY is not set")
    return span_id(kind, value, key)


def mask_for_store(text: str, known: Any = None) -> tuple[str, list[MaskedSpan]]:
    """Definite spans masked in the stored token form, against ``known`` (a registry snapshot) if given."""
    return mask_text(text, "definite", stored_span_id, known=known)


def mask_and_keep(text: str, owner: str = "", domain: str = "", known: Any = None) -> str:
    """``text`` with definite spans masked and their values kept, for a writer
    outside ingest. ``owner`` is an ``owner_key``. Unchanged when the store
    cannot keep a value. Raises ``RegistryUnavailable`` when the span registry
    is unusable: the caller holds the write (backstop-only masking would keep
    known values in the clear)."""
    if not text or not store_ready():
        return text
    from core.privacy.registry import RegistryUnavailable, known_values

    known = known if known is not None else known_values()
    if not known.ready:
        raise RegistryUnavailable(known.reason)
    masked, spans = mask_for_store(text, known)
    if spans:
        get_span_store().record_spans(spans, owner, domain)
    return masked


def derived_blocked(artifact_id: str, domain: str) -> str:
    """Why a derived pass (HyPE, entities, wiki) must not read this artifact, or "".

    ``key_pii``: the domain is read-locked, and entities and wiki pages are read
    across domains. ``enrichment_pending``: its text was stored unmasked while
    the span store could not keep values; the sweep masks it, then releases it.
    """
    from utils.domain_privacy import KEY_PII_DOMAINS, domain_slug

    if domain_slug(domain or "") in KEY_PII_DOMAINS:
        return "key_pii"
    if artifact_id and get_span_store().enrichment_held(artifact_id):
        return "enrichment_pending"
    return ""


def migrate_bare_owner_keys(store: SpanStore, classify: Callable[[str, str], str]) -> int:
    """Give each owner key, and each candidate, written before kinds the kind of
    what owns it. ``classify(owner_id, domain)`` answers "artifact", "memory" or
    "conversation". Returns the owners classified."""
    with store._conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT artifact_id, domain FROM span_artifacts WHERE artifact_id NOT LIKE 'artifact:%' "
            "AND artifact_id NOT LIKE 'memory:%' AND artifact_id NOT LIKE 'conversation:%'",
        ).fetchall()
    moved = 0
    for owner_id, domain in rows:
        kind = classify(owner_id, domain or "")
        with store._conn() as conn:
            conn.execute(
                "UPDATE OR IGNORE span_artifacts SET artifact_id = ? WHERE artifact_id = ?",
                (owner_key(kind, owner_id), owner_id),
            )
            conn.execute("DELETE FROM span_artifacts WHERE artifact_id = ?", (owner_id,))
        moved += 1
    with store._conn() as conn:
        legacy = conn.execute(
            "SELECT DISTINCT artifact_id, domain FROM candidates WHERE owner_classified = 0").fetchall()
    for owner_id, domain in legacy:
        kind = classify(owner_id, domain or "")
        with store._conn() as conn:
            conn.execute(
                "UPDATE OR IGNORE candidates SET owner_kind = ?, owner_classified = 1 "
                "WHERE artifact_id = ? AND owner_classified = 0",
                (kind, owner_id),
            )
        moved += 1
    return moved


def default_path() -> Path:
    return Path(os.getenv("DATA_DIR", "data")) / "spans.sqlite"


def _migrate_candidates(conn: sqlite3.Connection) -> None:
    """A candidates table from before owners had kinds: rebuild it with
    ``owner_kind`` (its rows are artifacts') and the kind-aware unique key."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(candidates)")}
    if not cols:
        return
    if "owner_kind" in cols:
        if "owner_classified" not in cols:
            conn.execute("ALTER TABLE candidates ADD COLUMN owner_classified INTEGER NOT NULL DEFAULT 1")
        return
    conn.execute("ALTER TABLE candidates RENAME TO candidates_before_kinds")
    conn.executescript(_SCHEMA)
    conn.execute(
        "INSERT INTO candidates (candidate_id, artifact_id, owner_kind, owner_classified, domain, kind, value_key, "
        "value_enc, context_masked, state, created_at, settled_at, settled_by, reason) "
        "SELECT candidate_id, artifact_id, 'artifact', 0, domain, kind, value_key, value_enc, context_masked, "
        "state, created_at, settled_at, settled_by, reason FROM candidates_before_kinds",
    )
    conn.execute("DROP TABLE candidates_before_kinds")


class SpanStore:
    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path) if path is not None else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            _migrate_candidates(conn)
            conn.executescript(_SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _encrypt(self, value: str) -> str:
        enc = _encryptor()
        if enc is None:
            raise SpanStoreUnavailable("CERID_ENCRYPTION_KEY is not set or invalid")
        return str(enc.encrypt(value))

    def _decrypt(self, value: str) -> str:
        enc = _encryptor()
        if enc is None:
            raise SpanStoreUnavailable("CERID_ENCRYPTION_KEY is not set or invalid")
        return str(enc.decrypt(value))

    # -- spans ---------------------------------------------------------------

    def record_spans(self, spans: Sequence[MaskedSpan], owner: str, domain: str = "") -> int:
        """Keep each masked span's value (none for a secret) and link it to its
        owner (an ``owner_key``; a bare id is an artifact's), if named."""
        artifact_id = _qualified(owner)
        now = utcnow_iso()
        rows = [
            (s.span_id, s.kind, None if s.kind == "secret" else self._encrypt(s.value), s.last4)
            for s in spans if s.span_id
        ]
        with self._conn() as conn:
            for sid, kind, value_enc, tail in rows:
                conn.execute(
                    "INSERT INTO spans (span_id, kind, value_enc, last4, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(span_id) DO UPDATE SET last_seen = excluded.last_seen",
                    (sid, kind, value_enc, tail, now, now),
                )
                if artifact_id:
                    conn.execute(
                        "INSERT OR IGNORE INTO span_artifacts (span_id, artifact_id, domain) VALUES (?, ?, ?)",
                        (sid, artifact_id, domain),
                    )
        return len(rows)

    def values(self, span_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """``{span_id: {kind, value, vault}}`` for the ids held; unknown ids are absent."""
        if not span_ids:
            return {}
        marks = ",".join("?" * len(span_ids))
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT span_id, kind, value_enc FROM spans WHERE span_id IN ({marks})",  # noqa: S608  # nosec B608 — only ? placeholders are interpolated
                list(span_ids),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            if row["kind"] == "secret" or row["value_enc"] is None:
                out[row["span_id"]] = {"kind": row["kind"], "value": None, "vault": row["kind"] == "secret"}
            else:
                out[row["span_id"]] = {"kind": row["kind"], "value": self._decrypt(row["value_enc"]), "vault": False}
        return out

    def linked(self, owner: str) -> set[str]:
        with self._conn() as conn:
            return {r[0] for r in conn.execute("SELECT span_id FROM span_artifacts WHERE artifact_id = ?", (owner,))}

    def unlink(self, owner: str, span_ids: Sequence[str]) -> int:
        """Undo links one write added; a span no owner holds any more goes too."""
        removed = 0
        with self._conn() as conn:
            for sid in span_ids:
                conn.execute("DELETE FROM span_artifacts WHERE span_id = ? AND artifact_id = ?", (sid, owner))
                if conn.execute("SELECT 1 FROM span_artifacts WHERE span_id = ? LIMIT 1", (sid,)).fetchone() is None:
                    removed += conn.execute("DELETE FROM spans WHERE span_id = ?", (sid,)).rowcount
        return removed

    def forget_owner(self, kind: str, owner_id: str) -> int:
        """Drop one owner's links and candidates (an artifact's hold too); a span
        no other owner holds goes with them. Returns the spans removed.

        Rows written before owners had kinds are matched too: a bare id, and,
        for a memory or conversation, the ``artifact:`` form a blanket
        migration would have given it."""
        keys = [owner_key(kind, owner_id), owner_id]
        if kind != "artifact":
            keys.append(owner_key("artifact", owner_id))
        marks = ",".join("?" * len(keys))
        with self._conn() as conn:
            held = [r[0] for r in conn.execute(
                f"SELECT span_id FROM span_artifacts WHERE artifact_id IN ({marks})", keys)]  # noqa: S608  # nosec B608 — only ? placeholders are interpolated
            conn.execute(f"DELETE FROM span_artifacts WHERE artifact_id IN ({marks})", keys)  # noqa: S608  # nosec B608 — only ? placeholders are interpolated
            conn.execute("DELETE FROM candidates WHERE artifact_id = ? AND owner_kind = ?", (owner_id, kind))
            if kind != "artifact":
                # A candidate from before kinds was filed as an artifact's.
                conn.execute(
                    "DELETE FROM candidates WHERE artifact_id = ? AND owner_kind = 'artifact' AND owner_classified = 0",
                    (owner_id,),
                )
            if kind == "artifact":
                conn.execute("DELETE FROM enrichment_pending WHERE artifact_id = ?", (owner_id,))
            removed = 0
            for sid in held:
                if conn.execute("SELECT 1 FROM span_artifacts WHERE span_id = ? LIMIT 1", (sid,)).fetchone() is None:
                    removed += conn.execute("DELETE FROM spans WHERE span_id = ?", (sid,)).rowcount
        return removed

    # -- candidates ------------------------------------------------------------

    def record_candidates(self, text: str, spans: Sequence[MaskedSpan], owner: str, domain: str = "") -> int:
        """Queue candidate spans with their masked context under their owner (an
        ``owner_key``); a repeat of one is kept once."""
        owner_kind, artifact_id = split_owner(owner)
        from core.privacy.spans import context_masked, find_spans

        if not any(s.certainty == "candidate" for s in spans):
            return 0
        # The detector no longer proposes candidates; their context shows every
        # detected span masked and the queued candidates in place.
        detected = find_spans(text)
        detected_starts = [d.start for d in detected]

        def clear_of_detected(s: MaskedSpan) -> bool:
            # find_spans is sorted and never overlapping, so only the last span
            # starting before s.end can overlap s.
            i = bisect.bisect_left(detected_starts, s.end)
            return i == 0 or detected[i - 1].end <= s.start

        queued = [s for s in spans if s.certainty == "candidate" and clear_of_detected(s)]
        every: list[Any] = sorted([*detected, *queued], key=lambda sp: sp.start)
        starts = [sp.start for sp in every]
        now = utcnow_iso()
        added = 0
        with self._conn() as conn:
            for s in spans:
                if s.certainty != "candidate":
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO candidates (candidate_id, artifact_id, owner_kind, domain, kind, "
                    "value_key, value_enc, context_masked, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "c_" + uuid.uuid4().hex[:16], artifact_id, owner_kind, domain, s.kind,
                        stored_span_id(s.kind, s.value), self._encrypt(s.value),
                        context_masked(text, s.start, s.end, s.kind, spans=every, starts=starts), now,
                    ),
                )
                added += cur.rowcount
        return added

    def open_candidates(self, limit: int = 50) -> list[Candidate]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM candidates WHERE state = 'open' ORDER BY created_at, candidate_id LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [
            Candidate(r["candidate_id"], r["artifact_id"], r["domain"], r["kind"],
                      self._decrypt(r["value_enc"]), r["context_masked"], r["state"], r["owner_kind"])
            for r in rows
        ]

    def candidate(self, candidate_id: str) -> Candidate:
        with self._conn() as conn:
            r = conn.execute("SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)).fetchone()
        if r is None:
            raise CandidateNotFound(candidate_id)
        return Candidate(r["candidate_id"], r["artifact_id"], r["domain"], r["kind"],
                         self._decrypt(r["value_enc"]), r["context_masked"], r["state"], r["owner_kind"])

    def close_candidate(self, candidate_id: str, verdict: str, by: str, reason: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE candidates SET state = ?, settled_at = ?, settled_by = ?, reason = ? WHERE candidate_id = ?",
                (verdict, utcnow_iso(), by, reason, candidate_id),
            )

    # -- enrichment held for masking ----------------------------------------------

    def hold_enrichment(self, artifact_id: str, domain: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO enrichment_pending (artifact_id, domain, queued_at) VALUES (?, ?, ?)",
                (artifact_id, domain, utcnow_iso()),
            )

    def enrichment_held(self, artifact_id: str) -> bool:
        with self._conn() as conn:
            return conn.execute(
                "SELECT 1 FROM enrichment_pending WHERE artifact_id = ?", (artifact_id,),
            ).fetchone() is not None

    def held_enrichment(self) -> list[tuple[str, str]]:
        with self._conn() as conn:
            return [(r[0], r[1]) for r in conn.execute(
                "SELECT artifact_id, domain FROM enrichment_pending ORDER BY queued_at")]

    def move_hold(self, artifact_id: str, domain: str) -> None:
        """A recategorized artifact's hold follows it to its new domain."""
        with self._conn() as conn:
            conn.execute("UPDATE enrichment_pending SET domain = ? WHERE artifact_id = ?", (domain, artifact_id))

    def release_enrichment(self, artifact_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM enrichment_pending WHERE artifact_id = ?", (artifact_id,))

    # -- stats -----------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        with self._conn() as conn:
            masked = {r["kind"]: r["n"] for r in conn.execute(
                "SELECT kind, count(*) AS n FROM spans GROUP BY kind")}
            cands: dict[str, dict[str, int]] = {}
            for r in conn.execute("SELECT kind, state, count(*) AS n FROM candidates GROUP BY kind, state"):
                cands.setdefault(r["kind"], {})[r["state"]] = r["n"]
            pending = conn.execute("SELECT count(*) FROM enrichment_pending").fetchone()[0]
        return {"definite": {"by_kind": masked}, "candidate": {"by_kind": cands}, "enrichment_pending": pending}


def unmask(span_ids: Sequence[str], *, client: str, reason: str) -> dict[str, dict[str, Any]]:
    """Values for ``span_ids``, after an audit row names the client, the ids and the reason.

    The audit write comes first and raises ``AuditLogError`` when it fails: no
    value leaves unaudited.
    """
    from core.utils.audit_log import record

    ids = list(dict.fromkeys(span_ids))
    record("spans.unmask", actor=client, target=",".join(ids), detail={"span_ids": ids, "reason": reason})
    return get_span_store().values(ids)


_store: SpanStore | None = None
_store_lock = threading.Lock()


def get_span_store() -> SpanStore:
    global _store
    with _store_lock:
        if _store is None or _store.path != default_path():
            _store = SpanStore()
        return _store


def reset_span_store() -> None:
    """Drop the singleton (tests)."""
    global _store
    with _store_lock:
        _store = None
