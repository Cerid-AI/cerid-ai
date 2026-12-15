# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Artifact listing and recategorization endpoints."""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel

import config
from app.db import neo4j as graph
from app.deps import get_chroma, get_neo4j, get_redis
from core.retrieval.artifact_rows import artifact_row_ids, remove_artifact_hype_rows
from core.utils import cache
from core.utils.swallowed import log_swallowed_error
from core.utils.time import utcnow_iso


# --- Response models (generated: single-return dict-literal routes) ---
class ArtifactFeedbackEndpointResponse(BaseModel):
    status: str
    artifact_id: Any
    signal: Any
    old_score: Any
    new_score: Any


class ArtifactDetailEndpointResponse(BaseModel):
    artifact_id: Any
    title: Any
    domain: Any
    filename: Any
    source_type: Any
    chunk_count: Any
    total_content: Any
    chunks: Any
    metadata: dict



router = APIRouter()
logger = logging.getLogger("ai-companion")


def recategorize(
    artifact_id: str,
    new_domain: str,
    sub_category: str = "",
    tags: str = "",
) -> dict:
    """Public — also called by mcp_sse.py execute_tool."""
    if new_domain not in config.DOMAINS:
        raise ValueError(f"Invalid domain: {new_domain}. Valid: {config.DOMAINS}")

    driver = get_neo4j()
    chroma = get_chroma()

    artifact = graph.get_artifact(driver, artifact_id)
    if not artifact:
        raise ValueError(f"Artifact not found: {artifact_id}")

    old_domain = artifact["domain"]
    if old_domain == new_domain:
        raise ValueError(f"Artifact already in domain '{new_domain}'")

    chunk_ids = json.loads(artifact.get("chunk_ids", "[]"))
    if not chunk_ids:
        raise ValueError(f"No chunk IDs found for artifact {artifact_id}")

    source_name = config.collection_name(old_domain)
    source_collection = chroma.get_or_create_collection(name=source_name)
    # The node lists only the retrievable chunks; the parent chunks move too.
    move_ids = list(dict.fromkeys(chunk_ids + artifact_row_ids(source_collection, artifact_id)))
    fetched = source_collection.get(ids=move_ids, include=["documents", "metadatas"])

    if not fetched["ids"]:
        raise ValueError(f"No chunks found in ChromaDB for artifact {artifact_id}")

    dest_collection = chroma.get_or_create_collection(
        name=config.collection_name(new_domain)
    )
    # AF-064: build tags_json here (the key the retrieval tag-boost actually
    # reads — query_agent.py's metadata.get("tags_json")) instead of stamping
    # the raw comma-string under "tags", which no reader consumes.
    tags_json: str | None = None
    if tags:
        if tags.startswith("["):
            tags_json = tags
        else:
            tags_json = json.dumps([t.strip().lower() for t in tags.split(",") if t.strip()])

    updated_metadatas = []
    for meta in fetched["metadatas"]:
        meta = dict(meta)
        meta["domain"] = new_domain
        meta["recategorized_at"] = utcnow_iso()
        if sub_category:
            meta["sub_category"] = sub_category
        if tags_json:
            meta["tags_json"] = tags_json
        updated_metadatas.append(meta)

    # Move the chunks in ChromaDB FIRST — the failure-prone cross-collection
    # op — and verify they landed before deleting the originals. The Neo4j
    # domain flip (a single-property update) happens LAST, so a ChromaDB
    # failure leaves BOTH stores on the old domain instead of drifting into a
    # Neo4j-new / ChromaDB-old split where the detail view shows empty content.
    dest_collection.add(
        ids=fetched["ids"],
        documents=fetched["documents"],
        metadatas=updated_metadatas,
    )
    verify = dest_collection.get(ids=fetched["ids"])
    if set(verify["ids"]) != set(fetched["ids"]):
        raise RuntimeError(
            f"ChromaDB recategorize verify failed for {artifact_id}: "
            f"{len(verify['ids'])}/{len(fetched['ids'])} chunks present in "
            f"'{new_domain}'; leaving stores on '{old_domain}'"
        )
    source_collection.delete(ids=move_ids)
    # HyPE questions are not moved: hydration reads their source chunk from the
    # old domain, where it no longer is. A backfill indexes the new domain.
    try:
        remove_artifact_hype_rows(chroma, source_name, artifact_id)
    except Exception as exc:  # noqa: BLE001 — the chunks moved; the questions are stale either way
        log_swallowed_error("app.routers.artifacts.recategorize_hype", exc)

    # Stores moved and verified — now flip Neo4j last.
    domains = graph.recategorize_artifact(driver, artifact_id, new_domain)
    # A derived-pass hold follows the artifact, so the sweep masks the right collection.
    try:
        from core.privacy.store import get_span_store

        get_span_store().move_hold(artifact_id, new_domain)
    except Exception as exc:  # noqa: BLE001 — the sweep reads the domain from the graph anyway
        log_swallowed_error("app.routers.artifacts.recategorize_span_hold", exc)

    # Update taxonomy if sub_category or tags provided (tags_json built above,
    # alongside the Chroma metadata write, so both stores agree).
    if sub_category or tags:
        graph.update_artifact_taxonomy(
            driver,
            artifact_id,
            sub_category=sub_category or config.DEFAULT_SUB_CATEGORY,
            tags_json=tags_json,
        )

    # AF-014: the Chroma chunks moved to the new domain's collection above, but
    # the BM25 + SPLADE keyword/sparse postings still point at the OLD domain.
    # Drop the stale old-domain postings, then re-index the retrieve-eligible
    # (child-level) chunks under the new domain — mirroring ingestion's
    # ``retrieve_eligible == (chunk_level == "child")`` rule so parent chunks are
    # not over-indexed. Removal uses the full chunk_id list (a no-op for ids not
    # present); re-add uses only what Chroma actually returned.
    try:
        from core.retrieval import bm25, sparse_index

        bm25.remove_chunks(old_domain, chunk_ids)
        sparse_index.remove_chunks(old_domain, chunk_ids)
        readd_ids: list[str] = []
        readd_texts: list[str] = []
        for cid, doc, meta in zip(
            fetched["ids"], fetched["documents"], fetched["metadatas"]
        ):
            if (meta or {}).get("chunk_level", "child") == "child":
                readd_ids.append(cid)
                readd_texts.append(doc)
        if readd_ids:
            bm25.index_chunks(new_domain, readd_ids, readd_texts)
            sparse_index.index_chunks(new_domain, readd_ids, readd_texts)
    except Exception as exc:  # noqa: BLE001 — lexical reconcile is best-effort
        log_swallowed_error("app.routers.artifacts.recategorize_lexical", exc)

    # Bust query-result caches for BOTH domains the artifact touched — a cached
    # result for old_domain may have included it, one for new_domain may now be
    # missing it — so re-ranked/rewritten results don't keep serving it stale.
    try:
        from utils.query_cache import invalidate_query_caches

        redis_client = get_redis()
        invalidate_query_caches(trigger="artifacts.recategorize", redis=redis_client, domain=old_domain)
        invalidate_query_caches(trigger="artifacts.recategorize", redis=redis_client, domain=new_domain)
    except Exception as exc:  # noqa: BLE001 — cache bust is best-effort
        log_swallowed_error("app.routers.artifacts.recategorize_cache", exc)

    try:
        cache.log_event(
            get_redis(),
            event_type="recategorize",
            artifact_id=artifact_id,
            domain=new_domain,
            filename=artifact.get("filename", ""),
            extra={"old_domain": old_domain, "sub_category": sub_category},
        )
    except Exception as e:
        log_swallowed_error('app.routers.artifacts', e)
        logger.error(f"Redis log failed: {e}")

    return {
        "status": "success",
        "artifact_id": artifact_id,
        "old_domain": domains["old_domain"],
        "new_domain": domains["new_domain"],
        "sub_category": sub_category or config.DEFAULT_SUB_CATEGORY,
        "chunks_moved": len(chunk_ids),
    }


