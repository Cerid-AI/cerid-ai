# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Core ingestion service functions.

Extracted from routers/ingestion.py to eliminate the circular import
between agents/memory.py → routers/ingestion.py. Routers and agents
both import from this service layer.

Two-phase write (Phase O.1)
---------------------------
Every new ingest now follows a two-phase commit protocol:

1. **Stage** — write Chroma chunks with ``cerid_state="pending"`` and
   ``cerid_pending_at=<iso>``.  A ``recovery_correlation_key`` (SHA-256 of
   ``content + source_uri + tenant``) is stamped on each row purely as a
   recovery/deadletter correlation tag (AF-062: nothing queries Chroma by it
   — actual write-idempotency comes from the content-addressed
   ``artifact_id = content_hash`` plus content-addressed chunk ids
   (``core/retrieval/chunk_ids.py``) and ``collection.upsert`` overwriting the
   same rows on re-delivery).

2. **Commit Neo4j** — call ``graph.create_artifact`` (fresh) or
   ``graph.update_artifact`` (re-ingest).  On success, flip all staged chunks to
   ``cerid_state="committed"`` via ``_flip_chunks_committed``.  On failure, leave
   the Chroma rows in ``pending`` state and report a non-success status — the
   ``IngestRecoveryJob`` in ``app/services/ingest_recovery.py`` scans for rows
   older than 60 s and either rolls them forward or purges them.  BOTH the fresh
   and re-ingest paths follow this protocol (CL-3/AF-005).

Retrieval gate (Phase O.1)
--------------------------
The main Chroma query in ``core/agents/query_agent.py`` passes the caller's
``metadata_filter`` through ``with_tenant_scope``.  That helper already
accepts an arbitrary dict that ChromaDB ANDs with the tenant scope.
Callers that want to exclude pending rows should add
``{"cerid_state": {"$ne": "pending"}}`` to their ``metadata_filter``.
The retrieval chokepoint list and the filter application are documented in
``_PENDING_FILTER`` below; query_agent applies it automatically when
``CERID_FILTER_PENDING_CHUNKS`` (default True) is set.  This module
exposes ``PENDING_STATE_FILTER`` for import by query_agent.

Public API is unchanged — all callers of ``ingest_content`` and
``ingest_file`` continue to work without modification.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import os
import re
from collections.abc import Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal

import config
from app.db import neo4j as graph
from app.deps import get_chroma, get_neo4j, get_redis
from app.parsers import parse_file
from app.services.ingest_ontology import OntologyError, apply_ontology
from app.services.storage_metrics import get_storage_report
from core.context.identity import get_tenant_id
from core.forget import registry as forget_registry
from core.lineage.current import CURRENT_ONLY_WHERE, VERSION_CLOSED
from core.privacy.spans import MASKED_METADATA_KEYS
from core.retrieval.artifact_rows import remove_artifact_hype_rows
from core.retrieval.chunk_ids import ChunkIdAssigner
from core.telemetry_kit.estate_telemetry import job
from core.utils import cache
from core.utils.embeddings import assert_chunk_write_allowed, embedding_stamp
from core.utils.loop_local import LoopLocal
from core.utils.swallowed import log_swallowed_error
from core.utils.time import utcnow_iso
from core.utils.tracing import background_request_id
from errors import StorageLimitExceededError
from utils.chunker import (
    chunk_text,
    chunk_with_parents,
    make_context_header,
    parent_child_enabled,
)
from utils.encryption import CHROMA_ENCRYPTED_FIELDS, encrypt_field
from utils.folder_privacy import WATCHED_FOLDER_KEY
from utils.metadata import ai_categorize, extract_metadata, extract_metadata_minimal

logger = logging.getLogger("ai-companion")

# ---------------------------------------------------------------------------
# Phase O.1 — two-phase write constants
# ---------------------------------------------------------------------------

#: ChromaDB ``where`` sub-clause that excludes pending (un-committed) chunks.
#: Imported by ``core/agents/query_agent.py`` to apply at every Chroma
#: query site.  Using ``$ne`` because Chroma doesn't support ``$not``
#: at the top level.
PENDING_STATE_FILTER: dict[str, Any] = {"cerid_state": {"$ne": "pending"}}


#: Frontmatter keys that travel through other code paths (taxonomy +
#: alias resolution + timestamp override) and so MUST NOT be re-written
#: as raw Artifact properties.  ``tags`` goes through ``tags_json`` →
#: ``create_artifact`` → ``:TAGGED_WITH``; ``aliases`` goes into
#: ``resolve_pending_artifacts``; ``created`` / ``updated`` are coerced
#: into ``created_at`` / ``updated_at`` Artifact columns explicitly.
_FRONTMATTER_KEYS_HANDLED_ELSEWHERE: frozenset[str] = frozenset(
    {"tags", "aliases", "created", "updated", "title"},
)


def _encrypt_chroma_metadata(meta: dict[str, Any]) -> dict[str, Any]:
    """Encrypt ``CHROMA_ENCRYPTED_FIELDS`` values for the Chroma-bound copy only.

    Returns a new dict — the caller's ``base_meta`` (still needed in plaintext
    for the Neo4j artifact write) is never mutated. No-op end to end without
    ``CERID_ENCRYPTION_KEY``, since ``encrypt_field`` passes values through
    unchanged in that case.

    Fail-open per field: a value that ``encrypt_field`` cannot encode (e.g. a
    lone Unicode surrogate from a parser using ``errors="surrogateescape"``)
    is left in plaintext rather than aborting the ingest. One bad field must
    never drop the others or fail the whole write.
    """
    result = dict(meta)
    for field_name in CHROMA_ENCRYPTED_FIELDS:
        value = result.get(field_name)
        if isinstance(value, str) and value:
            try:
                result[field_name] = encrypt_field(value)
            except Exception as e:
                log_swallowed_error(
                    "ingestion.encrypt_chroma_metadata",
                    e,
                    context={"field": field_name},
                )
    return result


def _frontmatter_to_artifact_props(
    frontmatter: dict[str, Any],
    *,
    created_override: str | None = None,
    updated_override: str | None = None,
) -> dict[str, Any]:
    """Project the frontmatter dict onto Artifact node property names.

    RAG Cycle C2.2 — collapses the user-facing key shape into the
    Neo4j-safe shape:

    * Reserved scalars (``status``, ``cssclass``, ``source``) → same
      property name on the Artifact node.
    * ``cerid:<name>`` custom keys → ``cerid_<name>`` (Neo4j property
      names can't contain colons).
    * ``created`` / ``updated`` → ``created_at`` / ``updated_at`` using
      the caller-supplied ISO-coerced overrides (the frontmatter values
      may be ``datetime`` objects which Neo4j can store but we keep
      timestamps as strings for cross-store consistency).
    * ``tags`` / ``aliases`` / ``title`` are skipped — they flow through
      other paths (taxonomy, alias resolution, :func:`_document_title`).
    * Non-string non-primitive values (nested dicts) are skipped to
      stay within Neo4j's property-type matrix.
    """
    out: dict[str, Any] = {}
    for key, value in frontmatter.items():
        if not isinstance(key, str):
            continue
        if key in _FRONTMATTER_KEYS_HANDLED_ELSEWHERE:
            continue
        if value is None:
            continue
        if key.startswith("cerid:"):
            # ``cerid:foo`` → ``cerid_foo``.  Sanitize the suffix to a
            # legal Neo4j property identifier — any non-alphanumeric
            # char (colons, spaces, dashes, dots) collapses to an
            # underscore. Prevents the inline ``a.cerid_foo bar`` Cypher
            # generated by set_artifact_properties from being invalid.
            import re as _re
            suffix = _re.sub(r"[^A-Za-z0-9_]+", "_", key[len("cerid:"):]).strip("_")
            if not suffix:
                continue
            prop_name = "cerid_" + suffix
            out[prop_name] = _coerce_artifact_property_value(value)
            continue
        # Reserved scalars land under their plain name.
        out[key] = _coerce_artifact_property_value(value)

    if created_override:
        out["created_at"] = created_override
    if updated_override:
        out["updated_at"] = updated_override

    return out


def _coerce_artifact_property_value(value: Any) -> Any:
    """Coerce a frontmatter value to a Neo4j-safe property type.

    Neo4j supports str / int / float / bool / None plus homogeneous
    lists of those.  Dicts are stringified (frontmatter rarely has
    nested mappings, but we don't want to drop them silently).  Lists
    of mixed types are str-cast for safety.
    """
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        if all(isinstance(v, str) for v in value):
            return list(value)
        return [str(v) for v in value]
    # datetime / date / dict / other — JSON-encode so the property
    # round-trips through retrieval.
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return str(value)


def _coerce_frontmatter_timestamp(value: Any) -> str:
    """Coerce a frontmatter ``created`` / ``updated`` value to ISO string.

    PyYAML's ``safe_load`` auto-parses ``YYYY-MM-DD`` and full ISO
    timestamps into ``datetime.date`` / ``datetime.datetime`` objects.
    Neo4j stores these as strings on the Artifact node so retrieval
    serialisation (JSON, openapi) doesn't need date-aware encoders.
    Strings pass through unchanged; anything else falls back to ``str()``.
    """
    import datetime as _dt
    if isinstance(value, _dt.datetime):
        return value.isoformat()
    if isinstance(value, _dt.date):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return str(value)


def _coerce_chroma_meta(value: Any) -> Any:
    """Coerce a metadata value into ChromaDB-compatible primitives.

    ChromaDB rejects ``list``/``dict``/``set``/``tuple`` values (its
    metadata schema is ``str | int | float | bool | None``). The Phase 2b
    parsers emit Python-native ``column_headers: list[str]``,
    ``heading_path: list[str]``, ``cells: list[str]``, etc. — JSON-encode
    those at the write boundary so retrieval code can decode back when
    needed (and so the legacy chunk_text path with primitive-only
    metadata is unaffected).
    """
    if isinstance(value, (list, dict, set, tuple)):
        return json.dumps(value if not isinstance(value, set) else sorted(value))
    return value


def _with_header(header: str, text: str) -> str:
    return f"{header}\n\n{text}" if header else text


def _parse_frontmatter_json(fm_json: Any) -> dict[str, Any]:
    if not fm_json:
        return {}
    try:
        parsed = json.loads(fm_json)
    except (json.JSONDecodeError, TypeError) as e:
        # The JSON came from our own Markdown parser, so a decode failure is a
        # real bug (not user input).
        logger.warning("frontmatter_json decode failed: %s", e)
        return {}
    return parsed if isinstance(parsed, dict) else {}


_TITLE_QUOTES = {('"', '"'), ("'", "'"), ("\u201c", "\u201d"), ("\u2018", "\u2019")}
# A title is a short label; the cap also bounds the cleanup loop on hostile input.
_TITLE_MAX_CHARS = 300
_QUOTED_MIN_LEN = 2


def _strip_trailing_markup(title: str) -> str:
    """Drop trailing ``¶`` marks and closing ATX ``#`` runs (only after
    whitespace, so "C#" stays). A loop, not a nested-quantifier regex."""
    while True:
        title = title.rstrip()
        if title.endswith("¶"):
            title = title[:-1]
            continue
        hashes = len(title) - len(title.rstrip("#"))
        if hashes and len(title) > hashes and title[-hashes - 1].isspace():
            title = title[:-hashes]
            continue
        return title


def _clean_title(raw: str) -> str:
    title = _strip_trailing_markup(raw.strip()[:_TITLE_MAX_CHARS])
    if len(title) >= _QUOTED_MIN_LEN and (title[0], title[-1]) in _TITLE_QUOTES:
        title = _strip_trailing_markup(title[1:-1].strip())
    return title


def _document_title(frontmatter: dict[str, Any], chunk_metadatas: list[dict[str, Any]]) -> str:
    """A layout document's own title: its frontmatter ``title``, else the first
    ``#`` heading the Markdown parser found, else ``""``."""
    candidates: list[Any] = [frontmatter.get("title")]
    candidates += [m["headers"].get("h1") for m in chunk_metadatas if isinstance(m.get("headers"), dict)]
    for raw in candidates:
        if isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
            title = _clean_title(str(raw))
            if title:
                return title
    return ""


def _record_embeddings(records: list[dict[str, Any]]) -> dict[str, list[list[float]]]:
    """Vectors for records that embed text other than what they store.

    A layout chunk stores its source header (the keyword index, the reranker and
    the answer read it) but embeds its document's title and body: the header's
    filename boilerplate pulled short on-topic chunks away from their questions
    (REFRESH 0.81 -> 0.68 cosine), while a body alone loses a document that never
    names its subject (the KJ method guide). Returned as upsert kwargs; empty
    lets Chroma embed the stored text, as for every other chunk.
    """
    if not any("embed_text" in r for r in records):
        return {}
    from core.utils.embeddings import get_embedding_function

    ef = get_embedding_function()
    if ef is None:
        return {}
    return {"embeddings": [[float(x) for x in v] for v in ef([r.get("embed_text", r["text"]) for r in records])]}


def _stamp_layout_embed(meta: dict[str, Any], title: str) -> None:
    """Record which string a layout chunk's vector was computed from.

    The vector itself is unchanged: ``_record_embeddings`` still embeds the
    title and the body, or the body alone. The probe and the restamp check
    read this back so they score that string, not the stored source header.
    """
    from app.startup.invariants import layout_embed_meta

    meta.update(layout_embed_meta(title))


def validate_file_path(file_path: str) -> Path:
    """Ensure file_path resolves within the configured archive directory."""
    allowed_root = Path(config.ARCHIVE_PATH).resolve()
    resolved = Path(file_path).resolve()
    try:
        resolved.relative_to(allowed_root)
    except ValueError:
        raise ValueError(
            f"Path '{file_path}' is outside the allowed archive directory ({allowed_root})."
        )
    return resolved


# ── Private helpers ────────────────────────────────────────────────────────────

def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


# Stamped as ``content_hash_version`` on the chunks of a PDF, DOCX, XLSX or
# ``.eml`` whose content hash is defined on the parser's extracted text.
# Artifacts without the stamp were hashed on the file's decoded bytes (version
# 1, for those formats) or on text that never changed (plain-text formats).
CONTENT_HASH_VERSION_EXTRACTED_TEXT = "2"

# ``source_path`` and ``permanode_id`` are parameters, not caller metadata.
# The reference fields are written only by :func:`cite_reference`. A path key
# is not an artifact field.
_DROPPED_CALLER_METADATA = frozenset({
    "source_path",
    "permanode_id",
    "reference_state",
    "claim_id",
    "cited_at",
    "sensitivity",
    "household_path",
    "file_path",
    "path",
})
_PERMANODE_ID = re.compile(r"^[0-9a-f]{32}$")
REFERENCE_CURRENT = "current"
REFERENCE_GONE = "gone"
# Retrieval reads chunks. A reingest rebuilds that metadata from the call, so
# these four are copied off the artifact the call is editing.
_CITATION_CHUNK_FIELDS = ("permanode_id", "reference_state", "claim_id", "cited_at", "sensitivity")


def _recovery_correlation_key(content: str, source_uri: str, tenant: str) -> str:
    """Stable correlation key for the two-phase ingest boundary.

    SHA-256 of (content + source_uri + tenant), stamped on each chunk as
    ``cerid_recovery_correlation_key`` in Chroma metadata. It is a
    recovery/deadletter correlation tag ONLY — no path queries Chroma by
    this key (AF-062). Write-idempotency instead comes from the
    content-addressed ``artifact_id = content_hash`` + ``collection.upsert``
    overwriting the same per-chunk ids, so re-delivery of identical content
    is naturally idempotent.
    """
    blob = "\x00".join([content, source_uri, tenant])
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _stage_chunks_pending(
    collection: Any,
    chunk_ids: list[str],
    recovery_correlation_key: str,
) -> None:
    """Stamp cerid_state=pending on the chunks just written.

    ChromaDB's ``update`` method mutates metadata in place.  Called immediately
    after ``collection.upsert()`` so the rows are invisible to the retrieval gate
    until Neo4j commits successfully.
    """
    if not chunk_ids:
        return
    pending_at = utcnow_iso()
    metadatas_patch = [
        {
            "cerid_state": "pending",
            "cerid_pending_at": pending_at,
            "cerid_recovery_correlation_key": recovery_correlation_key,
        }
        for _ in chunk_ids
    ]
    try:
        collection.update(ids=chunk_ids, metadatas=metadatas_patch)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error("app.services.ingestion.stage_pending", e)


def _flip_chunks_committed(collection: Any, chunk_ids: list[str]) -> None:
    """Flip cerid_state from pending → committed after Neo4j succeeds."""
    if not chunk_ids:
        return
    metadatas_patch = [{"cerid_state": "committed"} for _ in chunk_ids]
    try:
        collection.update(ids=chunk_ids, metadatas=metadatas_patch)
    except Exception as e:  # noqa: BLE001 — observability boundary
        # Non-fatal: the IngestRecoveryJob will forward-commit stale pending
        # rows, so a failed flip here doesn't create a permanent orphan.
        log_swallowed_error("app.services.ingestion.flip_committed", e)


