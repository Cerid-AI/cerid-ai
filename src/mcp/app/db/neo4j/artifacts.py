# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Neo4j artifact CRUD operations."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import sentry_sdk

import config
from core.utils.time import utcnow_iso

logger = logging.getLogger("ai-companion.graph")


# A writer no ingest vouched for: an unstamped caller, a node recovered from
# Chroma, or a node from before ``writers``. It is never a sole writer.
UNKNOWN_WRITER = "?"


def create_artifact(
    driver,
    artifact_id: str,
    filename: str,
    domain: str,
    keywords_json: str,
    summary: str,
    chunk_count: int,
    chunk_ids_json: str,
    content_hash: str = "",
    sub_category: str = "",
    tags_json: str = "[]",
    quality_score: float = 0.5,
    client_source: str = "",
    external_id: str = "",
    source_kind: str = "",
    writer: str | None = None,
    permanode_id: str | None = None,
    reference_state: str | None = None,
    sensitivity: str | None = None,
) -> str:
    """Create an Artifact node and link it to its Domain (and optionally SubCategory/Tags).

    ``permanode_id`` (with its ``reference_state`` and ``sensitivity``) is
    set in the same transaction that creates the node, so the
    ``artifact_permanode_id_unique`` constraint refuses a second artifact for
    one id before anything commits. A matched node keeps an id it already
    holds.

    ``writer`` is recorded in ``writers`` in the same transaction, on create
    and on a match. None records ``client_source``; a caller that cannot
    vouch for who wrote the content (recovery from Chroma) passes
    ``UNKNOWN_WRITER``.

    ``external_id`` + ``source_kind`` (AF-052) record the stable external
    identifier a connector assigned to this artifact (Apple Notes id, Mail
    Message-ID, …) alongside the connector kind that issued it. They are
    reserved for external captures — distinct from ``source_id`` (a :Source
    UUID) — and are the key :func:`find_artifact_by_external_id` matches on so
    a re-ingest of the same external item edits in place instead of creating a
    second artifact. Empty strings are the migration-safe default: artifacts
    predating this field carry no ``external_id`` property and never collide.
    """
    sub_cat = sub_category or config.DEFAULT_SUB_CATEGORY
    now = utcnow_iso()

    with driver.session() as session:
        return session.execute_write(
            _create_artifact_tx,
            artifact_id=artifact_id,
            filename=filename,
            domain=domain,
            sub_cat=sub_cat,
            tags_json=tags_json,
            keywords_json=keywords_json,
            summary=summary,
            chunk_count=chunk_count,
            chunk_ids_json=chunk_ids_json,
            content_hash=content_hash,
            quality_score=quality_score,
            client_source=client_source,
            external_id=external_id or "",
            source_kind=source_kind or "",
            writer=(client_source or UNKNOWN_WRITER) if writer is None else (writer or UNKNOWN_WRITER),
            now=now,
            permanode_id=permanode_id or None,
            reference_state=(reference_state or None) if permanode_id else None,
            sensitivity=(sensitivity or None) if permanode_id else None,
        )


def _create_artifact_tx(
    tx,
    *,
    artifact_id: str,
    filename: str,
    domain: str,
    sub_cat: str,
    tags_json: str,
    keywords_json: str,
    summary: str,
    chunk_count: int,
    chunk_ids_json: str,
    content_hash: str,
    quality_score: float,
    client_source: str,
    external_id: str,
    source_kind: str,
    writer: str,
    now: str,
    permanode_id: str | None = None,
    reference_state: str | None = None,
    sensitivity: str | None = None,
) -> str:
    """``create_artifact``'s managed-transaction body — see :func:`create_artifact`.

    Runs as ``session.execute_write(_create_artifact_tx, ...)`` so the neo4j
    driver retries the whole transaction (with backoff) on a
    ``TransientError`` — the ``UNWIND $tags ... MERGE (t:Tag)`` statement
    below takes write locks on shared ``Tag`` nodes and can deadlock against
    the re-categorisation ``DELETE`` in ``app/db/neo4j/taxonomy.py``.
    """
    result = tx.run(
        """
        MERGE (d:Domain {name: $domain})
        // MERGE (not CREATE) on the content-addressed id makes ingest
        // idempotent + concurrency-safe: a racing/replayed ingest of
        // identical content MATCHES the existing node (no a.id-UNIQUE
        // violation, so no rollback that would delete the other ingest's
        // upserted chunks). Neo4j locks on the id constraint during MERGE.
        MERGE (a:Artifact {id: $artifact_id})
        ON CREATE SET a += {
            filename: $filename,
            domain: $domain,
            sub_category: $sub_category,
            tags: $tags_json,
            keywords: $keywords_json,
            summary: $summary,
            chunk_count: $chunk_count,
            chunk_ids: $chunk_ids_json,
            content_hash: $content_hash,
            quality_score: $quality_score,
            client_source: $client_source,
            writers: [$writer],
            ingested_at: $ingested_at,
            updated_at: $ingested_at
        },
            a.permanode_id = $permanode_id,
            a.reference_state = $reference_state,
            a.sensitivity = $sensitivity
        ON MATCH SET
            a.updated_at = $ingested_at,
            a.chunk_count = $chunk_count,
            a.chunk_ids = $chunk_ids_json,
            a.writers = CASE WHEN $writer IN coalesce(a.writers, [$unknown])
                THEN coalesce(a.writers, [$unknown])
                ELSE coalesce(a.writers, [$unknown]) + $writer END,
            a.permanode_id = coalesce(a.permanode_id, $permanode_id),
            a.reference_state = coalesce(a.reference_state, $reference_state),
            a.sensitivity = coalesce(a.sensitivity, $sensitivity)
        // external_id / source_kind land on both create and match: a
        // content-addressed node first written by a filename/upload path
        // (no external_id) must still gain the identifier when the same
        // content later arrives from a connector. COALESCE keeps a
        // previously-set value from being wiped by an empty re-delivery.
        SET a.external_id = CASE WHEN $external_id <> '' THEN $external_id ELSE a.external_id END,
            a.source_kind = CASE WHEN $source_kind <> '' THEN $source_kind ELSE a.source_kind END
        MERGE (a)-[:BELONGS_TO]->(d)
        RETURN a.id AS id
        """,
        artifact_id=artifact_id,
        filename=filename,
        domain=domain,
        sub_category=sub_cat,
        tags_json=tags_json,
        keywords_json=keywords_json,
        summary=summary,
        chunk_count=chunk_count,
        chunk_ids_json=chunk_ids_json,
        content_hash=content_hash,
        quality_score=quality_score,
        client_source=client_source,
        external_id=external_id,
        source_kind=source_kind,
        writer=writer,
        unknown=UNKNOWN_WRITER,
        ingested_at=now,
        permanode_id=permanode_id,
        reference_state=reference_state,
        sensitivity=sensitivity,
    )
    record = result.single()
    aid = record["id"] if record else artifact_id

    # Link to SubCategory node
    sc_name = f"{domain}/{sub_cat}"
    tx.run(
        "MATCH (a:Artifact {id: $aid}), (sc:SubCategory {name: $sc_name}) "
        "MERGE (a)-[:CATEGORIZED_AS]->(sc)",
        aid=aid,
        sc_name=sc_name,
    )

    # Link to Tag nodes (batched — single query for all tags). Sorted so
    # concurrent writers acquire :Tag locks in the same order — an
    # unsorted UNWIND order is what let this statement deadlock against
    # the re-categorisation DELETE in taxonomy.py.
    try:
        tag_list = json.loads(tags_json) if tags_json else []
    except (json.JSONDecodeError, TypeError):
        tag_list = []
    clean_tags = sorted(t.strip().lower() for t in tag_list if t.strip())
    if clean_tags:
        tx.run(
            "UNWIND $tags AS tag_name "
            "MERGE (t:Tag {name: tag_name}) "
            "ON CREATE SET t.created_at = $now, t.usage_count = 1 "
            "ON MATCH SET t.usage_count = t.usage_count + 1 "
            "WITH t "
            "MATCH (a:Artifact {id: $aid}) "
            "MERGE (a)-[:TAGGED_WITH]->(t)",
            tags=clean_tags,
            aid=aid,
            now=now,
        )

    return aid


