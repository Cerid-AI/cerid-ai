# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Stable SDK endpoints for external cerid-series consumers.

These thin facades delegate to the existing agent/health endpoints,
providing a versioned contract (``/sdk/v1/``) that survives internal
refactoring of the ``/agent/`` paths.

Consumers should send ``X-Client-ID`` for per-client rate limiting and
domain scoping.  See ``config.settings.CONSUMER_REGISTRY`` for the
per-consumer configuration and ``docs/SDK_GUIDE.md`` for the endpoint
catalogue.

``X-Client-ID`` is SELF-ASSERTED. It is an unauthenticated request header,
so a caller who holds the shared ``X-API-Key`` can name any consumer in
the registry and receive that consumer's ``allowed_domains`` and rate
budget. For an entry that does not set ``sdk_credential_env``, that is
still routing configuration: the ``strict_domains`` wall scopes
well-behaved consumers rather than containing hostile ones. An entry that
sets ``sdk_credential_env`` (the NAME of an env var, never the value) opts
into a real boundary on ``/sdk/v1``: the caller must send that variable's
value as ``X-Client-Key`` or the claim is refused. See
``app/middleware/sdk_client_credential.py``. Entries without the key are
unchanged, which is how a sibling opts in without a flag day.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel

import config

# config.features and config.taxonomy are imported as MODULES, never as
# values. ``set_tier()`` rebinds ``FEATURE_TIER`` and the taxonomy writers
# rebind ``DOMAINS``; a ``from ... import`` here would freeze a boot-time
# copy that no runtime write can reach, which is how /sdk/v1/settings served
# "pro" from a process whose /settings said "enterprise" (F023/F339/F340).
import config.features as features_mod
import config.taxonomy as taxonomy_mod
from app.middleware.idempotency import idempotent
from app.models.sdk import (
    SDKDeleteArtifactResponse,
    SDKForgetExecuteRequest,
    SDKForgetExecuteResponse,
    SDKForgetPreviewRequest,
    SDKForgetPreviewResponse,
    SDKHallucinationResponse,
    SDKHealthResponse,
    SDKIngestRequest,
    SDKLLMCompleteRequest,
    SDKLLMCompleteResponse,
    SDKMemoryExtractAcceptedResponse,
    SDKMemoryExtractJobStatus,
    SDKMemoryExtractResponse,
    SDKMemoryRecallRequest,
    SDKMemoryRecallResponse,
    SDKQueryResponse,
    SDKReferenceRequest,
    SDKReferenceResponse,
    SDKSearchRequest,
    SDKSearchResponse,
)
from app.routers.agents import (
    AgentQueryRequest,
    HallucinationCheckRequest,
    MemoryExtractionRequest,
    agent_query_endpoint,
    hallucination_check_endpoint,
    memory_extract_endpoint,
)
from app.routers.health import degradation_status, health_check, list_collections
from app.routers.plugins import list_plugins
from app.routers.sdk_version import SDK_VERSION
from app.services.external_ingest import ExternalIngestRequest, IngestResult, ingest_external
from app.services.ingest_ontology import OntologyError, apply_ontology
from app.services.ingestion import (
    accepted_file_domain,
    cite_reference,
    ingest_content,
    ingest_file,
    require_permanode_id,
)
from app.services.private_mode import private_blocks
from app.services.request_policy import build_request_context
from core.processor.job import JobState
from core.utils.swallowed import log_swallowed_error
from utils.suite_spine import note_retrieval_rows


# --- Response models (generated: single-return dict-literal routes) ---
class SdkIngestWebhookResponse(BaseModel):
    status: str
    source_id: Any
    normalized_count: Any


class SdkPluginsResponse(BaseModel):
    plugins: list
    total: Any


class SdkSettingsResponse(BaseModel):
    version: Any
    tier: Any
    features: Any


class SdkTaxonomyResponse(BaseModel):
    domains: Any
    taxonomy: Any


class SdkIngestVoiceNoteResponse(BaseModel):
    status: str
    artifact_id: Any
    transcript: Any
    transcribe_ms: Any
    word_count: Any
    reason: Any = None
    duplicate_of: Any = None
    error: Any = None



router = APIRouter(prefix="/sdk/v1", tags=["SDK"])

_PERMANODE_CLIENT = "cerid-anneal"

_503 = {"description": "One or more backend services unavailable"}
_422 = {"description": "Invalid request parameters"}
_403 = {"description": "Consumer is not allowed to query the requested domain"}


def _restricted_http() -> HTTPException:
    return _blocked_http("consumer_domain_restricted")


def _blocked_http(reason: str) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={
            "retrieval_reason": reason,
            "retrieval_skipped": True,
        },
    )


_SDK_CHUNK_CAP = 4000


def _bound_chunk(row: dict[str, Any]) -> dict[str, Any]:
    content = row.get("content")
    if not isinstance(content, str) or len(content) <= _SDK_CHUNK_CAP:
        return row
    bounded = dict(row)
    bounded["content"] = content[:_SDK_CHUNK_CAP]
    bounded["truncated"] = True
    return bounded


def _bound_sdk_body(body: dict[str, Any], client_id: str) -> dict[str, Any]:
    """Cap chunk text for suite callers. The GUI keeps the full chunk.

    ``artifact_id`` and the assembled ``context`` stay. Only the per-chunk
    ``content`` field is cut, and the row says so.
    """
    if client_id == "gui":
        return body
    for key in ("sources", "results"):
        rows = body.get(key)
        if isinstance(rows, list):
            body[key] = [
                _bound_chunk(row) if isinstance(row, dict) else row
                for row in rows
            ]
    return body


def _label_miss(body: dict[str, Any]) -> dict[str, Any]:
    """An empty result that was not refused is a miss, not a silent wall."""
    if body.get("retrieval_reason"):
        return body
    total = body.get("total_results")
    rows = body.get("sources")
    if rows is None:
        rows = body.get("results")
    if total == 0 or (total is None and not rows):
        body["retrieval_reason"] = "miss"
    return body


def _stamp_ingest(domain: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """Apply the existing ontology. A bad explicit sub-category is a 422."""
    try:
        return apply_ontology(domain, metadata, strict=True)
    except OntologyError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": str(exc),
                "allowed_sub_categories": exc.allowed,
            },
        ) from exc


def _echo_stamps(result: Any, metadata: dict[str, Any]) -> Any:
    """A duplicate short-circuit returns before the chunk is stamped."""
    if not isinstance(result, dict):
        return result
    result.setdefault("domain", metadata.get("domain"))
    if metadata.get("sub_category"):
        result.setdefault("sub_category", metadata["sub_category"])
    if metadata.get("tags_json"):
        result.setdefault("tags_json", metadata["tags_json"])
    return result


def _reject_restricted(result: Any) -> Any:
    """Empty 200 on a domain wall is how Oracle starved. Surface it as 403."""
    body = result.model_dump() if hasattr(result, "model_dump") else result
    if isinstance(body, dict) and body.get("retrieval_reason") == "consumer_domain_restricted":
        raise _restricted_http()
    return result


def _writable_domains(request: Request) -> list[str] | None:
    """Domains this consumer may write into the corpus.

    Absent ``write_domains``: ``allowed_domains`` minus record-typed read
    grants, or None when ``allowed_domains`` is None (every domain). A
    ``record_types`` entry narrows what the consumer reads in that domain;
    it is not a licence to write there.

    Present ``write_domains``: that list, in its own order, intersected with
    the domains the consumer may read. When ``allowed_domains`` is None the
    intersection is the list itself. ``write_domains: []`` writes no corpus
    domain. The key does not narrow reads.

    ``write_only_domains`` is unioned after that intersection, in its own
    order, skipping names already present. It does not narrow the
    intersection, and the read allow-list does not consult it. When the
    intersection is None (every domain), the union stays None. Absent or
    empty, it adds nothing.
    """
    from app.services.request_policy import build_request_context

    ctx = build_request_context(client_id=request.headers.get("x-client-id", "gui"))
    allowed = ctx.allowed_domains_list()
    read_only = ctx.domain_record_types_dict() or {}
    if allowed is None:
        readable: list[str] | None = None
    else:
        readable = [d for d in allowed if d not in read_only]

    listed = ctx.write_domains_list()
    if listed is None:
        base = readable
    elif readable is None:
        base = list(listed)
    else:
        readable_set = set(readable)
        base = [d for d in listed if d in readable_set]

    extra = ctx.write_only_domains_list()
    if not extra or base is None:
        return base
    seen = set(base)
    added: list[str] = []
    for domain in extra:
        if domain in seen:
            continue
        seen.add(domain)
        added.append(domain)
    return [*base, *added]