# Set while an ingest stores text whose definite spans could not be masked (the
# span store has no keys): no derived pass may read it until the sweep masks it.
_DERIVED_HELD: ContextVar[bool] = ContextVar("ingest_derived_held", default=False)
# Chunk metadata flag for the same hold; the release sweep sets it to "false".
DERIVED_HELD_KEY = "derived_held"


def _hold_before_write(artifact_id: str, domain: str, base_meta: dict[str, Any]) -> None:
    """Record the hold before any chunk is written, and flag the chunks, so a
    derived pass that runs mid-ingest, or reads rows directly, refuses them.
    A hold that cannot be recorded fails the ingest."""
    if not _DERIVED_HELD.get():
        return
    from core.privacy.store import get_span_store

    get_span_store().hold_enrichment(artifact_id, domain)
    base_meta[DERIVED_HELD_KEY] = "true"


def _enqueue_entity_extraction_if_enabled(artifact_id: str) -> None:
    """Enqueue an EntityExtractionJob post-commit when the flag is on.

    Phase K1.1.  Called from ``ingest_content`` after Neo4j commit and
    Chroma flip succeed, and from ``_reingest_artifact`` (Phase 4.3) after
    a content-changing re-ingest lands.  Non-blocking — the job runs at
    LOW priority in the processor queue.  When the job completes it emits
    an ``entities_added`` event which the wiki-refresh subscriber consumes
    (Phase K1.2/K1.3).

    Defaults to ON for new ingests; operators can disable via
    ``CERID_ENTITY_EXTRACTION_ENABLED=false`` to revert to backfill-only
    behaviour.  Lazy imports keep the cost at zero when disabled.
    """
    if _DERIVED_HELD.get():
        return
    import os
    val = os.environ.get("CERID_ENTITY_EXTRACTION_ENABLED", "true").strip().lower()
    if val not in ("true", "1", "yes", "on"):
        return

    try:
        from app.db.redis.processor_queue import enqueue_job_if_absent  # noqa: PLC0415
        from app.processor.jobs.entity_extraction import EntityExtractionJob  # noqa: PLC0415
    except ImportError as e:
        logger.debug("entity_extraction.enqueue: import failed (non-fatal): %s", e)
        return

    try:
        payload: dict[str, Any] = {
            "artifact_id": artifact_id,
            "tenant_id": "default",
        }
        job = EntityExtractionJob(**payload)
        # enqueue_if_absent (not enqueue_job): re-ingest can re-fire this
        # hook for the same artifact_id before an earlier job drains (e.g.
        # a bulk reindex loop) — collapse onto the existing pending/running
        # job instead of stacking duplicates behind it.
        enqueue_job_if_absent(job, payload=payload)
        logger.debug("entity_extraction.enqueued artifact_id=%s", artifact_id)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.entity_extraction_enqueue", e,
            context={"artifact_id": artifact_id},
        )


def _enqueue_hype_jobs_if_enabled(
    chunk_ids: list[str],
    coll_name: str,
    artifact_id: str,
) -> None:
    """Enqueue a HyPEIndexingJob per committed chunk when the flag is on.

    Phase R.3.  Called inside ``ingest_content`` after Neo4j commit and
    Chroma flip succeed.  Non-blocking — each job is enqueued at LOW priority
    and executed asynchronously by the background processor.

    AF-094: the payload carries only ``chunk_id``/``collection_name``/
    ``artifact_id`` — no chunk text. The chunk is already committed to
    Chroma by this point, so ``HyPEIndexingJob`` re-fetches its content
    from ``collection_name`` at run time instead of every enqueue writing
    the full chunk text into a Redis job hash.

    Lazy-imports HyPEIndexingJob so there is zero import-time cost when the
    flag is off (the default).  Silently skips if the processor queue is
    unavailable (e.g. unit tests that don't boot the full app stack).
    """
    if _DERIVED_HELD.get():
        return
    import os
    val = os.environ.get("RETRIEVAL_HYPE_ENABLED", "false").strip().lower()
    if val not in ("true", "1", "yes", "on"):
        return

    try:
        from app.db.redis.processor_queue import enqueue_job_if_absent  # noqa: PLC0415
        from app.processor.jobs.hype_indexing import HyPEIndexingJob  # noqa: PLC0415
    except ImportError as e:
        logger.debug("hype_indexer.enqueue: import failed (non-fatal): %s", e)
        return

    for chunk_id in chunk_ids:
        try:
            payload: dict[str, Any] = {
                "chunk_id": chunk_id,
                "collection_name": coll_name,
                "artifact_id": artifact_id,
            }
            job = HyPEIndexingJob(**payload)
            # AF-071: enqueue_job_if_absent (not plain enqueue_job), mirroring
            # the entity-extraction collapse guard above — a re-ingest that
            # re-fires this hook for the same chunk before an earlier HyPE job
            # drains collapses onto it instead of stacking a duplicate.
            enqueue_job_if_absent(job, payload=payload)
            logger.debug(
                "hype_indexer.enqueued chunk_id=%s artifact_id=%s",
                chunk_id, artifact_id,
            )
        except Exception as e:  # noqa: BLE001 — observability boundary
            log_swallowed_error(
                "app.services.ingestion.hype_enqueue", e,
                context={"chunk_id": chunk_id, "artifact_id": artifact_id},
            )


def _rollback_chromadb(chunk_ids: list[str], domain: str = "") -> None:
    """Compensating transaction: remove staged chunks when the Neo4j write fails.

    Fans across ALL chunk-bearing stores through the content-lifecycle
    coordinator — Chroma AND the BM25 / SPLADE lexical indexes — so a partial
    ingest that seeded the lexical indexes before the graph write failed does
    not leave orphaned keyword/sparse postings (AF-070). Cache busting is
    skipped: the rolled-back chunks were staged ``pending`` and never
    retrievable, so no query-result cache references them.
    """
    try:
        from app.services.content_lifecycle import remove_orphan_chunks

        result = remove_orphan_chunks(chunk_ids, domain, chroma=None, bust_caches=False)
        logger.warning(
            "Rolled back %d staged chunks after graph failure (removed=%s)",
            len(chunk_ids), result.removed,
        )
    except Exception as e:
        log_swallowed_error('app.services.ingestion', e)
        logger.error(
            "CRITICAL: chunk rollback failed for %d chunks — orphaned data: %s",
            len(chunk_ids), e,
        )


def _check_duplicate(content_hashes: Sequence[str], domain: str) -> dict | None:
    """The artifact already holding this content under any of ``content_hashes``.

    The first hash is the current one; the rest are the hashes earlier
    releases computed for the same file (see ``ingest_content``'s
    ``prior_hashes``), so an artifact ingested under an older definition still
    counts as the same content.
    """
    try:
        driver = get_neo4j()
        with driver.session() as session:
            result = session.run(
                "MATCH (a:Artifact)-[:BELONGS_TO]->(d:Domain) "
                "WHERE a.content_hash IN $hashes "
                "RETURN a.id AS id, a.filename AS filename, d.name AS domain",
                hashes=list(content_hashes),
            )
            record = result.single(strict=False)
            if record:
                return {
                    "id": record["id"],
                    "filename": record["filename"],
                    "domain": record["domain"],
                }
    except Exception as e:
        log_swallowed_error('app.services.ingestion', e)
        logger.warning(f"Dedup check failed (proceeding with ingest): {e}")
    return None


def note_source_path(artifact_id: str, source_path: str | None, filename: str | None) -> None:
    """Identical content arriving from a path: an artifact with no path yet
    adopts it, and one whose old path is gone has moved there. A second copy
    of a file that still exists elsewhere changes nothing."""
    if not source_path:
        return
    try:
        node = graph.get_artifact_versions(get_neo4j(), artifact_id) or {}
        known = str(node.get("source_path") or "")
        # A file is moved only when its old folder can be read and the file is
        # gone from it; an unmounted folder is not a move.
        if known == source_path or (known and (os.path.exists(known) or not os.path.isdir(os.path.dirname(known)))):
            return
        props: dict[str, Any] = {"source_path": source_path}
        if known and filename:
            props["filename"] = filename
            props["updated_at"] = utcnow_iso()
        graph.set_artifact_properties(get_neo4j(), artifact_id, props)
    except Exception as e:  # noqa: BLE001 — identity bookkeeping must not fail the ingest
        log_swallowed_error("app.services.ingestion.source_path_note", e)


def require_permanode_id(value: str) -> str:
    """The Steward permanode id: 32 lowercase hex characters."""
    if not _PERMANODE_ID.fullmatch(value):
        raise ValueError("permanode_id must be 32 lowercase hex characters")
    return value


# Posted class, then the domains that class may use. The domain is not rewritten.
_ADMIT_DOMAINS: dict[str, frozenset[str]] = {
    "ordinary": frozenset({"general"}),
    "personal": frozenset({"personal", "calendar", "inbox"}),
    "key_pii": frozenset({"key_pii"}),
}

def _permanode_refusal(
    content: str,
    domain: str,
    sensitivity: str | None,
    decision: str | None,
    reason: str | None,
    verdict: str | None = None,
) -> str | None:
    """Why a permanode ingest must not be chunked. None means admit.

    The reason is not parsed, no class is raised, and nothing here calls a
    model or reads a path. A refusal stores no artifact and no permanode id.
    A document verdict other than extract-candidate is not ordinary text:
    link-media may land only in media, and catalog-only stays out.
    """
    if verdict in {"catalog-only", "resource-fork-only"}:
        return "verdict"
    if verdict == "link-media":
        if domain != "media" or sensitivity not in {None, "ordinary", "personal"}:
            return "verdict"
        if decision != "admit":
            return "decision"
        if not isinstance(reason, str) or reason == "":
            return "reason"
        if not isinstance(content, str) or content == "":
            return "body"
        return None
    if verdict not in {None, "extract-candidate"}:
        return "verdict"
    if decision != "admit":
        return "decision"
    if not isinstance(reason, str) or reason == "":
        return "reason"
    if not isinstance(content, str) or content == "":
        return "body"
    allowed = _ADMIT_DOMAINS.get(sensitivity) if isinstance(sensitivity, str) else None
    if allowed is None or domain not in allowed:
        return "class"
    return None


def _vectors_for_update(embeddings: Any, count: int) -> list[Any] | None:
    """Stored vectors to hand back with a metadata update.

    An update that omits embeddings asks the collection to recompute them.
    A citation changes metadata only.
    """
    if embeddings is None:
        return None
    try:
        rows = list(embeddings)
    except TypeError:
        return None
    if len(rows) != count or any(row is None for row in rows):
        return None
    return rows


def _stamp_chunk_fields(domain: str, artifact_id: str, fields: dict[str, str]) -> None:
    """Write citation fields onto existing chunk metadata. Does not delete rows
    and does not recompute embeddings."""
    if not domain or not artifact_id or not fields:
        return
    chroma = get_chroma()
    collection = chroma.get_or_create_collection(name=config.collection_name(domain))
    got = collection.get(
        where={"artifact_id": artifact_id},
        include=["metadatas", "embeddings"],
    )
    ids = list(got.get("ids") or [])
    if not ids:
        return
    vectors = _vectors_for_update(got.get("embeddings"), len(ids))
    if vectors is None:
        raise RuntimeError(
            f"citation metadata for {artifact_id} was not written: stored embeddings were not readable"
        )
    updated = []
    for meta in list(got.get("metadatas") or []):
        row = dict(meta or {})
        row.update(fields)
        updated.append(row)
    collection.update(ids=ids, metadatas=updated, embeddings=vectors)


def _held_permanode(permanode_id: str, domain: str) -> dict[str, Any] | None:
    """The duplicate answer for an id another artifact already holds, or None."""
    held = graph.find_artifact_by_permanode_id(get_neo4j(), permanode_id)
    if not held:
        return None
    logger.info(
        "permanode %s already held by artifact %s (reference_state=%s)",
        permanode_id, held["id"], held.get("reference_state") or REFERENCE_CURRENT,
    )
    return {
        "status": "duplicate",
        "artifact_id": held["id"],
        "domain": held.get("domain") or domain,
        "chunks": 0,
        "timestamp": utcnow_iso(),
        "duplicate_of": held.get("filename") or "",
        "permanode_id": permanode_id,
    }


def _is_permanode_conflict(exc: Exception) -> bool:
    """The uniqueness constraint refused an id another artifact holds."""
    text = str(exc).lower()
    return "permanode_id" in text and ("constraint" in text or "already exists" in text)


def _bind_new_permanode(
    artifact_id: str,
    domain: str,
    permanode_id: str,
    sensitivity: str | None = None,
) -> str:
    """Store ``permanode_id`` when the artifact does not already hold one.

    Returns the id the artifact keeps. Does not write a path and does not
    re-embed. A gone reference stays gone. ``sensitivity`` is the posted
    class, stored only with a new id.
    """
    driver = get_neo4j()
    bound = graph.get_artifact_citation(driver, artifact_id)
    if bound is None:
        raise LookupError(artifact_id)
    stored = str(bound.get("permanode_id") or "")
    if stored:
        return stored
    # Read and write in one statement: a racing bind of another id loses here.
    kept = graph.bind_permanode_id(driver, artifact_id, permanode_id)
    if kept is None:
        raise LookupError(artifact_id)
    if kept != permanode_id:
        return kept
    state = str(bound.get("reference_state") or "") or REFERENCE_CURRENT
    if state not in (REFERENCE_CURRENT, REFERENCE_GONE):
        state = REFERENCE_CURRENT
    fields = {"permanode_id": permanode_id, "reference_state": state}
    if sensitivity:
        fields["sensitivity"] = sensitivity
    graph.set_artifact_properties(driver, artifact_id, fields)
    _stamp_chunk_fields(str(bound.get("domain") or domain), artifact_id, fields)
    return permanode_id


def cite_reference(
    artifact_id: str,
    *,
    reference_state: str,
    claim_id: str,
    cited_at: str | None = None,
) -> dict[str, str]:
    """Record that the artifact's file is no longer current.

    Sets ``reference_state``, ``claim_id``, and ``cited_at`` on the artifact
    and on its existing chunk metadata. Does not delete chunks and does not
    forget the artifact.
    """
    if reference_state != REFERENCE_GONE:
        raise ValueError("reference_state must be gone")
    claim = str(claim_id).strip()
    if not claim:
        raise ValueError("claim_id is required")
    when = cited_at or utcnow_iso()
    driver = get_neo4j()
    target = graph.get_artifact_citation(driver, artifact_id)
    if target is None:
        raise LookupError(artifact_id)
    fields = {
        "reference_state": REFERENCE_GONE,
        "claim_id": claim,
        "cited_at": when,
    }
    graph.set_artifact_properties(driver, artifact_id, fields)
    _stamp_chunk_fields(str(target.get("domain") or ""), artifact_id, fields)
    return {
        "artifact_id": artifact_id,
        "reference_state": REFERENCE_GONE,
        "claim_id": claim,
        "cited_at": when,
        "permanode_id": str(target.get("permanode_id") or ""),
    }


def _current_version_rows(collection: Any, artifact_id: str) -> dict[str, dict[str, Any]]:
    """The rows of an artifact's current version, by chunk id, with metadata."""
    got = collection.get(
        where={"$and": [{"artifact_id": artifact_id}, CURRENT_ONLY_WHERE]}, include=["metadatas"],
    )
    return {cid: dict(meta or {}) for cid, meta in zip(got.get("ids") or [], got.get("metadatas") or [])}


def _open_version_meta(
    artifact_id: str, version: int, current: dict[str, Any] | None, now: str,
) -> dict[str, Any]:
    """Version fields of a row in the current version. A passage the previous
    version had keeps the time it became true."""
    return {
        "lineage_id": artifact_id,
        "version": version,
        "valid_from": str((current or {}).get("valid_from") or ("" if current is not None else now)),
        "valid_to": "",
        "superseded_by": "",
        VERSION_CLOSED: 0,
    }


def _close_rows(
    collection: Any, domain: str, artifact_id: str, version: int,
    closing: list[str], current_rows: dict[str, dict[str, Any]], now: str,
) -> None:
    """Close the passages a new version dropped: they stay, answerable as of
    their time and as history, and leave the keyword indexes, which serve
    current text only."""
    if not closing:
        return
    collection.update(ids=closing, metadatas=[
        {**current_rows[cid], "lineage_id": artifact_id, "version": int(current_rows[cid].get("version") or version),
         "valid_to": now, VERSION_CLOSED: 1}
        for cid in closing
    ])
    try:
        from core.retrieval.bm25 import remove_chunks as _bm25_remove
        _bm25_remove(domain, closing)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error("app.services.ingestion.bm25_close_reingest", e)
    try:
        from core.retrieval.sparse_index import remove_chunks as _sparse_remove
        _sparse_remove(domain, closing)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error("app.services.ingestion.sparse_close_reingest", e)