def set_artifact_properties(
    driver,
    artifact_id: str,
    properties: dict[str, Any],
) -> int:
    """Set arbitrary Neo4j properties on an existing Artifact node.

    RAG Cycle C2.2 — used by the ingestion service to land frontmatter
    fields (``status``, ``cssclass``, ``source``, ``cerid_priority``,
    …) on the just-created Artifact node.  Property names are
    Neo4j-legal identifiers — the caller is responsible for sanitising
    user-supplied keys (the frontmatter parser allowlists reserved keys
    + ``cerid:`` prefix; the service layer rewrites ``cerid:foo`` to
    ``cerid_foo`` because Neo4j property names can't contain colons).

    Values that aren't Neo4j-native scalars (str/int/float/bool/None and
    lists thereof) are skipped — frontmatter ``aliases`` lists land as
    list-of-strings, which Neo4j supports natively as a property type.
    Returns the number of properties successfully written.
    """
    if not properties:
        return 0

    # Strip empty/None values — the caller's frontmatter pass may emit
    # None for keys the user intentionally cleared in YAML, and setting
    # ``a.status = null`` would actively delete an existing value.  We
    # don't want frontmatter omissions to wipe Artifact properties.
    clean: dict[str, Any] = {
        k: v for k, v in properties.items() if v is not None
    }
    if not clean:
        return 0

    with driver.session() as session:
        # Build the SET clause with parameterised values so the caller
        # never injects raw Cypher.  Property names go in the clause
        # text (which is why the helper relies on the allowlist
        # guarantee from the frontmatter parser); values are bound.
        set_clauses = ", ".join(f"a.{k} = $prop_{k}" for k in clean)
        params: dict[str, Any] = {"artifact_id": artifact_id}
        for k, v in clean.items():
            params[f"prop_{k}"] = v
        session.run(
            f"MATCH (a:Artifact {{id: $artifact_id}}) SET {set_clauses}",
            **params,
        )
    return len(clean)


# What a re-ingest needs to know about the artifact it updates, including its
# version history (forget phase 5, spec §7).
_REINGEST_FIELDS = (
    "RETURN a.id AS id, a.content_hash AS content_hash, a.chunk_ids AS chunk_ids, "
    "a.version AS version, a.versions AS versions, a.ingested_at AS ingested_at, "
    "a.source_path AS source_path, a.permanode_id AS permanode_id, "
    "a.reference_state AS reference_state, a.claim_id AS claim_id, a.cited_at AS cited_at, "
    "a.sensitivity AS sensitivity"
)

_REINGEST_KEYS = (
    "id", "content_hash", "chunk_ids", "version", "versions", "ingested_at", "source_path",
)
_CITATION_KEYS = ("permanode_id", "reference_state", "claim_id", "cited_at", "sensitivity")


def _record_get(record: Any, key: str) -> Any:
    getter = getattr(record, "get", None)
    if not callable(getter):
        return record[key]
    try:
        return getter(key, None)
    except TypeError:
        return getter(key)


_MISSING = object()


def _record_contains(record: Any, key: str) -> bool:
    """True when ``key`` is a field of the row, including a null field.

    A Neo4j record from the reingest query has every returned column. A
    mapping that omits a column is not that row: treating the omission as a
    null content hash rewrites a new document as a new version of another.
    """
    getter = getattr(record, "get", None)
    if callable(getter):
        try:
            return getter(key, _MISSING) is not _MISSING
        except TypeError:
            pass
    try:
        return key in record
    except TypeError:
        return False


def _reingest_record(record: Any) -> dict[str, Any] | None:
    if not record or any(not _record_contains(record, key) for key in _REINGEST_KEYS):
        return None
    row = {k: _record_get(record, k) for k in _REINGEST_KEYS}
    for key in _CITATION_KEYS:
        value = _record_get(record, key)
        if isinstance(value, str) and value:
            row[key] = value
    return row


def get_artifact_versions(driver, artifact_id: str) -> dict[str, Any] | None:
    """What version bookkeeping needs about an artifact (forget phase 5): its
    domain, current content hash, version history and source path."""
    with driver.session() as session:
        record = session.run(
            "MATCH (a:Artifact {id: $id}) "
            "OPTIONAL MATCH (a)-[:BELONGS_TO]->(d:Domain) "
            "RETURN a.id AS id, coalesce(d.name, a.domain) AS domain, a.content_hash AS content_hash, "
            "a.version AS version, a.versions AS versions, a.source_path AS source_path, "
            "a.chunk_ids AS chunk_ids LIMIT 1",
            id=artifact_id,
        ).single()
    return dict(record) if record else None


def find_artifact_by_filename(
    driver,
    filename: str,
    domain: str,
    *,
    any_path: bool = False,
) -> dict[str, Any] | None:
    """Find an existing artifact by filename and domain, among artifacts with no
    source path: a file known by its full path is matched by that path
    (:func:`find_artifact_by_source_path`), so two files that share a name in
    different folders stay two documents. ``any_path`` matches any artifact of
    that name, for a caller that knows no path."""
    path_clause = "" if any_path else "WHERE a.source_path IS NULL OR a.source_path = '' "
    with driver.session() as session:
        result = session.run(
            "MATCH (a:Artifact {filename: $filename, domain: $domain}) "
            + path_clause
            + _REINGEST_FIELDS + " ORDER BY a.ingested_at ASC LIMIT 1",
            filename=filename,
            domain=domain,
        )
        return _reingest_record(result.single())


def link_upload(driver, artifact_id: str, conversation_id: str, *, existing: bool) -> None:
    """A file uploaded in a chat (forget spec §6.6), so the chat's delete dialog
    can offer it. An edge, not a property: artifacts are content-addressed, so
    one file dropped in two chats is one artifact. ``existing`` marks content
    the knowledge base already held before this upload; the dialog does not
    check it by default."""
    with driver.session() as session:
        session.run(
            "MATCH (a:Artifact {id: $aid}) MERGE (c:Conversation {id: $cid}) "
            "MERGE (a)-[u:UPLOADED_IN]->(c) ON CREATE SET u.at = $now, u.existing = $existing",
            aid=artifact_id, cid=conversation_id, now=utcnow_iso(), existing=existing,
        )