def _require_write_grant(
    request: Request, domain: str, *, resolve_empty: bool = False,
) -> str:
    """The one write-grant check for every ``/sdk/v1`` write.

    Returns the domain the write may use. 403
    ``consumer_domain_restricted`` when a restricted consumer names a
    domain outside ``_writable_domains`` (the read intersection, narrowed
    by ``write_domains`` when that key is present, then unioned with
    ``write_only_domains``). A grant of None may write any domain,
    including the empty string a caller later defaults.

    ``resolve_empty`` is only for a caller-supplied domain that may be
    omitted: one writable domain fills it in, several is 422. A target
    that was already resolved (an artifact's domain, a hard-coded store
    domain) leaves it false, so an empty domain is a 403 rather than a
    guess.
    """
    allowed = _writable_domains(request)
    if allowed is None:
        return domain
    if not domain and resolve_empty:
        if len(allowed) == 1:
            return allowed[0]
        raise HTTPException(
            status_code=422,
            detail="domain is required for this consumer",
        )
    if domain not in allowed:
        raise _restricted_http()
    return domain


def _may_read_domain(request: Request, domain: str) -> bool:
    """Whether this consumer may read ``domain``: its allow-list, less
    record-typed grants and the read-locked domains."""
    from utils.domain_privacy import is_read_locked

    client_id = request.headers.get("x-client-id", "gui")
    if is_read_locked(domain, client_id):
        return False
    ctx = build_request_context(client_id=client_id)
    allowed = ctx.allowed_domains_list()
    if allowed is None:
        return True
    return domain in allowed and domain not in (ctx.domain_record_types_dict() or {})


def _hide_unreadable(request: Request, result: Any) -> Any:
    """An ingest result names no artifact in a domain the caller may not read:
    not a duplicate's domain or filename, a near duplicate, or a related file."""
    if not isinstance(result, dict):
        return result
    held = result.get("domain")
    readable = isinstance(held, str) and bool(held) and _may_read_domain(request, held)
    hidden = dict(result)
    if result.get("status") == "duplicate" and not readable:
        hidden.pop("domain", None)
        hidden.pop("duplicate_of", None)
    # The near-duplicate search runs in the ingest domain.
    if not readable:
        hidden.pop("near_duplicate_of", None)
    related = result.get("related")
    if isinstance(related, list):
        hidden["related"] = [
            r for r in related
            if isinstance(r, dict)
            and isinstance(r.get("domain"), str)
            and r["domain"]
            and _may_read_domain(request, r["domain"])
        ]
    return hidden


def _write_only_for(request: Request) -> frozenset[str]:
    """The ``write_only_domains`` this consumer may not also read."""
    from app.services.request_policy import build_request_context

    ctx = build_request_context(client_id=request.headers.get("x-client-id", "gui"))
    extra = ctx.write_only_domains_list() or []
    allowed = ctx.allowed_domains_list()
    if allowed is None:
        return frozenset()
    read_only = ctx.domain_record_types_dict() or {}
    readable = {d for d in allowed if d not in read_only}
    return frozenset(d for d in extra if d not in readable)


def _require_removal_grant(request: Request, art: dict[str, Any]) -> None:
    """Delete and forget: the write grant, then sole authorship in a write-only domain.

    A write-only domain holds the owner's corpus as well as this consumer's
    writes, and the consumer cannot read it. Artifact ids are
    content-addressed, so another consumer's identical text lands on the same
    node. There the consumer may remove an artifact only when every recorded
    writer is itself (``writers``, kept by ``create_artifact`` and
    ``ingest_content``). A node with no ``writers`` predates the record and is
    never removable this way.
    """
    domain = art.get("domain") or ""
    _require_write_grant(request, domain)
    if domain not in _write_only_for(request):
        return
    client_id = request.headers.get("x-client-id") or ""
    writers = set(art.get("writers") or [])
    if not client_id or writers != {client_id}:
        raise _restricted_http()


def _resolve_write_domain(request: Request, domain: str) -> str:
    """Resolve a caller-supplied domain, defaulting an empty one."""
    return _require_write_grant(request, domain, resolve_empty=True)


def _require_memory_write(request: Request) -> None:
    """403 when this consumer may not write memories.

    The grant is the registry ``memory_write`` flag (derived from a
    conversations write when the key is absent), not an
    ``allowed_domains`` entry. Adding ``conversations`` would widen reads.
    """
    from app.services.request_policy import build_request_context

    client_id = request.headers.get("x-client-id", "gui")
    if not build_request_context(client_id=client_id).allows_memory_write():
        raise _restricted_http()


# ---------------------------------------------------------------------------
# Async memory-extract routing (canonical background processor)
# ---------------------------------------------------------------------------
#
# Memory extraction runs inline by default, or is handed to the canonical
# background processor (``app.processor`` / ``RedisJobQueue``, on
# ``app.state.processor_queue``) and polled for its result. The async path is
# gated the same way the retired RQ system gated it: explicit opt-in via
# ``MEMORY_QUEUE_MODE=async``, or auto-enabled on local-inference installs
# where inline extraction blows the interactive SLO. The processor worker is
# always started with the app, so the old RQ worker-liveness probe collapses
# to "the processor queue is present on app.state" — checked at enqueue time
# so a request never enqueues into a queue nobody drains (which would lose the
# memory).

# Processor lifecycle state → the SDK's stable status vocabulary. Mapping keeps
# the public ``GET /memory/extract/jobs/{job_id}`` contract unchanged across
# the RQ→processor migration.
_PROC_STATE_TO_SDK_STATUS: dict[JobState, str] = {
    JobState.PENDING: "queued",
    JobState.RUNNING: "started",
    JobState.COMPLETED: "finished",
    JobState.FAILED: "failed",
    JobState.HELD: "failed",
    JobState.PAUSED: "deferred",
}


def _memory_async_enabled() -> bool:
    """True when ``/sdk/v1/memory/extract`` defaults to the async path.

    ``MEMORY_QUEUE_MODE`` is the ONLY switch. This used to also return True
    whenever the active provider was local, which silently flipped the
    response code to 202 on the shipped local-inference target while the
    endpoint description, docs/SDK_GUIDE.md and .env.example all said 202
    happens when MEMORY_QUEUE_MODE=async. Both bundled SDK clients validate
    the body without checking the status and default every count to 0, so
    that 202 read as "0 memories extracted" — a well-formed report of a
    broken pipeline for a job that actually ran. An operator who wants
    fire-and-forget on local inference sets the documented knob.
    """
    return str(getattr(config, "MEMORY_QUEUE_MODE", "sync")).lower() == "async"


# ---------------------------------------------------------------------------
# Core endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/query",
    response_model=SDKQueryResponse,
    summary="KB Query",
    description="Multi-domain knowledge base search with hybrid BM25+vector retrieval and optional LLM reranking. "
    "Results are scoped by the consumer's allowed_domains in CONSUMER_REGISTRY.",
    responses={403: _403, 422: _422, 503: _503},
)
async def sdk_query(req: AgentQueryRequest, request: Request):
    if private_blocks(2):
        raise _blocked_http("private_mode")
    result = _reject_restricted(await agent_query_endpoint(req, request))
    if isinstance(result, dict):
        client_id = request.headers.get("x-client-id", "gui")
        _bound_sdk_body(result, client_id)
        _label_miss(result)
        sources = result.get("sources")
        rows = sources if isinstance(sources, list) and sources else result.get("results")
        note_retrieval_rows(client_id, rows)
    return result


@router.post(
    "/hallucination",
    response_model=SDKHallucinationResponse,
    summary="Hallucination Detection",
    description="Verify factual claims in a response against the KB. Returns per-claim status "
    "(verified/unverified/uncertain) with sources and confidence scores.",
    responses={422: _422, 503: _503},
)
async def sdk_hallucination(req: HallucinationCheckRequest, request: Request):
    return await hallucination_check_endpoint(req, request)