def _replace_rows(collection: Any, domain: str, artifact_id: str, gone: list[str]) -> None:
    collection.delete(ids=gone)
    try:
        from core.retrieval.artifact_rows import remove_chunk_hype_rows
        remove_chunk_hype_rows(get_chroma(), collection.name, artifact_id, gone)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error("app.services.ingestion.hype_replace_reindex", e)
    for name, module in (("bm25", "core.retrieval.bm25"), ("sparse", "core.retrieval.sparse_index")):
        try:
            import importlib
            importlib.import_module(module).remove_chunks(domain, gone)
        except Exception as e:  # noqa: BLE001 — observability boundary
            log_swallowed_error(f"app.services.ingestion.{name}_replace_reindex", e)


def _record_document_version(prev: dict, artifact_id: str, version: int, content_hash: str, now: str) -> None:
    """Note the new version on the node and erase what only versions past
    ``DOCUMENT_VERSIONS_KEPT`` held, through the forget engine (a receipt, and
    never a person's forget: ``requested_by`` is retention)."""
    versions = _json_list_of_dicts(prev.get("versions"))
    if not versions:
        versions = [{"version": int(prev.get("version") or 1), "content_hash": prev.get("content_hash") or "",
                     "valid_from": prev.get("ingested_at") or ""}]
    versions.append({"version": version, "content_hash": content_hash, "valid_from": now})
    kept = int(config.DOCUMENT_VERSIONS_KEPT or 0)
    if kept > 0 and len(versions) > kept:
        try:
            _retire_versions(artifact_id, str(versions[-kept]["valid_from"]))
        except Exception as e:  # noqa: BLE001 — retried at the next re-ingest
            log_swallowed_error("app.services.ingestion.version_retention", e, context={"artifact_id": artifact_id})
        versions = versions[-kept:]
    graph.set_artifact_properties(get_neo4j(), artifact_id, {
        "version": version, "versions": json.dumps(versions), "lineage_id": artifact_id,
    })


def _retire_versions(artifact_id: str, cutoff: str) -> int:
    """Erase the closed passages that stopped being true before ``cutoff``,
    the start of the oldest version kept."""
    from core.lineage.current import parse_time

    limit = parse_time(cutoff)
    if limit is None:
        return 0
    node = graph.get_artifact_versions(get_neo4j(), artifact_id) or {}
    collection = get_chroma().get_or_create_collection(name=config.collection_name(str(node.get("domain") or "")))
    got = collection.get(where={"$and": [{"artifact_id": artifact_id}, {VERSION_CLOSED: 1}]}, include=["metadatas"])
    old = [
        cid for cid, meta in zip(got.get("ids") or [], got.get("metadatas") or [])
        if (end := parse_time((meta or {}).get("valid_to"))) is not None and end <= limit
    ]
    if not old:
        return 0
    from app.services.forget import engine
    from core.forget.registry import RETENTION, Subject

    if engine.forget_available():
        engine.forget_permanently([Subject("chunk", cid) for cid in old], requested_by=RETENTION)
    else:
        from app.services.content_lifecycle import remove_chunks
        remove_chunks(artifact_id, old, str(node.get("domain") or ""))
    logger.info("Retired %d passages of %s older than its kept versions", len(old), artifact_id[:8])
    return len(old)


