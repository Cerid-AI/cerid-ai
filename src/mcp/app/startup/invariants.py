# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Startup invariants — run at lifespan start and refreshed on a background
cadence (``refresh_invariants_loop``, every ``INVARIANTS_REFRESH_S``); see
that function and ``get_invariants_snapshot`` below. ``/health`` no longer
triggers a rebuild inline on each poll — it serves the last background
snapshot.

Reports observable facts beyond "connected", derived from the audit
findings of 2026-04-17:

    * Chroma collections with zero embeddings (10/13 found empty in audit).
    * Neo4j :VerificationReport nodes with no outgoing edges (audit: 16/16).
    * NLI model load status (see ``core.utils.nli.warmup``).
    * Whether stored vectors are in the serving embedder's space
      (``probe_vector_space``) — run at boot and again on every refresh
      tick, so a boot-time ``unverified`` heals once the embedder is back.

Each check is independently fault-tolerant — a broken subsystem contributes
an entry to ``errors`` rather than crashing the snapshot.

``healthy_invariants`` is the single boolean that ``/health`` uses to flip
to HTTP 503.  Orphan VerificationReports are *not* a hard failure post
Task 2 (historical data cannot be backfilled), but NLI load failure *is*
— verification, Self-RAG, and RAGAS all depend on it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from dataclasses import dataclass
from typing import Any

from app.deps import get_chroma, get_neo4j, get_redis
from config.constants import INVARIANTS_REFRESH_S

logger = logging.getLogger("ai-companion.invariants")

# The writer contract guarantees that every saved :VerificationReport
# carries provenance via at least ONE of three channels:
#
#   1. [:VERIFIED] / [:EXTRACTED_FROM] edges      (kb_nli path)
#   2. ``source_urls`` array                      (web_search path)
#   3. ``verification_methods`` array             (cross_model + any path)
#
# An orphan is a node missing ALL THREE. Keeping the probe aligned with
# the writer's contract (and with the m0002 cleanup migration) means the
# count is a true regression signal: a non-zero result after v0.84.1
# implies a writer regression, nothing else.
_ORPHAN_CYPHER = """
MATCH (v:VerificationReport)
WHERE NOT (v)-[:VERIFIED|EXTRACTED_FROM]->()
  AND (v.source_urls IS NULL OR size(v.source_urls) = 0)
  AND (v.verification_methods IS NULL OR size(v.verification_methods) = 0)
RETURN count(v) AS orphans
"""


def _collection_name(c: Any) -> str | None:
    """Pull the collection name regardless of driver return shape."""
    if isinstance(c, str):  # chromadb clients that list names, not Collection objects
        return c
    if isinstance(c, dict):
        return c.get("name")
    return getattr(c, "name", None)


def _collection_count(c: Any) -> int:
    """Pull the collection item count; default to 0 on any driver error."""
    try:
        if isinstance(c, dict):
            return int(c.get("count", 0))
        count_attr = getattr(c, "count", None)
        if callable(count_attr):
            return int(count_attr())
        return int(count_attr or 0)
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        return 0


# Feature flag → the domain its verified writer actually fills. An empty
# collection is a gap only when one of these flags is entitled, or a connected
# :Source names the domain. Taxonomy domains with neither (strategy, marketing,
# …) are created eagerly at boot and staying empty is normal.
#
# The domain is the writer's target, not the feature's name. In particular
# apple_calendar_eventkit's desktop connector writes ``projects`` (not
# ``meetings``); meeting audio lands in ``meetings`` through meeting_diarization.
_WRITER_FEATURE_DOMAINS: dict[str, str] = {
    "inbox_triage": "inbox",
    "meeting_diarization": "meetings",
    "daily_digest": "digests",
    "gmail_connector": "mail",
    "outlook_connector": "mail",
    "apple_mail_reader": "mail",
    "apple_notes_reader": "notes",
    "imessage_reader": "messages",
    "apple_photos_reader": "personal",
    "reminders_eventkit": "tasks",
    "apple_calendar_eventkit": "projects",
}

# Connected sources only. ``create_source`` stores the target inside the JSON
# ``config`` property and does not set a top-level ``s.domain``. Status is
# returned so a paused / needs_auth row can be dropped in Python — the probe
# must not iterate a driver result (a MagicMock result iterates forever).
_SOURCE_DOMAIN_CYPHER = """
MATCH (s:Source)
RETURN s.domain AS domain, s.config AS config, s.status AS status
"""


