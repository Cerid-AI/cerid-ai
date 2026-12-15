# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Rewrite stored chunk text in place: Chroma (re-embedded), BM25, sparse and HyPE.

Two writers use it. Settling a candidate as ``mask`` replaces that value in
its artifact's chunks; the backfill (``scripts/mask_existing_spans.py``) masks
definite spans in everything ingested before ingest masked. A dry run walks the
same rows and writes nothing.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from core.privacy.spans import MASKED_METADATA_KEYS, MaskedSpan
from core.utils.swallowed import log_swallowed_error

Transform = Callable[[str], tuple[str, list[MaskedSpan]]]

_PAGE = 500


def _row_owner(row_id: str, meta: dict[str, Any]) -> str:
    """The owner key of a stored row: a verified memory's or an artifact's."""
    from core.privacy.store import owner_key
    from core.retrieval.artifact_rows import is_verified_memory_row

    owner = str(meta.get("artifact_id") or meta.get("source_artifact_id") or "")
    return owner_key("memory" if is_verified_memory_row(row_id, meta) else "artifact", owner)


@dataclass
class RewriteCounts:
    scanned: int = 0
    changed: int = 0
    by_kind: Counter[str] = field(default_factory=Counter)
    errors: int = 0

    def add(self, other: RewriteCounts) -> None:
        self.scanned += other.scanned
        self.changed += other.changed
        self.by_kind.update(other.by_kind)
        self.errors += other.errors


def _metadata_transform(meta: dict[str, Any], transform: Transform) -> tuple[dict[str, Any] | None, list[MaskedSpan]]:
    """The chunk's text-bearing metadata masked: every ``MASKED_METADATA_KEYS``
    field, ``summary`` decrypted and re-encrypted when field encryption is on."""
    from utils.encryption import decrypt_field, encrypt_field

    changed: dict[str, Any] = {}
    spans: list[MaskedSpan] = []
    for key in sorted(MASKED_METADATA_KEYS):
        raw = meta.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        plain = decrypt_field(raw) if key == "summary" else raw
        new, found = transform(plain)
        spans.extend(found)
        if new != plain:
            changed[key] = encrypt_field(new) if key == "summary" else new
    return ({**meta, **changed}, spans) if changed else (None, [])


def rewrite_collection(
    collection: Any,
    transform: Transform,
    *,
    domain: str,
    apply: bool,
    where: dict[str, Any] | None = None,
    keyword_indexes: bool = True,
    on_spans: Callable[[str, str, list[MaskedSpan]], None] | None = None,
    owner_transform: Callable[[str], Transform] | None = None,
) -> RewriteCounts:
    """Rewrite every row ``transform`` changes (``owner_transform(owner_key)``
    gives a row's transform when it depends on who owns the row). On ``apply``,
    ``on_spans(owner, text, spans)`` sees every row (``spans`` empty when nothing
    was masked) before any row is rewritten, so a value is kept before its text goes."""
    counts = RewriteCounts()
    offset = 0
    while True:
        batch = collection.get(
            limit=_PAGE, offset=offset, include=["documents", "metadatas"],
            **({"where": where} if where else {}),
        )
        ids = list(batch.get("ids") or [])
        if not ids:
            break
        docs = list(batch.get("documents") or [None] * len(ids))
        metas = list(batch.get("metadatas") or [None] * len(ids))
        up_ids: list[str] = []
        up_docs: list[str] = []
        up_metas: list[dict[str, Any]] = []
        for cid, doc, meta in zip(ids, docs, metas, strict=False):
            counts.scanned += 1
            meta = dict(meta or {})
            text = doc or ""
            owner = _row_owner(cid, meta)
            row_transform = owner_transform(owner) if owner_transform else transform
            new_text, spans = row_transform(text)
            new_meta, meta_spans = _metadata_transform(meta, row_transform)
            spans = spans + meta_spans
            if apply and on_spans is not None:
                on_spans(owner, text, spans)
            if new_text == text and new_meta is None:
                continue
            counts.changed += 1
            counts.by_kind.update(s.kind for s in spans)
            if not apply:
                continue
            up_ids.append(cid)
            up_docs.append(new_text)
            up_metas.append(new_meta or meta)
        if apply and up_ids:
            try:
                # No embeddings: the collection's bound embedder re-embeds from the new text.
                collection.update(ids=up_ids, documents=up_docs, metadatas=up_metas)
                if keyword_indexes:
                    _reindex_keywords(domain, up_ids, up_docs, up_metas)
            except Exception as exc:  # noqa: BLE001 — counted; the run reports it and the next run retries
                log_swallowed_error("app.services.span_rewrite.update", exc)
                counts.errors += len(up_ids)
        offset += len(ids)
    return counts