def _json_list_of_dicts(raw: Any) -> list[dict[str, Any]]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return []
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _drop_purged_chunks(
    records: list[dict[str, Any]], pre_metas: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Leave out passages the forget engine purged, and the children of a
    purged parent, so re-ingesting a document cannot write them back. A
    trashed passage is still written: the read filter hides it, and Restore
    brings it back. ``pre_metas`` is index-aligned with ``records`` when set."""
    try:
        purged = forget_registry.purged_ids("chunk")
        retired = forget_registry.get_registry().forgotten_only_by("chunk", forget_registry.VERSION_KEEPING)
    except Exception as exc:  # noqa: BLE001 — an unreadable registry must not block ingest
        log_swallowed_error("app.services.ingestion.purged_chunks", exc)
        return records, pre_metas
    # A passage removed only by version keeping (its version aged out, or an
    # update was undone) may come back in a new version: that cancels those
    # forgets, never a person's.
    for r in records:
        if r["id"] in retired:
            forget_registry.record_readd("chunk", r["id"], requested_by="ingest",
                                         only_requested_by=forget_registry.VERSION_KEEPING)
    purged = purged - retired
    if not purged:
        return records, pre_metas
    keep = [i for i, r in enumerate(records) if r["id"] not in purged and (r.get("parent_id") or "") not in purged]
    if len(keep) == len(records):
        return records, pre_metas
    return [records[i] for i in keep], ([pre_metas[i] for i in keep] if pre_metas else pre_metas)


def _kept_citation_fields(prev: dict) -> dict[str, str]:
    """Citation fields already stored on ``prev``, for the chunks a reingest rebuilds."""
    kept: dict[str, str] = {}
    for key in _CITATION_CHUNK_FIELDS:
        value = prev.get(key)
        if isinstance(value, str) and value:
            kept[key] = value
    return kept


def _reingest_artifact(
    prev: dict,
    content: str,
    domain: str,
    metadata: dict | None,
    content_hash: str,
    *,
    pre_chunked: list[dict[str, Any]] | None = None,
) -> dict:
    """Update an existing artifact with new content. Preserves relationships.

    ``pre_chunked`` (Phase 2.6 re-index): when the caller has already produced
    layout-aware element chunks (CSV/markdown/code/PDF/sentence-window), they
    are used verbatim — matching the fresh-ingest chunk shape so a forced
    re-index never silently downgrades a layout-aware artifact to token chunks.
    When absent, the token chunker runs with optional contextual enrichment.

    Phase 4.3 (re-ingest hygiene): "preserves relationships" covers the
    human-curated / cross-artifact graph (RELATES_TO, WIKILINKS_TO,
    TAGGED_WITH, BELONGS_TO, ...) — this function never touches those.
    It does NOT cover an artifact's own ``MENTIONS`` edges, which are
    content-derived provenance: when ``content_hash`` differs from
    ``prev["content_hash"]`` the content actually changed, so the old
    MENTIONS edges point at entities extracted from text that no longer
    exists. Those are cleared and entity extraction is re-enqueued for
    the new content (see the ``content_changed`` block below). A
    ``force_reindex`` call re-embeds UNCHANGED content (same hash) and
    intentionally skips this — nothing to re-extract.
    """
    chroma = get_chroma()
    coll_name = config.collection_name(domain)
    collection = chroma.get_or_create_collection(name=coll_name)
    artifact_id = prev["id"]
    content_changed = prev.get("content_hash") != content_hash

    old_chunk_ids = json.loads(prev.get("chunk_ids", "[]") or "[]")

    # A re-ingest that names no watched folder keeps the one the old chunks
    # named. Not guarded: rewriting the chunks without it would put content
    # from a folder marked not searchable back into answers.
    if old_chunk_ids and not (metadata or {}).get(WATCHED_FOLDER_KEY):
        prior = collection.get(ids=old_chunk_ids[:1], include=["metadatas"])
        prior_folder = next(
            (m.get(WATCHED_FOLDER_KEY) for m in prior.get("metadatas") or [] if m),
            None,
        )
        if prior_folder:
            metadata = {**(metadata or {}), WATCHED_FOLDER_KEY: prior_folder}

    # The current version's rows (spec §7): passages the new text keeps stay as
    # they are, the ones it drops are closed below rather than deleted, so the
    # earlier version stays answerable "as of" its time and as history. The
    # node lists only the retrievable chunks; parents are found by artifact id.
    current_rows = _current_version_rows(collection, artifact_id)
    # HyPE questions were generated from the old text. force_reindex keeps the
    # same text, so its questions still hold.
    if content_changed:
        try:
            remove_artifact_hype_rows(chroma, coll_name, artifact_id)
        except Exception as e:  # noqa: BLE001 — observability boundary
            log_swallowed_error("app.services.ingestion.hype_remove_reingest", e)
    # Create new chunks. Two paths mirror ingest_content: layout-aware
    # pre_chunked input (element chunkers) preserves structural granularity +
    # metadata; otherwise the token chunker with optional contextual enrichment.
    filename = metadata.get("filename", "") if metadata else ""
    sub_cat = metadata.get("sub_category", "") if metadata else ""
    ctx_header = ""
    pre_chunk_metadatas: list[dict[str, Any]] = []
    embed_bodies: list[str] | None = None
    doc_title = ""
    _edge_marker_types = {"WikilinkEdge", "EmailThreadEdge"}
    if pre_chunked:
        text_pre_chunked = [
            c for c in pre_chunked
            if c.get("metadata", {}).get("element_type") not in _edge_marker_types
        ]
        chunks = [
            _with_header(make_context_header(filename=filename, domain=domain, sub_category=sub_cat), c["text"])
            for c in text_pre_chunked
        ]
        pre_chunk_metadatas = [dict(c.get("metadata", {})) for c in text_pre_chunked]
        doc_title = _document_title(
            _parse_frontmatter_json(pre_chunk_metadatas[0].get("frontmatter_json")) if pre_chunk_metadatas else {},
            pre_chunk_metadatas,
        )
        embed_bodies = [_with_header(doc_title, c["text"]) for c in text_pre_chunked]
    else:
        ctx_header = make_context_header(filename=filename, domain=domain, sub_category=sub_cat)
        chunks = chunk_text(
            content, max_tokens=config.CHUNK_MAX_TOKENS, overlap=config.CHUNK_OVERLAP,
            context_header=ctx_header,
        )

        # Contextual enrichment — LLM-generated situational summaries per chunk
        if config.ENABLE_CONTEXTUAL_CHUNKS and not _DERIVED_HELD.get():
            try:
                from core.utils.contextual import contextualize_chunks
                chunks = contextualize_chunks(chunks, content, metadata)
            except Exception as e:  # noqa: BLE001 — observability boundary
                log_swallowed_error("app.services.ingestion.contextual_reingest", e)

    # RAG C2.6 — parent-child dispatch (token path only; pre_chunked is already
    # leaf-granular, matching ingest_content's `not pre_chunked` guard).
    pc_active = parent_child_enabled() and not pre_chunked
    chunk_records: list[dict[str, Any]] = []
    if pc_active:
        try:
            pc_chunks = chunk_with_parents(
                content,
                artifact_id=artifact_id,
                max_tokens=config.CHUNK_MAX_TOKENS,
                overlap=config.CHUNK_OVERLAP,
                context_header=ctx_header,
            )
        except Exception as e:  # noqa: BLE001 — observability boundary
            log_swallowed_error(
                "app.services.ingestion.chunk_with_parents_reingest", e,
            )
            pc_chunks = []
        if pc_chunks:
            for rec in pc_chunks:
                level = rec.get("chunk_level", "child")
                chunk_records.append({
                    "id": rec["chunk_id"],
                    "text": rec["text"],
                    "level": level,
                    "parent_id": (
                        rec.get("parent_chunk_id", "")
                        if level == "child"
                        else ""
                    ),
                    "retrieve_eligible": level == "child",
                })
        else:
            pc_active = False
    if not chunk_records:
        chunk_id_for = ChunkIdAssigner(artifact_id)
        for i, c in enumerate(chunks):
            chunk_records.append({
                "id": chunk_id_for.assign("child", c),
                "text": c,
                "level": "child",
                "parent_id": "",
                "retrieve_eligible": True,
                **({"embed_text": embed_bodies[i]} if embed_bodies else {}),
            })

    base_meta = {
        "domain": domain,
        "artifact_id": artifact_id,
        "ingested_at": utcnow_iso(),
        "tenant_id": get_tenant_id(),
    }
    if metadata:
        base_meta.update(metadata)
    # Caller-supplied metadata cannot override tenant_id — that would let
    # an upload escape its own tenant scope at retrieval time.
    base_meta["tenant_id"] = get_tenant_id()
    _hold_before_write(artifact_id, domain, base_meta)
    # Phase 4.4 — re-ingested chunks get the same non-spoofable embedding
    # stamp as fresh ingests (ingest_content); without it a re-index would
    # strip the version provenance the re-embed job keys on.
    base_meta.update(embedding_stamp(domain))
    base_meta.update(_kept_citation_fields(prev))

    chunk_records, pre_chunk_metadatas = _drop_purged_chunks(chunk_records, pre_chunk_metadatas)
    chunk_ids = [r["id"] for r in chunk_records]
    chunk_documents = [r["text"] for r in chunk_records]
    now = base_meta["ingested_at"]
    prior_version = int(prev.get("version") or 1)
    version = prior_version + 1 if content_changed else prior_version
    closing = [cid for cid in current_rows if cid not in set(chunk_ids)]
    if pre_chunk_metadatas:
        # Per-chunk structural metadata (column_headers, heading_path,
        # window_text, file:start_line:end_line) merges over base_meta —
        # mirrors ingest_content's pre_chunked write. tenant_id is re-asserted
        # last so a parser metadata entry can't escape its tenant scope;
        # list/dict values are JSON-coerced for ChromaDB.
        chunk_metadatas = []
        for i, extras in enumerate(pre_chunk_metadatas):
            merged: dict[str, Any] = {**base_meta}
            for k, v in extras.items():
                merged[k] = _coerce_chroma_meta(v)
            merged["chunk_index"] = i
            merged["tenant_id"] = base_meta["tenant_id"]
            merged["chunk_level"] = "child"
            merged["parent_chunk_id"] = ""
            _stamp_layout_embed(merged, doc_title)
            chunk_metadatas.append(merged)
    else:
        chunk_metadatas = [
            {
                **base_meta,
                "chunk_index": i,
                "chunk_level": rec["level"],
                "parent_chunk_id": rec["parent_id"],
            }
            for i, rec in enumerate(chunk_records)
        ]
    # Version fields: a passage the new text keeps keeps the time it became
    # true; a new or returning one starts now.
    for cid, meta in zip(chunk_ids, chunk_metadatas):
        meta.update(_open_version_meta(artifact_id, version, current_rows.get(cid), now))
    # Encrypt the Chroma-bound metadata copy (currently just "summary") —
    # base_meta below stays plaintext for the Neo4j update further down.
    chunk_metadatas = [_encrypt_chroma_metadata(m) for m in chunk_metadatas]

    # upsert (not add): content-addressed chunk IDs make re-delivery of identical
    # content overwrite the same rows instead of duplicating them (idempotent).
    # Every passage of the new text can be one the user purged; the node is
    # then updated to hold none.
    if chunk_ids:
        record_embeddings = _record_embeddings(chunk_records)
        assert_chunk_write_allowed(record_embeddings.get("embeddings"))
        collection.upsert(
            ids=chunk_ids,
            documents=chunk_documents,
            metadatas=chunk_metadatas,
            **record_embeddings,
        )
    if content_changed:
        _close_rows(collection, domain, artifact_id, prior_version, closing, current_rows, now)
    elif closing:
        # The same text chunked differently is not a new version: the rows it
        # no longer produces are replaced, not kept as history.
        _replace_rows(collection, domain, artifact_id, closing)

    # AF-005 (CL-3): stage the re-ingested chunks 'pending' through the SAME
    # two-phase helper the fresh path uses, so a failed Neo4j update below leaves
    # recoverable rows instead of live-but-orphaned chunks. Previously re-ingest
    # wrote chunks with no cerid_state (immediately visible) and swallowed a
    # failed update as "updated" — the recovery job (which scans for 'pending')
    # could never heal the resulting divergence.
    _reingest_source_uri = base_meta.get("source_uri") or base_meta.get("filename") or ""
    _reingest_tenant = base_meta.get("tenant_id") or ""
    _reingest_recovery_key = _recovery_correlation_key(content, _reingest_source_uri, _reingest_tenant)
    _stage_chunks_pending(collection, chunk_ids, _reingest_recovery_key)

    bm25_ids = [r["id"] for r in chunk_records if r["retrieve_eligible"]]
    bm25_texts = [r["text"] for r in chunk_records if r["retrieve_eligible"]]
    child_chunk_ids = bm25_ids
    chunks = bm25_texts

    # BM25 index — children-only when parent-child is active.
    try:
        from core.retrieval.bm25 import index_chunks
        index_chunks(domain, bm25_ids, bm25_texts)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.bm25_index_reingest", e,
        )

    # SPLADE-v3 sparse index (C3.2) — same children-only granularity.
    # No-op when RETRIEVAL_SPARSE_ENABLED is off (the default state).
    # Sparse exceptions must not break the two-phase commit; the same
    # broad-catch + log_swallowed_error pattern as BM25 is used.
    try:
        from core.retrieval.sparse_index import index_chunks as sparse_index_chunks
        sparse_index_chunks(domain, bm25_ids, bm25_texts)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.sparse_index_reingest", e,
        )

    # Compute quality_score with the canonical 6-dimension scorer (same as the
    # fresh-ingest path) so re-ingested artifacts aren't scored by a divergent
    # simplified formula.
    from core.utils.quality import compute_quality_score as _compute_quality

    quality_score = _compute_quality(
        summary=base_meta.get("summary", ""),
        keywords=base_meta.get("keywords_json", "[]"),
        tags=base_meta.get("tags_json", "[]"),
        sub_category=base_meta.get("sub_category", ""),
        default_sub_category=config.DEFAULT_SUB_CATEGORY,
        ingested_at=base_meta.get("ingested_at"),
        content=content,
        domain=domain,
        source_type=base_meta.get("source_type", "upload"),
    )

    # Update Neo4j artifact (preserves relationships)
    try:
        graph.update_artifact(
            get_neo4j(),
            artifact_id=artifact_id,
            keywords_json=base_meta.get("keywords_json", "[]"),
            summary=base_meta.get("summary", content[:200]),
            chunk_count=len(child_chunk_ids),
            chunk_ids_json=json.dumps(child_chunk_ids),
            content_hash=content_hash,
            quality_score=quality_score,
        )
    except Exception as e:
        log_swallowed_error('app.services.ingestion', e)
        logger.error(f"Failed to update artifact in Neo4j during re-ingest: {e}")
        # AF-005 (CL-3): the new chunks are staged 'pending' in Chroma/BM25/SPLADE.
        # Leave them so the IngestRecoveryJob can forward-commit them (grouped by
        # artifact_id with the real chunk_count). Do NOT flip committed and do NOT
        # report success — reporting "updated" here previously left the node
        # pointing at the now-deleted OLD chunk_ids while the NEW chunks were
        # invisible to recovery (never marked pending) → permanent divergence.
        return {
            "status": "error",
            "artifact_id": artifact_id,
            "domain": domain,
            "chunks": 0,
            "error": str(e),
            "timestamp": utcnow_iso(),
        }
    else:
        # Neo4j committed — promote the staged chunks pending → committed so the
        # retrieval gate stops hiding them.
        _flip_chunks_committed(collection, chunk_ids)
        changed_props: dict[str, Any] = {}
        if base_meta.get("source_path") and prev.get("source_path") != base_meta["source_path"]:
            changed_props["source_path"] = base_meta["source_path"]
        if doc_title:
            changed_props["title"] = doc_title
        if changed_props:
            graph.set_artifact_properties(get_neo4j(), artifact_id, changed_props)
        if content_changed:
            _record_document_version(prev, artifact_id, version, content_hash, now)
        # Phase 4.3 — re-ingest hygiene. Only runs once the artifact's
        # content_hash/chunk_ids have actually landed in Neo4j (the
        # `else` only fires on success) — a failed update_artifact leaves
        # the artifact's OLD MENTIONS untouched rather than clearing them
        # ahead of a graph write that never happened, so there is no
        # window where the artifact ends up with neither old nor new
        # MENTIONS. force_reindex re-embeds unchanged content
        # (content_changed=False) and deliberately skips this — those
        # MENTIONS are still accurate for the (identical) new content.
        if content_changed:
            from app.services.derived import mark_derived_stale
            mark_derived_stale([artifact_id])  # before its mentions go: their pages read the old text
            try:
                graph.remove_mentions_for_artifact(get_neo4j(), artifact_id)
            except Exception as e:  # noqa: BLE001 — observability boundary
                log_swallowed_error(
                    "app.services.ingestion.reingest_mentions_clear", e,
                    context={"artifact_id": artifact_id},
                )
            # Re-run extraction through the same mechanism first-ingest
            # uses (enqueue_if_absent semantics inside the helper collapse
            # a re-ingest loop's repeated calls onto one pending job).
            _enqueue_entity_extraction_if_enabled(artifact_id=artifact_id)

    logger.info(f"Re-ingested artifact {artifact_id[:8]} ({base_meta.get('filename', '?')})")

    # Phase 2.2 / CL-14 — the re-embedded chunks above make any cached
    # /agent/query result computed against the old text stale. Bust BOTH caches
    # through the unified contract (the flat cache C1 was previously left stale).
    try:
        from utils.query_cache import invalidate_query_caches_threaded
        invalidate_query_caches_threaded(
            trigger="ingestion.reingest_artifact", redis=get_redis(), domain=domain,
        )
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.query_cache_invalidate_reingest", e,
        )
    # multi_domain_query's per-collection doc-count cache also needs busting —
    # a domain that was empty before this re-ingest must be re-checked on the
    # very next query rather than reporting empty for up to the TTL.
    try:
        from core.agents.query_agent import invalidate_collection_count_cache
        invalidate_collection_count_cache(domain)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.collection_count_cache_invalidate_reingest", e,
        )

    return {
        "status": "updated",
        "artifact_id": artifact_id,
        "domain": domain,
        "chunks": len(chunks),
        "quality_score": quality_score,
        "timestamp": utcnow_iso(),
    }


# ── Public service functions ───────────────────────────────────────────────────

# AF-042: tracks whether the last-seen storage status was "warning" so the
# structured warning log fires once per transition into the band rather than
# once per ingest call while the corpus sits in the warning range.
_storage_warn_logged = False


def _check_storage_backpressure() -> None:
    """Ingest backpressure gate (AF-042).

    Reads the same cached storage report ``GET /system/storage`` serves
    (``app/services/storage_metrics.py``) and enforces
    ``STORAGE_WARN_PCT`` / ``STORAGE_CRITICAL_PCT``:

    - below WARN: proceed silently.
    - WARN..CRITICAL: proceed, but log a structured warning once per
      transition into the band (not once per ingest call).
    - at/above CRITICAL: raise :class:`StorageLimitExceededError` (rendered
      as HTTP 507 by the app-wide CeridError handler) so the corpus cannot
      grow unbounded.

    Backpressure only — this never deletes or evicts existing content.
    Eviction is a separate, destructive policy decision that needs its own
    design; see the AF-042 finding note. Gated by
    ``STORAGE_BACKPRESSURE_ENABLED`` (default True) so an operator can
    disable enforcement while keeping the read-only report unaffected.
    A broken storage report (Chroma/Neo4j/Redis unreachable) fails OPEN —
    a monitoring outage must not also take down ingest.
    """
    global _storage_warn_logged
    if not config.STORAGE_BACKPRESSURE_ENABLED:
        return
    try:
        # Pass this module's own (test-mockable) connection getters through
        # rather than letting storage_metrics open a second, independent
        # connection path — see the module docstring in storage_metrics.py.
        report = get_storage_report(
            get_chroma_fn=get_chroma, get_neo4j_fn=get_neo4j, get_redis_fn=get_redis,
        )
    except Exception as e:  # noqa: BLE001 — fail-open boundary
        log_swallowed_error("app.services.ingestion.storage_backpressure", e)
        return

    status = report.get("status", "healthy")
    if status == "critical":
        raise StorageLimitExceededError(
            f"Corpus storage at {report.get('usage_pct')}% of "
            f"{report.get('limit_mb')}MB (critical threshold "
            f"{report.get('critical_pct')}%) — ingest rejected until usage drops",
            details={
                "usage_pct": report.get("usage_pct"),
                "limit_mb": report.get("limit_mb"),
                "critical_pct": report.get("critical_pct"),
            },
        )
    if status == "warning":
        if not _storage_warn_logged:
            logger.warning(
                "storage_backpressure_warning usage_pct=%s limit_mb=%s warn_pct=%s",
                report.get("usage_pct"), report.get("limit_mb"), report.get("warn_pct"),
            )
            _storage_warn_logged = True
    else:
        _storage_warn_logged = False


def _forget_gate(artifact_id: str, on_forgotten: str) -> dict[str, Any] | None:
    """Decide what an ingest does with content whose artifact was forgotten.

    ``readd`` (explicit ingest): the content comes back and the registry records
    ``readded`` against the forget it cancels, so it imports on every machine.
    ``skip`` (automatic rescans and polls): leave it forgotten, or a forgotten
    file would return at the next poll. Content never forgotten passes untouched.
    """
    if not forget_registry.is_forgotten("artifact", artifact_id):
        return None
    if on_forgotten == "skip":
        return {
            "status": "skipped",
            "reason": "forgotten",
            "artifact_id": artifact_id,
            "chunks": 0,
            "timestamp": utcnow_iso(),
        }
    forget_registry.record_readd("artifact", artifact_id, requested_by="ingest")
    return None


_INGEST_SKIP = frozenset({"skipped", "dropped"})
_INGEST_FAIL = frozenset({"error", "failed"})


def _note_ingest_outcome(run: Any, result: Any) -> None:
    """Map an ingest return status onto the open ``job.finished`` run."""
    if not isinstance(result, dict):
        return
    status = result.get("status")
    if status in _INGEST_SKIP:
        run.skip(str(result.get("reason") or status))
    elif status in _INGEST_FAIL:
        run.fail(str(result.get("error") or result.get("reason") or status))


def _record_ingest(fn):
    """One ``job.finished`` per ingest run. A raise is ``failed`` and propagates."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with background_request_id(), job("ingest") as run:
            result = fn(*args, **kwargs)
            _note_ingest_outcome(run, result)
            return result

    return wrapper


@_record_ingest
def ingest_content(
    content: str,
    domain: str = "general",
    metadata: dict[str, Any] | None = None,
    *,
    skip_quality: bool = False,
    pre_chunked: list[dict[str, Any]] | None = None,
    enrich: bool = True,
    force_reindex: bool = False,
    prior_hashes: Sequence[str] = (),
    on_forgotten: Literal["readd", "skip"] = "readd",
    source_path: str | None = None,
    permanode_id: str | None = None,
    sensitivity: str | None = None,
    decision: str | None = None,
    reason: str | None = None,
    verdict: str | None = None,
) -> dict:
    """Ingest, then record the caller among the artifact's writers.

    Every branch below that names an artifact, a new one or an existing one
    this content landed on, records the writer here, so removal in a
    write-only domain (``app.routers.sdk``) can tell a sole writer from a
    shared node. A failed record raises: an unrecorded writer would let
    another consumer remove this content.

    A node its sole writer has claimed for removal takes no new writer. The
    ingest then runs again from the start, as a new ingest once the purge has
    removed the node; if the node is still being removed, the answer is an
    error to retry, never a success the purge would undo.
    """
    original = content
    masking = _SpanMasking.prepare(content, pre_chunked, metadata)
    content, pre_chunked, metadata = masking.content, masking.pre_chunked, masking.metadata
    if masking.spans:
        # Content already held under its unmasked text is that same document.
        prior_hashes = (*prior_hashes, _content_hash(original))
    # Every identity this text has had, before anything is written: a document
    # forgotten under its unmasked hash stays forgotten once it is masked.
    for held_as in dict.fromkeys((*prior_hashes, _content_hash(content))):
        gated = _forget_gate(held_as, on_forgotten)
        if gated is not None:
            return gated
    masking.keep()

    def _run() -> dict:
        return _ingest_content(
            content,
            domain,
            metadata,
            skip_quality=skip_quality,
            pre_chunked=pre_chunked,
            enrich=enrich,
            force_reindex=force_reindex,
            prior_hashes=prior_hashes,
            on_forgotten=on_forgotten,
            source_path=source_path,
            permanode_id=permanode_id,
            sensitivity=sensitivity,
            decision=decision,
            reason=reason,
            verdict=verdict,
        )

    writer = str((metadata or {}).get("client_source") or "")
    held = _DERIVED_HELD.set(masking.holds_spans)
    try:
        result = masking.finish(_run(), original, domain)
    finally:
        _DERIVED_HELD.reset(held)
    for attempt in range(2):
        artifact_id = result.get("artifact_id") if isinstance(result, dict) else None
        if not artifact_id:
            return result
        # No node matched after a failed graph write is not a race: recovery
        # rebuilds that node with an unknown writer.
        if graph.add_writer(get_neo4j(), artifact_id, writer) or result.get("status") not in _WRITER_STATUSES:
            return result
        if attempt == 0:
            logger.info("artifact %s is being removed; ingesting again", artifact_id)
            held = _DERIVED_HELD.set(masking.holds_spans)
            try:
                result = masking.finish(_run(), original, domain)
            finally:
                _DERIVED_HELD.reset(held)
    return {
        "status": "error",
        "domain": domain,
        "chunks": 0,
        "timestamp": utcnow_iso(),
        "error": "The matching artifact is being removed; retry the ingest",
    }


# Results that name an artifact this ingest landed on.
_WRITER_STATUSES = frozenset({"success", "updated", "duplicate"})
# Results whose text this ingest wrote.
_HELD_STATUSES = frozenset({"success", "updated"})



def _masked_metadata_texts(metadata: Any) -> list[str]:
    if not isinstance(metadata, dict):
        return []
    return [v for k, v in metadata.items() if k in MASKED_METADATA_KEYS and isinstance(v, str)]


def _mask_metadata(metadata: dict[str, Any] | None, spans: list[Any], known: Any = None) -> dict[str, Any] | None:
    """``metadata`` with its text keys masked; the same object when nothing changed."""
    from core.privacy.store import mask_for_store

    if not isinstance(metadata, dict):
        return metadata
    changed: dict[str, Any] = {}
    for key in MASKED_METADATA_KEYS:
        value = metadata.get(key)
        if isinstance(value, str) and value:
            masked, more = mask_for_store(value, known)
            if more:
                spans.extend(more)
                changed[key] = masked
    return {**metadata, **changed} if changed else metadata


class _SpanMasking:
    """Definite key-PII and secret spans masked before anything chunks, embeds,
    enriches or indexes the text (estate-spans contract). Values go to the
    protected span store before the masked text is written; candidates queue
    for review once the artifact id is known."""

    def __init__(self, content: str, pre_chunked: list[dict[str, Any]] | None,
                 spans: list[Any], ready: bool, holds_spans: bool = False,
                 metadata: dict[str, Any] | None = None) -> None:
        self.content = content
        self.pre_chunked = pre_chunked
        self.metadata = metadata
        self.spans = spans
        self.ready = ready
        # Unmasked definite spans stored because the store could not keep them.
        self.holds_spans = holds_spans

    @classmethod
    def prepare(
        cls, content: str, pre_chunked: list[dict[str, Any]] | None, metadata: dict[str, Any] | None = None,
    ) -> _SpanMasking:
        from core.privacy.registry import known_values
        from core.privacy.store import mask_for_store, store_ready

        # One registry snapshot for the whole ingest. An unusable registry is a
        # system fault: derived passes wait for the sweep, whatever the text holds.
        known = known_values()
        if not store_ready():
            # Masking a value the store cannot keep would lose it. The text is
            # stored as is and every derived pass waits for the sweep to mask it.
            from core.privacy.spans import find_spans

            texts = [content, *(str(c.get("text") or "") for c in pre_chunked or []),
                     *_masked_metadata_texts(metadata), *(t for c in pre_chunked or []
                                                         for t in _masked_metadata_texts(c.get("metadata")))]
            holds = not known.ready or any(s.certainty == "definite" for t in texts for s in find_spans(t, known))
            return cls(content, pre_chunked, [], False, holds, metadata)
        masked, spans = mask_for_store(content, known)
        masked_meta = _mask_metadata(metadata, spans, known)
        chunks = pre_chunked
        if pre_chunked:
            chunks = []
            for chunk in pre_chunked:
                text, more = mask_for_store(str(chunk.get("text") or ""), known)
                spans.extend(more)
                chunk_meta = chunk.get("metadata")
                masked_chunk_meta = (_mask_metadata(chunk_meta, spans, known)
                                     if isinstance(chunk_meta, dict) else chunk_meta)
                if more or masked_chunk_meta is not chunk_meta:
                    chunk = {**chunk, "text": text, "metadata": masked_chunk_meta}
                chunks.append(chunk)
        return cls(masked, chunks, spans, True, holds_spans=not known.ready, metadata=masked_meta)

    def keep(self) -> None:
        """Store the values before the masked text exists anywhere: a crash after this loses nothing."""
        if self.spans:
            from core.privacy.store import get_span_store

            get_span_store().record_spans(self.spans, "")

    def finish(self, result: Any, original: str, domain: str) -> Any:
        if not isinstance(result, dict):
            return result
        if not self.ready:
            result["spans"] = {"masked": 0, "candidates": 0, "store": "unavailable"}
            if self.holds_spans and result.get("artifact_id") and result.get("status") in _HELD_STATUSES:
                result["spans"]["enrichment"] = "held"
            return result
        artifact_id = result.get("artifact_id")
        if artifact_id and result.get("status") in _WRITER_STATUSES and self.spans:
            from core.privacy.store import get_span_store, owner_key

            get_span_store().record_spans(self.spans, owner_key("artifact", str(artifact_id)), domain)
        # The detector proposes no candidates (known values only); the key stays for callers.
        result["spans"] = {"masked": len({s.span_id for s in self.spans}), "candidates": 0}
        if self.holds_spans and artifact_id and result.get("status") in _HELD_STATUSES:
            result["spans"]["enrichment"] = "held"
        return result


def _ingest_content(
    content: str,
    domain: str = "general",
    metadata: dict[str, Any] | None = None,
    *,
    skip_quality: bool = False,
    pre_chunked: list[dict[str, Any]] | None = None,
    enrich: bool = True,
    force_reindex: bool = False,
    prior_hashes: Sequence[str] = (),
    on_forgotten: Literal["readd", "skip"] = "readd",
    source_path: str | None = None,
    permanode_id: str | None = None,
    sensitivity: str | None = None,
    decision: str | None = None,
    reason: str | None = None,
    verdict: str | None = None,
) -> dict:
    """Core ingest path. Called by REST endpoints, agents, and MCP tool dispatcher.

    ``source_path`` is the file's full path, which identifies a document across
    versions (spec §7). Only :func:`ingest_file`, which read the file, passes
    it; a ``source_path`` in caller metadata is dropped, so no caller can name
    another document's path and replace its text.

    ``permanode_id`` is the Steward 32-hex id and has the same privilege:
    caller metadata that contains it is dropped. A second offer of an id
    already stored returns that artifact, including one whose reference is
    gone, and does not embed or write a path. The content hash stays the
    hash of the extracted text.

    An id that is not already stored is chunked only when ``decision`` is
    ``admit``, ``reason`` is a non-empty string, the body is present, and
    ``sensitivity`` may use the posted domain: ordinary only general,
    personal only personal, calendar, or inbox, and key_pii only key_pii.
    Anything else writes no chunk and stores no id. The domain is not
    rewritten and the reason is not parsed.

    ``prior_hashes`` are the content hashes earlier releases computed for this
    same input (``ingest_file`` passes the decoded-bytes hash for a PDF, DOCX,
    XLSX or ``.eml``, whose canonical text is now the parser's). The dedup
    check matches on any of them, so re-ingesting a file already held under
    the old hash is a duplicate, not a second artifact.

    ``force_reindex`` (Phase 2.6): re-embed + re-index an artifact whose content
    is UNCHANGED so newly-enabled retrieval features (contextual chunking,
    sentence-window) apply retroactively. It bypasses the content-hash dedup
    short-circuit and routes to ``_reingest_artifact`` (which deletes the old
    Chroma/BM25/sparse rows, rewrites all three from the same content-addressed
    chunk ids, and invalidates the semantic cache) — so it is idempotent:
    re-running is safe. Relationships/entities are preserved (not re-extracted).

    When ``skip_quality`` is True the weighted 4-dimension quality score is
    skipped (neutral 0.5 stored) — used by wizard / bulk paths that don't
    have the summary/keywords the quality function expects. The curator
    agent can re-score later when artifact metadata is enriched.

    ``pre_chunked`` (Workstream E Phase 2b wire-in) accepts an already-
    dispatched chunk list of ``[{"text": str, "metadata": dict}, ...]``
    from :func:`core.ingest.dispatch.layout_aware_parse`. When supplied,
    the inline ``chunk_text`` + ``contextualize_chunks`` step is skipped
    and the per-chunk metadata (column_headers, heading_path,
    file:start_line:end_line, etc.) is merged into ChromaDB metadata so
    retrieval can filter by structural shape. ``content`` is still the
    canonical artifact text used for content_hash / AI categorization /
    Neo4j summary — ``pre_chunked`` only overrides the chunk-write step.

    ``enrich`` (Phase 5.1 — the enrichment seam) auto-classifies
    ``sub_category`` + ``tags`` via ``ai_categorize`` when the caller
    supplied neither. This makes enrichment opt-OUT at the single ingest
    chokepoint: the memory / connector / digest / text_input paths that
    historically passed a hardcoded domain and never tagged now get the
    same wiki-granularity + tag-sorting metadata as file uploads. Triage
    passes ``enrich=False`` because it already classified before calling.
    Enrichment NEVER changes ``domain`` — the Chroma collection was chosen
    from ``domain`` above, so domain corrections go through ``recategorize()``
    (Track B), never here. Classifier failure logs + proceeds untagged;
    ingest never blocks on it.

    Enrichment, contextual chunks, HyPE and entity extraction run for every
    class: the text reaching them has its key-PII and secret spans masked
    (``ingest_content``), and a cloud call masks again on egress.
    """
    if not config.corpus_domain(domain):
        raise OntologyError(f"{domain} is not a corpus domain and cannot be ingested", allowed=[])
    metadata = {k: v for k, v in (metadata or {}).items() if k not in _DROPPED_CALLER_METADATA}
    if source_path:
        metadata["source_path"] = source_path
    if permanode_id:
        permanode_id = require_permanode_id(permanode_id)
        held = _held_permanode(permanode_id, domain)
        if held:
            return held
        refusal = _permanode_refusal(content, domain, sensitivity, decision, reason, verdict)
        if refusal is not None:
            logger.info("permanode %s not admitted (%s)", permanode_id, refusal)
            from app.observability.permanode_gate import record_skip

            record_skip(get_redis, refusal, sensitivity)
            return {
                "status": "skipped",
                "reason": refusal,
                "domain": domain,
                "chunks": 0,
                "timestamp": utcnow_iso(),
            }
        metadata.pop("decision", None)
        metadata.pop("reason", None)
    _check_storage_backpressure()

    chroma = get_chroma()
    coll_name = config.collection_name(domain)
    collection = chroma.get_or_create_collection(name=coll_name)

    content_hash = _content_hash(content)
    # Content-addressed artifact_id → chunk ids hash it with each chunk's text
    # (core/retrieval/chunk_ids.py), so identical content re-delivered (e.g. a
    # connector replays within the pending window before the Neo4j node commits)
    # upserts the SAME rows instead of creating duplicates — idempotent ingest.
    # content_hash is globally UNIQUE, so a content-addressed id is consistent
    # with the one-artifact-per-content model the DB already enforces.
    artifact_id = content_hash

    gated = _forget_gate(artifact_id, on_forgotten)
    if gated is not None:
        return gated

    # force_reindex deliberately re-embeds unchanged content, so the exact-hash
    # dedup short-circuit is skipped; the filename re-ingest branch below routes
    # to _reingest_artifact (which owns idempotent old-chunk cleanup).
    existing = None if force_reindex else _check_duplicate((content_hash, *prior_hashes), domain)
    if existing:
        if permanode_id and existing.get("domain") != domain:
            # The same text already lives in another domain. Binding the id
            # there would file a permanode the gate admitted for ``domain``
            # under a domain it never judged, and name that domain back.
            logger.info("permanode %s not bound: identical text is held in another domain", permanode_id)
            return {
                "status": "skipped",
                "reason": "domain",
                "domain": domain,
                "chunks": 0,
                "timestamp": utcnow_iso(),
            }
        if permanode_id:
            try:
                kept = _bind_new_permanode(
                    existing["id"], existing.get("domain") or domain, permanode_id, sensitivity,
                )
            except Exception as e:
                if not _is_permanode_conflict(e):
                    raise
                log_swallowed_error("app.services.ingestion.permanode_bind_conflict", e)
                held = _held_permanode(permanode_id, domain)
                if held is None:
                    raise
                return held
            return {
                "status": "duplicate",
                "artifact_id": existing["id"],
                "domain": existing["domain"],
                "chunks": 0,
                "timestamp": utcnow_iso(),
                "duplicate_of": existing["filename"],
                "permanode_id": kept,
            }
        note_source_path(existing["id"], (metadata or {}).get("source_path"), (metadata or {}).get("filename"))
        fname = (metadata or {}).get("filename", "?")
        logger.info(
            f"Duplicate detected: '{fname}' matches "
            f"existing artifact {existing['id']} ('{existing['filename']}' in {existing['domain']})"
        )
        return {
            "status": "duplicate",
            "artifact_id": existing["id"],
            "domain": existing["domain"],
            "chunks": 0,
            "timestamp": utcnow_iso(),
            "duplicate_of": existing["filename"],
        }

    # Semantic deduplication (Pro feature)
    near_dup = None
    try:
        from utils.features import is_feature_enabled

        if is_feature_enabled("semantic_dedup"):
            from utils.dedup import check_semantic_duplicate

            near_dup = check_semantic_duplicate(
                text=content,
                domain=domain,
                chroma_client=get_chroma(),
            )
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.semantic_dedup", e,
        )

    # AF-052 — re-ingestion check by external identifier. Connectors
    # (Apple Notes/Mail/…) assign a stable external_id that is NOT a :Source
    # UUID (the /ingest/structured handler routes it here). A re-ingest of the
    # same (source_kind, external_id) with edited content is an EDIT of the
    # existing artifact, not a second one. This runs BEFORE the filename check
    # because those connectors carry no stable `filename` (apple_notes posts a
    # title, not a filename) — the filename branch below can never fire for
    # them, so without this an edited note always produced a duplicate.
    # Migration-safe: find_artifact_by_external_id never matches artifacts that
    # predate the external_id property.
    # A permanode id that is not already held is a new artifact. Matching
    # external_id, source_path, or filename must not rewrite the old one.
    _external_id = (metadata or {}).get("external_id")
    if _external_id and not permanode_id:
        try:
            _source_kind = (metadata or {}).get("source_kind", "")
            prev = graph.find_artifact_by_external_id(
                get_neo4j(), _source_kind, _external_id,
            )
            if prev and (force_reindex or prev["content_hash"] != content_hash):
                return _reingest_artifact(
                    prev, content, domain, metadata, content_hash,
                    pre_chunked=pre_chunked,
                )
        except Exception as e:
            log_swallowed_error("app.services.ingestion.external_id_reingest", e)
            logger.warning(f"external_id re-ingest check failed (proceeding): {e}")

    # Re-ingestion check by full source path (spec §7): a document's identity
    # is where it lives, so two files sharing a name in different folders stay
    # two documents. The basename check below covers only artifacts with no
    # path (uploads, and files ingested before paths were kept).
    _source_path = (metadata or {}).get("source_path")
    if _source_path and not permanode_id:
        try:
            prev = graph.find_artifact_by_source_path(get_neo4j(), _source_path, domain)
            if prev and (force_reindex or prev["content_hash"] != content_hash):
                return _reingest_artifact(
                    prev, content, domain, metadata, content_hash,
                    pre_chunked=pre_chunked,
                )
        except Exception as e:
            log_swallowed_error("app.services.ingestion.source_path_reingest", e)
            logger.warning(f"source_path re-ingest check failed (proceeding): {e}")

    # Re-ingestion check: same filename, different content
    fname = (metadata or {}).get("filename", "text_input")
    if fname != "text_input" and not permanode_id:
        try:
            prev = graph.find_artifact_by_filename(get_neo4j(), fname, domain)
            # A caller that knows no path (an upload, an archive reindex, text
            # from the SDK) still means the document of that name.
            if prev is None and (not _source_path or force_reindex):
                prev = graph.find_artifact_by_filename(get_neo4j(), fname, domain, any_path=True)
            if prev and (force_reindex or prev["content_hash"] != content_hash):
                return _reingest_artifact(
                    prev, content, domain, metadata, content_hash,
                    pre_chunked=pre_chunked,
                )
        except Exception as e:
            log_swallowed_error('app.services.ingestion', e)
            logger.warning(f"Re-ingest check failed (proceeding as new): {e}")

    # Workstream E Phase 2b wire-in: when caller supplies layout-aware
    # pre-chunked text + per-chunk metadata, skip the token-chunker and
    # contextual-enrichment passes. The pre-chunked path already shaped
    # each row / section / function as its own chunk with structural
    # metadata that downstream retrieval depends on.
    pre_chunk_metadatas: list[dict[str, Any]] = []
    embed_bodies: list[str] | None = None
    # RAG Cycle C2.1 — pre-chunked input may contain zero-text
    # ``WikilinkEdge`` chunks alongside the real text chunks. Those are
    # metadata-only edge markers consumed by the post-create graph commit
    # below; they must NOT be sent to ChromaDB (would pollute retrieval
    # with empty-document rows) and must NOT participate in chunk-id
    # assignment (the chunk_id we hand the graph layer points at the
    # text chunk that produced the wikilink).
    wikilink_edge_chunks: list[dict[str, Any]] = []
    # RAG Cycle C2.2 — YAML frontmatter dict extracted from the first
    # text chunk (markdown parser stamps it on the first MarkdownSection
    # element).  ``aliases`` flows into resolve_pending_artifacts;
    # ``tags`` merges into the Neo4j Tag taxonomy; reserved scalars +
    # ``cerid:*`` custom keys land as Artifact node properties.
    frontmatter: dict[str, Any] = {}
    doc_title = ""
    # Zero-text, metadata-only edge markers. WikilinkEdge is consumed by the
    # graph-commit below; EmailThreadEdge is the email_strategy's analogue.
    # Neither must reach ChromaDB — an empty document pollutes retrieval
    # (empty/garbage zero-vector row) or errors the embedder.
    _edge_marker_types = {"WikilinkEdge", "EmailThreadEdge"}
    if pre_chunked:
        text_pre_chunked = [
            c for c in pre_chunked
            if c.get("metadata", {}).get("element_type") not in _edge_marker_types
        ]
        wikilink_edge_chunks = [
            c for c in pre_chunked
            if c.get("metadata", {}).get("element_type") == "WikilinkEdge"
        ]
        # Layout chunks store the same source header as token chunks: an element
        # chunk never names its document, so a question naming it ("the KJ
        # method") missed kj-method.md entirely (audit F125). They embed their
        # document's title and body (see _record_embeddings).
        ctx_header = make_context_header(
            filename=(metadata or {}).get("filename", ""), domain=domain,
            sub_category=(metadata or {}).get("sub_category", ""),
        )
        chunks = [_with_header(ctx_header, c["text"]) for c in text_pre_chunked]
        pre_chunk_metadatas = [
            dict(c.get("metadata", {})) for c in text_pre_chunked
        ]
        # Lift frontmatter off the first text chunk so it doesn't get
        # written into every chunk's ChromaDB metadata (the dict lives on
        # the Artifact node, not on each chunk). AF-058: the JSON is parsed
        # here purely to populate the Artifact's frontmatter — it is NOT
        # re-stored on the chunk. The prior code re-attached it to chunk 0
        # "for downstream consumers (search filters etc.)", but no store-side
        # consumer ever read it back, so that copy was dead storage.
        if pre_chunk_metadatas:
            frontmatter = _parse_frontmatter_json(pre_chunk_metadatas[0].pop("frontmatter_json", None))
        doc_title = _document_title(frontmatter, pre_chunk_metadatas)
        embed_bodies = [_with_header(doc_title, c["text"]) for c in text_pre_chunked]
    else:
        fname_for_header = (metadata or {}).get("filename", "")
        sub_cat_for_header = (metadata or {}).get("sub_category", "")
        ctx_header = make_context_header(
            filename=fname_for_header, domain=domain, sub_category=sub_cat_for_header,
        )
        chunks = chunk_text(
            content, max_tokens=config.CHUNK_MAX_TOKENS, overlap=config.CHUNK_OVERLAP,
            context_header=ctx_header,
        )

        # Contextual enrichment — LLM-generated situational summaries per chunk.
        if config.ENABLE_CONTEXTUAL_CHUNKS and not _DERIVED_HELD.get():
            try:
                from core.utils.contextual import contextualize_chunks
                chunks = contextualize_chunks(chunks, content, metadata)
            except Exception as e:
                log_swallowed_error('app.services.ingestion', e)
                logger.warning("Contextual enrichment skipped: %s", e)

    # ── RAG C2.6 — parent-child chunk dispatch ────────────────────────────
    # When ``ENABLE_PARENT_CHILD_RETRIEVAL`` is on AND the caller didn't
    # supply pre-chunked layout-aware input, split each parent chunk into
    # smaller children. Both classes are written to Chroma; retrieval ranks
    # against children and substitutes parent text at read time. When the
    # flag is off, every chunk is labelled ``chunk_level="child"`` with an
    # empty ``parent_chunk_id`` so the metadata shape is uniform and the
    # query-side filter doesn't need a runtime branch.
    pc_active = parent_child_enabled() and not pre_chunked
    # ``chunk_records`` is the canonical structure for the rest of this
    # function: a list of (id, text, level, parent_id, retrieve_eligible).
    # retrieve_eligible flags rows that participate in BM25 + HyPE indexing
    # and that count toward the artifact's chunk_count (children-only when
    # parent-child is active; every row otherwise).
    chunk_records: list[dict[str, Any]] = []
    if pc_active:
        try:
            pc_chunks = chunk_with_parents(
                content,
                artifact_id=artifact_id,
                max_tokens=config.CHUNK_MAX_TOKENS,
                overlap=config.CHUNK_OVERLAP,
                context_header=ctx_header,
            )
        except Exception as e:  # noqa: BLE001 — observability boundary
            log_swallowed_error(
                "app.services.ingestion.chunk_with_parents", e,
            )
            pc_chunks = []
        if pc_chunks:
            for rec in pc_chunks:
                level = rec.get("chunk_level", "child")
                chunk_records.append({
                    "id": rec["chunk_id"],
                    "text": rec["text"],
                    "level": level,
                    "parent_id": (
                        rec.get("parent_chunk_id", "")
                        if level == "child"
                        else ""
                    ),
                    "retrieve_eligible": level == "child",
                })
        else:
            # Fall through to flat if the helper returned nothing.
            pc_active = False
    if not chunk_records:
        chunk_id_for = ChunkIdAssigner(artifact_id)
        for i, c in enumerate(chunks):
            chunk_records.append({
                "id": chunk_id_for.assign("child", c),
                "text": c,
                "level": "child",
                "parent_id": "",
                "retrieve_eligible": True,
                **({"embed_text": embed_bodies[i]} if embed_bodies else {}),
            })

    ingested_at = utcnow_iso()
    base_meta = {
        "domain": domain,
        "artifact_id": artifact_id,
        "ingested_at": ingested_at,
        "tenant_id": get_tenant_id(),
    }
    if metadata:
        base_meta.update(metadata)
        # AF-088: coerce list/dict/set/tuple caller-metadata values into
        # ChromaDB-compatible primitives right away. Previously this only
        # happened in the pre_chunked extras-merge loop (:1148 below) and
        # the reingest path's equivalent — a caller passing e.g. a raw list
        # in `metadata` on this (non-pre_chunked) main path spread an
        # unsupported type straight into every chunk's Chroma metadata.
        base_meta = {k: _coerce_chroma_meta(v) for k, v in base_meta.items()}
    # Caller-supplied metadata cannot override tenant_id — that would let
    # an upload escape its own tenant scope at retrieval time.
    base_meta["tenant_id"] = get_tenant_id()
    _hold_before_write(artifact_id, domain, base_meta)
    if permanode_id:
        base_meta["permanode_id"] = permanode_id
        base_meta["reference_state"] = REFERENCE_CURRENT
        if isinstance(sensitivity, str):
            base_meta["sensitivity"] = sensitivity

    # Todo item 6 — artifacts ingested without a filename were all stored as
    # the literal name "text_input" (provenance unrecoverable, citations
    # useless). Derive a display title instead: caller-supplied title first
    # (connectors pass e.g. the mail subject), then the content's own heading
    # or opening line. Runs AFTER the filename-keyed re-ingest check above,
    # which reads the raw caller metadata — a derived title never becomes a
    # re-ingest key for this call, so two inputs opening with the same line
    # cannot clobber each other.
    _raw_fname = str(base_meta.get("filename") or "").strip()
    if _raw_fname in ("", "text_input"):
        from core.utils.title_derivation import derive_title

        _derived = str(base_meta.get("title") or "").strip() or derive_title(content)
        if _derived:
            base_meta["filename"] = _derived
            # The derived title is the filename above. A title_derived flag
            # used to be stamped here and nothing read it. Values already
            # stored in Chroma are left alone (no migration).

    # Phase 4.4 — stamp every chunk with the embedding model that will
    # actually compute its vector. Caller-supplied metadata cannot
    # override this either, for the same reason as tenant_id: it
    # describes what happened, not what a caller believes happened.
    base_meta.update(embedding_stamp(domain))

    # Propagate client_source for provenance tracking
    if metadata and metadata.get("client_source"):
        base_meta["client_source"] = metadata["client_source"]

    # RAG Cycle C2.2 — fold frontmatter ``tags`` into ``tags_json`` so
    # the Neo4j Tag taxonomy wiring inside ``create_artifact`` sees the
    # union of caller-supplied tags + frontmatter tags.  Existing tags
    # win on duplicates (case-insensitive) — frontmatter only adds.
    fm_tags_raw = frontmatter.get("tags")
    if isinstance(fm_tags_raw, list) and fm_tags_raw:
        existing_tags_json = base_meta.get("tags_json", "[]") or "[]"
        existing_tags: list[Any]
        try:
            decoded = json.loads(existing_tags_json) if existing_tags_json else []
            existing_tags = decoded if isinstance(decoded, list) else []
        except (json.JSONDecodeError, TypeError):
            existing_tags = []
        existing_lower = {
            t.strip().lower() for t in existing_tags if isinstance(t, str) and t.strip()
        }
        merged_tags: list[str] = [
            t for t in existing_tags if isinstance(t, str)
        ]
        for tag in fm_tags_raw:
            if not isinstance(tag, str):
                continue
            clean = tag.strip().lower()
            if not clean or clean in existing_lower:
                continue
            merged_tags.append(clean)
            existing_lower.add(clean)
        base_meta["tags_json"] = json.dumps(merged_tags)

    # ``created`` / ``updated`` from frontmatter override the
    # system-set ingest timestamp so an Obsidian note that was created
    # in 2023 doesn't claim 2026 in the Artifact node.  YAML may emit
    # datetime objects — coerce to ISO string so Neo4j's property type
    # stays consistent across all artifacts.
    if frontmatter.get("created"):
        base_meta["created_at"] = _coerce_frontmatter_timestamp(
            frontmatter["created"],
        )
    if frontmatter.get("updated"):
        base_meta["updated_at"] = _coerce_frontmatter_timestamp(
            frontmatter["updated"],
        )

    # AF-056: near_dup is already surfaced to the caller via the ingest
    # response's near_duplicate_of (below) — no reader consumes a
    # near_duplicate_of/near_duplicate_similarity stamp on the Chroma chunk
    # metadata itself, so it is not written here.

    # A caller that already named a shelf via metadata.kind (Anneal) keeps
    # it. Set the sub-category before enrichment so the classifier, which
    # only knows TAXONOMY, cannot replace lesson/decision/run/conversation
    # with a guess from another domain.
    _kind = str(base_meta.get("kind") or "").strip().lower()
    if _kind and not base_meta.get("sub_category") and _kind in config.sub_categories_for(domain):
        base_meta["sub_category"] = _kind

    # Phase 5.1 — enrichment seam. Fill sub_category + tags via the classifier
    # when the caller supplied neither (memory / connector / digest /
    # text_input paths). Opt-out via enrich=False (triage already classified).
    # Runs AFTER caller + frontmatter tags are merged so those win. NEVER
    # touches domain — the collection was chosen from `domain` above; domain
    # corrections are Track B (recategorize). For domain=="conversations" this
    # naturally yields sub_category + tags only, satisfying the isolation
    # constraint without a special case.
    if enrich and not _DERIVED_HELD.get():
        _existing_tags_json = base_meta.get("tags_json", "[]") or "[]"
        try:
            _has_tags = bool(json.loads(_existing_tags_json))
        except (json.JSONDecodeError, TypeError):
            _has_tags = False
        _has_subcat = bool(base_meta.get("sub_category"))
        if not _has_tags or not _has_subcat:
            try:
                from core.utils.contextual import _run_coro_isolated

                # Module-level ai_categorize (imported above) so tests can
                # patch app.services.ingestion.ai_categorize.
                _enr = _run_coro_isolated(ai_categorize(content, fname)) or {}
                if not _has_subcat and _enr.get("sub_category"):
                    base_meta["sub_category"] = _enr["sub_category"]
                if not _has_tags and isinstance(_enr.get("tags"), list) and _enr["tags"]:
                    base_meta["tags_json"] = json.dumps([
                        t.strip().lower()
                        for t in _enr["tags"]
                        if isinstance(t, str) and t.strip()
                    ])
                # domain intentionally NOT adopted (see docstring + note above).
            except Exception as exc:  # noqa: BLE001 — enrichment is best-effort; ingest never blocks on it
                log_swallowed_error("app.services.ingestion.enrich", exc)

    # The collection was already chosen from ``domain``. A caller metadata
    # key of the same name cannot relabel the chunk. Sub-category and tags
    # are then pulled onto the ontology that already exists (TAXONOMY,
    # TAG_VOCABULARY, OPERATIONAL_ONTOLOGY). Strict rejection of a bad
    # sub-category happens at the SDK, before this call; a best-effort
    # classifier here is coerced, not failed. An existing ``content_hash``
    # (Gmail and Outlook stamp their own message id) is left alone.
    base_meta["domain"] = domain
    apply_ontology(domain, base_meta, strict=False)

    # Phase O.1 — recovery correlation key: SHA-256(content + source_uri + tenant).
    # source_uri comes from metadata["filename"] if available.
    _source_uri = base_meta.get("filename", base_meta.get("source_uri", ""))
    _tenant = base_meta["tenant_id"]
    recovery_correlation_key = _recovery_correlation_key(content, _source_uri, _tenant)

    # Wikilink edges name their source chunk by position in this sequence.
    pre_drop_retrieval_ids = [r["id"] for r in chunk_records if r["retrieve_eligible"]]
    chunk_records, pre_chunk_metadatas = _drop_purged_chunks(chunk_records, pre_chunk_metadatas)
    if not chunk_records:
        return {
            "status": "skipped",
            "reason": "forgotten",
            "artifact_id": artifact_id,
            "chunks": 0,
            "timestamp": utcnow_iso(),
        }
    chunk_ids = [r["id"] for r in chunk_records]
    chunk_documents = [r["text"] for r in chunk_records]
    if pre_chunk_metadatas:
        # Per-chunk structural metadata (column_headers, heading_path,
        # file:start_line:end_line) merges over base_meta. tenant_id is
        # re-asserted last so a malformed parser metadata entry can't
        # escape its own tenant scope. Values are JSON-coerced because
        # ChromaDB rejects list/dict metadata.
        chunk_metadatas = []
        for i, extras in enumerate(pre_chunk_metadatas):
            merged: dict[str, Any] = {**base_meta}
            for k, v in extras.items():
                merged[k] = _coerce_chroma_meta(v)
            merged["chunk_index"] = i
            merged["tenant_id"] = base_meta["tenant_id"]
            # RAG C2.6 — pre-chunked rows are all leaf chunks. Stamp the
            # uniform parent-child fields so query-side filters apply
            # consistently regardless of how the chunks were produced.
            merged["chunk_level"] = "child"
            merged["parent_chunk_id"] = ""
            _stamp_layout_embed(merged, doc_title)
            chunk_metadatas.append(merged)
    else:
        chunk_metadatas = []
        for i, rec in enumerate(chunk_records):
            md = {
                **base_meta,
                "chunk_index": i,
                "chunk_level": rec["level"],
                "parent_chunk_id": rec["parent_id"],
            }
            chunk_metadatas.append(md)

    # Compute quality_score using the weighted 6-dimension formula (skip in fast
    # paths where summary/keywords haven't been populated — curator re-scores
    # later; neutral 0.5 lets retrieval work in the meantime).
    if skip_quality:
        quality_score = 0.5
    else:
        from core.utils.quality import compute_quality_score as _compute_quality

        quality_score = _compute_quality(
            summary=base_meta.get("summary", ""),
            keywords=base_meta.get("keywords_json", "[]"),
            tags=base_meta.get("tags_json", "[]"),
            sub_category=base_meta.get("sub_category", ""),
            default_sub_category=config.DEFAULT_SUB_CATEGORY,
            ingested_at=base_meta.get("ingested_at"),
            # Thread the in-scope signals the scorer weights but previously
            # received as defaults: content drives the richness dimension (25%
            # weight — collapsed to 0 without it), domain enables domain-adaptive
            # scoring, source_type carries authority. retrieval_count stays 0
            # (nothing has been retrieved at ingest time — correct).
            content=content,
            domain=domain,
            source_type=base_meta.get("source_type", "upload"),
        )
        # Phase 0.5 #10 — per-source quality floor. Apply the drop gate BEFORE
        # any chunk is staged so a drop is fully atomic (no Chroma/Neo4j write
        # to roll back, no embedding cost incurred). No-op unless an operator
        # set this source's quality_floor > 0 (scores clamp at QUALITY_MIN_FLOOR).
        from app.services.quality_floors import should_drop

        if should_drop(base_meta.get("source_id"), quality_score):
            logger.info(
                "Dropped below source quality floor: source=%s score=%.3f",
                base_meta.get("source_id"), quality_score,
            )
            return {
                "status": "dropped",
                "artifact_id": artifact_id,
                "reason": "below_source_quality_floor",
                "quality_score": quality_score,
                "domain": domain,
                "chunks": 0,
                "timestamp": utcnow_iso(),
            }

    # Encrypt the Chroma-bound metadata copy (currently just "summary") —
    # base_meta below stays plaintext for the Neo4j create_artifact call.
    chunk_metadatas = [_encrypt_chroma_metadata(m) for m in chunk_metadatas]

    # upsert (not add): content-addressed chunk IDs make re-delivery of identical
    # content overwrite the same rows instead of duplicating them (idempotent).
    record_embeddings = _record_embeddings(chunk_records)
    assert_chunk_write_allowed(record_embeddings.get("embeddings"))
    collection.upsert(
        ids=chunk_ids,
        documents=chunk_documents,
        metadatas=chunk_metadatas,
        **record_embeddings,
    )

    # Phase O.1 — stage: mark all chunks as pending so the retrieval gate
    # excludes them until the Neo4j commit confirms the write.
    _stage_chunks_pending(collection, chunk_ids, recovery_correlation_key)

    # RAG C2.6 — BM25 indexes only retrieve-eligible chunks (children in
    # parent-child mode, every chunk otherwise). Parents are read-time
    # context substitutions, not retrieval targets.
    bm25_ids = [r["id"] for r in chunk_records if r["retrieve_eligible"]]
    bm25_texts = [r["text"] for r in chunk_records if r["retrieve_eligible"]]
    # The artifact's stored chunk_count and chunk_ids_json reflect the
    # retrieve-eligible set so graph_expand_results and curator paths
    # continue to drive against retrievable rows.
    child_chunk_ids = bm25_ids
    child_chunk_texts = bm25_texts
    # ``chunks`` is the legacy list used downstream for quality scoring
    # and the response payload. Keep it pointing at the retrieve-eligible
    # set so quality scoring and per-artifact stats don't double-count
    # parents.
    chunks = child_chunk_texts

    # Index for BM25 hybrid search
    try:
        from core.retrieval.bm25 import index_chunks
        index_chunks(domain, bm25_ids, bm25_texts)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error("app.services.ingestion.bm25_index", e)

    # SPLADE-v3 sparse index (C3.2) — same children-only granularity.
    # No-op when RETRIEVAL_SPARSE_ENABLED is off; the encoder is
    # never instantiated in that case so cold-start cost is zero.
    try:
        from core.retrieval.sparse_index import index_chunks as sparse_index_chunks
        sparse_index_chunks(domain, bm25_ids, bm25_texts)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error("app.services.ingestion.sparse_index", e)

    # quality_score was computed + the per-source floor gate applied above,
    # before chunk staging (Phase 0.5 #10), so the drop stays atomic.

    artifact_created = False
    try:
        driver = get_neo4j()
        graph.create_artifact(
            driver,
            artifact_id=artifact_id,
            filename=base_meta.get("filename", "text_input"),
            domain=domain,
            keywords_json=base_meta.get("keywords_json", "[]"),
            summary=base_meta.get("summary", content[:200]),
            chunk_count=len(child_chunk_ids),
            chunk_ids_json=json.dumps(child_chunk_ids),
            content_hash=content_hash,
            sub_category=base_meta.get("sub_category", config.DEFAULT_SUB_CATEGORY),
            tags_json=base_meta.get("tags_json", "[]"),
            quality_score=quality_score,
            client_source=base_meta.get("client_source", ""),
            external_id=base_meta.get("external_id", ""),
            source_kind=base_meta.get("source_kind", ""),
            # Set in the create transaction, under the uniqueness constraint.
            permanode_id=permanode_id,
            reference_state=REFERENCE_CURRENT if permanode_id else None,
            sensitivity=base_meta.get("sensitivity") if permanode_id else None,
        )
        artifact_created = True
        node_props: dict[str, Any] = {}
        if base_meta.get("source_path"):
            node_props["source_path"] = base_meta["source_path"]
        if node_props:
            graph.set_artifact_properties(driver, artifact_id, node_props)
        # Phase O.1 — commit: flip Chroma chunks from pending → committed.
        # Non-fatal if this flip fails; IngestRecoveryJob will forward-commit.
        _flip_chunks_committed(collection, chunk_ids)

        # CL-1 — fund the :Source economy. When this artifact came from a
        # registered :Source (metadata carries its UUID and the node exists),
        # create the FROM_SOURCE edge — the write path that the per-source
        # quality floor, retention, counters, and cascade-delete readers were
        # all built against but nothing ever called. Existence-checked via
        # get_source so an external-capture id (which now belongs in
        # external_id, not source_id) can never create a dangling edge or
        # spurious counter. The counter bump itself is deferred until after
        # relationship discovery runs below (AF-023), so total_edges reflects
        # what discover_relationships actually found instead of always
        # advancing by zero. Non-fatal to the ingest.
        _source_id = base_meta.get("source_id")
        _source_linked = False
        if _source_id:
            try:
                from app.db.neo4j.sources import get_source, link_artifact
                if get_source(driver, _source_id) is not None:
                    link_artifact(driver, artifact_id, _source_id)
                    _source_linked = True
            except Exception as e:  # noqa: BLE001 — source linkage is non-fatal
                log_swallowed_error("app.services.ingestion.source_link", e)

        # RAG Cycle C2.2 — frontmatter → Artifact properties.
        # Reserved scalars (status, cssclass, source) + ``cerid:*`` custom
        # keys (rewritten as ``cerid_*`` because Neo4j property names
        # can't contain colons) + the overridden created/updated
        # timestamps go on the Artifact node so downstream querying can
        # filter by them.  ``tags`` was already merged into ``tags_json``
        # before create_artifact, so it doesn't need a second pass.
        # ``aliases`` is consumed by resolve_pending_artifacts below; we
        # also stamp it on the Artifact for traceability. ``title`` is the
        # cleaned document title the layout chunks embed, not the raw value.
        extra_props = _frontmatter_to_artifact_props(
            frontmatter,
            created_override=base_meta.get("created_at"),
            updated_override=base_meta.get("updated_at"),
        ) if frontmatter else {}
        if doc_title:
            extra_props["title"] = doc_title
        if extra_props:
            try:
                graph.set_artifact_properties(
                    driver=driver,
                    artifact_id=artifact_id,
                    properties=extra_props,
                )
            except Exception as e:  # noqa: BLE001 — observability boundary
                log_swallowed_error(
                    "app.services.ingestion.frontmatter_props", e,
                )

        # Tephra Cycle-2 — authored_at coalesce writer.
        # Persist the best available authored timestamp so the Timeline axis
        # toggle can surface content-time vs ingest-time once coverage
        # exceeds the deferred toggle threshold (>15% of windowed artifacts).
        # Priority: frontmatter 'created' > email_date > published_date >
        # date_added > null.  No axis toggle shipped in v1 — this is write-
        # only so coverage compounds from first ingest forward.
        _authored_at = (
            base_meta.get("created_at")          # frontmatter override (already coerced)
            or base_meta.get("email_date")        # email IMAP source
            or base_meta.get("published_date")    # RSS feed source
            or base_meta.get("date_added")        # bookmark source
            or None
        )
        if _authored_at:
            try:
                graph.set_artifact_properties(
                    driver=driver,
                    artifact_id=artifact_id,
                    properties={"authored_at": str(_authored_at)},
                )
            except Exception as e:  # noqa: BLE001 — observability boundary
                log_swallowed_error(
                    "app.services.ingestion.authored_at_write", e,
                    context={"artifact_id": artifact_id},
                )

        # Phase R.3 — HyPE: enqueue background indexing job per chunk.
        # Only fires when RETRIEVAL_HYPE_ENABLED=true (off by default until
        # eval gate is cleared).  Non-blocking — HyPE runs asynchronously
        # in the processor queue at LOW priority.
        # RAG C2.6 — HyPE indexes child granularity to match BM25 + vector
        # ranking precision. Parent chunks are read-time only.
        _enqueue_hype_jobs_if_enabled(
            chunk_ids=child_chunk_ids,
            coll_name=coll_name,
            artifact_id=artifact_id,
        )

        # Phase K1.1 — Entity extraction on ingest. Closes the wiki orphan
        # loop by feeding the entity graph (which the wiki refresh
        # subscriber reads in K1.3). Non-blocking, LOW priority. Default ON;
        # operators revert to backfill-only via CERID_ENTITY_EXTRACTION_ENABLED=false.
        _enqueue_entity_extraction_if_enabled(artifact_id=artifact_id)
    except Exception as e:
        log_swallowed_error('app.services.ingestion', e)
        err_msg = str(e).lower()
        if permanode_id and not artifact_created and _is_permanode_conflict(e):
            # Another artifact took this id between the check above and the
            # create. Nothing of this ingest committed in the graph; remove
            # its staged vectors and answer with the artifact that holds the id.
            logger.info("permanode %s taken concurrently; rolling back staged chunks", permanode_id)
            _rollback_chromadb(chunk_ids, domain)
            held = _held_permanode(permanode_id, domain)
            if held is not None:
                return held
        if "constraint" in err_msg and "content_hash" in err_msg:
            logger.info(f"Concurrent duplicate detected via constraint: {base_meta.get('filename', '?')}")
            _rollback_chromadb(chunk_ids, domain)
            return {
                "status": "duplicate",
                "artifact_id": artifact_id,
                "domain": domain,
                "chunks": 0,
                "timestamp": utcnow_iso(),
                "duplicate_of": "(concurrent)",
            }
        # Phase O.1 — on Neo4j failure, leave Chroma rows in pending state.
        # The IngestRecoveryJob will scan for stale pending rows and either
        # roll-forward (if Neo4j becomes available) or purge after 2 retries.
        logger.error(
            "Neo4j artifact creation failed (chunks staged as pending for recovery): %s", e
        )
        return {
            "status": "error",
            "artifact_id": artifact_id,
            "domain": domain,
            "chunks": 0,
            "timestamp": utcnow_iso(),
            "error": f"Graph storage failed: {e}",
        }

    try:
        cache.log_event(
            get_redis(),
            event_type="ingest",
            artifact_id=artifact_id,
            domain=domain,
            filename=base_meta.get("filename", "text_input"),
        )
    except Exception as e:
        log_swallowed_error('app.services.ingestion', e)
        logger.error(f"Redis log failed: {e}")

    # Discover and create relationships with existing artifacts
    relationships_created = 0
    if artifact_created:
        try:
            relationships_created = graph.discover_relationships(
                driver=get_neo4j(),
                artifact_id=artifact_id,
                filename=base_meta.get("filename", "text_input"),
                domain=domain,
                keywords_json=base_meta.get("keywords_json", "[]"),
                content=content[:5000],  # limit content scan for performance
            )
        except Exception as e:
            log_swallowed_error('app.services.ingestion', e)
            logger.warning(f"Relationship discovery failed (non-blocking): {e}")

    # CL-1 (cont.) — bump the :Source counters now that discover_relationships
    # has run, so total_edges (AF-023) advances by what was actually created
    # instead of always being +0. Non-fatal to the ingest.
    if artifact_created and _source_linked and _source_id:
        try:
            from app.db.neo4j.sources import increment_source_counters
            increment_source_counters(
                driver, _source_id,
                artifacts=1, chunks=len(child_chunk_ids),
                edges=relationships_created,
            )
        except Exception as e:  # noqa: BLE001 — source linkage is non-fatal
            log_swallowed_error("app.services.ingestion.source_link", e)

    # RAG Cycle C2.1 — wikilink edge commits (mirror of the
    # EmailThreadEdge → REPLIES_TO contract). For each zero-text
    # ``WikilinkEdge`` chunk emitted by the markdown chunker, write a
    # ``WIKILINKS_TO`` or ``EMBEDS`` Neo4j edge (or a pending edge to a
    # ``PendingArtifact`` placeholder when the target hasn't been ingested
    # yet). Then sweep for any pending artifacts that this new artifact
    # resolves — both calls are wrapped in observability boundaries
    # because edge-creation must never break ingestion.
    if artifact_created:
        # Resolve against child_chunk_ids: the chunker emits indices into
        # the flat retrieval-eligible sequence, which is child-only when
        # parent-child is enabled. Indexing into ``chunk_ids`` (which has
        # parents interleaved when pc is on) would point at a parent row
        # — not retrieval-visible — for any wikilink past the first
        # parent's position. Caught in C2 audit.
        retrieval_chunk_ids = pre_drop_retrieval_ids
        kept_chunk_ids = set(child_chunk_ids if child_chunk_ids else chunk_ids)
        for edge_chunk in wikilink_edge_chunks:
            edge_meta = edge_chunk.get("metadata", {})
            try:
                source_idx_str = str(edge_meta.get("wikilink_source_chunk_idx", "0"))
                source_idx = int(source_idx_str)
                # Guard against an out-of-range chunk index (shouldn't
                # happen but the chunker is across the import boundary).
                if not retrieval_chunk_ids:
                    continue
                if 0 <= source_idx < len(retrieval_chunk_ids):
                    source_chunk_id = retrieval_chunk_ids[source_idx]
                else:
                    source_chunk_id = retrieval_chunk_ids[0]
                if source_chunk_id not in kept_chunk_ids:
                    continue  # the linking passage was purged
                target = str(edge_meta.get("wikilink_target", "")).strip()
                if not target:
                    continue
                is_embed = str(edge_meta.get("wikilink_is_embed", "false")) == "true"
                graph.write_wikilink_edge(
                    driver=get_neo4j(),
                    source_artifact_id=artifact_id,
                    target_name=target,
                    is_embed=is_embed,
                    source_chunk_id=source_chunk_id,
                    alias=str(edge_meta.get("wikilink_alias", "")),
                    heading=str(edge_meta.get("wikilink_heading", "")),
                )
            except Exception as e:  # noqa: BLE001 — observability boundary
                log_swallowed_error(
                    "app.services.ingestion.wikilink_edge", e,
                )
        try:
            # RAG Cycle C2.2 — frontmatter ``aliases`` thread.  A note
            # whose frontmatter lists ``aliases: [Foo]`` should resolve
            # any inbound ``[[Foo]]`` link to this artifact even if its
            # filename stem is different.
            fm_aliases_raw = frontmatter.get("aliases") if frontmatter else None
            alias_list: list[str] | None = None
            if isinstance(fm_aliases_raw, list):
                alias_list = [
                    a for a in fm_aliases_raw
                    if isinstance(a, str) and a.strip()
                ]
                if not alias_list:
                    alias_list = None
            graph.resolve_pending_artifacts(
                driver=get_neo4j(),
                artifact_id=artifact_id,
                filename=base_meta.get("filename", "text_input"),
                aliases=alias_list,
            )
        except Exception as e:  # noqa: BLE001 — observability boundary
            log_swallowed_error(
                "app.services.ingestion.wikilink_resolve_pending", e,
            )

    # Fire webhook notification
    try:
        from utils.webhooks import notify_ingestion_complete
        asyncio.get_running_loop().create_task(
            notify_ingestion_complete(artifact_id, domain, base_meta.get("filename", "text_input"), len(chunks))
        )
    except RuntimeError:
        pass  # no running loop (e.g. sync context) — webhook skipped
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.webhook_notify", e,
        )

    # Surface related artifacts in response
    related = []
    if relationships_created > 0:
        try:
            found = graph.find_related_artifacts(
                get_neo4j(), artifact_ids=[artifact_id], depth=1, max_results=5,
            )
            related = [
                {"id": r["id"], "filename": r["filename"], "domain": r["domain"],
                 "relationship_type": r.get("relationship_type", "")}
                for r in found
            ]
        except Exception as e:  # noqa: BLE001 — observability boundary
            log_swallowed_error(
                "app.services.ingestion.related_lookup", e,
            )

    result = {
        "status": "success",
        "artifact_id": artifact_id,
        "domain": domain,
        "chunks": len(chunks),
        "quality_score": quality_score,
        "relationships_created": relationships_created,
        "related": related,
        "timestamp": utcnow_iso(),
    }

    # Include near-duplicate info if detected
    if near_dup:
        result["near_duplicate_of"] = {
            "artifact_id": near_dup["artifact_id"],
            "filename": near_dup["filename"],
            "similarity": near_dup["similarity"],
        }

    # Phase 2.2 / CL-14 — a new artifact makes any cached /agent/query result
    # stale. ingest_file/ingest_batch/attachments all funnel through this
    # success path, so one hook covers every ingest route — including the
    # service-layer callers (a2a, sdk, automations, migration, session_summary,
    # queue/tasks, data_sources, vault_write, multimodal) that reach ingest_content
    # directly and previously left the flat cache C1 stale (AF-095). Bust BOTH
    # caches through the unified contract.
    try:
        from utils.query_cache import invalidate_query_caches_threaded
        invalidate_query_caches_threaded(
            trigger="ingestion.ingest_content", redis=get_redis(), domain=domain,
        )
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.query_cache_invalidate", e,
        )
    # multi_domain_query's per-collection doc-count cache also needs busting —
    # a domain that was empty before this ingest must be re-checked on the
    # very next query rather than reporting empty for up to the TTL.
    try:
        from core.agents.query_agent import invalidate_collection_count_cache
        invalidate_collection_count_cache(domain)
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.collection_count_cache_invalidate", e,
        )

    return result


