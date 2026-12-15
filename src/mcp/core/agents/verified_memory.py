# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Verified-fact-to-memory promotion — closes the verification → memory loop.

When the hallucination detection pipeline verifies a claim with high confidence
(NLI entailment ≥ threshold, verdict = "supported"), this module promotes it
to an empirical :Memory node with full provenance (VERIFIED_BY relationship
to the :VerificationReport, RELATES_TO the source :Artifact nodes).

Empirical memories have no decay curve — they persist permanently and receive
the highest authority boost during retrieval.

Fire-and-forget from streaming.py — never blocks the verification response.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

import sentry_sdk

import config
from core.privacy.store import get_span_store, mask_for_store, owner_key, store_ready

logger = logging.getLogger("ai-companion.verified_memory")

# Per-claim async locks guarding the dedup-then-write critical section.
# Two concurrent verifications of the same claim text must serialize their
# detect_memory_conflict → create_memory path, otherwise both can pass the
# duplicate check before either commits the :Memory node and create duplicates.
# Keyed by normalized claim hash so different claims promote in parallel.
_PROMOTE_LOCKS: dict[str, asyncio.Lock] = {}


# Provenance keys the canonical adapter can resolve from the nested
# ``sources: [{...}]`` shape onto the flat production shape.
_PROVENANCE_KEYS = (
    "source_artifact_id",
    "source_filename",
    "source_domain",
    "source_snippet",
)


def _normalize_claim(raw: Any) -> dict[str, Any]:
    """Resolve claim provenance across the three historical claim shapes.

    ``core.agents.hallucination.models`` declares one canonical claim shape and
    one adapter (``ClaimVerification.from_legacy_dict``). This module never
    adopted it: it read the *speculative* nested ``sources: [{artifact_id}]``
    shape while ``verify_claim`` has only ever emitted the flat
    ``source_artifact_id``, so every promoted memory landed with empty
    provenance — the P1.4 defect class the canonical model exists to eliminate,
    reproduced in a module that predates its adoption.

    Only **provenance** is lifted from the adapter, and only where the raw claim
    left it empty. Returning ``model_dump()`` wholesale is not safe here: it
    materializes every field with a default, so a defaulted ``status`` /
    ``similarity`` / ``claim_type`` becomes indistinguishable from a supplied
    one and silently shadows the legacy aliases (``verdict``, ``confidence``,
    ``type``) that the filters below fall back to. Defaults must not outrank
    real data.
    """
    if not isinstance(raw, dict):
        return {}
    if raw.get("source_artifact_id") or not raw.get("sources"):
        return raw  # already flat, or nothing nested to fold — no work to do
    try:
        from core.agents.hallucination.models import ClaimVerification

        resolved = ClaimVerification.from_legacy_dict(raw).model_dump()
    except Exception as exc:  # noqa: BLE001 — adapter must never block promotion
        from core.utils.swallowed import log_swallowed_error

        log_swallowed_error("core.agents.verified_memory.normalize_claim", exc)
        return raw

    merged = dict(raw)
    for key in _PROVENANCE_KEYS:
        if not merged.get(key) and resolved.get(key):
            merged[key] = resolved[key]
    if not merged.get("source_urls") and resolved.get("source_urls"):
        merged["source_urls"] = resolved["source_urls"]
    return merged


def _claim_lock(claim_text: str) -> asyncio.Lock:
    normalized = " ".join(claim_text.strip().lower().split())
    key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    # dict.setdefault is atomic under the GIL — safe across coroutines
    return _PROMOTE_LOCKS.setdefault(key, asyncio.Lock())


def _memory_exists(neo4j_driver: Any, memory_id: str) -> bool:
    if neo4j_driver is None:
        return False
    with neo4j_driver.session() as session:
        rec = session.run("MATCH (m:Memory {id: $id}) RETURN count(m) AS n", id=memory_id).single()
    return bool(rec and rec["n"])