@router.post(
    "/memory/extract",
    summary="Memory Extraction",
    description=(
        "Extract facts, decisions, and preferences from conversation text "
        "and store as KB artifacts. Deduplicates against existing memories.\n\n"
        "``MEMORY_QUEUE_MODE`` on the server is the only thing that selects "
        "the response code, and it ships as ``sync``. When it is set to "
        "``async`` (and a worker is running), the default behaviour is "
        "**fire-and-forget**: returns ``202 Accepted`` immediately with a "
        "``job_id`` and a ``status_url``, and **no counts** — a 202 body "
        "carries no ``memories_extracted``. Poll "
        "``GET /sdk/v1/memory/extract/jobs/{job_id}`` for the result. "
        "Clients MUST branch on the status code: 200 is a result envelope, "
        "202 is a job receipt.\n\n"
        "Pass ``?wait=true`` to force the synchronous path (waits for the "
        "full extract → consolidate → store pipeline before responding) — "
        "use for callers that need the result envelope inline."
    ),
    responses={
        200: {"model": SDKMemoryExtractResponse, "description": "Sync result (wait=true or queue disabled)"},
        202: {"model": SDKMemoryExtractAcceptedResponse, "description": "Accepted for async processing"},
        403: _403,
        422: _422,
        503: _503,
    },
)
async def sdk_memory_extract(req: MemoryExtractionRequest, request: Request, wait: bool = False):
    """Default-async endpoint with sync escape hatch.

    Routing:
      * ``wait=true`` OR ``MEMORY_QUEUE_MODE != async``  → sync path
        (existing behaviour: full extract→consolidate→store, returns
        ``SDKMemoryExtractResponse`` 200).
      * Otherwise  → enqueue + 202 ``SDKMemoryExtractAcceptedResponse``.

    The sync escape hatch keeps every existing caller binary-compatible
    until they choose to switch. New callers should default to async and
    poll the status endpoint — that's what the systemic class-of-problem
    answer asks for: post-fact annotation work doesn't belong on the
    request critical path.
    """
    from fastapi.responses import JSONResponse

    # Before extraction or enqueue. A consumer without memory_write stores
    # nothing and queues nothing.
    _require_memory_write(request)
    queue = getattr(request.app.state, "processor_queue", None)

    if wait or queue is None or not _memory_async_enabled():
        # Sync path — also the fail-safe fallback when the processor queue is
        # not up: enqueuing into a queue nobody drains would lose the memory.
        # Idempotency-Key (GA P0.5 D1) on the sync path only; the async/202 path
        # is already job-id idempotent via the queue record.
        return await idempotent(request, lambda: memory_extract_endpoint(req))

    from app.db.redis import turn_text
    from app.deps import get_redis
    from app.processor.jobs.memory_extract import MemoryExtractJob, enqueue_payload

    # The text goes under its conversation, the job record holds only a
    # reference (forget spec §6.5). The worker re-instantiates the job as
    # ``MemoryExtractJob(**record.payload)``.
    payload = await asyncio.to_thread(enqueue_payload, req.response_text, req.conversation_id, req.model)
    record = MemoryExtractJob(**payload).new_record(payload=payload)
    try:
        job_id = await queue.enqueue(record)
    except Exception:
        turn_text.discard(get_redis(), payload["text_key"])
        raise
    accepted = SDKMemoryExtractAcceptedResponse(
        job_id=job_id,
        status="queued",
        status_url=f"/sdk/v1/memory/extract/jobs/{job_id}",
        conversation_id=req.conversation_id,
    )
    return JSONResponse(
        status_code=202,
        content=accepted.model_dump(),
        headers={"Location": accepted.status_url},
    )