# ---------------------------------------------------------------------------
# RAG Cycle C2.4 — recursive email-attachment ingestion
# ---------------------------------------------------------------------------

# Source type stamped on attachment artifacts so downstream filters can
# distinguish them from primary email ingestions.
_EMAIL_ATTACHMENT_SOURCE_TYPE = "email_attachment"


def _ingest_single_attachment(
    *,
    blob: Any,  # core.ingest.attachments.AttachmentBlob — Any to avoid eager import
    parent_artifact_id: str,
    parent_domain: str,
    parent_meta: dict[str, Any],
) -> dict[str, Any] | None:
    """Synchronously ingest one attachment blob; return a summary or None.

    Steps:

    1. Magic-byte sniff the bytes against the filename extension.
       Mismatch → log + skip (returns None).
    2. Dispatch to the parser registry by extension. Unsupported
       extension → log + skip.
    3. Write the bytes to ``tempfile.NamedTemporaryFile`` (the existing
       parser interface is file-path-only), parse, then delete.
    4. Stamp metadata: ``source_type='email_attachment'``,
       ``parent_artifact_id``, and the parent email's identifying fields
       (Message-ID, sender, subject) where present in ``parent_meta``.
    5. Call ``ingest_content`` directly (skips ``validate_file_path``).
    6. Write the ``HAS_ATTACHMENT`` Neo4j edge — both for a fresh ingest
       and for the dedup-hit case, so an attachment that's already
       ingested under a different email still links to this email.

    Errors propagate to the caller (which logs via
    ``log_swallowed_error`` and continues with the next attachment).
    """
    import os
    import tempfile

    from app.parsers import parse_file as _parse_file
    from app.parsers.email import _SKIP_NESTED_ATTACHMENTS
    from app.parsers.magic_bytes import magic_bytes_match
    from app.parsers.registry import PARSER_REGISTRY
    from utils.metadata import extract_metadata_minimal

    suffix = Path(blob.filename).suffix.lower()
    if not suffix or suffix not in PARSER_REGISTRY:
        logger.info(
            "email_attachment skipped (unsupported extension): "
            "parent=%s attachment=%s suffix=%r",
            parent_artifact_id[:8], blob.filename, suffix,
        )
        return {
            "filename": blob.filename,
            "status": "skipped",
            "reason": f"unsupported extension {suffix!r}",
        }

    ok, detected = magic_bytes_match(suffix, blob.content_bytes)
    if not ok:
        logger.warning(
            "email_attachment_magic_mismatch: parent=%s attachment=%s "
            "suffix=%s detected=%r",
            parent_artifact_id[:8], blob.filename, suffix, detected,
        )
        # Counter hook — observability dashboards can sum log lines with
        # this stable prefix.
        log_swallowed_error(
            "app.services.ingestion.email_attachment_magic_mismatch",
            ValueError(
                f"magic-byte mismatch: ext={suffix} detected={detected!r}"
            ),
            context={
                "parent_artifact_id": parent_artifact_id,
                "attachment_filename": blob.filename,
                "declared_suffix": suffix,
                "detected_extension": detected,
            },
        )
        return {
            "filename": blob.filename,
            "status": "skipped",
            "reason": "magic-byte mismatch",
        }

    # Write to a temp file so the existing file-path parser interface
    # works unchanged. The file is cleaned up in the finally block even
    # on parser failure.
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=suffix, prefix="email_attach_")
    try:
        with os.fdopen(tmp_fd, "wb") as fh:
            fh.write(blob.content_bytes)

        # Cycle-prevention: if this attachment is itself an .eml, the
        # parser sees the ContextVar and emits body text + listing but
        # NO _attachments — so we won't recurse a second level deep.
        token = _SKIP_NESTED_ATTACHMENTS.set(True)
        try:
            parsed = _parse_file(tmp_path)
        finally:
            _SKIP_NESTED_ATTACHMENTS.reset(token)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError as e:  # noqa: BLE001 — observability boundary
            log_swallowed_error(
                "app.services.ingestion.email_attachment_tmp_cleanup", e,
                context={"tmp_path": tmp_path},
            )

    text = parsed.get("text", "")
    if not isinstance(text, str) or not text.strip():
        logger.info(
            "email_attachment skipped (no extractable text): "
            "parent=%s attachment=%s",
            parent_artifact_id[:8], blob.filename,
        )
        return {
            "filename": blob.filename,
            "status": "skipped",
            "reason": "no extractable text",
        }

    # Minimal metadata pass — attachments inherit the parent's domain
    # so the AI-categoriser is intentionally NOT invoked here (the
    # locked design: re-classification can run later if the curator
    # wants to). Filename-derived keywords give retrieval something to
    # match on without paying the spaCy/tiktoken cost per attachment.
    attachment_meta = extract_metadata_minimal(
        text, blob.filename, parent_domain,
    )
    attachment_meta["filename"] = blob.filename
    attachment_meta["domain"] = parent_domain
    attachment_meta["file_type"] = parsed.get(
        "file_type", attachment_meta.get("file_type", ""),
    )
    if parsed.get("page_count") is not None:
        attachment_meta["page_count"] = parsed["page_count"]

    # C2.4 — parentage stamps on the attachment artifact's metadata.
    # ``source_type`` makes the attachment surfaceable in retrieval
    # filters; ``parent_artifact_id`` is the explicit back-pointer used
    # by graph queries that walk HAS_ATTACHMENT in either direction.
    attachment_meta["source_type"] = _EMAIL_ATTACHMENT_SOURCE_TYPE
    attachment_meta["parent_artifact_id"] = parent_artifact_id
    if parent_meta.get(WATCHED_FOLDER_KEY):
        attachment_meta[WATCHED_FOLDER_KEY] = parent_meta[WATCHED_FOLDER_KEY]
    for parent_key, attach_key in (
        ("message_id", "parent_message_id"),
        ("from", "parent_email_from"),
        ("subject", "parent_email_subject"),
    ):
        val = parent_meta.get(parent_key)
        if val:
            # Cap each header field at a sane width so a malicious /
            # mis-formatted email can't push a 1 MB Subject header into
            # ChromaDB metadata.
            attachment_meta[attach_key] = str(val)[:512]

    ingest_result = ingest_content(
        text,
        parent_domain,
        attachment_meta,
        skip_quality=True,  # attachments use neutral quality — curator can re-score
    )

    child_artifact_id = ingest_result.get("artifact_id")
    status = ingest_result.get("status")
    if not child_artifact_id or status == "error":
        logger.warning(
            "email_attachment ingest failed: parent=%s attachment=%s status=%s",
            parent_artifact_id[:8], blob.filename, status,
        )
        return {
            "filename": blob.filename,
            "status": status or "error",
            "reason": ingest_result.get("error", "ingest failed"),
        }

    # Write the HAS_ATTACHMENT edge — both for new and dedup'd
    # attachments. The dedup case (status == "duplicate") still creates
    # the edge so a shared attachment links to BOTH parent emails.
    try:
        graph.write_has_attachment(
            driver=get_neo4j(),
            parent_id=parent_artifact_id,
            child_id=str(child_artifact_id),
            filename=blob.filename,
            content_type=blob.content_type,
        )
    except Exception as e:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "app.services.ingestion.email_attachment_edge", e,
            context={
                "parent_artifact_id": parent_artifact_id,
                "child_artifact_id": str(child_artifact_id),
                "attachment_filename": blob.filename,
            },
        )

    return {
        "filename": blob.filename,
        "status": status,
        "artifact_id": str(child_artifact_id),
        "content_type": blob.content_type,
    }