def find_artifact_by_permanode_id(driver, permanode_id: str) -> dict[str, Any] | None:
    """The artifact that holds this permanode id, including a gone reference.

    One id maps to one artifact. The match is not limited to
    ``reference_state = current``: a file that is no longer current still
    holds the id, and a second offer must return that artifact.
    """
    if not permanode_id:
        return None
    with driver.session() as session:
        record = session.run(
            "MATCH (a:Artifact {permanode_id: $permanode_id}) "
            "RETURN a.id AS id, a.filename AS filename, a.domain AS domain, "
            "a.content_hash AS content_hash, a.reference_state AS reference_state "
            "ORDER BY a.ingested_at ASC LIMIT 1",
            permanode_id=permanode_id,
        ).single()
    if not record:
        return None
    return {
        "id": record["id"],
        "filename": record.get("filename") or "",
        "domain": record.get("domain") or "",
        "content_hash": record.get("content_hash") or "",
        "reference_state": record.get("reference_state") or "",
    }


def bind_permanode_id(driver, artifact_id: str, permanode_id: str) -> str | None:
    """Give the artifact ``permanode_id`` unless it already holds one, in one statement.

    Returns the id the artifact holds afterwards, or None when no node
    matched. Two racing binds cannot both win: the read and the write are one
    ``SET``, and the uniqueness constraint refuses an id another artifact holds.
    """
    with driver.session() as session:
        record = session.run(
            "MATCH (a:Artifact {id: $id}) "
            "SET a.permanode_id = coalesce(a.permanode_id, $pid) "
            "RETURN a.permanode_id AS permanode_id",
            id=artifact_id,
            pid=permanode_id,
        ).single()
    return str(record["permanode_id"]) if record else None


def get_artifact_citation(driver, artifact_id: str) -> dict[str, Any] | None:
    """The citation fields on one artifact: domain, permanode id, reference state."""
    if not artifact_id:
        return None
    with driver.session() as session:
        record = session.run(
            "MATCH (a:Artifact {id: $id}) "
            "OPTIONAL MATCH (a)-[:BELONGS_TO]->(d:Domain) "
            "RETURN a.id AS id, coalesce(d.name, a.domain) AS domain, "
            "a.permanode_id AS permanode_id, a.reference_state AS reference_state "
            "LIMIT 1",
            id=artifact_id,
        ).single()
    if not record:
        return None
    return {
        "id": record["id"],
        "domain": record.get("domain") or "",
        "permanode_id": record.get("permanode_id") or "",
        "reference_state": record.get("reference_state") or "",
    }


def find_artifact_by_source_path(driver, source_path: str, domain: str) -> dict[str, Any] | None:
    """Find the artifact a file at ``source_path`` was ingested as (spec §7:
    a document's identity is its source, never its basename alone)."""
    if not source_path:
        return None
    with driver.session() as session:
        result = session.run(
            "MATCH (a:Artifact {source_path: $source_path, domain: $domain}) "
            + _REINGEST_FIELDS + " ORDER BY a.ingested_at ASC LIMIT 1",
            source_path=source_path,
            domain=domain,
        )
        return _reingest_record(result.single())


def get_source_paths(driver, artifact_ids: list[str]) -> dict[str, str]:
    """``{artifact_id: source_path}`` for those of ``artifact_ids`` that record
    the file they were ingested from."""
    if not artifact_ids:
        return {}
    with driver.session() as session:
        result = session.run(
            "UNWIND $ids AS aid MATCH (a:Artifact {id: aid}) "
            "WHERE coalesce(a.source_path, '') <> '' "
            "RETURN a.id AS id, a.source_path AS source_path",
            ids=artifact_ids,
        )
        return {record["id"]: record["source_path"] for record in result}


def find_artifact_by_external_id(
    driver,
    source_kind: str,
    external_id: str,
) -> dict[str, Any] | None:
    """Find an existing artifact by its (source_kind, external_id) pair.

    AF-052 — the dedup key for external captures (Apple Notes/Mail/…). A
    connector re-ingesting the same external item (same ``external_id``, edited
    content) matches here so the ingest service routes it to the edit/update
    path instead of creating a second artifact. Returns the same shape as
    :func:`find_artifact_by_filename` so both re-ingest branches are
    interchangeable. Scoped by ``source_kind`` so two connectors can't collide
    on a shared external id. An empty ``external_id`` never matches (the
    property is unset on artifacts predating this field), keeping the read
    migration-safe.
    """
    if not external_id:
        return None
    with driver.session() as session:
        result = session.run(
            "MATCH (a:Artifact {source_kind: $source_kind, external_id: $external_id}) "
            + _REINGEST_FIELDS + " ORDER BY a.ingested_at ASC LIMIT 1",
            source_kind=source_kind or "",
            external_id=external_id,
        )
        return _reingest_record(result.single())


def update_artifact(
    driver,
    artifact_id: str,
    keywords_json: str,
    summary: str,
    chunk_count: int,
    chunk_ids_json: str,
    content_hash: str,
    quality_score: float | None = None,
) -> None:
    """Update an existing artifact's content fields on re-ingestion."""
    with driver.session() as session:
        query = """
            MATCH (a:Artifact {id: $artifact_id})
            SET a.keywords = $keywords_json,
                a.summary = $summary,
                a.chunk_count = $chunk_count,
                a.chunk_ids = $chunk_ids_json,
                a.content_hash = $content_hash,
                a.modified_at = $modified_at,
                a.updated_at = $modified_at
            """
        params: dict[str, Any] = {
            "artifact_id": artifact_id,
            "keywords_json": keywords_json,
            "summary": summary,
            "chunk_count": chunk_count,
            "chunk_ids_json": chunk_ids_json,
            "content_hash": content_hash,
            "modified_at": utcnow_iso(),
        }
        if quality_score is not None:
            query += ", a.quality_score = $quality_score"
            params["quality_score"] = quality_score
        session.run(query, **params)
    logger.info(f"Updated artifact {artifact_id[:8]} (re-ingestion)")


def get_artifact(driver, artifact_id: str) -> dict[str, Any] | None:
    """Fetch a single artifact by ID."""
    with driver.session() as session:
        result = session.run(
            "MATCH (a:Artifact {id: $artifact_id})-[:BELONGS_TO]->(d:Domain) "
            "RETURN a.id AS id, a.filename AS filename, a.domain AS domain, "
            "a.sub_category AS sub_category, a.tags AS tags, "
            "a.keywords AS keywords, a.summary AS summary, "
            "a.chunk_count AS chunk_count, a.chunk_ids AS chunk_ids, "
            "a.ingested_at AS ingested_at, a.recategorized_at AS recategorized_at, "
            "a.client_source AS client_source, a.writers AS writers, d.name AS domain_name",
            artifact_id=artifact_id,
        )
        record = result.single()
        if not record:
            return None
        return {
            "id": record["id"],
            "filename": record["filename"],
            "domain": record["domain_name"],
            "sub_category": record["sub_category"] or config.DEFAULT_SUB_CATEGORY,
            "tags": record["tags"] or "[]",
            "keywords": record["keywords"],
            "summary": record["summary"],
            "chunk_count": record["chunk_count"],
            "chunk_ids": record["chunk_ids"],
            "ingested_at": record["ingested_at"],
            "recategorized_at": record["recategorized_at"],
            "client_source": record["client_source"] or "",
            "writers": list(record["writers"] or []),
        }