def _reindex_keywords(domain: str, ids: list[str], docs: list[str], metas: list[dict[str, Any]]) -> None:
    from core.retrieval import bm25, sparse_index

    bm25.remove_chunks(domain, ids)
    sparse_index.remove_chunks(domain, ids)
    by_tenant: dict[str | None, tuple[list[str], list[str]]] = {}
    for cid, doc, meta in zip(ids, docs, metas, strict=True):
        tenant = meta.get("tenant_id") if isinstance(meta.get("tenant_id"), str) else None
        bucket = by_tenant.setdefault(tenant, ([], []))
        bucket[0].append(cid)
        bucket[1].append(doc)
    for tenant, (cids, texts) in by_tenant.items():
        bm25.index_chunks(domain, cids, texts, tenant_id=tenant)
        sparse_index.index_chunks(domain, cids, texts, tenant_id=tenant)


def rewrite_domain(
    chroma: Any,
    domain: str,
    transform: Transform,
    *,
    apply: bool,
    artifact_id: str | None = None,
    on_spans: Callable[[str, str, list[MaskedSpan]], None] | None = None,
    owner_transform: Callable[[str], Transform] | None = None,
) -> RewriteCounts:
    """A domain's chunks and its HyPE questions."""
    import config
    from core.retrieval.artifact_rows import _hype_collection

    base = config.collection_name(domain)
    counts = rewrite_collection(
        chroma.get_or_create_collection(name=base), transform, domain=domain, apply=apply,
        where={"artifact_id": artifact_id} if artifact_id else None, on_spans=on_spans,
        owner_transform=owner_transform,
    )
    hype = _hype_collection(chroma, base)
    if hype is not None:
        counts.add(rewrite_collection(
            hype, transform, domain=domain, apply=apply, keyword_indexes=False,
            where={"source_artifact_id": artifact_id} if artifact_id else None, on_spans=on_spans,
            owner_transform=owner_transform,
        ))
    return counts


def invalidate_after_rewrite(trigger: str, domain: str | None) -> None:
    """Cached answers (query and semantic caches) may quote text a rewrite just
    masked, whether a chunk or graph text; ``None`` flushes every domain."""
    from app.services.content_lifecycle import invalidate_caches

    invalidate_caches(trigger=trigger, domain=domain)


_ARTIFACT_TEXT = ("summary", "keywords", "filename", "title")
_GRAPH_TEXT = (
    *(("Artifact", prop) for prop in _ARTIFACT_TEXT),
    ("Memory", "text"),
)


def rewrite_graph(driver: Any, transform: Transform, *, apply: bool,
                  on_spans: Callable[[str, str, list[MaskedSpan]], None] | None = None,
                  owner_transform: Callable[[str], Transform] | None = None) -> RewriteCounts:
    """Neo4j text that came from the content: artifact summaries and keywords, memory text."""
    counts = RewriteCounts()
    for label, prop in _GRAPH_TEXT:
        skip = 0
        while True:
            with driver.session() as session:
                rows = list(session.run(
                    f"MATCH (n:{label}) WHERE n.{prop} IS NOT NULL "  # noqa: S608 — fixed label/prop pairs
                    f"RETURN n.id AS id, n.{prop} AS text ORDER BY n.id SKIP $skip LIMIT $limit",
                    skip=skip, limit=_PAGE,
                ))
            if not rows:
                break
            for row in rows:
                counts.scanned += 1
                text = row["text"]
                if not isinstance(text, str):
                    continue
                owner = f"{label.lower()}:{row['id']}"
                new, spans = (owner_transform(owner) if owner_transform else transform)(text)
                if new == text:
                    continue
                counts.changed += 1
                counts.by_kind.update(s.kind for s in spans)
                if apply:
                    if on_spans is not None:
                        on_spans(owner, text, spans)
                    with driver.session() as session:
                        session.run(f"MATCH (n:{label} {{id: $id}}) SET n.{prop} = $text", id=row["id"], text=new)
            skip += len(rows)
    return counts