async def _ingest_email_attachments(
    *,
    attachments: list[Any],
    parent_artifact_id: str,
    parent_domain: str,
    parent_meta: dict[str, Any],
) -> list[dict[str, Any]]:
    """Iterate parsed attachments; ingest each off-thread.

    Each blob is processed sequentially under a single ``to_thread`` call
    so the parent ingest's response shape is preserved. We catch every
    per-attachment exception so one bad attachment doesn't abort the
    rest of the batch.
    """
    summaries: list[dict[str, Any]] = []
    for blob in attachments:
        try:
            summary = await asyncio.to_thread(
                _ingest_single_attachment,
                blob=blob,
                parent_artifact_id=parent_artifact_id,
                parent_domain=parent_domain,
                parent_meta=parent_meta,
            )
        except Exception as e:  # noqa: BLE001 — observability boundary
            log_swallowed_error(
                "app.services.ingestion.email_attachment", e,
                context={
                    "parent_artifact_id": parent_artifact_id,
                    "attachment_filename": getattr(blob, "filename", "?"),
                },
            )
            summaries.append({
                "filename": getattr(blob, "filename", "?"),
                "status": "error",
                "reason": str(e),
            })
            continue
        if summary is not None:
            summaries.append(summary)
    return summaries


def accepted_file_domain(domain: str) -> str:
    """Keep a domain the ontology already knows. Anything else is general.

    Operational corpora (``anneal_*``, ``trading``, ``boardroom_*``) are
    deliberately absent from ``config.DOMAINS``. Treating "not in DOMAINS"
    as unknown would file those corpora in the owner's general collection.
    """
    if domain and config.known_domain(domain):
        return domain
    return config.DEFAULT_DOMAIN