def add_writer(driver, artifact_id: str, client: str) -> bool:
    """Record ``client`` among the consumers whose ingest landed on this artifact.

    The id is content-addressed, so a second consumer's identical text, a
    same-name re-ingest or a near duplicate lands on the first writer's node.
    A node from before ``writers`` starts from ``UNKNOWN_WRITER``, since who
    else wrote it then was never recorded, and an unstamped writer is
    ``UNKNOWN_WRITER``, never nobody.

    Returns whether a node took the writer. A node a sole writer has claimed
    for removal (``removal_pending``) takes none, and neither does a missing
    node; the caller decides what that ingest becomes.
    """
    with driver.session() as session:
        record = session.run(
            "MATCH (a:Artifact {id: $artifact_id}) "
            "WHERE a.removal_pending IS NULL "
            "WITH a, coalesce(a.writers, [$unknown]) AS known "
            "SET a.writers = CASE WHEN $writer IN known THEN known ELSE known + $writer END "
            "RETURN a.id AS id",
            artifact_id=artifact_id,
            writer=client or UNKNOWN_WRITER,
            unknown=UNKNOWN_WRITER,
        ).single()
    return record is not None


def claim_removal(driver, artifact_id: str, client: str) -> bool:
    """Mark the artifact as being removed by ``client``, only while ``client``
    is its one recorded writer. One statement: a writer added after this
    cannot be purged with it, because ``add_writer`` skips a claimed node."""
    if not client:
        return False
    with driver.session() as session:
        record = session.run(
            "MATCH (a:Artifact {id: $artifact_id}) "
            "WHERE a.writers = [$client] AND a.removal_pending IS NULL "
            "SET a.removal_pending = $client RETURN a.id AS id",
            artifact_id=artifact_id,
            client=client,
        ).single()
    return record is not None


def release_removal(driver, artifact_id: str, client: str) -> None:
    """Drop ``client``'s removal claim when the removal did not start."""
    with driver.session() as session:
        session.run(
            "MATCH (a:Artifact {id: $artifact_id}) WHERE a.removal_pending = $client "
            "REMOVE a.removal_pending",
            artifact_id=artifact_id,
            client=client,
        )


def list_artifacts(
    driver,
    domain: str | None = None,
    domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    sub_category: str | None = None,
    tag: str | None = None,
    client_source: str | None = None,
    since: str | None = None,
    min_quality: float | None = None,
    search: str | None = None,
    offset: int = 0,
    limit: int = 50,
    include_machine: bool = True,
    include_forgotten: bool = True,
) -> list[dict[str, Any]]:
    """List artifacts, optionally filtered by domain, sub_category, tag, client_source, date, quality, and a filename/summary substring.

    ``include_machine=False`` (UX-26) excludes machine-named artifacts —
    extracted memories, audit transcripts, test markers, and content-hash
    hex names — so a default Library view shows what the user chose to
    keep. Defaults to True so internal callers (curator, reindex loops,
    digests) keep seeing the full population.
    """
    base_query = "MATCH (a:Artifact)-[:BELONGS_TO]->(d:Domain) "
    conditions = []
    params: dict[str, Any] = {"limit": limit, "offset": offset}

    if not include_forgotten:
        # Moved to Trash by the forget engine: hidden everywhere until restored.
        conditions.append("NOT coalesce(a.archived_reason, '') STARTS WITH 'forget:'")
    if not include_machine:
        # coalesce: a null filename must be filtered as machine noise, not
        # dropped from BOTH views by null-propagation through NOT.
        conditions.append(
            "NOT (coalesce(a.filename, '') = '' "
            "OR a.filename STARTS WITH 'memory_' "
            "OR a.filename STARTS WITH 'audit-tr_' "
            "OR a.filename STARTS WITH 'e2e-marker-' "
            "OR a.filename STARTS WITH 'preservation-probe-' "
            "OR a.filename =~ '[0-9a-fA-F]{16,}')"
        )

    if domain:
        conditions.append("d.name = $domain")
        params["domain"] = domain
    if domains is not None:
        # A consumer's wall: only these domains, and none when it is empty.
        conditions.append("d.name IN $domains")
        params["domains"] = list(domains)
    if exclude_domains:
        conditions.append("NOT d.name IN $exclude_domains")
        params["exclude_domains"] = list(exclude_domains)
    if sub_category:
        conditions.append("a.sub_category = $sub_category")
        params["sub_category"] = sub_category
    if tag:
        # Join against Tag node
        base_query = (
            "MATCH (a:Artifact)-[:BELONGS_TO]->(d:Domain), "
            "(a)-[:TAGGED_WITH]->(t:Tag {name: $tag}) "
        )
        params["tag"] = tag.strip().lower()
    if client_source:
        conditions.append("a.client_source = $client_source")
        params["client_source"] = client_source
    if since:
        conditions.append("a.ingested_at >= $since")
        params["since"] = since
    if min_quality is not None:
        conditions.append("a.quality_score >= $min_quality")
        params["min_quality"] = min_quality
    if search:
        # Case-insensitive substring over filename + summary. Added
        # 2026-07-10: callers were already passing ?search= and FastAPI
        # silently dropped the unknown param — a filtered-delete loop
        # walked UNFILTERED pages as a result (the artifact-purge
        # incident). The param is now real.
        conditions.append(
            "(toLower(a.filename) CONTAINS toLower($search) "
            "OR toLower(coalesce(a.summary, '')) CONTAINS toLower($search))"
        )
        params["search"] = search

    if conditions:
        base_query += "WHERE " + " AND ".join(conditions) + " "

    base_query += (
        "RETURN a.id AS id, a.filename AS filename, a.domain AS domain, "
        "a.sub_category AS sub_category, a.tags AS tags, "
        "a.keywords AS keywords, a.summary AS summary, "
        "a.chunk_count AS chunk_count, a.chunk_ids AS chunk_ids, "
        "a.ingested_at AS ingested_at, a.recategorized_at AS recategorized_at, "
        "a.quality_score AS quality_score, a.client_source AS client_source, "
        "d.name AS domain_name "
        "ORDER BY a.ingested_at DESC SKIP $offset LIMIT $limit"
    )

    with driver.session() as session:
        result = session.run(base_query, **params)
        return [
            {
                "id": record["id"],
                "filename": record["filename"],
                "domain": record["domain_name"],
                "sub_category": record["sub_category"] or config.DEFAULT_SUB_CATEGORY,
                "tags": record["tags"] or "[]",
                "keywords": record["keywords"],
                "summary": record["summary"],
                "chunk_count": record["chunk_count"],
                "chunk_ids": record["chunk_ids"],
                "ingested_at": record["ingested_at"],
                "recategorized_at": record["recategorized_at"],
                "quality_score": record["quality_score"],
                "client_source": record["client_source"] or "",
            }
            for record in result
        ]