@router.get(
    "/memory/extract/jobs/{job_id}",
    response_model=SDKMemoryExtractJobStatus,
    summary="Memory Extract Job Status",
    description=(
        "Poll for the result of an async memory_extract job. Status "
        "transitions: ``queued → started → finished`` (success) or "
        "``queued → started → failed`` (worker error). The ``result`` "
        "field is populated only when ``status='finished'``; ``error`` "
        "is populated only when ``status='failed'``."
    ),
    responses={404: {"description": "Unknown job_id"}, 503: _503},
)
async def sdk_memory_extract_job_status(
    job_id: str, request: Request
) -> SDKMemoryExtractJobStatus:
    queue = getattr(request.app.state, "processor_queue", None)
    if queue is None:
        raise HTTPException(
            status_code=503,
            detail="Background processor queue is not available.",
        )

    record = await queue.get(job_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")

    status = _PROC_STATE_TO_SDK_STATUS.get(record.state, "unknown")
    payload: dict = {
        "job_id": job_id,
        "status": status,
        "enqueued_at": record.enqueued_at.isoformat() if record.enqueued_at else None,
        "started_at": record.started_at.isoformat() if record.started_at else None,
        "ended_at": record.completed_at.isoformat() if record.completed_at else None,
        "result": None,
        "error": None,
    }
    if status == "finished":
        # The worker stores the SDKMemoryExtractResponse envelope under the
        # job's text key, not in the record; Pydantic re-validates here so
        # any drift is loud. A forgotten conversation has no result left.
        from app.processor.jobs.memory_extract import stored_result

        envelope = await asyncio.to_thread(stored_result, str((record.payload or {}).get("text_key") or ""))
        if envelope is not None:
            payload["result"] = SDKMemoryExtractResponse(**envelope).model_dump()
    elif status == "failed":
        payload["error"] = record.error_message or "worker failure"

    return SDKMemoryExtractJobStatus(**payload)


@router.post(
    "/llm/complete",
    response_model=SDKLLMCompleteResponse,
    summary="Smart-routed LLM completion",
    description=(
        "Tier-aware LLM completion. Consumers describe the task "
        "(`task_type`, `cost_sensitivity`); the smart_router selects the "
        "best model from FREE / CHEAP / CAPABLE / RESEARCH / EXPERT tiers, "
        "preferring Ollama when available. Returns content plus the model "
        "actually used and an estimated cost-per-1K-tokens for budget tracking."
    ),
    responses={422: _422, 503: _503},
)
async def sdk_llm_complete(req: SDKLLMCompleteRequest) -> SDKLLMCompleteResponse:
    # Private Mode L2+ server-side gate (same contract as /chat/stream): a
    # direct SDK caller can pre-assemble KB/memory context into messages;
    # strip it before generation so the model never sees the KB at L2+.
    from app.services.private_mode import strip_injected_context
    from core.routing.egress import EgressRefused
    from core.routing.smart_router import (  # noqa: F401  (EXPERT_MODELS import for cost lookup)
        EXPERT_MODELS,
        BudgetUnsatisfiableError,
    )
    from core.utils.llm_client import route_and_call

    req.messages = strip_injected_context(req.messages)

    try:
        content, decision = await route_and_call(
            messages=req.messages,
            query=req.query or (req.messages[-1].get("content", "")[:200] if req.messages else ""),
            task_type=req.task_type,
            temperature=req.temperature,
            max_tokens=req.max_tokens,
            response_format=req.response_format,
            cost_sensitivity=req.cost_sensitivity,
            slo_budget_ms=req.slo_budget_ms,
        )
    except BudgetUnsatisfiableError as exc:
        # Fail fast so the caller can route to direct providers — silently
        # downgrading the tier would hide a quality drop. Retry-After is in
        # seconds (rounded up from ms) per RFC 7231 § 7.1.3.
        retry_after_s = max(1, (exc.retry_after_ms + 999) // 1000)
        raise HTTPException(
            status_code=503,
            detail={
                "error": "slo_budget_exceeded",
                "message": str(exc),
                "retry_after_ms": exc.retry_after_ms,
                "floor_p95_ms": exc.floor_p95_ms,
                "eligible_tier": exc.eligible_tier,
            },
            headers={"Retry-After": str(retry_after_s)},
        )
    except EgressRefused as exc:
        raise HTTPException(status_code=403, detail={"error": "egress_refused", "message": str(exc)}) from None
    return SDKLLMCompleteResponse(
        content=content,
        model=decision.model,
        provider=decision.provider,
        reason=decision.reason,
        estimated_cost_per_1k=decision.estimated_cost_per_1k,
        tier_p95_ms=decision.tier_p95_ms,
    )


def _with_sdk_versions(payload: dict) -> dict:
    """Stamp the two distinct versions a consumer needs to tell apart.

    ``version`` is the /sdk/v1 contract version — what a consumer negotiates
    against. ``app_version`` is the application build serving it. The two
    health endpoints used to disagree because one overwrote ``version`` with
    the SDK version and the other passed the app version through under the
    same key.
    """
    payload["app_version"] = payload.get("version")
    payload["version"] = SDK_VERSION
    return payload


def _internal_llm_snapshot() -> dict:
    """The LLM backend that would actually serve a request, right now.

    Resolved through ``get_routing_snapshot`` — the same authority
    /health/detailed reports — rather than from an import-time copy of
    INTERNAL_LLM_MODEL, which advertised a model the backend does not serve.
    """
    import os

    block: dict[str, Any] = {"provider": config.INTERNAL_LLM_PROVIDER, "model": "unset"}
    try:
        from core.utils.inference_routing import get_routing_snapshot

        block = dict(get_routing_snapshot().get("llm") or block)
    except Exception as exc:  # noqa: BLE001 — observability boundary
        log_swallowed_error("sdk.internal_llm_snapshot", exc)
    block["ollama_enabled"] = os.getenv("OLLAMA_ENABLED", "false").lower() in ("true", "1")
    return block


@router.get(
    "/health",
    response_model=SDKHealthResponse,
    summary="Health Check",
    description="Service connectivity and consumer-relevant feature flags. "
    "Returns 'healthy' when all services are connected, 'degraded' otherwise.",
)
def sdk_health():
    from config.features import FEATURE_TOGGLES

    base = _with_sdk_versions(health_check())
    base["features"] = {
        k: v for k, v in FEATURE_TOGGLES.items()
        if k in (
            "enable_hallucination_check",
            "enable_feedback_loop",
            "enable_self_rag",
            "enable_memory_extraction",
        )
    }
    base["internal_llm"] = _internal_llm_snapshot()
    base["embedding_vector_space"] = _sdk_vector_space()
    return base


_VECTOR_SPACE_TOP = ("status", "checked_at", "collections_checked", "sampled", "out_of_space",
                     "unverifiable", "max_fraction")
_VECTOR_SPACE_ROW = ("collection", "sampled", "out_of_space", "unverifiable", "fraction",
                     "median_self_similarity")


def _sdk_vector_space() -> dict[str, Any]:
    """The root /health vector-space verdict, for a sibling deciding whether to
    post into a collection. Status, timestamps, numbers and collection names:
    the probe's free-text ``reason`` stays on the root route."""
    from app.startup.invariants import get_vector_space_snapshot

    try:
        snap = get_vector_space_snapshot()
    except Exception as exc:  # noqa: BLE001 — unreadable is reported, not "ok"
        log_swallowed_error("app.routers.sdk.vector_space", exc)
        return {"status": "unavailable"}
    out: dict[str, Any] = {k: snap[k] for k in _VECTOR_SPACE_TOP if k in snap}
    for key in ("mismatched", "collections"):
        rows = snap.get(key)
        if isinstance(rows, list):
            out[key] = [
                {k: row[k] for k in _VECTOR_SPACE_ROW if k in row}
                for row in rows if isinstance(row, dict)
            ]
    return out


# ---------------------------------------------------------------------------
# Ingest endpoints
# ---------------------------------------------------------------------------


@router.post(  # response-model-allowed: dynamic response (shape varies)
    "/ingest",
    summary="Ingest Text",
    description=(
        "Ingest text into a domain the consumer may write. Only cerid-anneal may post permanode_id "
        "(403 otherwise), and a domain it may write but not read takes only a permanode ingest (422 without one)."
    ),
    responses={403: _403, 422: _422, 503: _503},
)
async def sdk_ingest(req: SDKIngestRequest, request: Request):
    # A restricted consumer writes only into its own domains, as /ingest/upload
    # already enforced; an unrestricted one keeps the "general" default.
    domain = _resolve_write_domain(request, req.domain or "") or "general"
    client_id = request.headers.get("x-client-id")
    if req.permanode_id and client_id != _PERMANODE_CLIENT:
        raise HTTPException(status_code=403, detail="permanode_id is posted only by cerid-anneal")
    # A domain this consumer writes but cannot read takes only judged
    # permanode text, never free text it could not see again.
    if domain in _write_only_for(request) and not req.permanode_id:
        raise HTTPException(
            status_code=422,
            detail=f"{domain} is write-only for this consumer: post a permanode_id with its decision",
        )
    # Preserve client-supplied provenance metadata (GA P0.2): external clients
    # pass rich metadata (title / provenance / source_file / …). Keep the
    # legacy `tags` field alongside it rather than overwriting with tags-only.
    metadata = dict(req.metadata or {})
    metadata.pop("permanode_id", None)
    metadata.pop("source_path", None)
    metadata.setdefault("tags", "" if req.tags is None else req.tags)
    # The header is the consumer. It wins over a body field of the same name.
    if client_id:
        metadata["client_source"] = client_id
    metadata = _stamp_ingest(domain, metadata)
    permanode_id = None
    sensitivity = None
    decision = None
    reason = None
    if client_id == _PERMANODE_CLIENT and req.permanode_id:
        try:
            permanode_id = require_permanode_id(req.permanode_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        sensitivity = req.sensitivity
        decision = req.decision
        reason = req.reason

    def _write() -> Any:
        # Idempotency-Key (GA P0.5 D1): a retried ingest with the same key does not
        # double-write. No-op when the header is absent.
        return _hide_unreadable(
            request,
            _echo_stamps(
                ingest_content(
                    req.content,
                    domain=domain,
                    metadata=metadata,
                    permanode_id=permanode_id,
                    sensitivity=sensitivity,
                    decision=decision,
                    reason=reason,
                ),
                metadata,
            ),
        )

    return await idempotent(request, _write)


@router.post("/ingest/file", summary="Ingest File", responses={403: _403, 422: _422, 503: _503})  # response-model-allowed: dynamic response (shape varies)
async def sdk_ingest_file(req: dict, request: Request):
    # Same write scope as /ingest. An unrestricted consumer's empty domain
    # still means "categorize it".
    domain = _resolve_write_domain(request, req.get("domain") or "")
    if domain in _write_only_for(request):
        raise _restricted_http()
    metadata = dict(req.get("metadata") or {})
    client_id = request.headers.get("x-client-id") or ""
    if client_id:
        metadata["client_source"] = client_id
    if domain:
        metadata = _stamp_ingest(domain, metadata)
    stamps = {
        key: value
        for key, value in metadata.items()
        if isinstance(value, str) and key in {
            "sub_category", "tags_json", "kind", "source_kind", "client_source",
        }
    }
    # Idempotency-Key (GA P0.5 D1): a retried file ingest with the same key
    # returns the first result instead of ingesting the file twice.
    return await idempotent(
        request,
        lambda: ingest_file(
            req.get("file_path", ""),
            domain=domain,
            tags=req.get("tags", ""),
            categorize_mode=req.get("categorize_mode", ""),
            client_source=client_id,
            extra_metadata=stamps or None,
        ),
    )


@router.post(  # response-model-allowed: dynamic response (shape varies)
    "/ingest/document",
    summary="Ingest Document Bytes",
    description=(
        "Parse one uploaded document and store the extracted text under a permanode id. "
        "Only cerid-anneal may post it. The bytes are not kept and no path is stored. "
        "An empty extraction stores nothing. Ordinary text is admitted only to general."
    ),
    responses={403: _403, 422: _422, 503: _503},
)
async def sdk_ingest_document(
    request: Request,
    file: UploadFile = File(...),
    domain: str = Form("general"),
    permanode_id: str = Form(""),
    sensitivity: str = Form(""),
    decision: str = Form(""),
    reason: str = Form(""),
    verdict: str = Form(""),
    title: str = Form(""),
):
    from app.routers.upload import MAX_UPLOAD_BYTES
    from app.services.document_bytes import ingest_document_bytes
    from app.services.ingestion import require_permanode_id

    client_id = request.headers.get("x-client-id")
    if client_id != _PERMANODE_CLIENT:
        raise HTTPException(status_code=403, detail="document bytes are posted only by cerid-anneal")
    resolved = _resolve_write_domain(request, domain)
    try:
        pid = require_permanode_id(permanode_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"File too large. Maximum: {MAX_UPLOAD_BYTES} bytes")

    async def _work() -> Any:
        try:
            result = await asyncio.to_thread(
                ingest_document_bytes,
                file.filename or "",
                raw,
                domain=resolved,
                permanode_id=pid,
                sensitivity=sensitivity,
                decision=decision,
                reason=reason,
                verdict=verdict,
                title=title,
                client_source=client_id or "",
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _hide_unreadable(request, result)

    # Idempotency-Key (GA P0.5 D1): a retried document post with the same key
    # stores the text once.
    return await idempotent(request, _work)


@router.post(
    "/ingest/external",
    response_model=IngestResult,
    summary="Generic external ingest",
    description=(
        "Accept an arbitrary JSON payload from any external service and ingest "
        "its content into the Cerid knowledge base.  The caller supplies a "
        "``field_mappings`` config that declares how to extract canonical fields "
        "(content, source URI, timestamp, tags, title, external ID) from the "
        "raw ``payload``.  A single payload can map to N ingest items via array "
        "fan-out (e.g. ``highlights[].text``).  "
        "The ``source_type`` label is stored as provenance metadata and is never "
        "branched on in code — this endpoint is generic and not special-cased "
        "for any particular service.  "
        "Each mapping value is a dotted path into the payload: ``text`` reads "
        "``payload['text']``, ``meta.source.url`` walks nested objects, and "
        "``highlights[].text`` fans out to one item per array element. "
        "``content`` and ``source_uri`` must both fan out or both be plain; "
        "mixing them is a mapping failure. Recognised keys: ``content``, "
        "``source_uri``, ``ts``, ``tags``, ``title``, ``id``.\n\n"
        "**Failures are reported in the body, not the status line.** A "
        "mapping failure — an unresolvable path or a fan-out mismatch — "
        "returns ``200`` with ``accepted: 0`` and one entry in ``errors`` "
        "carrying ``phase: \"mapping\"``; per-item ingest failures return "
        "``200`` with the successes counted in ``accepted`` and one ``errors`` "
        "entry per failed item, keyed by its ``index``. Callers MUST inspect "
        "``errors`` and ``accepted`` rather than treating ``200`` as "
        "\"everything stored\"."
    ),
    responses={
        200: {
            "description": (
                "Batch processed. Per-item and mapping failures appear in "
                "``errors``; ``accepted`` counts what was actually stored."
            ),
        },
        403: _403,
        422: {"description": "Malformed request body (schema validation)"},
        503: _503,
    },
)
async def sdk_ingest_external(request: ExternalIngestRequest, http_request: Request) -> IngestResult:
    # ExternalIngestRequest has no domain field. ingest_external always
    # stores into "general". Refuse before the batch is mapped or written.
    _require_write_grant(http_request, "general")
    from core.context.identity import get_tenant_id

    tenant = get_tenant_id()
    # Idempotency-Key (GA P0.5 D1): `request` here is the body model; headers
    # live on the FastAPI `http_request`. No-op without the header.
    return await idempotent(http_request, lambda: ingest_external(request, tenant=tenant))


# ---------------------------------------------------------------------------
# Webhook receiver — generic inbound HTTP endpoint per (:Source)
# ---------------------------------------------------------------------------


@router.post(
    "/ingest/webhook/{token}",
    summary="Token-gated webhook receiver",
    description=(
        "Generic inbound endpoint for any external service. The ``{token}`` "
        "path segment identifies a previously-created webhook-kind Source "
        "record whose ``config`` carries the matching token + optional HMAC "
        "secret. Returns ``202 Accepted`` immediately and queues the payload "
        "for async processing.\n\n"
        "**Authentication:** the token itself is the credential. For higher "
        "assurance, configure an HMAC secret on the source and require "
        "``X-Cerid-Signature: sha256=<hex>`` on every request; mismatched "
        "signatures return 401.\n\n"
        "**Adapter routing:** payloads can carry the canonical fields "
        "directly OR the source's config can declare per-source "
        "``field_mappings`` (Readwise / Pocket / Slack / GitHub-events / "
        "etc.) that extract them from a third-party-shaped payload."
    ),
    responses={
        404: {"description": "Unknown webhook token"},
        401: {"description": "HMAC signature missing or invalid"},
    },
    status_code=202,
 response_model=SdkIngestWebhookResponse)
async def sdk_ingest_webhook(token: str, request: Request) -> dict[str, str]:
    """Token-gated webhook receiver. See module docstring.

    Idempotency-Key (GA P0.5 D1): a redelivered payload carrying the same key
    is accepted once. Senders that omit the header — most third-party webhook
    producers — are unaffected; ``idempotent`` runs the work unchanged.
    """
    # No consumer domain gate. The path token (and an optional HMAC on the
    # source) is the credential. This route does not read X-Client-ID, so
    # there is no consumer whose grant could be enforced. The payload is
    # queued for the source the token names; which domain that source
    # writes is the drain's choice, not a header a third-party sender
    # does not present.
    return await idempotent(request, lambda: _sdk_ingest_webhook_impl(token, request))


async def _sdk_ingest_webhook_impl(token: str, request: Request) -> dict[str, str]:
    """Webhook body — split out so the route can wrap it in ``idempotent``."""
    import json as _json

    from app.db.neo4j import sources as srcdb
    from app.deps import get_neo4j, get_redis
    from app.services.webhook_tokens import (
        find_webhook_source,
        verify_hmac_signature,
    )
    from core.utils.swallowed import log_swallowed_error
    from core.utils.time import utcnow_iso

    driver = get_neo4j()

    # Resolve the webhook source by token.
    source = find_webhook_source(driver, token)
    if source is None:
        raise HTTPException(status_code=404, detail="Unknown webhook token")

    # Read body once; HMAC + ingestion both need it.
    body = await request.body()

    # Optional HMAC verification when the source's config declares a secret.
    config = source.get("config", {}) or {}
    secret = config.get("hmac_secret") if isinstance(config, dict) else None
    signature_header = request.headers.get("X-Cerid-Signature", "")
    if secret and not verify_hmac_signature(secret, body, signature_header):
        raise HTTPException(
            status_code=401,
            detail="HMAC signature missing or invalid",
        )

    try:
        payload = _json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, _json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail=f"Malformed JSON: {exc}")

    source_id = source["id"]

    # Adapter-recipe routing. If the source declares a provider
    # (e.g., kind=chat_capture + provider=slack), look up the
    # matching recipe and normalize the payload into one or more
    # CanonicalArtifact records before enqueue. Falls back to raw
    # payload pass-through when no recipe is registered.
    try:
        srcdb.update_source_status(driver, source_id, status="connected")
    except Exception as exc:  # noqa: BLE001 — observability boundary
        log_swallowed_error(
            "sdk_ingest_webhook.update_status",
            exc,
            context={"source_id": source_id},
        )

    provider = (config.get("provider") or "").strip() if isinstance(config, dict) else ""
    normalized: list[dict] | None = None
    requires_sig = False
    if provider:
        try:
            # Side-effect-imports the adapter package (registers recipes).
            import core.ingest.adapters as _adapters  # noqa: F401
            from core.ingest.adapters.registry import get_recipe

            recipe = get_recipe(source["kind"], provider)
            if recipe is not None:
                requires_sig = bool(getattr(recipe, "requires_signature", False))
                artifacts = recipe.fn(payload, config or {})
                normalized = [
                    {
                        "title": a.title,
                        "content": a.content,
                        "url": a.url,
                        "timestamp": a.timestamp,
                        "provider": a.provider,
                        "raw": a.raw,
                    }
                    for a in artifacts
                ]
        except Exception as exc:  # noqa: BLE001 — observability boundary
            log_swallowed_error(
                "sdk_ingest_webhook.recipe",
                exc,
                context={"source_id": source_id, "provider": provider},
            )

    # Enforce the recipe's signature mandate: a provider whose recipe declares
    # requires_signature (e.g. github, stripe) MUST have an hmac_secret on the
    # source to verify against — otherwise the receiver silently accepts
    # unauthenticated payloads. The HMAC value-check above only fires when a
    # secret is present; this closes the "mandated but unconfigured" gap.
    if requires_sig and not secret:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Provider {provider!r} requires HMAC signing; configure an "
                "hmac_secret on the source before sending webhooks."
            ),
        )

    # Only acknowledge (202) once the payload is durably enqueued. If the
    # queue is unavailable or the push fails, return 503 so the sender
    # retries per webhook conventions — acknowledging a payload we dropped
    # is irrecoverable data loss with no retry signal to the sender.
    redis_client = get_redis()
    if redis_client is None:
        raise HTTPException(
            status_code=503,
            detail="Webhook queue unavailable; please retry.",
        )
    try:
        redis_client.rpush(
            f"cerid:webhook_inbox:{source_id}",
            _json.dumps(
                {
                    "received_at": utcnow_iso(),
                    "payload": payload,
                    "normalized": normalized,
                },
            ),
        )
    except Exception as exc:  # noqa: BLE001 — surfaced as 503 below
        log_swallowed_error(
            "sdk_ingest_webhook.enqueue",
            exc,
            context={"source_id": source_id},
        )
        raise HTTPException(
            status_code=503,
            detail="Failed to enqueue webhook payload; please retry.",
        ) from exc

    return {
        "status": "accepted",
        "source_id": source_id,
        "normalized_count": str(len(normalized)) if normalized is not None else "0",
    }


# ---------------------------------------------------------------------------
# Voice-note ingest — multipart upload → transcript → artifact
# ---------------------------------------------------------------------------


@router.post(
    "/ingest/voice-note",
    summary="Voice-note transcribe + ingest",
    description=(
        "Accepts a short audio clip (WAV / WebM / M4A — anything ffmpeg can "
        "decode), transcribes it with the bundled whisper.cpp pipeline, and "
        "ingests the transcript as an artifact linked to a voice_note Source.\n\n"
        "Recommended clip length: 30 s – 5 min. Larger clips should route "
        "through the Meeting Capture pipeline (``/meetings``) instead."
    ),
    responses={
        200: {
            "description": (
                "Transcribed, but no artifact was created — ``status`` is "
                "``duplicate`` (see ``duplicate_of``), ``dropped`` or "
                "``skipped`` (see ``reason``). The transcript is still "
                "returned."
            ),
        },
        201: {"description": "Transcribed and stored as a new artifact"},
        403: _403,
        422: {"description": "Invalid audio payload"},
        500: {"description": "Transcription pipeline failure"},
        501: {"description": "Whisper runtime deps not installed"},
        502: {
            "description": (
                "Transcribed, but the ingest pipeline failed — see ``error``"
            ),
        },
    },
    status_code=201,
 response_model=SdkIngestVoiceNoteResponse)
async def sdk_ingest_voice_note(request: Request, response: Response) -> dict:
    """Multipart upload → transcript → artifact.

    The endpoint is *synchronous*: the wizard waits for the transcript
    so it can pulse the duration and surface a snippet in the F11
    overlay's result step. Long-running transcription (>10s) is the
    caller's signal to switch to the Meeting Capture pipeline.

    Idempotency-Key (GA P0.5 D1): a retry carrying the same key returns the
    first transcript instead of re-running transcription and creating a
    duplicate artifact.
    """
    # The transcript is stored in the hard-coded domain "general".
    # Refuse before transcription and before ingest.
    _require_write_grant(request, "general")
    result = await idempotent(request, lambda: _sdk_ingest_voice_note_impl(request))
    response.status_code = _voice_note_status_code(result.get("status"))
    return result


#: Outcome -> HTTP status. The route declared a flat 201, so a duplicate
#: (``artifact_id: None``) and an outright ingest failure both reported
#: "Created" to callers that, per the documented pattern, read 2xx as stored.
_VOICE_NOTE_STATUS_CODES = {
    "success": 201,
    "updated": 201,
    "duplicate": 200,
    "dropped": 200,
    "skipped": 200,
}


def _voice_note_status_code(ingest_status: Any) -> int:
    """201 only when an artifact was created; 502 for an ingest failure."""
    return _VOICE_NOTE_STATUS_CODES.get(str(ingest_status), 502)


async def _sdk_ingest_voice_note_impl(request: Request) -> dict:
    """Voice-note body — split out so the route can wrap it in ``idempotent``."""
    import tempfile
    import time as _time
    from pathlib import Path as _Path

    # Multipart parse — FastAPI's File()/Form() dependency injection
    # works but Request.form() is simpler when we only need one field.
    form = await request.form()
    audio = form.get("audio")
    if audio is None or not hasattr(audio, "read"):
        raise HTTPException(status_code=422, detail="missing 'audio' multipart field")

    suffix = _Path(getattr(audio, "filename", "voice.wav")).suffix or ".wav"
    started = _time.perf_counter()

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(await audio.read())
        tmp_path = _Path(tmp.name)

    try:
        # Reuse the meeting_capture transcription path — whisper.cpp via
        # pywhispercpp. The plugin is internal-only; community builds
        # receive 501 with installation guidance.
        try:
            from plugins.meeting_capture import decode, transcribe
        except ImportError as exc:
            raise HTTPException(
                status_code=501,
                detail=(
                    f"voice-note transcription unavailable: {exc}. "
                    "Install meeting_capture plugin deps (pywhispercpp + ffmpeg)."
                ),
            ) from exc

        try:
            pcm_path = await asyncio.to_thread(decode.to_pcm16, tmp_path)
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail=f"audio decode failed: {exc}",
            ) from exc

        try:
            transcript_result = await asyncio.to_thread(transcribe.transcribe_pcm, pcm_path)
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"transcription failed: {exc}",
            ) from exc

        text = (transcript_result.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=422, detail="transcript was empty")

        # Ingest as a fresh artifact in the general domain. Metadata
        # carries the voice_note marker so retrieval can filter on it.
        from app.services.ingestion import ingest_content as _ingest_content

        ingest_result = await asyncio.to_thread(
            _ingest_content,
            text,
            "general",
            {
                "kind": "voice_note",
            },
            skip_quality=False,
        )

        elapsed_ms = int((_time.perf_counter() - started) * 1000)
        return {
            "status": ingest_result.get("status", "error"),
            "artifact_id": ingest_result.get("artifact_id"),
            "transcript": text,
            "transcribe_ms": elapsed_ms,
            "word_count": len(text.split()),
            "reason": ingest_result.get("reason"),
            "duplicate_of": ingest_result.get("duplicate_of"),
            "error": ingest_result.get("error"),
        }
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Collections / Taxonomy / Search
# ---------------------------------------------------------------------------