async def ingest_file(
    file_path: str,
    domain: str = "",
    sub_category: str = "",
    tags: str = "",
    categorize_mode: str = "",
    client_source: str = "",
    *,
    skip_metadata: bool = False,
    skip_quality: bool = False,
    extra_metadata: dict[str, Any] | None = None,
    force_reindex: bool = False,
    on_forgotten: Literal["readd", "skip"] = "readd",
) -> dict:
    """Parse a file, extract metadata, optionally AI-categorize, chunk, and store.

    ``force_reindex`` (Phase 2.6): re-parse + re-embed a file-backed artifact
    whose content is unchanged so newly-enabled retrieval features apply
    retroactively. Threaded straight into ``ingest_content``; idempotent.

    ``skip_metadata`` swaps the NLP-heavy ``extract_metadata()`` (spaCy NER
    + tiktoken) for the fast ``extract_metadata_minimal()`` fallback used
    by the setup wizard — trades keyword/summary quality for sub-100ms
    latency. ``skip_quality`` is threaded into ``ingest_content`` and skips
    the 4-dimension quality scorer. Both flags are opt-in and default False;
    the frontend sets them on the wizard's "Try It Out" ingest so the user
    isn't waiting for metadata extraction before their first query.

    ``extra_metadata`` (Phase 8a wire-in) lets callers stamp arbitrary
    string-valued metadata onto every chunk written to chromadb. The
    knowledge-pack harness uses this to attach pack provenance:
    ``source_url``, ``license_spdx``, ``retrieved_at``, ``recipe_rev``,
    ``adapter``. Caller-supplied values are merged AFTER the
    NLP-extracted metadata so they can't be overwritten by a noisy
    summary/keyword pass; ``tenant_id`` is still re-asserted at the
    chromadb-write boundary (in ``ingest_content``) so the
    ``extra_metadata`` channel can never be used to escape a tenant.
    """
    validate_file_path(file_path)
    filename = Path(file_path).name
    source_path = os.path.abspath(file_path)

    # Workstream E Phase 2b wire-in: when ENABLE_LAYOUT_AWARE_PARSING is on,
    # supported extensions (.csv, .md, .markdown, .py) route through
    # core/ingest/parsers/ so each row / section / function becomes its own
    # chunk with structural metadata. Falls through to the legacy parse_file
    # path on any failure or unsupported extension.
    pre_chunked: list[dict[str, Any]] | None = None
    prior_hashes: tuple[str, ...] = ()
    hash_version: str | None = None
    parsed: dict[str, Any]
    if config.ENABLE_LAYOUT_AWARE_PARSING:
        from core.ingest.dispatch import layout_aware_parse, legacy_hash_text
        layout_result = await asyncio.to_thread(layout_aware_parse, file_path)
        if layout_result is not None:
            text, pre_chunked = layout_result
            ext = Path(file_path).suffix.lstrip(".").lower()
            parsed = {
                "text": text,
                "file_type": ext,
                "page_count": None,
                "parser": "layout_aware",
            }
            # A binary or MIME file was hashed by its decoded bytes before its
            # canonical text became the parser's. Carry that hash so dedup
            # still recognises the artifact, and stamp the definition used.
            legacy_text = await asyncio.to_thread(legacy_hash_text, file_path)
            if legacy_text is not None:
                prior_hashes = (_content_hash(legacy_text),)
                hash_version = CONTENT_HASH_VERSION_EXTRACTED_TEXT
            if ext == "eml":
                # The layout-aware parser yields chunks only. Attachments,
                # and the header fields stamped onto them, come from the
                # email parser. Best-effort, like the recursion they feed.
                try:
                    email_parsed = await asyncio.to_thread(parse_file, file_path)
                except Exception as e:  # noqa: BLE001 — the email is still ingested
                    log_swallowed_error(
                        "app.services.ingestion.eml_attachment_parse", e,
                    )
                else:
                    for key in ("_attachments", "subject", "message_id", "from"):
                        if key in email_parsed:
                            parsed[key] = email_parsed[key]
        else:
            # Run sync parser in thread pool to avoid blocking the event loop
            parsed = await asyncio.to_thread(parse_file, file_path)
    else:
        # Run sync parser in thread pool to avoid blocking the event loop
        # (CPU-bound: PDF/DOCX parsing can take 100ms–2s per file)
        parsed = await asyncio.to_thread(parse_file, file_path)
    text = parsed["text"]
    if skip_metadata:
        meta = extract_metadata_minimal(text, filename, domain or config.DEFAULT_DOMAIN)
    else:
        meta = extract_metadata(text, filename, domain or config.DEFAULT_DOMAIN)
    mode = categorize_mode or (
        "manual" if domain and domain in config.DOMAINS else config.CATEGORIZE_MODE
    )
    if mode != "manual" and not domain:
        ai_result = await ai_categorize(text, filename, mode)
        if ai_result.get("suggested_domain"):
            domain = ai_result["suggested_domain"]
            meta["ai_categorized"] = "true"
            meta["categorize_mode"] = mode
        if ai_result.get("keywords"):
            meta["keywords_json"] = json.dumps(ai_result["keywords"])
        if ai_result.get("summary"):
            meta["summary"] = ai_result["summary"]
        # Sub-category and tags from AI
        if ai_result.get("sub_category") and not sub_category:
            sub_category = ai_result["sub_category"]
        if ai_result.get("tags") and not tags:
            tags = json.dumps(ai_result["tags"])
    domain = accepted_file_domain(domain)
    meta["domain"] = domain
    meta["sub_category"] = sub_category or config.DEFAULT_SUB_CATEGORY
    # Normalize tags: accept JSON array string or comma-separated
    if tags:
        if tags.startswith("["):
            meta["tags_json"] = tags
        else:
            meta["tags_json"] = json.dumps([t.strip().lower() for t in tags.split(",") if t.strip()])
    meta["file_type"] = parsed.get("file_type", "")
    if parsed.get("page_count") is not None:
        meta["page_count"] = parsed["page_count"]
    if hash_version is not None:
        meta["content_hash_version"] = hash_version
    if client_source:
        meta["client_source"] = client_source
    # C2.4 — stamp ``source_type="email"`` on .eml/.mbox parents so the
    # ``(:Artifact {source_type: "email"})-[:HAS_ATTACHMENT]->(:Artifact)``
    # contract from the locked design is discoverable in graph queries
    # without re-parsing the artifact body.
    if parsed.get("file_type") in ("eml", "mbox"):
        meta["source_type"] = "email"
    # Phase 8a: pack-provenance fields — kept as plain strings so they
    # round-trip through chromadb metadata cleanly. Caller-supplied
    # ``extra_metadata`` is *appended* (not overwritten) so a malformed
    # NLP-extract pass can't smuggle a different source_url into the
    # provenance chain.
    if extra_metadata:
        for k, v in extra_metadata.items():
            if v is None:
                continue
            meta[str(k)] = str(v)
    # Run sync ingest_content in thread pool to avoid blocking the event loop
    # (I/O-bound: Neo4j, ChromaDB, Redis writes + CPU-bound tiktoken chunking).
    # Forward layout-aware pre_chunked through so per-chunk structural
    # metadata (column_headers, heading_path, ...) reaches ChromaDB.
    result = await asyncio.to_thread(
        ingest_content,
        text, domain, meta,
        skip_quality=skip_quality,
        pre_chunked=pre_chunked,
        force_reindex=force_reindex,
        prior_hashes=prior_hashes,
        on_forgotten=on_forgotten,
        source_path=source_path,
    )
    result["filename"] = filename
    result["categorize_mode"] = mode
    result["metadata"] = {
        k: v for k, v in meta.items()
        if k in ("filename", "domain", "sub_category", "keywords_json", "summary", "tags_json", "file_type", "estimated_tokens")
    }

    # C2.5 — surface mbox truncation on the ingest response so the UI can
    # warn the user that messages beyond the cap were silently dropped.
    if parsed.get("mbox_truncated"):
        result["mbox_truncated"] = True
        result["mbox_total_messages"] = parsed.get("mbox_total_messages")
        result["mbox_message_cap"] = parsed.get("mbox_message_cap")

    # RAG Cycle C2.4 — recursive email-attachment ingestion.
    # When the parsed file is an .eml / .mbox, the parser emits a list
    # of AttachmentBlob payloads under ``_attachments``. Each blob is
    # ingested as its own Artifact and linked back to the parent email
    # via a ``HAS_ATTACHMENT`` Neo4j edge. Failures are logged and
    # skipped — the parent ingest already succeeded, attachment recursion
    # is best-effort augmentation.
    attachments = parsed.get("_attachments") or []
    parent_artifact_id = result.get("artifact_id")
    if attachments and parent_artifact_id and result.get("status") in (
        "success", "updated", "duplicate"
    ):
        # Project the email's own header fields onto a shared dict so
        # each attachment artifact's metadata can carry the parent's
        # Message-ID / From / Subject for retrieval-side filtering.
        parent_meta_for_children: dict[str, Any] = dict(meta)
        if parsed.get("subject"):
            parent_meta_for_children["subject"] = parsed["subject"]
        if parsed.get("message_id"):
            parent_meta_for_children["message_id"] = parsed["message_id"]
        if parsed.get("from"):
            parent_meta_for_children["from"] = parsed["from"]
        attachment_summaries = await _ingest_email_attachments(
            attachments=attachments,
            parent_artifact_id=str(parent_artifact_id),
            parent_domain=domain,
            parent_meta=parent_meta_for_children,
        )
        if attachment_summaries:
            result["attachments_ingested"] = attachment_summaries

    return result