async def promote_verified_facts(
    verification_report: dict[str, Any],
    chroma_client: Any,
    neo4j_driver: Any,
    redis_client: Any = None,
    *,
    min_confidence: float | None = None,
    min_nli_entailment: float | None = None,
    create_memory_fn: Any = None,
) -> dict[str, int]:
    """Promote high-confidence verified claims to empirical :Memory nodes.

    Only claims meeting ALL criteria are promoted:
    1. verdict == "supported"
    2. confidence >= min_confidence (default: 0.8)
    3. claim type is not ignorance/evasion (these are meta-claims, not facts)
    4. the verdict carries an NLI entailment score against its evidence and
       it is >= min_nli_entailment (default: 0.7); a claim without a score
       (cross-model agreement, external verdicts) is never promoted
    5. the verdict names a source: a KB artifact or a URL

    Creates :Memory nodes with memory_type="empirical", source="verification",
    and links them to the VerificationReport via VERIFIED_BY.

    Returns:
        {"promoted": int, "skipped_low_confidence": int,
         "skipped_duplicate": int, "skipped_type": int,
         "skipped_no_entailment": int, "skipped_no_source": int, "errors": int},
        plus "skipped_forgotten" when the conversation is forgotten and nothing ran.
    """
    if min_confidence is None:
        min_confidence = getattr(config, "VERIFIED_MEMORY_MIN_CONFIDENCE", 0.8)
    if min_nli_entailment is None:
        min_nli_entailment = getattr(config, "VERIFIED_MEMORY_MIN_NLI", 0.7)

    claims = verification_report.get("claims", [])
    report_id = verification_report.get("conversation_id", "")

    counts = {
        "promoted": 0,
        "skipped_low_confidence": 0,
        "skipped_duplicate": 0,
        "skipped_type": 0,
        "skipped_no_entailment": 0,
        "skipped_no_source": 0,
        "errors": 0,
    }

    from core.forget import registry as forget_registry
    if forget_registry.is_forgotten("conversation", report_id):
        counts["skipped_forgotten"] = len(claims)
        return counts

    # A memory is a derived pass: while the span registry is unusable its
    # masking would miss known values, so nothing is promoted (as ingest holds).
    from core.privacy.registry import known_values

    known = known_values()
    if not known.ready:
        counts["held_registry_unavailable"] = len(claims)
        return counts

    _SKIP_TYPES = {"ignorance", "evasion", "citation"}

    for raw_claim in claims:
        try:
            claim_data = _normalize_claim(raw_claim)
            verdict = claim_data.get("status", claim_data.get("verdict", ""))
            # Production claims use "similarity", verification reports use "confidence"
            confidence = float(claim_data.get("similarity", claim_data.get("confidence", 0.0)))
            # "type" is the legacy report key; "claim_type" is what the live
            # pipeline stamps. Reading only "type" made Filter 3 dead code.
            claim_type = claim_data.get("claim_type") or claim_data.get("type") or "factual"
            claim_text = claim_data.get("claim", "")
            # Real NLI entailment exists only where the claim was scored against
            # KB evidence (the kb_nli and kb verdict paths); cross-model and
            # external verdicts carry none (None here). It is never fabricated
            # from confidence — Filter 4 below refuses to promote without it.
            _raw_nli = claim_data.get("nli_entailment")
            nli_entailment = float(_raw_nli) if _raw_nli is not None else None

            # Filter 1: Only "supported" / "verified" verdicts
            if verdict not in ("supported", "verified"):
                counts["skipped_low_confidence"] += 1
                continue

            # Filter 2: Must meet confidence bar
            if confidence < min_confidence:
                counts["skipped_low_confidence"] += 1
                continue

            # Filter 3: Skip meta-claim types and citation artifacts
            if claim_type in _SKIP_TYPES:
                counts["skipped_type"] += 1
                continue

            # Filter 4: the entailment bar. Until 2026-10 a claim with no NLI
            # score gated on confidence instead, so a second model agreeing at
            # 1.0 cleared a bar meant for entailment against evidence and its
            # sentences became empirical memories. Agreement is a verdict, not
            # grounding: no score, no promotion.
            if nli_entailment is None:
                counts["skipped_no_entailment"] += 1
                continue
            if nli_entailment < min_nli_entailment:
                counts["skipped_low_confidence"] += 1
                continue

            # A second model agreeing is a verdict, not a source. Without this
            # a refusal no pattern names ("X is not a widely recognized term, I
            # cannot provide a definition") and the sentences of a generated
            # essay became the user's empirical memories and fed later answers.
            if not claim_data.get("source_artifact_id") and not claim_data.get("source_urls"):
                counts["skipped_no_source"] += 1
                continue

            # Filter 5: Non-empty claim text
            if not claim_text or len(claim_text.strip()) < 10:
                counts["skipped_type"] += 1
                continue

            # Serialize dedup + write so two concurrent promotions of the
            # same claim cannot both pass detect_memory_conflict and create
            # duplicate :Memory nodes. Keyed per-claim so unrelated claims
            # still promote in parallel.
            # The memory's identity stays the claim as spoken; what is stored
            # and compared against stored memories is the masked text.
            stored_text, spans = mask_for_store(claim_text, known) if store_ready() else (claim_text, [])
            async with _claim_lock(claim_text):
                # Dedup: check if equivalent memory already exists
                from core.agents.memory import detect_memory_conflict

                conflicts = await detect_memory_conflict(
                    stored_text,
                    chroma_client,
                    neo4j_driver,
                    similarity_threshold=0.90,  # Higher bar: near-duplicate
                )
                if conflicts:
                    counts["skipped_duplicate"] += 1
                    logger.debug(
                        "Verified fact already exists as memory (sim=%.3f): %s",
                        conflicts[0].get("similarity", 0),
                        stored_text[:60],
                    )
                    continue

                # Create the Memory node via injected callable (keeps core/ free of app/ imports)
                if create_memory_fn is None:
                    logger.warning("promote_verified_facts: no create_memory_fn provided, skipping")
                    counts["errors"] += 1
                    continue

                # _normalize_claim has already folded the nested
                # ``sources: [{artifact_id}]`` shape onto the flat production
                # key, so one read covers both. Reading only the nested shape
                # left every promoted memory with empty provenance, because
                # verify_claim has only ever emitted the flat one.
                primary_artifact_id = claim_data.get("source_artifact_id", "")

                # One identity per claim (forget spec §6.3): the same claim is
                # one memory on every machine, and a claim the person forgot
                # keeps its forgotten id, so it is not promoted again.
                from core.forget import registry as forget_registry
                from core.retrieval.artifact_rows import (
                    VERIFIED_MEMORY_SOURCE,
                    verified_memory_id,
                    verified_memory_row_id,
                )

                memory_id = verified_memory_id(claim_text)
                if forget_registry.is_forgotten("memory", memory_id):
                    counts["skipped_forgotten"] = counts.get("skipped_forgotten", 0) + 1
                    continue
                if _memory_exists(neo4j_driver, memory_id):
                    # Already this claim's memory, perhaps superseded or merged
                    # since; promoting again must not bring it back as current.
                    counts["skipped_duplicate"] += 1
                    continue
                if spans:
                    get_span_store().record_spans(spans, owner_key("memory", memory_id), "conversations")
                memory_id = create_memory_fn(neo4j_driver, {
                    "id": memory_id,
                    "conversation_id": report_id,
                    "text": stored_text,
                    "memory_type": "empirical",
                    "source": "verification",
                    "confidence": confidence,
                    "base_score": confidence,
                    "artifact_id": primary_artifact_id,
                    # An externally verified claim has no artifact; the URLs
                    # it was checked against are its only provenance.
                    "source_urls": list(claim_data.get("source_urls") or []),
                })

                # Link to VerificationReport via VERIFIED_BY relationship.
                #
                # Sprint C change: MATCH-only, no MERGE. Pre-Sprint C this
                # block did ``MERGE (r:VerificationReport {conversation_id:
                # $rid})`` which created stub nodes with nothing but a
                # conversation_id — the exact orphan pattern m0002
                # cleans up and I1 preservation gates detect. With auto-
                # persist on /agent/hallucination (Sprint C), the real
                # report is written AFTER this path runs; if we can't
                # find one yet, we skip the link (memory still carries
                # its own provenance via RELATES_TO). The link is a
                # cross-reference convenience, not required for any
                # retrieval correctness.
                if report_id and neo4j_driver:
                    try:
                        with neo4j_driver.session() as session:
                            linked = session.run(
                                "MATCH (m:Memory {id: $mid}), "
                                "      (r:VerificationReport {conversation_id: $rid}) "
                                "MERGE (m)-[:VERIFIED_BY]->(r) "
                                "RETURN count(*) AS n",
                                mid=memory_id,
                                rid=report_id,
                            ).single()
                            if not linked or linked["n"] == 0:
                                # Report not persisted yet — expected when
                                # auto-persist runs after this path.
                                logger.debug(
                                    "verified_memory.verified_by_skipped_no_report",
                                    extra={"memory_id": memory_id, "report_id": report_id},
                                )
                    except Exception:
                        logger.exception(
                            "verified_memory.verified_by_link_failed",
                            extra={"memory_id": memory_id, "report_id": report_id},
                        )
                        sentry_sdk.capture_exception()

                # Ingest the claim text into ChromaDB conversations collection
                # so it appears in future memory recall queries
                try:
                    from datetime import datetime, timezone

                    coll_name = config.collection_name("conversations")
                    collection = chroma_client.get_or_create_collection(name=coll_name)
                    now_iso = datetime.now(timezone.utc).isoformat()
                    collection.upsert(
                        ids=[verified_memory_row_id(memory_id, stored_text)],
                        documents=[stored_text],
                        metadatas=[{
                            "artifact_id": memory_id,
                            **({"conversation_id": report_id} if report_id else {}),
                            "memory_type": "empirical",
                            "memory_source_type": VERIFIED_MEMORY_SOURCE,
                            "domain": "conversations",
                            "filename": f"verified_fact_{memory_id[:8]}",
                            "ingested_at": now_iso,
                            "decay_anchor": now_iso,
                        }],
                    )
                except Exception as exc:
                    from core.utils.swallowed import log_swallowed_error

                    log_swallowed_error("core.agents.verified_memory.chroma_ingest", exc)
                    logger.exception(
                        "verified_memory.chroma_ingest_failed",
                        extra={"memory_id": memory_id},
                    )
                    sentry_sdk.capture_exception()
                    # Recall reads this collection, so a memory that is not in
                    # it was not promoted.
                    counts["errors"] += 1
                    continue

                counts["promoted"] += 1
                logger.info(
                    "Promoted verified fact to memory (id=%s, conf=%.2f): %s",
                    memory_id, confidence, stored_text[:80],
                )

        except Exception as exc:
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error('core.agents.verified_memory', exc)
            counts["errors"] += 1
            logger.debug("Verified memory promotion failed for claim", exc_info=True)

    if counts["promoted"]:
        logger.info(
            "Verified memory promotion complete: %d promoted, %d skipped (low_conf=%d, dup=%d, type=%d), %d errors",
            counts["promoted"],
            counts["skipped_low_confidence"] + counts["skipped_duplicate"] + counts["skipped_type"],
            counts["skipped_low_confidence"],
            counts["skipped_duplicate"],
            counts["skipped_type"],
            counts["errors"],
        )

    return counts