def _visible_domains_for(request: Request) -> list[str] | None:
    """Domains the calling consumer is scoped to, or None for unrestricted.

    Reads the same ``X-Client-ID`` → CONSUMER_REGISTRY mapping the retrieval
    endpoints use, so the discovery routes describe the KB the caller can
    actually read rather than the whole one.
    """
    ctx = build_request_context(client_id=request.headers.get("x-client-id", "gui"))
    return ctx.allowed_domains_list()


@router.get("/collections", summary="List Collections")  # response-model-allowed: dynamic response (shape varies)
def sdk_collections(request: Request):
    result = list_collections()
    allowed = _visible_domains_for(request)
    if allowed is None:
        return result
    permitted = {config.collection_name(d) for d in allowed}
    names = [c for c in result.get("collections", []) if c in permitted]
    return {"total": len(names), "collections": names}


@router.get("/taxonomy", summary="Domain Taxonomy", response_model=SdkTaxonomyResponse)
def sdk_taxonomy(request: Request):
    # Derived from TAXONOMY at read time rather than from the DOMAINS list:
    # every writer mutates TAXONOMY in place but *rebinds* DOMAINS, so the
    # keys are the live answer and the list is a snapshot.
    taxonomy = taxonomy_mod.TAXONOMY
    allowed = _visible_domains_for(request)
    if allowed is None:
        return {"domains": list(taxonomy.keys()), "taxonomy": dict(taxonomy)}
    allowed_set = set(allowed)
    return {
        "domains": list(allowed),
        "taxonomy": {k: v for k, v in taxonomy.items() if k in allowed_set},
    }