def count_artifacts(
    driver,
    domain: str | None = None,
    domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    sub_category: str | None = None,
    tag: str | None = None,
    client_source: str | None = None,
    since: str | None = None,
    min_quality: float | None = None,
    search: str | None = None,
    include_machine: bool = True,
    include_forgotten: bool = True,
) -> int:
    """Count artifacts matching the same filters as :func:`list_artifacts`,
    without materializing rows. Used wherever a caller needs a true total
    (e.g. dry-run reporting, pagination) instead of ``len(list_artifacts(...))``
    against a capped page, which under-reports once the result set exceeds
    the page's ``limit``.

    ``include_machine`` must mirror the list call it totals for — a count
    over a different population than the page recreates the mismatched-count
    class (UX-28).
    """
    base_query = "MATCH (a:Artifact)-[:BELONGS_TO]->(d:Domain) "
    conditions = []
    params: dict[str, Any] = {}

    if not include_forgotten:
        conditions.append("NOT coalesce(a.archived_reason, '') STARTS WITH 'forget:'")
    if not include_machine:
        conditions.append(
            "NOT (coalesce(a.filename, '') = '' "
            "OR a.filename STARTS WITH 'memory_' "
            "OR a.filename STARTS WITH 'audit-tr_' "
            "OR a.filename STARTS WITH 'e2e-marker-' "
            "OR a.filename STARTS WITH 'preservation-probe-' "
            "OR a.filename =~ '[0-9a-fA-F]{16,}')"
        )

    if domain:
        conditions.append("d.name = $domain")
        params["domain"] = domain
    if domains is not None:
        # A consumer's wall: only these domains, and none when it is empty.
        conditions.append("d.name IN $domains")
        params["domains"] = list(domains)
    if exclude_domains:
        conditions.append("NOT d.name IN $exclude_domains")
        params["exclude_domains"] = list(exclude_domains)
    if sub_category:
        conditions.append("a.sub_category = $sub_category")
        params["sub_category"] = sub_category
    if tag:
        base_query = (
            "MATCH (a:Artifact)-[:BELONGS_TO]->(d:Domain), "
            "(a)-[:TAGGED_WITH]->(t:Tag {name: $tag}) "
        )
        params["tag"] = tag.strip().lower()
    if client_source:
        conditions.append("a.client_source = $client_source")
        params["client_source"] = client_source
    if since:
        conditions.append("a.ingested_at >= $since")
        params["since"] = since
    if min_quality is not None:
        conditions.append("a.quality_score >= $min_quality")
        params["min_quality"] = min_quality
    if search:
        conditions.append(
            "(toLower(a.filename) CONTAINS toLower($search) "
            "OR toLower(coalesce(a.summary, '')) CONTAINS toLower($search))"
        )
        params["search"] = search

    if conditions:
        base_query += "WHERE " + " AND ".join(conditions) + " "
    base_query += "RETURN count(a) AS total"

    with driver.session() as session:
        row = session.run(base_query, **params).single()
        return int(row["total"]) if row and row["total"] is not None else 0


def list_duplicate_artifacts(driver) -> list[dict[str, Any]]:
    """Return artifacts that share a ``content_hash`` with at least one other
    artifact (exact duplicates), across all domains, in a single grouped
    aggregation.

    Replaces a per-domain ``list_artifacts(..., limit=10000)`` scan that
    pulled every artifact into memory just to find the few duplicates — this
    returns ONLY duplicate members. Each row carries the fields the duplicates
    view needs.
    """
    cypher = """
        MATCH (a:Artifact)
        WHERE a.content_hash IS NOT NULL AND a.content_hash <> ''
        WITH a.content_hash AS ch, collect(a) AS arts
        WHERE size(arts) >= 2
        UNWIND arts AS a
        RETURN ch AS content_hash, a.id AS id, a.filename AS filename,
               a.domain AS domain, a.summary AS summary,
               a.quality_score AS quality_score, a.ingested_at AS ingested_at,
               a.chunk_count AS chunk_count
        ORDER BY ch
    """
    with driver.session() as session:
        return [dict(r) for r in session.run(cypher).data()]


def domain_artifact_stats(driver) -> dict[str, dict[str, Any]]:
    """Per-domain artifact count, average quality, and truncated-summary
    (synopsis-candidate) count via a single grouped aggregation — replaces a
    per-domain 10k-row in-memory scan.

    The truncated-summary predicate mirrors
    ``core.agents.curator._is_truncated_summary`` exactly: empty / under 50
    chars / no terminal sentence punctuation (``.!?``). Keep the two in sync.
    """
    cypher = """
        MATCH (a:Artifact)
        WITH a.domain AS domain, trim(coalesce(a.summary, '')) AS s, a.quality_score AS q
        RETURN domain,
               count(*) AS artifacts,
               avg(q) AS avg_quality,
               sum(CASE WHEN s = '' OR size(s) < 50 OR NOT s =~ '(?s).*[.!?]'
                        THEN 1 ELSE 0 END) AS synopsis_candidates
    """
    out: dict[str, dict[str, Any]] = {}
    with driver.session() as session:
        for r in session.run(cypher).data():
            dom = r.get("domain") or "unknown"
            avg_q = r.get("avg_quality")
            out[dom] = {
                "artifacts": int(r.get("artifacts") or 0),
                "avg_quality": round(float(avg_q), 4) if avg_q is not None else 0.0,
                "synopsis_candidates": int(r.get("synopsis_candidates") or 0),
            }
    return out


def get_quality_scores(
    driver,
    artifact_ids: list[str],
) -> dict[str, float]:
    """Batch-fetch quality_score for artifact IDs. Returns {id: score}.

    Unscored artifacts default to 0.5 (neutral).
    """
    if not artifact_ids:
        return {}
    with driver.session() as session:
        result = session.run(
            "UNWIND $ids AS aid "
            "MATCH (a:Artifact {id: aid}) "
            "RETURN a.id AS id, a.quality_score AS score",
            ids=artifact_ids,
        )
        return {
            record["id"]: record["score"] if record["score"] is not None else 0.5
            for record in result
        }


def get_artifact_summaries(
    driver,
    artifact_ids: list[str],
) -> dict[str, str]:
    """Batch-fetch summary for artifact IDs. Returns {id: summary}."""
    if not artifact_ids:
        return {}
    with driver.session() as session:
        result = session.run(
            "UNWIND $ids AS aid "
            "MATCH (a:Artifact {id: aid}) "
            "RETURN a.id AS id, a.summary AS summary",
            ids=artifact_ids,
        )
        return {
            record["id"]: record["summary"]
            for record in result
            if record["summary"]
        }


def get_quality_and_summaries(
    driver,
    artifact_ids: list[str],
) -> tuple[dict[str, float], dict[str, str]]:
    """Batch-fetch quality_score AND summary in a single Cypher round-trip.

    Returns ``(scores_dict, summaries_dict)`` with the same semantics as
    :func:`get_quality_scores` and :func:`get_artifact_summaries`.
    """
    if not artifact_ids:
        return {}, {}
    with driver.session() as session:
        result = session.run(
            "UNWIND $ids AS aid "
            "MATCH (a:Artifact {id: aid}) "
            "RETURN a.id AS id, a.quality_score AS score, a.summary AS summary",
            ids=artifact_ids,
        )
        scores: dict[str, float] = {}
        summaries: dict[str, str] = {}
        for record in result:
            scores[record["id"]] = record["score"] if record["score"] is not None else 0.5
            if record["summary"]:
                summaries[record["id"]] = record["summary"]
        return scores, summaries


def update_artifact_summary(
    driver,
    artifact_id: str,
    summary: str,
) -> bool:
    """Update an artifact's summary text. Returns True if the artifact was found."""
    now = utcnow_iso()
    with driver.session() as session:
        result = session.run(
            "MATCH (a:Artifact {id: $aid}) "
            "SET a.summary = $summary, a.modified_at = $now, a.updated_at = $now "
            "RETURN a.id AS id",
            aid=artifact_id,
            summary=summary,
            now=now,
        )
        return result.single() is not None


def _parse_chunk_ids(raw: Any) -> list[str]:
    raw = raw or "[]"
    try:
        return json.loads(raw) if isinstance(raw, str) else list(raw)
    except (json.JSONDecodeError, TypeError):
        return []