def _rewrite_artifact_graph_text(driver: Any, artifact_id: str, transform: Transform, *, apply: bool = True) -> int:
    """One artifact's graph text (summary, keywords, filename, title) masked by
    ``transform``. Returns how many properties held a span; writes only on ``apply``."""
    fields = ", ".join(f"a.{prop} AS {prop}" for prop in _ARTIFACT_TEXT)
    with driver.session() as session:
        row = session.run(f"MATCH (a:Artifact {{id: $id}}) RETURN {fields}", id=artifact_id).single()  # noqa: S608 — fixed props
    changed = 0
    for prop in _ARTIFACT_TEXT:
        text = row[prop] if row else None
        if not isinstance(text, str) or not text:
            continue
        new, spans = transform(text)
        if not spans:
            continue
        changed += 1
        if apply:
            with driver.session() as session:
                session.run(f"MATCH (a:Artifact {{id: $id}}) SET a.{prop} = $text", id=artifact_id, text=new)
    return changed


# Owners whose stored text settle can rewrite. A conversation's turns are kept
# in its sync file, which no candidate is recorded against.
_MASKABLE_OWNERS = frozenset({"artifact", "memory"})


def _rewrite_memory_graph_text(driver: Any, memory_id: str, transform: Transform) -> int:
    with driver.session() as session:
        row = session.run("MATCH (m:Memory {id: $id}) RETURN m.text AS text", id=memory_id).single()
    text = row["text"] if row else None
    if not isinstance(text, str) or not text:
        return 0
    new, spans = transform(text)
    if not spans:
        return 0
    with driver.session() as session:
        session.run("MATCH (m:Memory {id: $id}) SET m.text = $text", id=memory_id, text=new)
    return 1


def classify_owner(driver: Any, sync_dir: str) -> Callable[[str, str], str]:
    """What owns a bare (pre-kind) owner id: a verified memory, a conversation or an artifact."""
    def classify(owner_id: str, domain: str) -> str:
        if domain == "conversations" or not domain:
            with driver.session() as session:
                if session.run("MATCH (m:Memory {id: $id}) RETURN 1 AS n LIMIT 1", id=owner_id).single():
                    return "memory"
            if sync_dir:
                from app.sync.user_state import read_conversation

                try:
                    if read_conversation(sync_dir, owner_id):
                        return "conversation"
                except ValueError:
                    pass  # not a valid conversation id, so not one
        return "artifact"

    return classify


def settle_candidate(candidate_id: str, *, verdict: str, by: str, reason: str, client: str) -> dict[str, Any]:
    """Close a candidate. ``mask`` keeps its value in the protected store and
    replaces it, in its artifact's chunks, with the stored token, re-embedding
    each changed chunk. Both verdicts write an audit row first."""
    from app.deps import get_chroma, get_neo4j
    from core.privacy.spans import last4, token_for
    from core.privacy.store import get_span_store, owner_key, stored_span_id
    from core.utils.audit_log import record

    store = get_span_store()
    cand = store.candidate(candidate_id)
    if cand.state != "open":
        raise ValueError(f"candidate {candidate_id} is already settled ({cand.state})")
    if verdict == "mask" and cand.owner_kind not in _MASKABLE_OWNERS:
        raise ValueError(f"a {cand.owner_kind} candidate cannot be masked here")
    record("spans.settle", actor=client, target=candidate_id,
           detail={"verdict": verdict, "by": by, "reason": reason, "kind": cand.kind,
                   "owner_kind": cand.owner_kind, "artifact_id": cand.artifact_id})
    changed = 0
    if verdict == "mask":
        sid = stored_span_id(cand.kind, cand.value)
        token = token_for(cand.kind, cand.value, sid)
        kept = MaskedSpan(cand.kind, 0, len(cand.value), "candidate", cand.value, last4(cand.kind, cand.value), sid, token)
        store.record_spans([kept], owner_key(cand.owner_kind, cand.artifact_id), cand.domain)

        def replace(text: str) -> tuple[str, list[MaskedSpan]]:
            n = text.count(cand.value)
            return (text.replace(cand.value, token), [kept] * n) if n else (text, [])

        # A verified memory's row carries its memory id as artifact_id, so the
        # same filter finds an artifact's chunks or a memory's row.
        changed = rewrite_domain(get_chroma(), cand.domain, replace, apply=True, artifact_id=cand.artifact_id).changed
        if cand.owner_kind == "memory":
            graph_changed = _rewrite_memory_graph_text(get_neo4j(), cand.artifact_id, replace)
        else:
            graph_changed = _rewrite_artifact_graph_text(get_neo4j(), cand.artifact_id, replace)
        if changed or graph_changed:
            invalidate_after_rewrite(f"spans.settle:{candidate_id}", cand.domain)
    store.close_candidate(candidate_id, verdict, by, reason)
    return {"candidate_id": candidate_id, "state": verdict, "chunks_rewritten": changed}