@router.get("/health/detailed", summary="Detailed Health")  # response-model-allowed: dynamic response (shape varies)
def sdk_health_detailed():
    return _with_sdk_versions(degradation_status())


@router.get("/settings", summary="SDK Settings", response_model=SdkSettingsResponse)
def sdk_settings():
    return {
        "version": SDK_VERSION,
        "tier": features_mod.current_tier(),
        "features": dict(features_mod.FEATURE_FLAGS),
    }


@router.post(
    "/search",
    summary="KB Search",
    response_model=SDKSearchResponse,
    responses={403: _403, 422: _422, 503: _503},
)
async def sdk_search(req: SDKSearchRequest, request: Request):
    """KB search under the same request policy as ``/sdk/v1/query``.

    K4 / #327: this endpoint used to take no ``Request``, so it could not read
    ``X-Client-ID`` and forwarded the caller's own ``domain`` verbatim — a
    consumer scoped to one domain read the whole KB by calling /search instead
    of /query. It now resolves the identical RequestContext, honours the
    Private-Mode L2 "skip KB" gate, and queues behind KB_POOL like its siblings.
    """
    from app.concurrency import KB_POOL, PoolTimeout
    from app.deps import get_chroma, get_graph_store, get_neo4j, get_redis
    from app.services.request_policy import build_request_context
    from core.agents.query_agent import agent_query_full

    if private_blocks(2):
        raise _blocked_http("private_mode")

    ctx = build_request_context(client_id=request.headers.get("x-client-id", "gui"))
    try:
        async with KB_POOL.acquire(timeout=2.0):
            result = await agent_query_full(
                query=req.query,
                domains=[req.domain],
                top_k=req.top_k,
                exclude_packs=req.exclude_packs,
                external_augmentation=False,
                allowed_domains=ctx.allowed_domains_list(),
                strict_domains=ctx.strict_domains,
                domain_record_types=ctx.domain_record_types_dict(),
                chroma_client=get_chroma(),
                redis_client=get_redis(),
                neo4j_driver=get_neo4j(),
                graph_store=get_graph_store(),
                skip_cache=bool(req.as_of),
                as_of=req.as_of,
            )
    except PoolTimeout as exc:
        raise HTTPException(
            status_code=503,
            detail="Retrieval is queued behind other knowledge queries. Retry in a moment.",
        ) from exc
    _reject_restricted(result)
    sources = result.get("sources", []) if isinstance(result, dict) else []
    client_id = request.headers.get("x-client-id", "gui")
    bounded = _bound_sdk_body({"results": list(sources)}, client_id)
    body: dict[str, Any] = {
        "results": bounded["results"],
        "total_results": len(sources),
        "confidence": result.get("confidence", 0.0) if isinstance(result, dict) else 0.0,
    }
    if isinstance(result, dict) and result.get("retrieval_reason"):
        body["retrieval_reason"] = result["retrieval_reason"]
    labelled = _label_miss(body)
    note_retrieval_rows(client_id, labelled.get("results"), fallback_domain=req.domain)
    return labelled