def delete_artifact(
    driver,
    artifact_id: str,
) -> dict[str, Any]:
    """Delete an artifact, all its relationships, and any HAS_ATTACHMENT
    children (cascade — AF-069). Returns deletion details.

    Attachment children (e.g. files extracted from an email) are chained
    off the parent via ``HAS_ATTACHMENT`` at any depth; leaving them behind
    when the parent is deleted orphans their :Artifact nodes in Neo4j.
    Their chunk_ids are folded into the returned ``chunk_ids`` list so the
    content-lifecycle coordinator's Chroma/BM25/SPLADE fan-out cleans up
    the children's chunks too, not just the parent's. Their ids come back as
    ``attachment_ids`` for the rows no node lists (parent chunks, HyPE).
    """
    with driver.session() as session:
        # Fetch chunk_ids before deletion (needed for tombstone + ChromaDB cleanup)
        result = session.run(
            "MATCH (a:Artifact {id: $id}) "
            "OPTIONAL MATCH (a)-[:HAS_ATTACHMENT*1..]->(c:Artifact) "
            "WITH a, collect(DISTINCT c) AS children "
            "RETURN a.chunk_ids AS chunk_ids, a.domain AS domain, a.filename AS filename, "
            "       [x IN children | x.chunk_ids] AS child_chunk_ids, "
            "       [x IN children | x.id] AS attachment_ids",
            id=artifact_id,
        )
        record = result.single()
        if not record:
            return {"deleted": False, "reason": "not_found"}

        chunk_ids = _parse_chunk_ids(record["chunk_ids"])
        for raw_child_chunk_ids in record.get("child_chunk_ids") or []:
            chunk_ids.extend(_parse_chunk_ids(raw_child_chunk_ids))
        attachment_ids = list(record.get("attachment_ids") or [])

        domain = record["domain"] or ""
        filename = record["filename"] or ""

        # AF-068 — before detaching this artifact, revert any inbound
        # WIKILINKS_TO/EMBEDS edges to a PendingArtifact placeholder keyed
        # by this artifact's filename stem, mirroring the placeholder
        # wikilinks.py's write_wikilink_edge creates on ingest (:96) and
        # the shape resolve_pending_artifacts (:150-211) expects to promote.
        # Without this, deleting a wikilink target and later re-ingesting a
        # same-named note finds no placeholder — the inbound links are
        # silently lost instead of reverting to pending.
        stem = Path(filename).stem if filename else ""
        if stem:
            now = utcnow_iso()
            for rel_type in ("WIKILINKS_TO", "EMBEDS"):
                session.run(
                    f"MATCH (src:Artifact)-[old_rel:{rel_type}]->(a:Artifact {{id: $id}}) "
                    "WITH src, old_rel "
                    "MERGE (p:PendingArtifact {name: $stem}) "
                    "  ON CREATE SET p.created_at = $now "
                    f"MERGE (src)-[new_rel:{rel_type} "
                    "    {source_chunk_id: old_rel.source_chunk_id}]->(p) "
                    "ON CREATE SET new_rel = properties(old_rel), "
                    "              new_rel.pending = true",
                    id=artifact_id,
                    stem=stem,
                    now=now,
                )

        # Delete the artifact, its relationships, and any HAS_ATTACHMENT
        # children in the same transaction.
        session.run(
            "MATCH (a:Artifact {id: $id}) "
            "OPTIONAL MATCH (a)-[:HAS_ATTACHMENT*1..]->(c:Artifact) "
            "DETACH DELETE a, c",
            id=artifact_id,
        )

    logger.info("Deleted artifact %s (%s)", artifact_id[:8], filename)
    return {
        "deleted": True,
        "artifact_id": artifact_id,
        "domain": domain,
        "filename": filename,
        "chunk_ids": chunk_ids,
        "attachment_ids": attachment_ids,
    }


def set_archived(
    driver,
    artifact_id: str,
    *,
    archived_at: str | None = None,
    extra: dict[str, Any] | None = None,
    only_if_visible: bool = False,
) -> bool:
    """Soft-delete: mark an artifact ``archived`` (reversible — chunks stay in
    the stores). Centralizes the ``a.archived = true`` write that callers
    (soft-delete, quarantine) previously inlined, so the content-lifecycle
    coordinator owns the single archived-write path.

    ``archived_at`` defaults to server-side ``datetime()`` when omitted. ``extra``
    merges caller-specific properties (e.g. quarantine's ``purge_after`` /
    ``quarantine_reason``) onto the node in the same write. Returns ``True`` when
    the artifact existed and was flagged.

    ``only_if_visible`` leaves an artifact that is already archived untouched, so
    a reversible hide never takes over an archive made for another reason (and
    undoing it can never un-archive that artifact). Any other archive drops an
    earlier ``archived_reason``: once the artifact is archived for a second
    reason, undoing the first must not un-archive it.
    """
    guard = "WHERE coalesce(a.archived, false) = false " if only_if_visible else ""
    takeover = "" if only_if_visible else "REMOVE a.archived_reason "
    with driver.session() as session:
        record = session.run(
            "MATCH (a:Artifact {id: $id}) "
            + guard
            + "SET a.archived = true, "
            "    a.archived_at = coalesce($archived_at, datetime()) "
            + takeover
            + "SET a += $extra "
            "RETURN a.id AS id",
            id=artifact_id,
            archived_at=archived_at,
            extra=extra or {},
        ).single()
    if record is None:
        return False
    logger.info("Archived artifact %s", artifact_id[:8])
    return True


def clear_archived(driver, artifact_id: str, *, reason: str) -> bool:
    """Undo a ``set_archived`` made with ``extra={"archived_reason": reason}``.

    Only an archive carrying exactly this reason is cleared, so restoring a
    forget can never un-quarantine an artifact hidden for another reason.
    """
    with driver.session() as session:
        record = session.run(
            "MATCH (a:Artifact {id: $id}) WHERE a.archived_reason = $reason "
            "REMOVE a.archived, a.archived_at, a.archived_reason "
            "RETURN a.id AS id",
            id=artifact_id,
            reason=reason,
        ).single()
    return record is not None


def delete_artifacts_by_domain(driver, domain: str) -> dict[str, Any]:
    """Delete EVERY :Artifact in a domain in one domain-scoped DETACH DELETE.

    AF-093: clear_domain previously fetched ``list_artifacts(limit=10000)`` and
    looped ``delete_artifact`` one node at a time (N Neo4j round-trips), and a
    domain with more than 10k artifacts left the tail as orphaned nodes whose
    Chroma chunks were already gone (the collection is dropped wholesale). A
    single domain-scoped delete is O(1) round-trips and has no 10k cliff.
    Returns ``{deleted, chunks}`` (chunks summed from the ``chunk_count`` property).
    """
    with driver.session() as session:
        row = session.run(
            "MATCH (a:Artifact {domain: $domain}) "
            "RETURN count(a) AS deleted, sum(coalesce(a.chunk_count, 0)) AS chunks",
            domain=domain,
        ).single()
        deleted = int(row["deleted"]) if row and row["deleted"] is not None else 0
        chunks = int(row["chunks"]) if row and row["chunks"] is not None else 0
        identities: list[dict[str, Any]] = []
        if deleted:
            identities = [
                dict(record)
                for record in session.run(
                    "MATCH (a:Artifact {domain: $domain}) "
                    "RETURN a.id AS id, a.chunk_ids AS chunk_ids, a.filename AS filename",
                    domain=domain,
                )
            ]
            session.run(
                "MATCH (a:Artifact {domain: $domain}) DETACH DELETE a",
                domain=domain,
            )
    from app.sync.tombstones import record_tombstone

    for item in identities:
        artifact_id = str(item.get("id") or "")
        if not artifact_id:
            continue
        record_tombstone(
            artifact_id,
            _parse_chunk_ids(item.get("chunk_ids")),
            domain=domain,
            filename=item.get("filename") or "",
        )
    logger.info("Deleted %d artifacts (%d chunks) from domain %s", deleted, chunks, domain)
    return {"deleted": deleted, "chunks": chunks}