# ── Batch ingestion ──────────────────────────────────────────────────────────

# Concurrency limiter shared with single-file ingestion — prevents overloading
# ChromaDB / Neo4j with too many parallel writes. AF-072: reads
# config.INGEST_CONCURRENCY (default 3) instead of hardcoding the limit.
_ingest_semaphore = LoopLocal(lambda: asyncio.Semaphore(config.INGEST_CONCURRENCY))

BATCH_MAX_ITEMS = 20


async def ingest_batch(
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Ingest up to BATCH_MAX_ITEMS files/content entries concurrently.

    Each item should contain either ``file_path`` or ``content`` (not both).
    Returns per-item results with overall success/failure counts.
    Individual failures do not block the rest of the batch.
    """
    if len(items) > BATCH_MAX_ITEMS:
        raise ValueError(
            f"Batch size {len(items)} exceeds maximum ({BATCH_MAX_ITEMS})"
        )

    # AF-042: check once for the whole batch, before spawning per-item work.
    # ``_ingest_one`` below catches per-item exceptions into an error dict
    # rather than propagating them, so a per-item ``ingest_content()`` call
    # raising here would degrade into a partial-failure batch instead of the
    # clean reject the caller expects at CRITICAL — checking at the entry of
    # the batch path is what actually stops the batch.
    _check_storage_backpressure()

    async def _ingest_one(item: dict[str, Any]) -> dict[str, Any]:
        """Ingest a single item under the shared semaphore."""
        async with _ingest_semaphore.get():
            try:
                if item.get("file_path"):
                    return await ingest_file(
                        file_path=item["file_path"],
                        domain=item.get("domain", ""),
                        sub_category=item.get("sub_category", ""),
                        tags=item.get("tags", ""),
                        categorize_mode=item.get("categorize_mode", ""),
                    )
                elif item.get("content"):
                    return await asyncio.to_thread(
                        ingest_content,
                        item["content"],
                        item.get("domain", "general"),
                        item.get("metadata"),
                    )
                else:
                    return {"status": "error", "error": "Item must have 'file_path' or 'content'"}
            except Exception as e:
                log_swallowed_error('app.services.ingestion', e)
                logger.error("Batch ingest item failed: %s", e)
                return {
                    "status": "error",
                    "error": str(e),
                    "file_path": item.get("file_path", ""),
                }

    results = await asyncio.gather(
        *[_ingest_one(item) for item in items],
        return_exceptions=True,
    )

    # Convert any bare exceptions to error dicts
    clean_results: list[dict[str, Any]] = []
    for i, r in enumerate(results):
        if isinstance(r, BaseException):
            clean_results.append({
                "status": "error",
                "error": str(r),
                "file_path": items[i].get("file_path", ""),
            })
        else:
            clean_results.append(r)  # type: ignore[arg-type]

    succeeded = sum(1 for r in clean_results if r.get("status") in ("success", "duplicate", "updated"))
    failed = len(clean_results) - succeeded

    return {
        "results": clean_results,
        "succeeded": succeeded,
        "failed": failed,
    }