@router.get("/plugins", summary="List Plugins", response_model=SdkPluginsResponse)
def sdk_plugins():
    result = list_plugins()
    return {"plugins": [p.model_dump() for p in result.plugins], "total": result.total}


@router.post(
    "/memory/recall",
    response_model=SDKMemoryRecallResponse,
    summary="Memory Recall",
    description="Salience-aware memory recall scoped to the consumer allow-list.",
    responses={403: _403, 422: _422, 503: _503},
)
async def sdk_memory_recall(req: SDKMemoryRecallRequest, request: Request):
    from app.deps import get_chroma, get_neo4j
    from app.services.request_policy import build_request_context
    from core.agents.guarded_retrieval import guarded_recall_memories
    from core.agents.request_context import ConsumerScopeRestricted

    client_id = request.headers.get("x-client-id", "gui")
    ctx = build_request_context(client_id=client_id)
    try:
        results = await guarded_recall_memories(
            request_context=ctx,
            query=req.query,
            chroma_client=get_chroma(),
            neo4j_driver=get_neo4j(),
            top_k=req.top_k,
            as_of=req.as_of,
        )
    except ConsumerScopeRestricted:
        raise _restricted_http() from None
    except Exception as exc:  # noqa: BLE001 — empty recall, not 500
        log_swallowed_error("app.routers.sdk.memory_recall", exc)
        return SDKMemoryRecallResponse(memories=[], total=0, degraded=True)
    filtered = [
        r
        for r in (results or [])
        if r.get("adjusted_score", r.get("score", 0)) >= req.min_score
    ]
    # These rows are read from the conversations collection and carry no domain of their own.
    note_retrieval_rows(client_id, filtered, fallback_domain="conversations")
    return SDKMemoryRecallResponse(memories=filtered, total=len(filtered))


def _upload_rewrites_to_general(domain: str) -> bool:
    """``upload_file_endpoint`` keeps a domain only when it is in ``config.DOMAINS``."""
    return not domain or domain not in config.DOMAINS


def _ingest_file_keeps_domain(domain: str) -> bool:
    """True when ``/sdk/v1/ingest/file`` would store this domain, not general."""
    return bool(domain) and accepted_file_domain(domain) == domain and config.corpus_domain(domain)


def _upload_general_refusal(domain: str) -> HTTPException:
    """A restricted upload must not be filed in general, outside its grant."""
    return HTTPException(
        status_code=422,
        detail=(
            f"domain {domain!r} would be stored as general by /sdk/v1/ingest/upload; "
            "use /sdk/v1/ingest/file"
        ),
    )


async def _spool_granted_upload(
    file: UploadFile,
    domain: str,
    *,
    tags: str,
    sub_category: str,
    categorize_mode: str,
    client_id: str,
) -> Any:
    """Store an upload whose domain ``upload_file_endpoint`` would rewrite.

    That function has no parameter that keeps a domain outside
    ``config.DOMAINS``. ``ingest_file`` — the call ``/sdk/v1/ingest/file``
    uses — keeps a domain ``accepted_file_domain`` already knows, and it
    only reads a path inside the archive root. The spool is removed after
    the call; scanners skip the dot directory.
    """
    import shutil
    import tempfile
    from pathlib import Path

    from app.parsers.magic_bytes import validate_magic_bytes
    from app.routers.upload import MAX_UPLOAD_BYTES
    from config.features import check_feature

    # Same tier gate the upload endpoint applies. The byte checks match it
    # too: this path never calls that function, because the call would
    # replace ``domain`` with general.
    check_feature("file_upload_gui")
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")
    suffix = Path(file.filename).suffix.lower()
    if suffix not in config.SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported file type: '{suffix}'. "
                f"Supported: {sorted(config.SUPPORTED_EXTENSIONS)}"
            ),
        )
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File too large: {file.size} bytes. Maximum: {MAX_UPLOAD_BYTES} bytes (50 MB)",
        )
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File too large. Maximum: {MAX_UPLOAD_BYTES} bytes (50 MB)",
        )
    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Empty file")
    validate_magic_bytes(suffix, content, filename=file.filename)

    archive = Path(config.ARCHIVE_PATH)
    staging = archive / ".sdk-ingest-upload"
    try:
        staging.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _upload_general_refusal(domain) from exc

    dest_dir = Path(tempfile.mkdtemp(prefix="sdk_", dir=staging))
    dest = dest_dir / Path(file.filename).name
    try:
        dest.write_bytes(content)
        # An explicit domain did not run the categorizer. Reporting the
        # default smart mode would say that it had.
        return await ingest_file(
            str(dest),
            domain=domain,
            sub_category=sub_category,
            tags=tags,
            categorize_mode=categorize_mode or "manual",
            client_source=client_id or "upload",
        )
    finally:
        try:
            shutil.rmtree(dest_dir)
        except OSError as exc:
            log_swallowed_error(
                "app.routers.sdk.ingest_upload_spool",
                exc,
                context={"path": str(dest_dir)},
            )


@router.post(  # response-model-allowed: dynamic response (shape varies; same as /ingest)
    "/ingest/upload",
    summary="Ingest Upload",
    description="Multipart file ingest under /sdk/v1. Restricted consumers must name an allowed domain, "
    "and may not upload into a domain they can write but not read.",
    responses={403: _403, 422: _422, 503: _503},
)
async def sdk_ingest_upload(
    request: Request,
    file: UploadFile = File(...),
    domain: str = Query(""),
    tags: str = Query(""),
    sub_category: str = Query(""),
    categorize_mode: str = Query(""),
):
    from app.routers.upload import upload_file_endpoint

    resolved = _resolve_write_domain(request, domain)
    # A file carries no permanode decision, so a write-only domain refuses it.
    if resolved in _write_only_for(request):
        raise _restricted_http()
    # Operational domains (trading, anneal_*, boardroom_*) are absent from
    # config.DOMAINS, so upload_file_endpoint would file a granted upload
    # in general. A restricted consumer takes the ingest_file path instead.
    # An unrestricted consumer (gui) keeps today's upload behaviour.
    if _writable_domains(request) is not None and _upload_rewrites_to_general(resolved):
        if not _ingest_file_keeps_domain(resolved):
            raise _upload_general_refusal(resolved)

        async def _kept() -> Any:
            return await _spool_granted_upload(
                file,
                resolved,
                tags=tags,
                sub_category=sub_category,
                categorize_mode=categorize_mode,
                client_id=request.headers.get("x-client-id") or "",
            )

        return await idempotent(request, _kept)

    async def _work():
        return await upload_file_endpoint(
            file=file,
            domain=resolved,
            sub_category=sub_category,
            tags=tags,
            categorize_mode=categorize_mode,
        )

    return await idempotent(request, _work)