def recategorize_artifact(
    driver,
    artifact_id: str,
    new_domain: str,
) -> dict[str, str]:
    """Move an artifact's BELONGS_TO relationship to a new Domain."""
    with driver.session() as session:
        result = session.run(
            """
            MATCH (a:Artifact {id: $artifact_id})-[r:BELONGS_TO]->(old:Domain)
            DELETE r
            MERGE (new:Domain {name: $new_domain})
            CREATE (a)-[:BELONGS_TO]->(new)
            SET a.domain = $new_domain,
                a.recategorized_at = $now,
                a.updated_at = $now
            RETURN old.name AS old_domain, new.name AS new_domain
            """,
            artifact_id=artifact_id,
            new_domain=new_domain,
            now=utcnow_iso(),
        )
        record = result.single()
        if not record:
            raise ValueError(f"Artifact not found: {artifact_id}")
        return {
            "old_domain": record["old_domain"],
            "new_domain": record["new_domain"],
        }


# ---------------------------------------------------------------------------
# Verification report persistence
# ---------------------------------------------------------------------------

#: What became of each cited source's edge (invariant S11-3). The report
#: stores ``edge_status``: a JSON object of cited source id to one of these.
EDGE_LINKED = "linked"
#: The forget registry has the source trashed or purged: no edge, and an
#: earlier one is removed.
EDGE_UNVERIFIABLE = "unverifiable"
#: No ``:Artifact`` or ``:Memory`` has the id and no forget of it is on record.
EDGE_MISSING = "missing"
#: The edge write raised; the next boot's backfill tries again.
EDGE_FAILED = "failed"

#: A report's stored ``edge_status`` and the sources it already has edges to:
#: ``linked`` holds both EXTRACTED_FROM and VERIFIED, ``touched`` either.
REPORT_EDGES_CYPHER = """
MATCH (r:VerificationReport) WHERE elementId(r) = $rid
OPTIONAL MATCH (r)-[e:EXTRACTED_FROM|VERIFIED]->(s) WHERE s:Artifact OR s:Memory
WITH r, s.id AS sid, collect(DISTINCT type(e)) AS types
RETURN r.edge_status AS edge_status,
       collect(CASE WHEN size(types) = 2 THEN sid END) AS linked,
       collect(sid) AS touched
"""

#: Links a verification report to the source a claim cites: a document
#: (``:Artifact``) or a recalled memory (``:Memory``), both cited by node id.
#: ``linked`` is 0 when the source does not exist.
LINK_CITED_SOURCE_CYPHER = """
MATCH (r:VerificationReport) WHERE elementId(r) = $rid
CALL () {
    MATCH (a:Artifact {id: $aid}) RETURN a AS src
    UNION
    MATCH (m:Memory {id: $aid}) RETURN m AS src
}
MERGE (r)-[:EXTRACTED_FROM]->(src)
MERGE (r)-[:VERIFIED]->(src)
RETURN count(src) AS linked
"""

UNLINK_CITED_SOURCE_CYPHER = """
MATCH (r:VerificationReport)-[e:EXTRACTED_FROM|VERIFIED]->(s)
WHERE elementId(r) = $rid AND s.id = $aid AND (s:Artifact OR s:Memory)
DELETE e
RETURN count(e) AS removed
"""

SET_EDGE_STATUS_CYPHER = """
MATCH (r:VerificationReport) WHERE elementId(r) = $rid
SET r.edge_status = $edge_status
"""


def forgotten_source_ids() -> frozenset[str]:
    """Ids a claim may cite that the forget registry has trashed or purged.
    The registry keeps an entry after a purge deletes the node, so this is
    what tells a forgotten source from one that never existed."""
    from core.forget import registry as forget_registry
    return forget_registry.forgotten_ids("artifact") | forget_registry.forgotten_ids("memory")


def link_cited_sources(
    session: Any,
    report_eid: str,
    source_ids: set[str],
    forgotten: frozenset[str],
) -> dict[str, int]:
    """Bring one report's source edges and ``edge_status`` in line with S11-3:
    an edge to every cited source that exists and is not forgotten, none to a
    forgotten one, and the outcome per source on the report. Idempotent: a
    report already in line is read and left alone. Returns what it changed."""
    row = session.run(REPORT_EDGES_CYPHER, rid=report_eid).single()
    stored = row["edge_status"] if row else None
    linked = set(row["linked"] or []) if row else set()
    touched = set(row["touched"] or []) if row else set()
    changes = {"edges_added": 0, "edges_removed": 0, "statuses_written": 0}
    status: dict[str, str] = {}
    for aid in sorted(source_ids):
        try:
            if aid in forgotten:
                status[aid] = EDGE_UNVERIFIABLE
                if aid in touched:
                    rec = session.run(UNLINK_CITED_SOURCE_CYPHER, rid=report_eid, aid=aid).single()
                    changes["edges_removed"] += int(rec["removed"]) if rec else 0
            elif aid in linked:
                status[aid] = EDGE_LINKED
            else:
                rec = session.run(LINK_CITED_SOURCE_CYPHER, rid=report_eid, aid=aid).single()
                if rec and rec["linked"]:
                    status[aid] = EDGE_LINKED
                    changes["edges_added"] += 1
                else:
                    status[aid] = EDGE_MISSING
        except Exception:
            logger.exception("verification_report.edge_merge_failed", extra={"report": report_eid, "aid": aid})
            sentry_sdk.capture_exception()
            status[aid] = EDGE_FAILED
            continue
        if status[aid] != EDGE_LINKED:
            logger.info(
                "verification_report.cited_source_not_linked",
                extra={"report": report_eid, "aid": aid, "edge_status": status[aid]},
            )
    edge_status = json.dumps(status, sort_keys=True)
    if edge_status != stored:
        session.run(SET_EDGE_STATUS_CYPHER, rid=report_eid, edge_status=edge_status)
        changes["statuses_written"] = 1
    return changes