class RecategorizeRequest(BaseModel):
    artifact_id: str
    new_domain: str
    sub_category: str = ""
    tags: str = ""


@router.get("/artifacts/{artifact_id}/related")  # response-model-allowed: dynamic response (shape varies)
async def related_artifacts_endpoint(
    artifact_id: str,
    depth: int = Query(2, ge=1, le=4),
    max_results: int = Query(5, ge=1, le=20),
):
    """Get artifacts related to the given artifact via knowledge graph traversal."""
    try:
        driver = get_neo4j()
        return graph.find_related_artifacts(
            driver, artifact_ids=[artifact_id], depth=depth, max_results=max_results
        )
    except Exception as e:
        logger.error(f"Related artifacts error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/artifacts/{artifact_id}", response_model=ArtifactDetailEndpointResponse)
async def artifact_detail_endpoint(artifact_id: str):
    """Fetch full artifact content: Neo4j metadata + reassembled ChromaDB chunks."""
    try:
        driver = get_neo4j()
        chroma = get_chroma()

        artifact = graph.get_artifact(driver, artifact_id)
        if not artifact:
            raise HTTPException(status_code=404, detail=f"Artifact not found: {artifact_id}")

        chunk_ids = json.loads(artifact.get("chunk_ids", "[]"))
        chunks = []
        total_content = ""

        if chunk_ids:
            collection = chroma.get_or_create_collection(
                name=config.collection_name(artifact["domain"])
            )
            fetched = collection.get(ids=chunk_ids, include=["documents", "metadatas"])

            # Build sorted chunks by chunk_index
            raw_chunks = []
            for i, doc_id in enumerate(fetched["ids"]):
                meta = fetched["metadatas"][i] if fetched["metadatas"] else {}
                text = fetched["documents"][i] if fetched["documents"] else ""
                idx = int(meta.get("chunk_index", i))
                raw_chunks.append({"index": idx, "text": text})

            raw_chunks.sort(key=lambda c: c["index"])
            chunks = raw_chunks
            total_content = "\n\n".join(str(c["text"]) for c in raw_chunks)

        return {
            "artifact_id": artifact["id"],
            "title": artifact.get("filename", ""),
            "domain": artifact["domain"],
            "filename": artifact.get("filename", ""),
            "source_type": artifact.get("source_type", ""),
            "chunk_count": artifact.get("chunk_count", len(chunks)),
            "total_content": total_content,
            "chunks": chunks,
            "metadata": {
                "sub_category": artifact.get("sub_category", ""),
                "tags": artifact.get("tags", "[]"),
                "keywords": artifact.get("keywords", ""),
                "summary": artifact.get("summary", ""),
                "ingested_at": artifact.get("ingested_at", ""),
                "recategorized_at": artifact.get("recategorized_at"),
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Artifact detail error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _artifact_list_walls(request: Request, domain: str | None) -> dict[str, Any]:
    """The consumer's domain scope for the artifact list. Naming a domain
    outside it, or a read-locked one, is 403 rather than an empty page."""
    from app.services.request_policy import build_request_context
    from utils.domain_privacy import is_read_locked, locked_read_domains

    client_id = request.headers.get("x-client-id", "gui")
    allowed = build_request_context(client_id=client_id).allowed_domains_list()
    if domain and ((allowed is not None and domain not in allowed) or is_read_locked(domain, client_id)):
        raise HTTPException(
            status_code=403,
            detail={"retrieval_reason": "consumer_domain_restricted", "retrieval_skipped": True},
        )
    return {"domains": allowed, "exclude_domains": sorted(locked_read_domains(client_id))}


@router.get("/artifacts")  # response-model-allowed: dynamic response (shape varies)
async def list_artifacts_endpoint(
    response: Response,
    request: Request,
    domain: str | None = Query(None, description="Filter by domain"),
    sub_category: str | None = Query(None, description="Filter by sub-category"),
    tag: str | None = Query(None, description="Filter by tag"),
    client_source: str | None = Query(None, description="Filter by ingestion client (e.g. 'gui', 'trading-agent')"),
    since: str | None = Query(None, description="ISO date — only return artifacts ingested after this date"),
    min_quality: float | None = Query(None, ge=0, le=1, description="Minimum quality score (0-1)"),
    search: str | None = Query(None, min_length=1, max_length=200, description="Case-insensitive substring match over filename and summary"),
    include_machine: bool = Query(False, description="Include machine-named artifacts (extracted memories, audit transcripts, hex/content-hash names) — excluded from the default Library view (UX-26)"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    limit: int = Query(50, ge=1, le=500),
):
    walls = _artifact_list_walls(request, domain)
    try:
        driver = get_neo4j()
        items = graph.list_artifacts(
            driver,
            domain=domain,
            **walls,
            sub_category=sub_category,
            tag=tag,
            client_source=client_source,
            since=since,
            min_quality=min_quality,
            search=search,
            offset=offset,
            limit=limit,
            include_machine=include_machine,
            include_forgotten=False,
        )
        # WB-24: expose the true total (not the page's length) so a client
        # paging via `offset` can tell when it has fetched everything, instead
        # of assuming a returned page shorter than `limit` never happens.
        total = graph.count_artifacts(
            driver,
            domain=domain,
            **walls,
            sub_category=sub_category,
            tag=tag,
            client_source=client_source,
            since=since,
            min_quality=min_quality,
            search=search,
            include_machine=include_machine,
            include_forgotten=False,
        )
        response.headers["X-Total-Count"] = str(total)
        response.headers["X-Has-More"] = "true" if offset + len(items) < total else "false"
        return items
    except Exception as e:
        logger.error(f"List artifacts error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/recategorize")  # response-model-allowed: dynamic response (shape varies)
async def recategorize_endpoint(req: RecategorizeRequest):
    try:
        return recategorize(req.artifact_id, req.new_domain, req.sub_category, req.tags)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Recategorize error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Adaptive quality feedback
# ---------------------------------------------------------------------------

class FeedbackRequest(BaseModel):
    signal: str  # "inject" or "dismiss"
    query: str = ""  # the query that surfaced this artifact


# Quality score adjustment amounts
_INJECT_BOOST = 0.05
_DISMISS_PENALTY = 0.03


@router.post("/artifacts/{artifact_id}/feedback", response_model=ArtifactFeedbackEndpointResponse)
async def artifact_feedback_endpoint(artifact_id: str, req: FeedbackRequest):
    """Record user inject/dismiss feedback and adjust artifact quality score.

    When a user injects a KB result into their chat, its quality score gets a
    small boost. When dismissed, it gets a small penalty. This creates an
    adaptive loop where frequently-useful artifacts rise in quality-weighted
    retrieval rankings.
    """
    if req.signal not in ("inject", "dismiss"):
        raise HTTPException(status_code=400, detail="signal must be 'inject' or 'dismiss'")

    try:
        driver = get_neo4j()
        artifact = graph.get_artifact(driver, artifact_id)
        if not artifact:
            raise HTTPException(status_code=404, detail=f"Artifact not found: {artifact_id}")

        current_score = float(artifact.get("quality_score", 0.5))
        if req.signal == "inject":
            new_score = min(1.0, current_score + _INJECT_BOOST)
        else:
            new_score = max(0.0, current_score - _DISMISS_PENALTY)

        # Update quality_score on the Neo4j node
        with driver.session() as session:
            session.run(
                "MATCH (a:Artifact {id: $aid}) "
                "SET a.quality_score = $score, a.quality_scored_at = $now",
                aid=artifact_id, score=round(new_score, 4), now=utcnow_iso(),
            )

        # Bust query-result caches so re-ranked (quality-weighted) results aren't
        # served stale after the score change (AF-064/099). Scoped to the
        # artifact's own domain — already fetched above, no extra store read.
        try:
            from utils.query_cache import invalidate_query_caches

            invalidate_query_caches(
                trigger="artifacts.feedback", redis=get_redis(),
                domain=artifact.get("domain") or None,
            )
        except Exception as exc:  # noqa: BLE001 — cache bust is best-effort
            log_swallowed_error("app.routers.artifacts.feedback_cache", exc)

        # Log feedback to Redis for analytics
        try:
            cache.log_event(
                get_redis(),
                event_type="quality_feedback",
                artifact_id=artifact_id,
                domain=artifact.get("domain", ""),
                filename=artifact.get("filename", ""),
                extra={
                    "signal": req.signal,
                    "query": req.query[:200] if req.query else "",
                    "old_score": round(current_score, 4),
                    "new_score": round(new_score, 4),
                },
            )
        except Exception as exc:
            log_swallowed_error("app.routers.artifacts.feedback_redis_log", exc)

        return {
            "status": "ok",
            "artifact_id": artifact_id,
            "signal": req.signal,
            "old_score": round(current_score, 4),
            "new_score": round(new_score, 4),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Artifact feedback error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