@router.delete(
    "/artifacts/{artifact_id}",
    response_model=SDKDeleteArtifactResponse,
    summary="Delete Artifact",
    description=(
        "Hard-delete one artifact if the consumer may write its domain. In a domain the consumer may write "
        "but not read, only an artifact no other consumer has written."
    ),
    responses={403: _403, 404: {"description": "Artifact not found"}, 422: _422, 503: _503},
)
async def sdk_delete_artifact(artifact_id: str, request: Request):
    from app.db.neo4j.artifacts import claim_removal, get_artifact
    from app.deps import get_neo4j
    from app.services.forget.engine import purge_artifact

    art = await asyncio.to_thread(get_artifact, get_neo4j(), artifact_id)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    _require_removal_grant(request, art)
    sole_writer = (art.get("domain") or "") in _write_only_for(request)

    async def _work():
        # The writers check above read the node; another consumer's identical
        # text may have landed since. The claim re-checks and marks in one
        # statement, and a claimed node takes no new writer.
        if sole_writer:
            client_id = request.headers.get("x-client-id") or ""
            if not await asyncio.to_thread(claim_removal, get_neo4j(), artifact_id, client_id):
                raise _restricted_http()
        done = await asyncio.to_thread(purge_artifact, artifact_id, requested_by="sdk")
        if not done:
            raise HTTPException(
                status_code=503,
                detail="Erasing started but a store did not finish; it is retried automatically",
            )
        chunks_removed = int(art.get("chunk_count") or 0)
        return SDKDeleteArtifactResponse(
            deleted=True,
            artifact_id=artifact_id,
            filename=art.get("filename") or "",
            chunks_removed=chunks_removed,
            message=f"Deleted artifact {artifact_id[:8]}",
        )

    return await idempotent(request, _work)


@router.post(
    "/artifacts/{artifact_id}/reference",
    response_model=SDKReferenceResponse,
    summary="Cite a reference as gone",
    description=(
        "Record that the Steward claim for this artifact is no longer current. "
        "Sets reference_state, claim_id, and cited_at. Does not delete chunks "
        "and does not forget the artifact. The caller is cerid-anneal, and the "
        "artifact must be in a domain it may write and hold a permanode id."
    ),
    responses={
        403: _403,
        404: {"description": "Artifact not found"},
        409: {"description": "The artifact holds no permanode id"},
        422: _422,
        503: _503,
    },
)
async def sdk_cite_reference(artifact_id: str, req: SDKReferenceRequest, request: Request):
    from app.db.neo4j import get_artifact_citation
    from app.deps import get_neo4j

    if request.headers.get("x-client-id") != _PERMANODE_CLIENT:
        raise HTTPException(status_code=403, detail="reference citation is cerid-anneal")
    target = await asyncio.to_thread(get_artifact_citation, get_neo4j(), artifact_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    # The id alone would let the caller mark any artifact gone, in any domain.
    _require_write_grant(request, str(target.get("domain") or ""))
    if not target.get("permanode_id"):
        raise HTTPException(status_code=409, detail="The artifact holds no permanode id")

    def _write() -> dict[str, str]:
        try:
            return cite_reference(
                artifact_id,
                reference_state=req.reference_state,
                claim_id=req.claim_id,
                cited_at=req.cited_at,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Artifact not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return await idempotent(request, _write)


_409_TOKEN = {"description": "The confirm token is unknown, expired, already used or issued to another consumer"}


def _forget_user(request: Request) -> str:
    return str(getattr(request.state, "user_id", "") or "")


def _forget_caller(request: Request) -> str:
    """Who a confirm token is bound to: the consumer, and the signed-in user when there is one."""
    caller = f"sdk:{request.headers.get('x-client-id', 'gui')}"
    user = _forget_user(request)
    return f"{caller}:{user}" if user else caller


def _require_admin_to_forget(request: Request) -> None:
    """Multi-user mode: conversations carry no owner and artifacts are shared,
    so forgetting is an admin action there, as on the /forget routes."""
    if not config.CERID_MULTI_USER:
        return
    is_admin = bool(getattr(request.state, "is_admin", False)) or getattr(request.state, "role", "") == "admin"
    if not is_admin:
        raise HTTPException(status_code=403, detail="Forgetting needs an admin in multi-user mode")


def _ensure_may_forget(request: Request, subjects: list[Any]) -> None:
    """A consumer limited to some domains may forget documents and passages in
    the domains it may write, and in a write-only domain only what it alone wrote.
    Memories and conversations carry no domain to check."""
    from app.db.neo4j.artifacts import get_artifact
    from app.deps import get_neo4j
    from core.retrieval.chunk_ids import chunk_artifact_id

    allowed = _writable_domains(request)
    if allowed is None:
        return
    driver = get_neo4j()
    for subject in subjects:
        if subject.kind in ("memory", "conversation"):
            raise _restricted_http()
        artifact_id = subject.id if subject.kind == "artifact" else chunk_artifact_id(subject.id)
        art = get_artifact(driver, artifact_id) if artifact_id else None
        if not art:
            raise HTTPException(status_code=404, detail=f"Not found: {subject.kind} {subject.id}")
        _require_removal_grant(request, art)


def _claim_permanent_removals(request: Request, subjects: list[Any], mode: str) -> None:
    """Before a permanent forget, claim each artifact in a write-only domain for
    this consumer, as the delete route does. All or none: a refused claim
    releases the ones already made."""
    from app.db.neo4j.artifacts import claim_removal, get_artifact, release_removal
    from app.deps import get_neo4j
    from core.retrieval.chunk_ids import chunk_artifact_id

    if mode != "permanent":
        return
    write_only = _write_only_for(request)
    if not write_only:
        return
    client_id = request.headers.get("x-client-id") or ""
    driver = get_neo4j()
    claimed: list[str] = []
    for subject in subjects:
        if subject.kind not in ("artifact", "chunk"):
            continue
        artifact_id = subject.id if subject.kind == "artifact" else chunk_artifact_id(subject.id)
        if not artifact_id:
            continue
        art = get_artifact(driver, artifact_id)
        if not art or (art.get("domain") or "") not in write_only or artifact_id in claimed:
            continue
        if not claim_removal(driver, artifact_id, client_id):
            for done in claimed:
                release_removal(driver, done, client_id)
            raise _restricted_http()
        claimed.append(artifact_id)


@router.post(
    "/forget/preview",
    response_model=SDKForgetPreviewResponse,
    summary="Preview a Forget",
    description=(
        "Show what forgetting the subjects would remove and issue a single-use confirm token for exactly that "
        "set and mode, valid 15 minutes. Nothing is changed. A consumer limited to some domains may forget "
        "only documents and passages in the domains it may write, and in a domain it may write but not read, "
        "only what no other consumer has written. In multi-user mode only an admin may forget."
    ),
    responses={403: _403, 404: {"description": "A subject was not found"}, 422: _422, 503: _503},
)
async def sdk_forget_preview(req: SDKForgetPreviewRequest, request: Request):
    from app.deps import get_redis
    from app.services.forget import confirm
    from app.services.forget.subjects import parse_subjects

    _require_admin_to_forget(request)
    try:
        subjects = parse_subjects(req.subjects)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await asyncio.to_thread(_ensure_may_forget, request, subjects)
    result = await asyncio.to_thread(
        confirm.preview_for_token, get_redis(), subjects, req.mode, _forget_caller(request),
        may_forget=lambda shown: _ensure_may_forget(request, shown),
    )
    return SDKForgetPreviewResponse(**result)


@router.post(
    "/forget/execute",
    response_model=SDKForgetExecuteResponse,
    summary="Execute a Forget",
    description=(
        "Forget what a confirm token from `/forget/preview` was issued for, in the mode it was previewed with. "
        "The token works once and only for the consumer it was issued to; send an Idempotency-Key to retry "
        "safely."
    ),
    responses={403: {"description": "Multi-user mode and the caller is not an admin"}, 409: _409_TOKEN, 422: _422, 503: _503},
)
async def sdk_forget_execute(req: SDKForgetExecuteRequest, request: Request):
    from app.deps import get_redis
    from app.services.forget import confirm, engine

    _require_admin_to_forget(request)

    async def _work():
        try:
            result = await asyncio.to_thread(
                confirm.execute, get_redis(), req.confirm_token, _forget_caller(request), requested_by="sdk",
                user_id=_forget_user(request),
                may_execute=lambda subjects, mode: _claim_permanent_removals(request, subjects, mode),
            )
        except confirm.ConfirmTokenError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except engine.ForgetUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return SDKForgetExecuteResponse(**result)

    return await idempotent(request, _work)