def save_verification_report(
    driver,
    conversation_id: str,
    claims: list[dict],
    overall_score: float,
    verified: int = 0,
    unverified: int = 0,
    uncertain: int = 0,
    total: int = 0,
    agreed: int | None = None,
    message_id: str = "",
) -> str | None:
    """Persist a verification report with complete provenance.

    A report belongs to the assistant message it verified: it is keyed by
    ``(conversation_id, message_id)`` (forget spec §6.2), so a second message's
    verification no longer overwrites the first one's. ``message_id`` is empty
    for callers that verify a bare response.

    Returns the report id, or ``None`` when the conversation is forgotten: a
    verify still running when the user deleted the conversation must not
    re-create its report.

    ``agreed`` is the number of claims a second model agreed with and no source
    backs. A caller that does not send it stores no such property, which reads
    back as ``None``: unknown, not zero.

    Writes:
      * ``(:VerificationReport {conversation_id, message_id})`` with claims blob, scores,
        plus ``source_urls`` and ``verification_methods`` on the node so that
        external-verified claims retain provenance without an Artifact node.
      * ``(r)-[:EXTRACTED_FROM]->(src)`` for every cited source that exists
        and is not forgotten, where ``src`` is the ``:Artifact`` or ``:Memory``
        the claim cites.
      * ``(r)-[:VERIFIED]->(src)`` alias retained for backward compat.
      * ``r.edge_status``: per cited source, ``linked`` or why not
        (``link_cited_sources``).

    Claim normalization is delegated to
    ``core.agents.hallucination.models.ClaimVerification.from_legacy_dict``
    so this writer handles every historical claim shape (pre-v0.84
    legacy, v0.84 flat, speculative nested) through one adapter. Before
    Sprint B, the same shape-detection logic lived duplicated in this
    function, ``m0001``, and ``verified_memory``; the P1.4 bug landed
    because only one of them was updated. The canonical model makes
    that class of drift impossible.
    """
    from core.forget import registry as forget_registry
    if forget_registry.is_forgotten("conversation", conversation_id):
        return None

    import uuid

    from core.agents.hallucination.models import ClaimVerification

    report_id = str(uuid.uuid4())
    claims_json = json.dumps(claims)

    # Normalize incoming claims ONCE. All downstream reads go through
    # the model, never the raw dict. If a new shape ever appears, the
    # adapter is the single place to teach it.
    canonical: list[ClaimVerification] = []
    for raw in claims:
        try:
            canonical.append(ClaimVerification.from_legacy_dict(raw))
        except Exception as exc:
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error('app.db.neo4j.artifacts', exc)
            logger.warning(
                "verification_report.claim_normalize_failed: %s — keys=%s",
                exc, list(raw.keys()) if isinstance(raw, dict) else type(raw).__name__,
            )
            # Best-effort: skip malformed claim rather than 500 the whole save.
            continue

    artifact_ids: set[str] = set()
    source_urls: set[str] = set()
    methods: set[str] = set()
    for c in canonical:
        if c.verification_method:
            methods.add(c.verification_method)
        source_urls.update(u for u in c.source_urls if isinstance(u, str) and u)
        artifact_ids.update(c.artifact_ids())

    with driver.session() as session:
        report = session.run(
            """
            MERGE (r:VerificationReport {conversation_id: $cid, message_id: $mid})
            SET r.id = $rid,
                r.claims = $claims,
                r.overall_score = $score,
                r.verified = $verified,
                r.agreed = $agreed,
                r.unverified = $unverified,
                r.uncertain = $uncertain,
                r.total = $total,
                r.created_at = $now,
                r.source_urls = $source_urls,
                r.verification_methods = $verification_methods
            RETURN elementId(r) AS eid
            """,
            rid=report_id,
            cid=conversation_id,
            mid=message_id,
            claims=claims_json,
            score=overall_score,
            verified=verified,
            agreed=agreed,
            unverified=unverified,
            uncertain=uncertain,
            total=total,
            now=utcnow_iso(),
            source_urls=sorted(source_urls),
            verification_methods=sorted(methods),
        ).single()

        try:
            link_cited_sources(session, report["eid"], artifact_ids, forgotten_source_ids())
        except Exception as exc:  # noqa: BLE001 — the report is saved; the boot backfill (m0001) links it
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error("app.db.neo4j.artifacts.save_verification_report.edges", exc)

    logger.info(
        "Saved verification report %s for conversation %s (%d artifacts, %d urls, methods=%s)",
        report_id[:8], conversation_id[:8], len(artifact_ids), len(source_urls), sorted(methods),
    )

    # Phase 0.4a telemetry: best-effort daily counters for the
    # timeout-rate / uncertain-rate visibility gap (verification cites a
    # 26% uncertain rate with no regression guard). Must never break the
    # save that already happened above.
    try:
        from app.observability.verification_metrics import record_verification_report
        timeout_count = sum(1 for c in canonical if c.verification_method == "timeout")
        record_verification_report(
            claims_total=total,
            uncertain_count=uncertain,
            timeout_count=timeout_count,
        )
    except Exception as exc:
        from core.utils.swallowed import log_swallowed_error
        log_swallowed_error("app.db.neo4j.artifacts.save_verification_report.telemetry", exc)

    return report_id


_REPORT_FIELDS = (
    "r.id AS id, r.conversation_id AS conversation_id, coalesce(r.message_id, '') AS message_id, "
    "r.claims AS claims, r.overall_score AS overall_score, r.verified AS verified, r.agreed AS agreed, "
    "r.unverified AS unverified, r.uncertain AS uncertain, r.total AS total, r.created_at AS created_at, "
    "r.edge_status AS edge_status"
)


def _report_row(record: Any) -> dict:
    claims = []
    try:
        claims = json.loads(record["claims"])
    except (json.JSONDecodeError, TypeError):
        pass
    edge_status: dict = {}
    try:
        edge_status = json.loads(record.get("edge_status") or "{}")
    except (json.JSONDecodeError, TypeError):
        pass
    return {
        "report_id": record["id"],
        "conversation_id": record["conversation_id"],
        "message_id": record.get("message_id") or "",
        "claims": claims,
        "overall_score": record["overall_score"],
        "verified": record["verified"],
        "agreed": record["agreed"],
        "unverified": record["unverified"],
        "uncertain": record["uncertain"],
        "total": record["total"],
        "created_at": record["created_at"],
        "edge_status": edge_status,
    }


def get_verification_report(driver, conversation_id: str, message_id: str | None = None) -> dict | None:
    """Retrieve a saved verification report: the one for ``message_id``, or the
    conversation's latest when it is None. None for a forgotten conversation
    (its report is kept while it is in the trash)."""
    from core.forget import registry as forget_registry
    if forget_registry.is_forgotten("conversation", conversation_id):
        return None
    with driver.session() as session:
        if message_id is None:
            record = session.run(
                f"MATCH (r:VerificationReport {{conversation_id: $cid}}) RETURN {_REPORT_FIELDS} "
                "ORDER BY r.created_at DESC LIMIT 1",
                cid=conversation_id,
            ).single()
        else:
            record = session.run(
                f"MATCH (r:VerificationReport {{conversation_id: $cid, message_id: $mid}}) RETURN {_REPORT_FIELDS}",
                cid=conversation_id, mid=message_id,
            ).single()
    return _report_row(record) if record else None


def list_verification_reports(driver, conversation_id: str) -> dict[str, dict]:
    """Every saved report of a conversation that belongs to a message, keyed by
    message id, in the shape the web client renders. None of a forgotten one."""
    from core.forget import registry as forget_registry
    if forget_registry.is_forgotten("conversation", conversation_id):
        return {}
    with driver.session() as session:
        rows = [
            _report_row(r) for r in session.run(
                f"MATCH (r:VerificationReport {{conversation_id: $cid}}) WHERE coalesce(r.message_id, '') <> '' "
                f"RETURN {_REPORT_FIELDS}",
                cid=conversation_id,
            )
        ]
    return {row["message_id"]: client_report(row) for row in rows}


def client_report(row: dict) -> dict:
    """A stored report as the web client's HallucinationReport."""
    summary = {k: row.get(k) or 0 for k in ("total", "verified", "unverified", "uncertain")}
    if row.get("agreed") is not None:
        summary["agreed"] = row["agreed"]
    summary["skipped"] = sum(1 for c in row.get("claims") or [] if isinstance(c, dict) and c.get("status") == "skipped")
    return {
        "conversation_id": row["conversation_id"],
        "message_id": row["message_id"],
        "timestamp": row.get("created_at") or "",
        "skipped": False,
        "claims": row.get("claims") or [],
        "summary": summary,
    }