_CURRENT_DOMAIN = "MATCH (a:Artifact {id: $aid})-[:BELONGS_TO]->(d:Domain) RETURN d.name AS domain LIMIT 1"


def _current_domain(driver: Any, artifact_id: str) -> str:
    """The artifact's domain as the graph holds it now; "" when it is gone."""
    with driver.session() as session:
        row = session.run(_CURRENT_DOMAIN, aid=artifact_id).single()
    return str(row["domain"]) if row and row["domain"] else ""


def _clear_held_flag(collection: Any, artifact_id: str) -> None:
    rows = collection.get(where={"artifact_id": artifact_id}, include=["metadatas"])
    ids, metas = [], []
    for cid, meta in zip(rows.get("ids") or [], rows.get("metadatas") or [], strict=False):
        if (meta or {}).get("derived_held") == "true":
            ids.append(cid)
            metas.append({**meta, "derived_held": "false"})
    if ids:
        collection.update(ids=ids, metadatas=metas)


def release_held_enrichment(chroma: Any, driver: Any) -> dict[str, int]:
    """Mask each artifact held for enrichment, then release it to HyPE and entity
    extraction. Nothing moves until the span store can keep values. The domain is
    read from the graph now, since the artifact may have been recategorized. A
    hold is released only when the rewrite read at least one of its rows, wrote
    without error, and a re-scan finds no definite span left. An unusable
    span registry holds everything: the masking would miss known values.
    Inbox receipt text held for the same reason is released here too."""
    import config
    from app.services.ingestion import _enqueue_entity_extraction_if_enabled, _enqueue_hype_jobs_if_enabled
    from core.privacy.registry import known_values
    from core.privacy.spans import mask_text
    from core.privacy.store import get_span_store, mask_for_store, store_ready

    store = get_span_store()
    held = store.held_enrichment()
    known = known_values()
    if not store_ready() or not known.ready:
        return {"released": 0, "held": len(held), "receipts": 0}
    receipts = _release_held_receipts()

    def masker(text: str) -> tuple[str, list[MaskedSpan]]:
        return mask_for_store(text, known)

    released = 0
    for artifact_id, held_domain in held:
        domain = _current_domain(driver, artifact_id)
        if not domain:
            continue
        if domain != held_domain:
            store.move_hold(artifact_id, domain)

        def keep(owner: str, text: str, spans: list[MaskedSpan], _domain: str = domain) -> None:
            store.record_spans(spans, owner, _domain)

        counts = rewrite_domain(chroma, domain, masker, apply=True, artifact_id=artifact_id, on_spans=keep)
        graph_changed = _rewrite_artifact_graph_text(driver, artifact_id, masker)
        if counts.changed or graph_changed:
            invalidate_after_rewrite(f"spans.release:{artifact_id}", domain)
        if counts.errors or counts.scanned == 0:
            continue

        def definite(text: str) -> tuple[str, list[MaskedSpan]]:
            return mask_text(text, "definite", known=known)

        # Chunk text, chunk metadata and graph text must all read clean now.
        if rewrite_domain(chroma, domain, definite, apply=False, artifact_id=artifact_id).changed:
            continue
        if _rewrite_artifact_graph_text(driver, artifact_id, definite, apply=False):
            continue
        coll_name = config.collection_name(domain)
        collection = chroma.get_or_create_collection(name=coll_name)
        _clear_held_flag(collection, artifact_id)
        store.release_enrichment(artifact_id)
        released += 1
        rows = collection.get(where={"artifact_id": artifact_id}, include=["metadatas"])
        children = [
            cid for cid, meta in zip(rows.get("ids") or [], rows.get("metadatas") or [], strict=False)
            if (meta or {}).get("chunk_level") != "parent"
        ]
        _enqueue_hype_jobs_if_enabled(chunk_ids=children, coll_name=coll_name, artifact_id=artifact_id)
        _enqueue_entity_extraction_if_enabled(artifact_id=artifact_id)
    return {"released": released, "held": len(held) - released, "receipts": receipts}


def _release_held_receipts() -> int:
    """Inbox receipt text held while the registry was unusable, masked and put back."""
    import os
    from pathlib import Path

    path = Path(os.getenv("DATA_DIR", "data")) / "inbox.sqlite"
    if not path.exists():
        return 0
    from app.inbox.ledger import InboxLedger

    return InboxLedger(path).release_held_receipts()