def _domain_slug(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    slug = value.strip().lower().replace(" ", "_")
    return slug or None


def _config_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _domains_expected_from_features() -> set[str]:
    """Domains an entitled writer is supposed to fill.

    Uses the feature entitlement, not the operator automation toggle: an
    entitled inbox that has not triaged yet is still a gap. A broken features
    import contributes nothing rather than failing the chroma probe.
    """
    try:
        from config.features import is_feature_enabled
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("app.startup.invariants.expected_features", exc)
        return set()
    found: set[str] = set()
    for flag, domain in _WRITER_FEATURE_DOMAINS.items():
        try:
            enabled = bool(is_feature_enabled(flag))
        except Exception as exc:
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error("app.startup.invariants.expected_features", exc)
            continue
        if enabled:
            found.add(domain)
    return found


def _source_row_domains(row: dict[str, Any]) -> set[str]:
    """Domains one connected source is configured to write."""
    status = row.get("status")
    if isinstance(status, str) and status not in ("", "connected"):
        return set()
    if status is not None and not isinstance(status, str):
        return set()
    cfg = _config_dict(row.get("config"))
    slugs = {
        slug
        for slug in (
            _domain_slug(cfg.get("domain")),
            _domain_slug(cfg.get("domain_override")),
            _domain_slug(row.get("domain")),
        )
        if slug
    }
    return slugs


def _domains_expected_from_sources(neo4j: Any) -> set[str]:
    """Domains named by a connected :Source. No driver → no source domains.

    ``result.data()`` must be a real list of dicts. Anything else (including a
    MagicMock, whose ``data()`` is itself a mock) is treated as "no sources"
    so a unit driver cannot hang the probe or invent domains.
    """
    if neo4j is None:
        return set()
    try:
        with neo4j.session() as session:
            result = session.run(_SOURCE_DOMAIN_CYPHER)
            rows = result.data() if callable(getattr(result, "data", None)) else None
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("app.startup.invariants.expected_sources", exc)
        return set()
    if isinstance(rows, (str, bytes)) or not isinstance(rows, (list, tuple)):
        return set()
    found: set[str] = set()
    for row in rows:
        if isinstance(row, dict):
            found |= _source_row_domains(row)
    return found


def _expected_collection_names(neo4j: Any) -> set[str]:
    """Built-in collection names that should hold data on this host."""
    import config

    live = set(config.DOMAINS)
    slugs = _domains_expected_from_features() | _domains_expected_from_sources(neo4j)
    return {config.collection_name(d) for d in slugs if d in live}


def _probe_chroma(chroma: Any, neo4j: Any = None) -> dict[str, Any]:
    """Probe Chroma collections for dashboards.

    ``collections_empty`` lists built-in domain collections that exist, are
    empty, AND are expected to hold data: an entitled writer feature targets
    the domain, or a connected :Source names it. Eagerly created taxonomy
    collections with no feature and no source are not a gap. Custom/client
    collections stay in ``custom_collections`` either way. (P5)
    """
    import config

    builtin_cols = {config.collection_name(d) for d in config.DOMAINS}
    expected = _expected_collection_names(neo4j)
    empty: list[str] = []
    custom: list[str] = []
    cols = chroma.list_collections()
    for c in cols:
        name = _collection_name(c)
        if not name:
            continue
        if name not in builtin_cols:
            custom.append(name)
            continue
        if _collection_count(c) == 0 and name in expected:
            empty.append(name)
    return {"collections_empty": empty, "custom_collections": custom}


def _probe_neo4j(neo4j: Any) -> dict[str, Any]:
    """Probe: count of orphan VerificationReport nodes (post-Task-2 baseline)."""
    with neo4j.session() as session:
        row = session.run(_ORPHAN_CYPHER).single()
    orphans = 0
    if row is not None:
        # neo4j.Record supports dict-style access; MagicMock returns dicts.
        try:
            orphans = int(row["orphans"])
        except (KeyError, TypeError):
            orphans = int(row.get("orphans", 0)) if hasattr(row, "get") else 0
    return {"verification_report_orphans": orphans}


# Fact-orphan invariant (bi-temporal :Fact layer, m0004/m0006): every
# :Fact must have an inbound (:Entity)-[:HAS_FACT]-> edge. Mirrors the
# m0002/VerificationReport orphan gate above. The Phase C writer
# (app.db.neo4j.facts.write_facts) MERGEs the node and the edge together.
# A non-zero count is a leftover from an entity delete/merge or an import
# that used to drop HAS_FACT, not a hard failure: live graphs already hold
# orphans, so this stays out of healthy_invariants and is reported as
# invariant_warnings instead.
_FACT_ORPHAN_CYPHER = """
MATCH (f:Fact)
WHERE NOT (f)<-[:HAS_FACT]-()
RETURN count(f) AS orphans
"""


def _probe_fact_orphans(neo4j: Any) -> dict[str, Any]:
    """Probe: count of :Fact nodes with no inbound :HAS_FACT edge.

    Single cheap COUNT query. Tolerant of the :Fact label not existing
    yet — MATCH against a label with zero nodes returns zero rows, so
    an empty graph reports 0, not an error.
    """
    with neo4j.session() as session:
        row = session.run(_FACT_ORPHAN_CYPHER).single()
    orphans = 0
    if row is not None:
        try:
            orphans = int(row["orphans"])
        except (KeyError, TypeError):
            orphans = int(row.get("orphans", 0)) if hasattr(row, "get") else 0
    return {"fact_orphans": orphans}


# Store-divergence invariant (CL-12, audit 2026-07-15): the class of bug where
# a delete/hide path updates a subset of the {Neo4j, Chroma, BM25, SPLADE}
# stores, leaving the survivors serving orphaned content. This is a WARN-ONLY
# sample-based metric — it does NOT flip ``healthy_invariants`` in Phase 0
# (flip to gating only after a soak). Two axes:
#   * two_store_residual       — artifacts whose Neo4j chunk_count disagrees
#                                with the count of their chunks physically in
#                                Chroma (a delete/ingest that touched one store)
#   * vector_visible_archived  — archived artifacts whose chunks are still
#                                physically present (= vector-visible) in Chroma
#                                (the AF-001 storage-level residue)
# Sample-bounded so the /health poll stays cheap on large corpora.
_DIVERGENCE_SAMPLE_LIMIT = 200
_DIVERGENCE_SAMPLE_CYPHER = """
MATCH (a:Artifact)
RETURN a.id AS id,
       a.chunk_count AS chunk_count,
       a.chunk_ids AS chunk_ids,
       a.domain AS domain,
       coalesce(a.archived, false) AS archived
LIMIT $limit
"""


def _present_count(chroma: Any, items: list[tuple[str | None, list[str]]]) -> list[int]:
    """Count how many of each artifact's chunk_ids are COMMITTED-present in
    Chroma — batched to one ``get()`` per collection instead of one per
    artifact (200 -> 4 gets on a 4-domain, _DIVERGENCE_SAMPLE_LIMIT=200 sample).

    Restricting to ``cerid_state != pending`` (CL-3) means a stuck-pending
    artifact — node.chunk_count=N but its chunks never flipped committed
    after a failed two-store commit — reads as divergence instead of being
    masked by the pending rows. Chunks with no ``cerid_state`` (pre
    two-phase legacy) count as present. A brief transient window during a
    healthy ingest (staged pending → create_artifact → flip committed) can
    register momentarily; the metric is warn-only + sampled and the
    recovery job heals real stuck-pending within ~60 s.

    ``items`` is a list of (domain, chunk_ids) pairs, one per sampled
    artifact, in order. Returns the present-count per artifact, same order.
    """
    import config

    ids_by_domain: dict[str, set[str]] = {}
    for domain, chunk_ids in items:
        if chunk_ids and domain:
            ids_by_domain.setdefault(domain, set()).update(chunk_ids)

    present_by_domain: dict[str, set[str]] = {}
    coll_cache: dict[str, Any] = {}
    for domain, ids in ids_by_domain.items():
        name = config.collection_name(domain)
        coll = coll_cache.get(name)
        if coll is None:
            coll = chroma.get_or_create_collection(name=name)
            coll_cache[name] = coll
        got = coll.get(ids=list(ids), where={"cerid_state": {"$ne": "pending"}})
        present_by_domain[domain] = set((got or {}).get("ids") or [])

    counts: list[int] = []
    for domain, chunk_ids in items:
        if not chunk_ids or not domain:
            counts.append(0)
            continue
        counts.append(len(present_by_domain.get(domain, set()).intersection(chunk_ids)))
    return counts


def _probe_divergence(chroma: Any, neo4j: Any) -> dict[str, Any]:
    """Probe: sampled cross-store divergence between Neo4j and Chroma.

    Direct-store sample (no coordinator import): read a bounded set of
    :Artifact nodes, then for each count how many of its chunk_ids are
    physically present in its Chroma domain collection. A chunk_count vs
    present-count mismatch is a two-store divergence; an archived artifact
    whose chunks are still present is a vector-visible-archived residue.

    Warn-only. Every sub-step is defensive so a partial-store outage degrades
    the count rather than raising — the caller also wraps this in try/except.
    """
    import json as _json

    with neo4j.session() as session:
        rows = list(
            session.run(_DIVERGENCE_SAMPLE_CYPHER, limit=_DIVERGENCE_SAMPLE_LIMIT)
        )

    parsed: list[tuple[str | None, list[str], Any, Any]] = []
    for r in rows:
        raw_ids = r.get("chunk_ids") if hasattr(r, "get") else r["chunk_ids"]
        try:
            chunk_ids = (
                _json.loads(raw_ids) if isinstance(raw_ids, str) else (raw_ids or [])
            )
        except (ValueError, TypeError):
            chunk_ids = []
        if not isinstance(chunk_ids, list):
            chunk_ids = []
        domain = r.get("domain") if hasattr(r, "get") else r["domain"]
        chunk_count = r.get("chunk_count") if hasattr(r, "get") else r["chunk_count"]
        archived = r.get("archived") if hasattr(r, "get") else r["archived"]
        parsed.append((domain, chunk_ids, chunk_count, archived))

    present_counts = _present_count(chroma, [(domain, chunk_ids) for domain, chunk_ids, _, _ in parsed])

    two_store = 0
    vector_visible_archived = 0
    for (_domain, _chunk_ids, chunk_count, archived), present in zip(parsed, present_counts, strict=True):
        if isinstance(chunk_count, (int, float)) and int(chunk_count) != present:
            two_store += 1
        if archived and present > 0:
            vector_visible_archived += 1

    return {
        "two_store_residual": two_store,
        "vector_visible_archived": vector_visible_archived,
    }


_startup_logger = logging.getLogger("ai-companion.startup")


def _probe_collection_dim(collection: Any) -> int | None:
    """Return the embedding dimension of a Chroma collection, or None.

    Chroma exposes dim in different shapes across versions.  We try, in
    order: ``metadata['dimension']``, ``metadata['dim']``, and a single
    ``.peek(1)`` probe whose first embedding width we measure.  All
    probes are wrapped in broad ``try`` — a None return means "unknown"
    and the caller must treat it as non-fatal.
    """
    try:
        md = getattr(collection, "metadata", None) or {}
        for key in ("dimension", "dim", "hnsw:dim"):
            if key in md and md[key] is not None:
                return int(md[key])
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
    try:
        peek = collection.peek(1)
        _raw_emb = (peek or {}).get("embeddings")
        emb = list(_raw_emb) if _raw_emb is not None else []
        if emb and emb[0] is not None:
            return int(len(emb[0]))
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("app.startup.invariants._probe_collection_dim", exc)
    return None


def validate_collection_dimensions(client: Any, expected_dim: int) -> list[dict[str, Any]]:
    """Return a list of mismatches for Chroma collections whose stored
    embedding dim differs from ``expected_dim``.

    * Empty collections (peek returns no embeddings) are skipped — the
      dim isn't observable until the first doc lands.
    * Mismatches are logged at ERROR level to ``ai-companion.startup``
      with the tag ``embedding_dim_mismatch`` and a pointer to
      ``/admin/collections/repair`` so the operator can act.
    * Returns shape: ``[{"collection": str, "actual_dim": int, "expected_dim": int}]``.
    """
    mismatches: list[dict[str, Any]] = []
    for c in client.list_collections():
        name = _collection_name(c) or "<unknown>"
        actual = _probe_collection_dim(c)
        if actual is None:
            # Empty/unknown — don't report.
            continue
        if actual != expected_dim:
            mismatches.append(
                {"collection": name, "actual_dim": actual, "expected_dim": expected_dim}
            )
            _startup_logger.error(
                "embedding_dim_mismatch: collection=%r actual=%d expected=%d — "
                "run POST /admin/collections/repair to re-ingest under the current embedder",
                name, actual, expected_dim,
            )
    return mismatches


def run_startup_dim_check() -> list[dict[str, Any]]:
    """Iterate Chroma collections at boot; report dim mismatches.

    The collection layer can silently trap old embeddings after a model
    swap — the embedder produces 768-dim vectors but the collection was
    initialised at 384.  CI never catches this (empty collections start
    life without a dim); prod surfaces it as opaque add/query errors.

    This check runs in the lifespan ``run_in_executor`` and MUST NOT
    raise: any failure degrades to an info log and returns ``[]``.
    Soft-fail semantics are deliberate — hard-failing would lock the
    operator out of the ``/admin/collections/repair`` endpoint the
    mismatch log message points to.
    """
    try:
        # Look up validator through the package namespace so tests that
        # do ``patch.object(app.startup, "validate_collection_dimensions", ...)``
        # can intercept the call.  (A same-module bare name would resolve
        # before the patch applies.)
        import app.startup as _startup_pkg
        from app.deps import get_chroma
        from core.utils.embeddings import get_embedding_dim

        expected = int(get_embedding_dim())
        chroma = get_chroma()
        return _startup_pkg.validate_collection_dimensions(chroma, expected)
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        _startup_logger.info("startup dim check skipped (non-fatal): %s", exc)
        return []


# Measured 2026-09-21 across every non-empty collection on the personal stack:
# a stored chunk re-embedded by the serving model scores 0.999-1.000, while the
# same text through the other 768-dim model (nomic vs snowflake-arctic) scores
# -0.05 to 0.03. Same width, orthogonal spaces — which is why the dim check
# above cannot see a provider flip. 0.9 sits far from both.
_VECTOR_SPACE_MIN_SELF_SIM = 0.9
# A layout chunk re-embedded from its stored source header, instead of the
# title and body it was actually embedded from, scores 0.72-0.78 with the same
# model (finding fnd-53d7875f). That band is the false "degraded". A different
# model still scores about 0 on every string, so a pre-change row whose title
# is not recoverable is out of space only below this cutoff and unverifiable
# in the gap. It does not apply when the embedded text is known exactly.
_PRECHANGE_DRIFT_MAX = 0.5
# Measured 2026-10-06 on the Studio: the leading three chunks of ``coding`` were
# in-space while 984 of its 3,744 (26%) were not, and the probe said ok. Twelve
# chunks at evenly spaced offsets see a minority of that size; a collection
# whose sampled out-of-space share passes a tenth is reported even when the
# median is still in-space.
_VECTOR_SPACE_SAMPLE = 12
_VECTOR_SPACE_MAX_OUT_FRACTION = 0.1

_vector_space_snapshot: dict[str, Any] = {"status": "pending"}
# One Sentry event per streak of mismatch. The refresh loop re-probes every
# tick, and boot races the loop's first tick, so the mark is taken under the
# lock before the capture. An ok verdict clears it; unverified does not,
# because a down embedder is not evidence the index healed.
_vector_space_mismatch_alerted = False
_vector_space_alert_lock = threading.Lock()


def _cosine(a: Any, b: Any) -> float:
    import numpy as np

    va, vb = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    return float(va @ vb / denom) if denom else 0.0


def in_serving_space(stored: Any, fresh: Any) -> bool:
    """The boot probe's per-vector check: a stored vector is in the serving
    space when the serving embedder lands the same text back on it. Shared
    with the restamp mode of the managed re-embed job so "already in the
    serving space" means one thing everywhere."""
    return _cosine(stored, fresh) >= _VECTOR_SPACE_MIN_SELF_SIM


# Written by ingest onto every layout chunk. ``embed_form`` is ``body`` or
# ``title_body``; ``embed_title`` is present only when a title was prepended.
# Rows from before this marker have neither key.
EMBED_FORM = "embed_form"
EMBED_TITLE = "embed_title"
EMBED_FORM_BODY = "body"
EMBED_FORM_TITLE = "title_body"

# The line ``make_context_header`` writes, then the blank line ``_with_header``
# adds. The same shape ``core.retrieval.chunk_ids`` strips before hashing.
_STORED_HEADER = re.compile(r"\A(?:Source|Domain|Category): [^\n]*\n\n")

# element_type values a pre_chunked ingest stores. WikilinkEdge and
# EmailThreadEdge never reach Chroma.
_LAYOUT_ELEMENT_TYPES = frozenset({
    "Title", "NarrativeText", "ListItem", "Table", "Footer", "Header",
    "PageBreak", "MarkdownSection", "XLSXRow", "CSVRow", "EmailHeader",
    "EmailBody", "CodeFunction", "CodeClass", "CodeImport", "Image", "Other",
})
# Parsers that never supply a frontmatter title or an h1. Their embed text is
# the body alone, so a miss is a real space mismatch. MarkdownSection, and a
# docx Table that sits under a heading, can belong to a titled document.
_BODY_ONLY_ELEMENT_TYPES = frozenset({
    "Title", "NarrativeText", "ListItem", "Footer", "Header", "PageBreak",
    "Image", "XLSXRow", "CSVRow", "EmailHeader", "EmailBody",
    "CodeFunction", "CodeClass", "CodeImport", "Other",
})
_FIRST_CHUNK_INDEX = 0
_DOCX_SUFFIX = ".docx"
_PDF_SUFFIX = ".pdf"

_IN_SPACE = "in_space"
_OUT_OF_SPACE = "out_of_space"
_UNVERIFIABLE = "unverifiable"


def layout_embed_meta(title: str) -> dict[str, str]:
    """Metadata recording the text a layout chunk was embedded from.

    The stored document keeps its source header. The vector was computed from
    the title and the body when ``title`` is non-empty, and from the body
    alone otherwise. An empty title omits ``embed_title`` so the value is
    never an empty string.
    """
    if title:
        return {EMBED_FORM: EMBED_FORM_TITLE, EMBED_TITLE: title}
    return {EMBED_FORM: EMBED_FORM_BODY}


@dataclass(frozen=True)
class SpaceCheck:
    """Strings to re-embed, and whether a miss is decisive.

    ``exact`` means ``candidates`` is the text the chunk was embedded from.
    A pre-change layout row whose title is not on the chunk is not exact: a
    hit still proves it is in space, and a score in the same-model wrong-text
    band is unverifiable rather than a mismatch.
    """

    candidates: tuple[str, ...]
    exact: bool


def _layout_body(document: str) -> str:
    return _STORED_HEADER.sub("", document, count=1)


def _titled(title: str, body: str) -> str:
    return f"{title}\n\n{body}" if title else body


def _json_value(value: Any) -> Any:
    if not isinstance(value, str) or not value:
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _as_mapping(value: Any) -> dict[str, Any] | None:
    parsed = _json_value(value)
    return parsed if isinstance(parsed, dict) else None


def _cleaned_title(raw: Any) -> str:
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        return ""
    # Lazy: the probe must not import the ingest service at module load.
    from app.services.ingestion import _clean_title

    return _clean_title(str(raw))


def _h1(meta: dict[str, Any]) -> str:
    headers = _as_mapping(meta.get("headers")) or {}
    return _cleaned_title(headers.get("h1"))


def _filename_suffix(meta: dict[str, Any]) -> str:
    name = str(meta.get("filename") or "")
    dot = name.rfind(".")
    return name[dot:].lower() if dot >= 0 else ""


def _embedded_as_body_only(meta: dict[str, Any]) -> bool:
    """True when this pre-change row cannot have been embedded with a title."""
    element = meta.get("element_type")
    if element in _BODY_ONLY_ELEMENT_TYPES:
        return True
    if element != "Table":
        return False
    if _filename_suffix(meta) == _PDF_SUFFIX:
        return True
    heading = _json_value(meta.get("heading_path"))
    has_heading = isinstance(heading, list) and bool(heading)
    return "page_num" in meta and not has_heading


def _marked_layout_text(document: str, meta: dict[str, Any]) -> str | None:
    form = meta.get(EMBED_FORM)
    title = meta.get(EMBED_TITLE)
    has_title = isinstance(title, str) and bool(title)
    if form not in (EMBED_FORM_BODY, EMBED_FORM_TITLE) and not has_title:
        return None
    body = _layout_body(document)
    if form == EMBED_FORM_BODY:
        return body
    if isinstance(title, str) and title:
        return _titled(title, body)
    # ``title_body`` with the title itself missing: do not guess the body.
    return None


def _prechange_layout_check(document: str, meta: dict[str, Any]) -> SpaceCheck:
    body = _layout_body(document)
    if _embedded_as_body_only(meta):
        return SpaceCheck((body,), exact=True)

    frontmatter = _as_mapping(meta.get("frontmatter_json")) if "frontmatter_json" in meta else None
    if frontmatter is not None:
        title = _cleaned_title(frontmatter.get("title"))
        if title:
            return SpaceCheck((_titled(title, body),), exact=True)

    h1 = _h1(meta)
    # Docx has no frontmatter. The first section's h1 is the document title.
    if (
        _filename_suffix(meta) == _DOCX_SUFFIX
        and meta.get("element_type") == "MarkdownSection"
        and meta.get("chunk_index") == _FIRST_CHUNK_INDEX
        and h1
        and frontmatter is None
    ):
        return SpaceCheck((_titled(h1, body),), exact=True)

    candidates = [body]
    if h1:
        titled = _titled(h1, body)
        if titled not in candidates:
            candidates.append(titled)
    return SpaceCheck(tuple(candidates), exact=False)


def texts_for_space_check(document: str, metadata: Any) -> SpaceCheck:
    """The string or strings to re-embed when judging one stored chunk.

    A token chunk was embedded from its stored document. A layout chunk was
    embedded from its title and body, or the body alone, and the stored
    document wears a source header in front of that body.
    """
    meta = metadata if isinstance(metadata, dict) else {}
    marked = _marked_layout_text(document, meta)
    if marked is not None:
        return SpaceCheck((marked,), exact=True)
    if meta.get("element_type") not in _LAYOUT_ELEMENT_TYPES:
        return SpaceCheck((document,), exact=True)
    return _prechange_layout_check(document, meta)


def judge_vector_space(stored: Any, fresh: list[Any], *, exact: bool) -> tuple[str, float | None]:
    """Classify one stored vector against the vectors of its candidate texts.

    Returns ``(verdict, best_similarity)``. ``verdict`` is ``in_space``,
    ``out_of_space`` or ``unverifiable``. An exact row with no vector to
    compare is out of space, matching the restamp check's old rule. An
    inexact pre-change row in that position is unverifiable: a missing vector
    is not evidence of another model.
    """
    if stored is None or not fresh or any(vector is None for vector in fresh):
        return (_OUT_OF_SPACE if exact else _UNVERIFIABLE), None
    best = max(_cosine(stored, vector) for vector in fresh)
    if best >= _VECTOR_SPACE_MIN_SELF_SIM:
        return _IN_SPACE, best
    if exact or best < _PRECHANGE_DRIFT_MAX:
        return _OUT_OF_SPACE, best
    return _UNVERIFIABLE, best


def _sample_stored_chunks(collection: Any, sample: int) -> list[tuple[str, Any, dict[str, Any]]]:
    """Up to ``sample`` (document, embedding, metadata) triples at evenly spaced
    offsets, so a minority re-embedded by another model anywhere in the
    collection is as likely to be seen as one at the head. A collection no
    larger than the sample is read whole. Metadata is required to rebuild the
    text a layout chunk was embedded from; a row that carries none is judged
    on its stored document, as a token chunk is."""
    include = ["documents", "embeddings", "metadatas"]
    total = int(collection.count())
    if total == 0:
        return []
    if total <= sample:
        pages = [collection.get(limit=sample, include=include)]
    else:
        pages = [collection.get(limit=1, offset=i * total // sample, include=include) for i in range(sample)]
    pairs: list[tuple[str, Any, dict[str, Any]]] = []
    for got in pages:
        docs = got.get("documents") or []
        raw = got.get("embeddings")
        embs = list(raw) if raw is not None else []
        metas = got.get("metadatas")
        for i, (doc, emb) in enumerate(zip(docs, embs)):
            if not doc or emb is None:
                continue
            meta = metas[i] if metas is not None and i < len(metas) and isinstance(metas[i], dict) else {}
            pairs.append((doc, emb, meta))
    return pairs


def _collection_mismatched(report: dict[str, Any]) -> bool:
    judged = report["sampled"] - report["unverifiable"]
    if not judged:
        return False
    median = report["median_self_similarity"]
    fraction = report["fraction"]
    if median is not None and median < _VECTOR_SPACE_MIN_SELF_SIM:
        return True
    return fraction is not None and fraction > _VECTOR_SPACE_MAX_OUT_FRACTION


def probe_vector_space(client: Any, embed: Any, sample: int = _VECTOR_SPACE_SAMPLE) -> dict[str, Any]:
    """Re-embed stored chunks sampled across each collection with the serving
    embedder and require they land back on their own stored vectors.

    This checks the invariant that the per-chunk ``embedding_model`` stamp and
    the ONNX revision pin only assert: that queries and documents share one
    vector space. The stamps cannot be trusted for it — chunks written before
    ``serving_embedding_model`` existed record the ONNX config name even when
    Quenchforge produced the vector.

    Layout chunks are scored against the text they were embedded from (the
    document title and body, or the body alone), not against the stored
    document, which wears a source header. A pre-change layout row with no
    marker is recognised by ``element_type``. When its title can be rebuilt it
    is checked; when it cannot, a same-model score in the wrong-text band is
    ``unverifiable`` and is left out of the out-of-space fraction. It is never
    counted as in space without a hit. A different model still scores about 0
    and is out of space.

    A collection is mismatched when the median self-similarity of its judged
    chunks is under the floor (the whole index was built by another model) or
    when more than ``_VECTOR_SPACE_MAX_OUT_FRACTION`` of those judged chunks
    are out of space. Each collection reports ``sampled``, ``out_of_space``,
    ``unverifiable``, ``fraction`` and the median; the totals roll up.
    """
    import statistics

    collections: list[dict[str, Any]] = []
    for c in client.list_collections():
        name = _collection_name(c) or "<unknown>"
        try:
            # Keyword-only: app.deps' _EmbeddingAwareClient takes **kwargs, so a
            # positional name raised, was swallowed, and left every collection
            # unprobed — the check reported "unverified" forever.
            pairs = _sample_stored_chunks(client.get_collection(name=name), sample)
        except Exception as exc:
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error("app.startup.invariants.probe_vector_space", exc)
            continue
        if not pairs:
            continue
        plans = [texts_for_space_check(doc, meta) for doc, _, meta in pairs]
        flat: list[str] = []
        spans: list[tuple[int, int]] = []
        for plan in plans:
            start = len(flat)
            flat.extend(plan.candidates)
            spans.append((start, len(flat)))
        fresh = list(embed(flat))
        out_of_space = 0
        unverifiable = 0
        sims: list[float] = []
        for plan, (start, end), (_, stored, _) in zip(plans, spans, pairs):
            verdict, sim = judge_vector_space(stored, fresh[start:end], exact=plan.exact)
            if verdict == _UNVERIFIABLE:
                unverifiable += 1
                continue
            if verdict == _OUT_OF_SPACE:
                out_of_space += 1
            if sim is not None:
                sims.append(sim)
        judged = len(pairs) - unverifiable
        report: dict[str, Any] = {
            "collection": name,
            "sampled": len(pairs),
            "out_of_space": out_of_space,
            "unverifiable": unverifiable,
            "fraction": round(out_of_space / judged, 3) if judged else None,
            "median_self_similarity": round(statistics.median(sims), 3) if sims else None,
        }
        collections.append(report)
    if not collections:
        return {"status": "unverified", "reason": "no stored chunks to sample", "collections_checked": 0}
    judged_reports = [r for r in collections if r["sampled"] != r["unverifiable"]]
    if not judged_reports:
        return {
            "status": "unverified",
            "reason": "no stored chunks could be checked against their embedded text",
            "collections_checked": 0,
            "sampled": sum(r["sampled"] for r in collections),
            "out_of_space": 0,
            "unverifiable": sum(r["unverifiable"] for r in collections),
            "collections": collections,
        }
    mismatched = [r for r in judged_reports if _collection_mismatched(r)]
    fractions = [r["fraction"] for r in judged_reports if r["fraction"] is not None]
    return {
        "status": "mismatch" if mismatched else "ok",
        "collections_checked": len(judged_reports),
        "sampled": sum(r["sampled"] for r in collections),
        "out_of_space": sum(r["out_of_space"] for r in collections),
        "unverifiable": sum(r["unverifiable"] for r in collections),
        "max_fraction": max(fractions) if fractions else 0.0,
        "mismatched": mismatched,
        "collections": collections,
    }


def _collection_metadata(c: Any) -> dict[str, Any]:
    if isinstance(c, dict):
        md = c.get("metadata")
    else:
        md = getattr(c, "metadata", None)
    return md if isinstance(md, dict) else {}


def _record_stored_models(client: Any) -> list[str]:
    """Hand the embedding model(s) the collections record to the config check.

    Chroma collection metadata rarely carries ``embedding_model``; when no
    collection does, the list is empty and the config check compares against
    the served model instead (its ``compared_against`` says so). The per-chunk
    stamp is deliberately not consulted: chunks written before the serving-model
    stamp existed name the ONNX config model whichever leg produced the vector.
    """
    from core.utils.embeddings import set_recorded_embedding_models

    models = sorted({
        str(md["embedding_model"])
        for md in (_collection_metadata(c) for c in client.list_collections())
        if md.get("embedding_model")
    })
    set_recorded_embedding_models(models)
    return models


_warned_embed_conflicts: tuple[str, ...] | None = None


def warn_embed_config_mismatch() -> dict[str, Any] | None:
    """Log a WARNING when EMBEDDING_MODEL, the served embed model and the stored
    vector space disagree. Logged once per distinct set of conflicts, so the
    refresh tick does not repeat it. Never raises."""
    global _warned_embed_conflicts
    try:
        from core.utils.embeddings import embed_config_mismatch

        mismatch = embed_config_mismatch()
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("app.startup.invariants.embed_config_mismatch", exc)
        return None
    if mismatch is None:
        _warned_embed_conflicts = None
        return None
    conflicts = tuple(mismatch["conflicts"])
    if conflicts != _warned_embed_conflicts:
        _warned_embed_conflicts = conflicts
        _startup_logger.warning(
            "embed_config_mismatch: %s (compared against %s). Retrieval embeds queries "
            "with the served model; set EMBEDDING_MODEL to the model the collections were "
            "indexed with.",
            "; ".join(conflicts), mismatch["compared_against"],
        )
    return mismatch


def _mismatch_collection_names(mismatched: Any) -> list[str]:
    if not isinstance(mismatched, list):
        return []
    names: list[str] = []
    for item in mismatched:
        if isinstance(item, dict):
            name = item.get("collection")
        else:
            name = item
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _emit_vector_space_mismatch(result: dict[str, Any]) -> None:
    """One explicit Sentry event for a vector-space mismatch.

    LoggingIntegration keeps ``event_level=None``, so the ERROR log from the
    probe never becomes an issue. This capture is the issue. It does not
    change that integration.
    """
    import sentry_sdk

    mismatched = result.get("mismatched")
    names = _mismatch_collection_names(mismatched)
    tags = {"embedding_vector_space": "mismatch"}
    if names:
        # Tag values are strings and Sentry caps them at 200 characters.
        # The structured list lives on the context.
        tags["mismatched_collections"] = ",".join(names)[:200]
    sentry_sdk.capture_message(
        "embedding_vector_space_mismatch",
        level="error",
        tags=tags,
        contexts={
            "embedding_vector_space": {
                "mismatched": mismatched if isinstance(mismatched, list) else [],
                "collections_checked": result.get("collections_checked"),
                "max_fraction": result.get("max_fraction"),
            },
        },
    )


def _note_vector_space_transition(result: dict[str, Any]) -> None:
    """Capture on the edge into mismatch, and again only after a later ok.

    A missing or uninitialised SDK must not raise. A failed capture leaves
    the latch clear so the next tick can retry; a successful one holds it
    so consecutive mismatch ticks stay silent.
    """
    global _vector_space_mismatch_alerted
    status = result.get("status")
    with _vector_space_alert_lock:
        if status == "ok":
            _vector_space_mismatch_alerted = False
            return
        if status != "mismatch" or _vector_space_mismatch_alerted:
            return
        # Claim the transition before emitting so the boot probe and the
        # loop's first tick, which overlap, cannot both capture.
        _vector_space_mismatch_alerted = True
    try:
        _emit_vector_space_mismatch(result)
    except Exception as exc:
        with _vector_space_alert_lock:
            _vector_space_mismatch_alerted = False
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("app.startup.invariants.vector_space_mismatch", exc)


def run_startup_vector_space_check() -> dict[str, Any]:
    """Vector-space check, run at boot and on every ``refresh_invariants_loop``
    tick; soft-fail like ``run_startup_dim_check``.

    A mismatch means retrieval compares queries against documents from another
    model and returns near-noise with no error anywhere — the failure a flip of
    ``EMBEDDINGS_PROVIDER`` would cause on an index built under the other leg.
    An embedder that cannot run (daemon down at boot) is "unverified", not a
    mismatch, and the next tick replaces that verdict. ``checked_at`` dates the
    result so a ``/health`` reader can tell a fresh verdict from a stale one.

    It runs in an executor thread, outside any request, so it binds its own
    request id: the model server logs it and ``job.finished`` carries it.
    """
    from core.telemetry_kit.estate_telemetry import job
    from core.utils.tracing import background_request_id

    with background_request_id(), job("vector_space_check"):
        return _vector_space_check()


def _vector_space_check() -> dict[str, Any]:
    global _vector_space_snapshot
    from datetime import datetime, timezone

    try:
        from app.deps import get_chroma

        _record_stored_models(get_chroma())
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("app.startup.invariants.recorded_models", exc)
    warn_embed_config_mismatch()

    try:
        from app.deps import get_chroma
        from core.utils.embeddings import get_embedding_function

        embed = get_embedding_function()
        if embed is None:
            result: dict[str, Any] = {"status": "unverified", "reason": "server-side embedding"}
        else:
            result = probe_vector_space(get_chroma(), embed)
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("app.startup.invariants.vector_space", exc)
        result = {"status": "unverified", "reason": str(exc)[:200]}
    if result.get("status") == "mismatch":
        _startup_logger.error(
            "embedding_vector_space_mismatch: %s — the serving embedder does not reproduce "
            "the stored vectors; queries are being compared across two models. Restore the "
            "embedder the index was built with, or re-embed.",
            result.get("mismatched"),
        )
    result["checked_at"] = datetime.now(tz=timezone.utc).isoformat()
    _vector_space_snapshot = result
    _note_vector_space_transition(result)
    return result


def get_vector_space_snapshot() -> dict[str, Any]:
    return dict(_vector_space_snapshot)


def _probe_nli() -> dict[str, Any]:
    """Probe: is the NLI model loaded?  (Task 14: replaces silent swallow
    in ``core.utils.nli.warmup``.)"""
    try:
        from core.utils import nli
        loaded = bool(getattr(nli, "_MODEL_LOADED", False))
        return {"nli_model_loaded": loaded}
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        return {"nli_model_loaded": False, "nli_error": str(exc)}


def _probe_internal_modules() -> dict[str, Any]:
    """Probe: which internal-only bootstrap modules loaded at startup?

    Tells operators — via ``/health.invariants.internal_modules`` —
    whether the running server is the internal build (Pro/Enterprise
    plus trading/boardroom) or the public build. A partial result
    (some True, some False) indicates a **build regression**: an
    internal-only module went missing between the build and the run.
    """
    try:
        from app.internal_modules import snapshot
        return {"internal_modules": snapshot()}
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        return {"internal_modules": {}, "internal_modules_error": str(exc)}


def _probe_swallowed_errors(redis: Any) -> dict[str, Any]:
    """Probe: count of swallowed exceptions per module in the last hour.

    Exposed at ``/health.invariants.swallowed_errors_last_hour`` as a
    ``{module: count}`` dict. A rising count on a specific module
    ("ingestion.ai_categorize" spikes to 500/hr) is the visible signal
    that a silent-degradation class is actually firing — the whole
    point of ``log_swallowed_error``. Dashboards can alert on
    module-specific thresholds.
    """
    try:
        from core.utils.swallowed import swallowed_error_counts
        return {"swallowed_errors_last_hour": swallowed_error_counts(redis)}
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        return {"swallowed_errors_last_hour": {}, "swallowed_errors_error": str(exc)}


def healthy_from(snapshot: dict[str, Any]) -> bool:
    """The criticality gate: NLI load failure is the only hard invariant.

    Single source of truth for the ``healthy_invariants`` rule, shared by
    ``run_invariants`` (the background-refreshed snapshot) and
    ``app.routers.health._invariants_snapshot`` (which recomputes this on
    every ``/health`` rebuild against the live ``nli_model_loaded`` probe,
    so a snapshot frozen mid-refresh can't pin the gate stale for the rest
    of the ``INVARIANTS_REFRESH_S`` cadence).

    ``fact_orphans`` is deliberately not part of this gate. A non-zero count
    is surfaced as ``invariant_warnings`` and /health status "degraded".
    """
    return bool(snapshot.get("nli_model_loaded"))


def fact_orphan_count(value: Any) -> int:
    """Coerce a fact_orphans probe value. Missing or non-numeric is 0.

    ``-1`` (the probe-failed sentinel) is preserved so callers can tell a
    failed probe from a clean graph. Booleans are not counts.
    """
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def fact_orphan_warnings(value: Any) -> list[dict[str, Any]]:
    """Warning entries for a positive fact-orphan count. Empty otherwise.

    The cleanup command is the operator remediation. A zero count and the
    ``-1`` probe-failure sentinel produce no warning; the failure is already
    on ``errors``.
    """
    count = fact_orphan_count(value)
    if count <= 0:
        return []
    from scripts.cleanup_fact_orphans import APPLY_COMMAND
    return [{"code": "fact_orphans", "count": count, "cleanup": APPLY_COMMAND}]


def run_invariants(chroma: Any, redis: Any, neo4j: Any) -> dict[str, Any]:
    """Build a snapshot of observable invariants.

    Critical invariants (flip ``healthy_invariants`` to False when violated):
        * ``nli_model_loaded`` must be True.

    Non-critical (reported for dashboards, don't flip healthy_invariants):
        * ``collections_empty`` — empty built-in collections whose domain has
          an entitled writer or a connected source. A taxonomy collection
          with neither is not listed.
        * ``verification_report_orphans`` — historical data can't be
          backfilled; the migration (m0001) already ran.  New orphans would
          indicate a writer regression but we don't 503 on them here.
        * ``fact_orphans`` — :Fact nodes with no inbound :HAS_FACT edge.
          A count above 0 adds an ``invariant_warnings`` entry naming
          ``python -m scripts.cleanup_fact_orphans --apply``. It does not
          flip ``healthy_invariants`` (existing graphs already hold orphans).
          /health turns status to "degraded" while the count is non-zero.

    Returns a dict that is always JSON-serializable and never raises.
    """
    snapshot: dict[str, Any] = {"errors": []}

    try:
        snapshot.update(_probe_chroma(chroma, neo4j))
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        logger.warning("chroma invariant probe failed: %s", exc)
        snapshot["errors"].append(f"chroma: {exc}")
        snapshot["collections_empty"] = []

    try:
        snapshot.update(_probe_neo4j(neo4j))
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        logger.warning("neo4j invariant probe failed: %s", exc)
        snapshot["errors"].append(f"neo4j: {exc}")
        snapshot["verification_report_orphans"] = -1

    try:
        snapshot.update(_probe_fact_orphans(neo4j))
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        logger.warning("fact orphan invariant probe failed: %s", exc)
        snapshot["errors"].append(f"fact_orphans: {exc}")
        snapshot["fact_orphans"] = -1

    # Store-divergence sample (CL-12). WARN-ONLY — deliberately not part of the
    # healthy_invariants gate in Phase 0 (flip to gating after a soak).
    try:
        snapshot.update(_probe_divergence(chroma, neo4j))
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        logger.warning("divergence invariant probe failed: %s", exc)
        snapshot["errors"].append(f"divergence: {exc}")
        snapshot["two_store_residual"] = -1
        snapshot["vector_visible_archived"] = -1

    # CL-1 — surface whether the connector ingest sink is wired. A silent wiring
    # failure (main.py logs-and-continues) previously left connector polling dead
    # with no observable signal (polled=N, ingested=0). WARN-ONLY.
    try:
        from core.ingest.sources.ingest_sink import get_source_ingest_fn
        snapshot["source_ingest_fn_wired"] = get_source_ingest_fn() is not None
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        snapshot["source_ingest_fn_wired"] = False

    try:
        snapshot.update(_probe_nli())
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        logger.warning("nli invariant probe failed: %s", exc)
        snapshot["errors"].append(f"nli: {exc}")
        snapshot["nli_model_loaded"] = False

    try:
        snapshot.update(_probe_internal_modules())
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        logger.warning("internal_modules invariant probe failed: %s", exc)
        snapshot["errors"].append(f"internal_modules: {exc}")
        snapshot["internal_modules"] = {}

    try:
        snapshot.update(_probe_swallowed_errors(redis))
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error('app.startup.invariants', exc)
        logger.warning("swallowed_errors invariant probe failed: %s", exc)
        snapshot["errors"].append(f"swallowed_errors: {exc}")
        snapshot["swallowed_errors_last_hour"] = {}

    # Criticality gate — /health uses this to choose HTTP status.
    # fact_orphans stays out of the gate; a positive count is a warning.
    snapshot["healthy_invariants"] = healthy_from(snapshot)
    snapshot["invariant_warnings"] = fact_orphan_warnings(snapshot.get("fact_orphans", 0))
    return snapshot


# ---------------------------------------------------------------------------
# Task 5 — run_invariants() off the /health request path.
#
# The divergence probe above samples 200 artifacts and (post-batching) issues
# one Chroma get() per collection on every call. Run inline on every /health
# rebuild that was still 1,317 rebuilds/day driving it. A background task
# (started from the app lifespan, see app/main.py) refreshes the snapshot on
# its own INVARIANTS_REFRESH_S cadence; /health serves the last snapshot plus
# its computed_at, reporting {"status": "pending"} before the first refresh.
# ---------------------------------------------------------------------------

_cache: dict[str, Any] | None = None
_cache_computed_at: str | None = None


def get_invariants_snapshot() -> dict[str, Any]:
    """The last background-refreshed run_invariants() snapshot.

    Returns ``{"status": "pending"}`` until refresh_invariants_snapshot()
    has completed at least once (e.g. immediately after boot).
    """
    if _cache is None:
        return {"status": "pending"}
    snap = dict(_cache)
    snap["computed_at"] = _cache_computed_at
    return snap


def refresh_invariants_snapshot(chroma: Any, redis: Any, neo4j: Any) -> dict[str, Any]:
    """Compute run_invariants() and cache it with a computed_at timestamp."""
    global _cache, _cache_computed_at
    from datetime import datetime, timezone

    _cache = run_invariants(chroma, redis, neo4j)
    _cache_computed_at = datetime.now(tz=timezone.utc).isoformat()
    return get_invariants_snapshot()


async def refresh_invariants_loop() -> None:
    """Background refresh of the divergence-heavy run_invariants() snapshot.

    Started from the lifespan next to the BM25 warm-up (app/main.py). Runs
    an initial refresh immediately, then every INVARIANTS_REFRESH_S —
    decoupling the sampled-artifact / batched-Chroma-get divergence probe
    from the ~1,300/day /health rebuild cadence that used to trigger it
    inline. Never raises out: a failed refresh just leaves the previous
    snapshot (or the pending state) in place until the next tick.

    Each tick also re-runs the vector-space probe, so its verdict tracks the
    embedder and the index rather than freezing at whatever boot saw.
    """
    while True:
        try:
            neo4j_driver = get_neo4j()
            if neo4j_driver is not None:
                # Lightweight mode (no Neo4j) has nothing to sample — /health's
                # own lightweight-mode branch builds its snapshot inline.
                chroma = get_chroma()
                redis_client = get_redis()
                await asyncio.to_thread(
                    refresh_invariants_snapshot, chroma, redis_client, neo4j_driver,
                )
            await asyncio.to_thread(run_startup_vector_space_check)
            await asyncio.sleep(INVARIANTS_REFRESH_S)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error("app.startup.invariants.refresh_loop", exc)
            await asyncio.sleep(INVARIANTS_REFRESH_S)
