# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Settings endpoints — expose server configuration to the GUI."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

import config
import config.features as features_mod
from app.deps import get_redis
from app.services.private_mode import (
    PRIVATE_MODE_KEY,
    get_private_mode_level,
    l4_sessions_key,
    level_key,
    operator_floor_above,
)
from core.utils.swallowed import log_swallowed_error
from core.utils.version import get_version
from utils.encryption import get_encryptor
from utils.features import set_toggle
from utils.web_search import get_search_provider


# --- Response models (generated: single-return dict-literal routes) ---
class WipePrivateSessionResponse(BaseModel):
    wiped: bool
    level_after: int
    forgotten: int
    forget_id: str | None = None


class ResetPrivateModeResponse(BaseModel):
    level: int
    operator_floor: int | None = None


class UpdateSettingsEndpointResponse(BaseModel):
    status: str
    updated: Any


class RestoreSettingsDocumentRequest(BaseModel):
    """A server-signed snapshot of user/settings.json, plus in-memory values.

    ``document`` is written as the whole file, including its ``updated_at``,
    only when ``signature`` is the HMAC this process issued for that
    document and ``issued_at``. ``memory`` is applied to this process only,
    so a value that was never saved is not added to the file.
    """

    model_config = ConfigDict(extra="forbid")

    document: dict[str, Any] = Field(default_factory=dict)
    memory: dict[str, Any] = Field(default_factory=dict)
    issued_at: str
    signature: str


class RestoreSettingsDocumentResponse(BaseModel):
    restored: bool


class SettingsSnapshotResponse(BaseModel):
    """Persisted settings document and the signature that can put it back."""

    document: dict[str, Any]
    issued_at: str
    signature: str


class SetTierResponse(BaseModel):
    tier: Any
    feature_flags: Any


class SetPrivateModeResponse(BaseModel):
    level: Any
    operator_floor: int | None = None


class GetSettingsEndpointResponse(BaseModel):
    categorize_mode: Any
    chunk_max_tokens: Any
    chunk_overlap: Any
    enable_encryption: Any
    enable_feedback_loop: Any
    enable_hallucination_check: Any
    enable_memory_extraction: Any
    enable_model_router: Any
    enable_auto_inject: Any
    enable_self_rag: Any
    hallucination_threshold: Any
    auto_inject_threshold: Any
    auto_inject_max: Any
    forget_trash_days: Any
    cost_sensitivity: Any
    feature_tier: Any
    feature_flags: Any
    feature_toggles: Any
    multi_user: Any
    mcp_client_mode: Any
    mcp_client_allowlist: Any
    strict_agents_only: Any
    domains: Any
    taxonomy: Any
    storage_mode: Any
    sync_backend: Any
    machine_id: Any
    version: Any
    memory_config: dict
    bifrost_timeout: Any
    chroma_url: Any
    neo4j_uri: Any
    redis_url: Any
    archive_path: Any
    chunking_mode: Any
    hybrid_vector_weight: Any
    hybrid_keyword_weight: Any
    rerank_llm_weight: Any
    rerank_original_weight: Any
    pack_relevance_weight: Any
    temporal_half_life_days: Any
    temporal_recency_weight: Any
    enable_contextual_chunks: Any
    enable_adaptive_retrieval: Any
    adaptive_retrieval_light_top_k: Any
    enable_query_decomposition: Any
    query_decomposition_max_subqueries: Any
    enable_mmr_diversity: Any
    mmr_lambda: Any
    enable_intelligent_assembly: Any
    enable_late_interaction: Any
    late_interaction_top_n: Any
    late_interaction_blend_weight: Any
    enable_semantic_cache: Any
    semantic_cache_threshold: Any
    enable_memory_consolidation: Any
    enable_context_compression: Any
    trading_enabled: Any
    ollama_enabled: Any
    ollama_url: Any
    internal_llm_provider: Any
    internal_llm_model: Any
    rag_mode: Any
    enable_sparse_retrieval: Any
    hybrid_fusion_mode: Any
    hybrid_rrf_sparse_weight: Any
    embeddings_provider: Any
    rerank_provider: Any
    quenchforge_embed_model: Any
    quenchforge_rerank_model: Any
    processor_mode: Any
    processor_monthly_cap_usd: Any
    processor_api_cap_fallback: Any
    processor_api_threshold_tokens: Any


class EgressRow(BaseModel):
    """One outbound network path Cerid may take, and whether it's active now."""

    channel: str
    destination: str
    trigger: str
    payload_class: str
    status: str  # "local" | "external_off" | "external_on"
    setting_key: str


class EgressReport(BaseModel):
    egress: list[EgressRow]


router = APIRouter()
logger = logging.getLogger("ai-companion.settings")


def _redact_url(url: str) -> str:
    """Redact password from a connection URL (e.g. redis://:pass@host → redis://***@host)."""
    return re.sub(r"://([^@]*?)@", "://***@", url) if "@" in url else url


def _current_mcp_client_mode() -> str:
    """Read the current MCP_CLIENT_MODE for the GUI governance tab."""
    from app.services.mcp_client_policy import current_mode
    return current_mode().value


def _current_mcp_client_allowlist() -> set[str]:
    """Read the current MCP_CLIENT_ALLOWLIST for the GUI governance tab."""
    from app.services.mcp_client_policy import current_allowlist
    return current_allowlist()


def _is_strict_agents_only() -> bool:
    """Read the current STRICT_AGENTS_ONLY flag for the GUI governance tab."""
    from app.services.strict_agents_policy import is_strict_mode
    return is_strict_mode()


# ── Pydantic models ──────────────────────────────────────────────────────────

class SettingsUpdateRequest(BaseModel):
    """Subset of settings that can be changed at runtime without restart."""

    categorize_mode: str | None = Field(
        None, description="Categorization tier: manual, smart, or pro"
    )
    enable_feedback_loop: bool | None = Field(
        None, description="Toggle conversation feedback loop"
    )
    enable_hallucination_check: bool | None = Field(
        None, description="Toggle hallucination detection on feedback"
    )
    enable_memory_extraction: bool | None = Field(
        None, description="Toggle memory extraction from conversations"
    )
    hallucination_threshold: float | None = Field(
        None, ge=0.0, le=1.0, description="Confidence threshold for hallucination flagging"
    )
    cost_sensitivity: str | None = Field(
        None, description="Cost sensitivity level: low, medium, or high"
    )
    enable_auto_inject: bool | None = Field(
        None, description="Toggle automatic KB context injection for high-confidence results"
    )
    auto_inject_threshold: float | None = Field(
        None, ge=0.0, le=1.0, description="Minimum relevance score for auto-injection"
    )
    auto_inject_max: int | None = Field(
        None, ge=1, description="Maximum number of chunks auto-injected per message"
    )
    forget_trash_days: int | None = Field(
        None, ge=0, le=365,
        description="Days a forgotten item stays in the Trash before it is erased (0 = never automatically)",
    )
    enable_model_router: bool | None = Field(
        None, description="Toggle automatic model routing based on query complexity"
    )
    storage_mode: str | None = Field(
        None, description="Storage mode: extract_only or archive"
    )
    enable_self_rag: bool | None = Field(
        None, description="Toggle Self-RAG validation loop for retrieval refinement"
    )
    hybrid_vector_weight: float | None = Field(
        None, ge=0.0, le=1.0, description="Weight for vector similarity in hybrid search"
    )
    hybrid_keyword_weight: float | None = Field(
        None, ge=0.0, le=1.0, description="Weight for keyword matching in hybrid search"
    )
    rerank_llm_weight: float | None = Field(
        None, ge=0.0, le=1.0, description="Weight for LLM-based reranking score"
    )
    rerank_original_weight: float | None = Field(
        None, ge=0.0, le=1.0, description="Weight for original relevance score in reranking"
    )
    pack_relevance_weight: float | None = Field(
        None, ge=0.0, le=2.0,
        description="Knowledge-pack down-weight multiplier (Slice 7.2). <1.0 makes "
                    "personal data win ties; 1.0 = neutral. Advanced / SERVER scope.",
    )
    # Advanced RAG pipeline toggles
    enable_contextual_chunks: bool | None = Field(
        None, description="Toggle LLM-generated situational summaries on chunks"
    )
    enable_adaptive_retrieval: bool | None = Field(
        None, description="Toggle adaptive retrieval gate (skip/reduce for simple queries)"
    )
    adaptive_retrieval_light_top_k: int | None = Field(
        None, ge=1, le=20, description="Top-K for light retrieval mode"
    )
    enable_query_decomposition: bool | None = Field(
        None, description="Toggle multi-part query decomposition into parallel sub-queries"
    )
    query_decomposition_max_subqueries: int | None = Field(
        None, ge=2, le=8, description="Maximum sub-queries for query decomposition"
    )
    enable_mmr_diversity: bool | None = Field(
        None, description="Toggle MMR diversity reordering of results"
    )
    mmr_lambda: float | None = Field(
        None, ge=0.0, le=1.0, description="MMR lambda (1=pure relevance, 0=pure diversity)"
    )
    enable_intelligent_assembly: bool | None = Field(
        None, description="Toggle three-pass context assembly with facet coverage"
    )
    enable_late_interaction: bool | None = Field(
        None, description="Toggle ColBERT-inspired late interaction scoring"
    )
    late_interaction_top_n: int | None = Field(
        None, ge=2, le=20, description="Number of candidates for late interaction scoring"
    )
    late_interaction_blend_weight: float | None = Field(
        None, ge=0.0, le=0.5, description="Blend weight for late interaction score"
    )
    enable_semantic_cache: bool | None = Field(
        None, description="Toggle semantic query cache"
    )
    semantic_cache_threshold: float | None = Field(
        None, ge=0.5, le=1.0, description="Similarity threshold for cache hits"
    )
    enable_memory_consolidation: bool | None = Field(
        None, description="Enable memory dedup/consolidation during extraction"
    )
    enable_context_compression: bool | None = Field(
        None, description="Enable LLM-based conversation context compression"
    )
    rag_mode: str | None = Field(
        None, description="RAG mode: smart, always, or off"
    )

    # Cycle 3.2 — SPLADE-v3 sparse retrieval + 3-way RRF fusion.
    enable_sparse_retrieval: bool | None = Field(
        None,
        description=(
            "Toggle SPLADE++ learned-sparse retrieval (third retriever "
            "alongside vector + BM25). Defaults OFF; recommended once "
            "the corpus crosses CERID_RECOMMEND_SPARSE_AT documents."
        ),
    )
    enable_hype: bool | None = Field(
        None,
        description=(
            "Toggle HyPE (Hypothetical Prompt Embeddings) retrieval. "
            "Backed by env RETRIEVAL_HYPE_ENABLED. Surfaced via the "
            "recommender's Enable payload."
        ),
    )
    enable_parent_child_retrieval: bool | None = Field(
        None,
        description=(
            "Toggle parent-child (small-to-big) chunk retrieval. Backed "
            "by env ENABLE_PARENT_CHILD_RETRIEVAL. Surfaced via the recommender's "
            "Enable payload."
        ),
    )
    # v0.93.8 — per-workload GPU routing for Quenchforge (AMD Mac).
    embeddings_provider: str | None = Field(
        None,
        description=(
            "Where to run dense embeddings: 'sidecar' (default — auto-"
            "detects CoreML/CUDA on Mac ARM64/Linux), 'quenchforge' "
            "(opt-in GPU on Intel Mac + AMD), or 'in-process' (CPU)."
        ),
    )
    rerank_provider: str | None = Field(
        None,
        description=(
            "Where to run the cross-encoder reranker: 'sidecar' "
            "(default), 'quenchforge' (opt-in GPU on Intel Mac + AMD), "
            "or 'in-process' (CPU)."
        ),
    )
    quenchforge_embed_model: str | None = Field(
        None,
        description=(
            "GGUF model name Quenchforge serves on /v1/embeddings. "
            "Must produce 768-dim vectors to match ChromaDB. See "
            "docs/AMD_GPU_MODEL_RECOMMENDATIONS.md for vetted picks."
        ),
    )
    quenchforge_rerank_model: str | None = Field(
        None,
        description=(
            "GGUF reranker model name Quenchforge serves on /v1/rerank. "
            "BGE Reranker v2 m3 is the default recommendation."
        ),
    )
    # v0.93.9 — close the GET/PATCH asymmetry. internal_llm_provider was in
    # the GET response but operators could only change it via container env,
    # which forced a restart. Now mutable at runtime so provider flips take
    # effect on the next call_internal_llm invocation.
    internal_llm_provider: str | None = Field(
        None,
        description=(
            "Where pipeline-internal LLM calls go: 'openrouter' (default cloud), "
            "'ollama' (local stock Ollama daemon), or 'quenchforge' (local "
            "Mac+AMD via Quenchforge gateway). Affects ingest enrichment, "
            "LLM-rerank, memory extraction, claim extraction, etc."
        ),
    )
    internal_llm_model: str | None = Field(
        None,
        description=(
            "Model name passed to the internal-LLM provider. Empty resolves "
            "to provider-specific default (Ollama: OLLAMA_DEFAULT_MODEL; "
            "OpenRouter: llm_client._DEFAULT_INTERNAL_MODEL per call_llm "
            "fallback). For Quenchforge, must match a GGUF filename under "
            "the Quenchforge models dir."
        ),
    )
    hybrid_fusion_mode: str | None = Field(
        None,
        description=(
            "Fusion strategy: weighted_sum (legacy), rrf (vector+BM25), "
            "or tri_rrf (vector+BM25+SPLADE). Auto-picked to tri_rrf "
            "when the sparse toggle flips on."
        ),
    )
    hybrid_rrf_sparse_weight: float | None = Field(
        None, ge=0.0, le=5.0,
        description="Per-retriever weight for the SPLADE sparse leg in tri_rrf fusion.",
    )

    # Task 2.5c — background processor mode/cap operator surface
    # (docs/BACKGROUND_JOBS.md §9).
    processor_mode: str | None = Field(
        None,
        description="Background processor mode: local, hybrid, or disabled.",
    )
    processor_monthly_cap_usd: float | None = Field(
        None, ge=0.0,
        description="Monthly USD spend cap for hybrid-mode API-tier routing.",
    )
    processor_api_cap_fallback: str | None = Field(
        None,
        description="Behavior once the monthly cap is hit: local or hold.",
    )
    processor_api_threshold_tokens: int | None = Field(
        None, ge=0,
        description="Token count above which hybrid mode may route a job to the API tier.",
    )


# Where each field of SettingsUpdateRequest is saved. Every field belongs to
# exactly one group; tests/test_settings_restart_roundtrip.py fails otherwise.
#
# HOST_SETTING_KEYS: the right value depends on what is installed on the
# machine, so these go to config.HOST_SETTINGS_PATH and are never read from
# the sync directory, which is shared between machines.
HOST_SETTING_KEYS = frozenset({
    # Inference providers: each names a service that must be running here.
    "embeddings_provider",
    "rerank_provider",
    "internal_llm_provider",
    # Model names: must exist in this machine's local model server.
    "internal_llm_model",
    "quenchforge_embed_model",
    "quenchforge_rerank_model",
    # Needs the SPLADE model or a sidecar that serves it.
    "enable_sparse_retrieval",
    # Background processor: local or hybrid depends on the local model
    # server, and the cap, fallback and token threshold only tune that choice.
    "processor_mode",
    "processor_monthly_cap_usd",
    "processor_api_cap_fallback",
    "processor_api_threshold_tokens",
})

SYNCED_SETTING_KEYS = frozenset({
    "categorize_mode",
    "enable_feedback_loop",
    "enable_hallucination_check",
    "enable_memory_extraction",
    "hallucination_threshold",
    "cost_sensitivity",
    "enable_auto_inject",
    "auto_inject_threshold",
    "auto_inject_max",
    "forget_trash_days",
    "enable_model_router",
    "storage_mode",
    "enable_self_rag",
    "hybrid_vector_weight",
    "hybrid_keyword_weight",
    "rerank_llm_weight",
    "rerank_original_weight",
    "pack_relevance_weight",
    "enable_contextual_chunks",
    "enable_adaptive_retrieval",
    "adaptive_retrieval_light_top_k",
    "enable_query_decomposition",
    "query_decomposition_max_subqueries",
    "enable_mmr_diversity",
    "mmr_lambda",
    "enable_intelligent_assembly",
    "enable_late_interaction",
    "late_interaction_top_n",
    "late_interaction_blend_weight",
    "enable_semantic_cache",
    "semantic_cache_threshold",
    "enable_memory_consolidation",
    "enable_context_compression",
    "rag_mode",
    "enable_hype",
    "enable_parent_child_retrieval",
    "hybrid_fusion_mode",
    "hybrid_rrf_sparse_weight",
})


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.get("/settings", response_model=GetSettingsEndpointResponse)
async def get_settings_endpoint():
    """Return current server settings (read-only view of safe-to-expose config)."""
    return {
        "categorize_mode": config.CATEGORIZE_MODE,
        "chunk_max_tokens": config.CHUNK_MAX_TOKENS,
        "chunk_overlap": config.CHUNK_OVERLAP,
        # Whether field encryption is actually on: it runs exactly when a usable
        # CERID_ENCRYPTION_KEY is loaded. There is no separate switch.
        "enable_encryption": get_encryptor() is not None,
        "enable_feedback_loop": config.ENABLE_FEEDBACK_LOOP,
        "enable_hallucination_check": config.ENABLE_HALLUCINATION_CHECK,
        "enable_memory_extraction": config.ENABLE_MEMORY_EXTRACTION,
        "enable_model_router": config.ENABLE_MODEL_ROUTER,
        "enable_auto_inject": config.ENABLE_AUTO_INJECT,
        "enable_self_rag": config.ENABLE_SELF_RAG,
        "hallucination_threshold": config.HALLUCINATION_THRESHOLD,
        "auto_inject_threshold": config.AUTO_INJECT_THRESHOLD,
        "auto_inject_max": config.AUTO_INJECT_MAX,
        "forget_trash_days": config.FORGET_TRASH_DAYS,
        "cost_sensitivity": config.COST_SENSITIVITY,
        "feature_tier": config.FEATURE_TIER,
        "feature_flags": config.FEATURE_FLAGS,
        "feature_toggles": config.FEATURE_TOGGLES,
        "multi_user": config.CERID_MULTI_USER,
        # Sprint 1 governance flags (read live each call so operators flipping
        # these without restart show the current state in the UI).
        "mcp_client_mode": _current_mcp_client_mode(),
        "mcp_client_allowlist": sorted(_current_mcp_client_allowlist()),
        "strict_agents_only": _is_strict_agents_only(),
        "domains": config.DOMAINS,
        "taxonomy": config.TAXONOMY,
        "storage_mode": config.STORAGE_MODE,
        "sync_backend": config.SYNC_BACKEND,
        "machine_id": config.MACHINE_ID,
        "version": get_version(),
        "memory_config": {
            "min_response_length": 100,
            "memory_types": ["fact", "decision", "preference", "action_item"],
            "retention_days": config.MEMORY_RETENTION_DAYS,
            "storage_domain": "conversations",
            "extraction_model": "Llama 3.3 (free tier)",
        },
        # Infrastructure (read-only)
        "bifrost_timeout": config.BIFROST_TIMEOUT,  # legacy name, generic LLM call timeout
        "chroma_url": config.CHROMA_URL,
        "neo4j_uri": config.NEO4J_URI,
        "redis_url": _redact_url(config.REDIS_URL),
        "archive_path": config.ARCHIVE_PATH,
        "chunking_mode": config.CHUNKING_MODE,
        # Search tuning (read-write)
        "hybrid_vector_weight": config.HYBRID_VECTOR_WEIGHT,
        "hybrid_keyword_weight": config.HYBRID_KEYWORD_WEIGHT,
        "rerank_llm_weight": config.RERANK_LLM_WEIGHT,
        "rerank_original_weight": config.RERANK_ORIGINAL_WEIGHT,
        "pack_relevance_weight": config.PACK_RELEVANCE_WEIGHT,
        "temporal_half_life_days": config.TEMPORAL_HALF_LIFE_DAYS,
        "temporal_recency_weight": config.TEMPORAL_RECENCY_WEIGHT,
        # Advanced RAG pipeline (read-write)
        "enable_contextual_chunks": features_mod.ENABLE_CONTEXTUAL_CHUNKS,
        "enable_adaptive_retrieval": features_mod.ENABLE_ADAPTIVE_RETRIEVAL,
        "adaptive_retrieval_light_top_k": features_mod.ADAPTIVE_RETRIEVAL_LIGHT_TOP_K,
        "enable_query_decomposition": features_mod.ENABLE_QUERY_DECOMPOSITION,
        "query_decomposition_max_subqueries": features_mod.QUERY_DECOMPOSITION_MAX_SUBQUERIES,
        "enable_mmr_diversity": features_mod.ENABLE_MMR_DIVERSITY,
        "mmr_lambda": features_mod.MMR_LAMBDA,
        "enable_intelligent_assembly": features_mod.ENABLE_INTELLIGENT_ASSEMBLY,
        "enable_late_interaction": features_mod.ENABLE_LATE_INTERACTION,
        "late_interaction_top_n": features_mod.LATE_INTERACTION_TOP_N,
        "late_interaction_blend_weight": features_mod.LATE_INTERACTION_BLEND_WEIGHT,
        "enable_semantic_cache": features_mod.ENABLE_SEMANTIC_CACHE,
        "semantic_cache_threshold": features_mod.SEMANTIC_CACHE_THRESHOLD,
        "enable_memory_consolidation": features_mod.ENABLE_MEMORY_CONSOLIDATION,
        "enable_context_compression": features_mod.ENABLE_CONTEXT_COMPRESSION,
        # Trading agent integration
        "trading_enabled": config.CERID_TRADING_ENABLED,
        # Ollama add-on
        "ollama_enabled": os.getenv("OLLAMA_ENABLED", "false").lower() in ("true", "1"),
        "ollama_url": os.getenv("OLLAMA_URL", "http://localhost:11434"),
        "internal_llm_provider": config.INTERNAL_LLM_PROVIDER,
        "internal_llm_model": config.INTERNAL_LLM_MODEL or config.OLLAMA_DEFAULT_MODEL,
        "rag_mode": getattr(config, "RAG_MODE", "smart"),
        # Cycle 3.2 — SPLADE-v3 sparse + tri_rrf fusion config.
        "enable_sparse_retrieval": os.getenv(
            "RETRIEVAL_SPARSE_ENABLED", "false",
        ).strip().lower() in {"1", "true", "yes", "on"},
        "hybrid_fusion_mode": getattr(config, "HYBRID_FUSION_MODE", "weighted_sum"),
        "hybrid_rrf_sparse_weight": getattr(config, "HYBRID_RRF_SPARSE_WEIGHT", 1.0),
        # v0.93.8 — per-workload GPU routing for Quenchforge.
        "embeddings_provider": os.getenv("EMBEDDINGS_PROVIDER", "sidecar"),
        "rerank_provider": os.getenv("RERANK_PROVIDER", "sidecar"),
        "quenchforge_embed_model": os.getenv("QUENCHFORGE_EMBED_MODEL", ""),
        "quenchforge_rerank_model": os.getenv("QUENCHFORGE_RERANK_MODEL", ""),
        # Task 2.5c — background processor mode/cap operator surface.
        "processor_mode": config.PROCESSOR_MODE,
        "processor_monthly_cap_usd": config.PROCESSOR_MONTHLY_CAP_USD,
        "processor_api_cap_fallback": config.PROCESSOR_API_CAP_FALLBACK,
        "processor_api_threshold_tokens": config.PROCESSOR_API_THRESHOLD_TOKENS,
    }


def apply_settings_update(req: SettingsUpdateRequest) -> dict[str, str | bool | float]:
    """Write every field set on ``req`` to the running process.

    Returns the fields that were applied. PATCH /settings and the startup
    hydration both go through here, so a setting that can be saved is
    restored by the same code that applied it.
    """
    updated: dict[str, str | bool | float] = {}

    if req.categorize_mode is not None:
        valid_modes = ("manual", "smart", "pro")
        if req.categorize_mode not in valid_modes:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid categorize_mode: '{req.categorize_mode}'. Must be one of {valid_modes}",
            )
        config.CATEGORIZE_MODE = req.categorize_mode
        updated["categorize_mode"] = req.categorize_mode

    if req.enable_feedback_loop is not None:
        set_toggle("enable_feedback_loop", req.enable_feedback_loop)
        updated["enable_feedback_loop"] = req.enable_feedback_loop

    if req.enable_hallucination_check is not None:
        set_toggle("enable_hallucination_check", req.enable_hallucination_check)
        updated["enable_hallucination_check"] = req.enable_hallucination_check

    if req.enable_memory_extraction is not None:
        set_toggle("enable_memory_extraction", req.enable_memory_extraction)
        updated["enable_memory_extraction"] = req.enable_memory_extraction

    if req.hallucination_threshold is not None:
        config.HALLUCINATION_THRESHOLD = req.hallucination_threshold  # type: ignore[assignment]
        updated["hallucination_threshold"] = req.hallucination_threshold

    if req.cost_sensitivity is not None:
        valid_levels = ("low", "medium", "high")
        if req.cost_sensitivity not in valid_levels:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid cost_sensitivity: '{req.cost_sensitivity}'. Must be one of {valid_levels}",
            )
        config.COST_SENSITIVITY = req.cost_sensitivity
        updated["cost_sensitivity"] = req.cost_sensitivity

    if req.enable_auto_inject is not None:
        set_toggle("enable_auto_inject", req.enable_auto_inject)
        updated["enable_auto_inject"] = req.enable_auto_inject

    if req.auto_inject_threshold is not None:
        config.AUTO_INJECT_THRESHOLD = req.auto_inject_threshold  # type: ignore[assignment]
        updated["auto_inject_threshold"] = req.auto_inject_threshold

    if req.auto_inject_max is not None:
        config.AUTO_INJECT_MAX = req.auto_inject_max  # type: ignore[assignment]
        updated["auto_inject_max"] = req.auto_inject_max

    if req.forget_trash_days is not None:
        config.FORGET_TRASH_DAYS = req.forget_trash_days  # type: ignore[assignment]
        updated["forget_trash_days"] = req.forget_trash_days

    if req.enable_model_router is not None:
        set_toggle("enable_model_router", req.enable_model_router)
        updated["enable_model_router"] = req.enable_model_router

    if req.storage_mode is not None:
        valid_storage_modes = ("extract_only", "archive")
        if req.storage_mode not in valid_storage_modes:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid storage_mode: '{req.storage_mode}'. Must be one of {valid_storage_modes}",
            )
        config.STORAGE_MODE = req.storage_mode
        updated["storage_mode"] = req.storage_mode

    if req.enable_self_rag is not None:
        set_toggle("enable_self_rag", req.enable_self_rag)
        updated["enable_self_rag"] = req.enable_self_rag

    if req.hybrid_vector_weight is not None:
        config.HYBRID_VECTOR_WEIGHT = req.hybrid_vector_weight  # type: ignore[assignment]
        updated["hybrid_vector_weight"] = req.hybrid_vector_weight

    if req.hybrid_keyword_weight is not None:
        config.HYBRID_KEYWORD_WEIGHT = req.hybrid_keyword_weight  # type: ignore[assignment]
        updated["hybrid_keyword_weight"] = req.hybrid_keyword_weight

    if req.rerank_llm_weight is not None:
        config.RERANK_LLM_WEIGHT = req.rerank_llm_weight  # type: ignore[assignment]
        updated["rerank_llm_weight"] = req.rerank_llm_weight

    if req.rerank_original_weight is not None:
        config.RERANK_ORIGINAL_WEIGHT = req.rerank_original_weight  # type: ignore[assignment]
        updated["rerank_original_weight"] = req.rerank_original_weight

    if req.pack_relevance_weight is not None:
        config.PACK_RELEVANCE_WEIGHT = req.pack_relevance_weight  # type: ignore[assignment]
        updated["pack_relevance_weight"] = req.pack_relevance_weight

    # Advanced RAG pipeline — boolean toggles via set_toggle(), numeric params
    # via direct dual-mutation (not in FEATURE_TOGGLES registry).
    if req.enable_contextual_chunks is not None:
        set_toggle("enable_contextual_chunks", req.enable_contextual_chunks)
        updated["enable_contextual_chunks"] = req.enable_contextual_chunks

    if req.enable_adaptive_retrieval is not None:
        set_toggle("enable_adaptive_retrieval", req.enable_adaptive_retrieval)
        updated["enable_adaptive_retrieval"] = req.enable_adaptive_retrieval

    if req.adaptive_retrieval_light_top_k is not None:
        features_mod.ADAPTIVE_RETRIEVAL_LIGHT_TOP_K = req.adaptive_retrieval_light_top_k
        config.ADAPTIVE_RETRIEVAL_LIGHT_TOP_K = req.adaptive_retrieval_light_top_k  # type: ignore[assignment]
        updated["adaptive_retrieval_light_top_k"] = req.adaptive_retrieval_light_top_k

    if req.enable_query_decomposition is not None:
        set_toggle("enable_query_decomposition", req.enable_query_decomposition)
        updated["enable_query_decomposition"] = req.enable_query_decomposition

    if req.query_decomposition_max_subqueries is not None:
        features_mod.QUERY_DECOMPOSITION_MAX_SUBQUERIES = req.query_decomposition_max_subqueries
        config.QUERY_DECOMPOSITION_MAX_SUBQUERIES = req.query_decomposition_max_subqueries  # type: ignore[assignment]
        updated["query_decomposition_max_subqueries"] = req.query_decomposition_max_subqueries

    if req.enable_mmr_diversity is not None:
        set_toggle("enable_mmr_diversity", req.enable_mmr_diversity)
        updated["enable_mmr_diversity"] = req.enable_mmr_diversity

    if req.mmr_lambda is not None:
        features_mod.MMR_LAMBDA = req.mmr_lambda
        config.MMR_LAMBDA = req.mmr_lambda  # type: ignore[assignment]
        updated["mmr_lambda"] = req.mmr_lambda

    if req.enable_intelligent_assembly is not None:
        set_toggle("enable_intelligent_assembly", req.enable_intelligent_assembly)
        updated["enable_intelligent_assembly"] = req.enable_intelligent_assembly

    if req.enable_late_interaction is not None:
        set_toggle("enable_late_interaction", req.enable_late_interaction)
        updated["enable_late_interaction"] = req.enable_late_interaction

    if req.late_interaction_top_n is not None:
        features_mod.LATE_INTERACTION_TOP_N = req.late_interaction_top_n
        config.LATE_INTERACTION_TOP_N = req.late_interaction_top_n  # type: ignore[assignment]
        updated["late_interaction_top_n"] = req.late_interaction_top_n

    if req.late_interaction_blend_weight is not None:
        features_mod.LATE_INTERACTION_BLEND_WEIGHT = req.late_interaction_blend_weight
        config.LATE_INTERACTION_BLEND_WEIGHT = req.late_interaction_blend_weight  # type: ignore[assignment]
        updated["late_interaction_blend_weight"] = req.late_interaction_blend_weight

    if req.enable_semantic_cache is not None:
        set_toggle("enable_semantic_cache", req.enable_semantic_cache)
        updated["enable_semantic_cache"] = req.enable_semantic_cache

    if req.semantic_cache_threshold is not None:
        features_mod.SEMANTIC_CACHE_THRESHOLD = req.semantic_cache_threshold
        config.SEMANTIC_CACHE_THRESHOLD = req.semantic_cache_threshold  # type: ignore[assignment]
        updated["semantic_cache_threshold"] = req.semantic_cache_threshold

    if req.enable_memory_consolidation is not None:
        set_toggle("enable_memory_consolidation", req.enable_memory_consolidation)
        updated["enable_memory_consolidation"] = req.enable_memory_consolidation

    if req.enable_context_compression is not None:
        set_toggle("enable_context_compression", req.enable_context_compression)
        updated["enable_context_compression"] = req.enable_context_compression

    if req.rag_mode is not None:
        valid_rag_modes = ("smart", "always", "off")
        if req.rag_mode not in valid_rag_modes:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid rag_mode: '{req.rag_mode}'. Must be one of {valid_rag_modes}",
            )
        config.RAG_MODE = req.rag_mode
        updated["rag_mode"] = req.rag_mode

    # Cycle 3.2 — sparse retrieval + tri_rrf fusion.
    # RETRIEVAL_SPARSE_ENABLED is an env-var flag (mirrors HyPE +
    # parent-child). Mutating the live os.environ value lets us also
    # update the module-level SPARSE_ENABLED constant in
    # core.retrieval.sparse without restarting, so the next ingest /
    # search call sees the new state.
    if req.enable_sparse_retrieval is not None:
        os.environ["RETRIEVAL_SPARSE_ENABLED"] = (
            "true" if req.enable_sparse_retrieval else "false"
        )
        try:
            from core.retrieval import sparse as _sparse_mod
            _sparse_mod.SPARSE_ENABLED = bool(req.enable_sparse_retrieval)
        except Exception as _exc:  # noqa: BLE001 — observability boundary
            logger.warning("sparse module reload failed: %s", _exc)
        updated["enable_sparse_retrieval"] = req.enable_sparse_retrieval

    # ST3 — HyPE + parent-child are env-var flags (mirrors sparse above).
    # The recommender emits {"enable_hype": True} / {"enable_parent_child_
    # retrieval": True}; accepting them here is what makes the GUI "Enable"
    # button succeed instead of 400ing.
    if req.enable_hype is not None:
        os.environ["RETRIEVAL_HYPE_ENABLED"] = (
            "true" if req.enable_hype else "false"
        )
        updated["enable_hype"] = req.enable_hype

    if req.enable_parent_child_retrieval is not None:
        set_toggle("enable_parent_child_retrieval", req.enable_parent_child_retrieval)
        updated["enable_parent_child_retrieval"] = req.enable_parent_child_retrieval

    if req.hybrid_fusion_mode is not None:
        valid_modes = ("weighted_sum", "rrf", "tri_rrf")
        if req.hybrid_fusion_mode not in valid_modes:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid hybrid_fusion_mode: '{req.hybrid_fusion_mode}'. "
                    f"Must be one of {valid_modes}"
                ),
            )
        config.HYBRID_FUSION_MODE = req.hybrid_fusion_mode
        updated["hybrid_fusion_mode"] = req.hybrid_fusion_mode

    if req.hybrid_rrf_sparse_weight is not None:
        config.HYBRID_RRF_SPARSE_WEIGHT = req.hybrid_rrf_sparse_weight  # type: ignore[assignment]
        updated["hybrid_rrf_sparse_weight"] = req.hybrid_rrf_sparse_weight

    # v0.93.8 — per-workload GPU routing flags.  These are env-var
    # backed (consumed by core.utils.embeddings._maybe_embed_via_quenchforge
    # and core.agents.query_agent._maybe_rerank_via_quenchforge) so a
    # PATCH takes effect on the next request without restart.
    if req.embeddings_provider is not None:
        valid_providers = ("sidecar", "quenchforge", "in-process")
        if req.embeddings_provider not in valid_providers:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid embeddings_provider: '{req.embeddings_provider}'. "
                    f"Must be one of {valid_providers}"
                ),
            )
        os.environ["EMBEDDINGS_PROVIDER"] = req.embeddings_provider
        updated["embeddings_provider"] = req.embeddings_provider

    if req.rerank_provider is not None:
        valid_providers = ("sidecar", "quenchforge", "in-process")
        if req.rerank_provider not in valid_providers:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid rerank_provider: '{req.rerank_provider}'. "
                    f"Must be one of {valid_providers}"
                ),
            )
        os.environ["RERANK_PROVIDER"] = req.rerank_provider
        updated["rerank_provider"] = req.rerank_provider

    # utils.quenchforge_client resolves these as ``os.getenv(NAME) or
    # getattr(config.settings, NAME, "")``, so an env-only write cannot express
    # "cleared": an empty env value is falsy and dispatch silently falls back to
    # whatever the module captured at boot. Write every plane the client reads
    # so an explicit clear turns the lane off instead of reporting success and
    # keeping the old model.
    if req.quenchforge_embed_model is not None:
        os.environ["QUENCHFORGE_EMBED_MODEL"] = req.quenchforge_embed_model
        config.QUENCHFORGE_EMBED_MODEL = req.quenchforge_embed_model  # type: ignore[assignment]
        config.settings.QUENCHFORGE_EMBED_MODEL = req.quenchforge_embed_model
        updated["quenchforge_embed_model"] = req.quenchforge_embed_model

    if req.quenchforge_rerank_model is not None:
        os.environ["QUENCHFORGE_RERANK_MODEL"] = req.quenchforge_rerank_model
        config.QUENCHFORGE_RERANK_MODEL = req.quenchforge_rerank_model  # type: ignore[assignment]
        config.settings.QUENCHFORGE_RERANK_MODEL = req.quenchforge_rerank_model
        updated["quenchforge_rerank_model"] = req.quenchforge_rerank_model

    # v0.93.9 — internal_llm_provider + internal_llm_model live-mutation.
    # core.utils.internal_llm reads config.INTERNAL_LLM_PROVIDER at call
    # time (via getattr(config, "INTERNAL_LLM_PROVIDER", "openrouter")),
    # so we need to mutate BOTH os.environ (for any child process that
    # re-reads) AND the module attribute (for the live process).
    if req.internal_llm_provider is not None:
        valid_internal = ("openrouter", "ollama", "quenchforge")
        if req.internal_llm_provider not in valid_internal:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid internal_llm_provider: "
                    f"'{req.internal_llm_provider}'. "
                    f"Must be one of {valid_internal}"
                ),
            )
        # E1 CR-089: route through the write authority so OLLAMA_ENABLED stays
        # coherent with the active provider — pre-fix this wrote INTERNAL_LLM_PROVIDER
        # env+attr but never OLLAMA_ENABLED, so choosing 'ollama' split dispatch.
        from core.routing.provider_state import set_active_provider
        set_active_provider(req.internal_llm_provider, req.internal_llm_model)
        updated["internal_llm_provider"] = req.internal_llm_provider
        if req.internal_llm_model is not None:
            updated["internal_llm_model"] = req.internal_llm_model
    elif req.internal_llm_model is not None:
        os.environ["INTERNAL_LLM_MODEL"] = req.internal_llm_model
        config.INTERNAL_LLM_MODEL = req.internal_llm_model  # type: ignore[attr-defined]
        updated["internal_llm_model"] = req.internal_llm_model

    # Task 2.5c — background processor mode/cap operator surface
    # (docs/BACKGROUND_JOBS.md §9). app.processor.worker and
    # app.processor.model_policy read these via ``from config import
    # settings`` — the config.settings submodule object, which is DIFFERENT
    # from the config package namespace populated by ``from config.settings
    # import *``. Mutate both so a PATCH takes effect on the worker's next
    # tick (see worker.py's "read live each tick" comment) as well as in
    # this endpoint's own GET response.
    if req.processor_mode is not None:
        normalized_processor_mode = req.processor_mode.strip().lower()
        valid_processor_modes = ("local", "hybrid", "disabled")
        if normalized_processor_mode not in valid_processor_modes:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid processor_mode: '{req.processor_mode}'. "
                    f"Must be one of {valid_processor_modes}"
                ),
            )
        config.PROCESSOR_MODE = normalized_processor_mode
        config.settings.PROCESSOR_MODE = normalized_processor_mode
        updated["processor_mode"] = normalized_processor_mode

    if req.processor_monthly_cap_usd is not None:
        config.PROCESSOR_MONTHLY_CAP_USD = req.processor_monthly_cap_usd  # type: ignore[assignment]
        config.settings.PROCESSOR_MONTHLY_CAP_USD = req.processor_monthly_cap_usd
        updated["processor_monthly_cap_usd"] = req.processor_monthly_cap_usd

    if req.processor_api_cap_fallback is not None:
        normalized_cap_fallback = req.processor_api_cap_fallback.strip().lower()
        valid_cap_fallbacks = ("local", "hold")
        if normalized_cap_fallback not in valid_cap_fallbacks:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid processor_api_cap_fallback: '{req.processor_api_cap_fallback}'. "
                    f"Must be one of {valid_cap_fallbacks}"
                ),
            )
        config.PROCESSOR_API_CAP_FALLBACK = normalized_cap_fallback
        config.settings.PROCESSOR_API_CAP_FALLBACK = normalized_cap_fallback
        updated["processor_api_cap_fallback"] = normalized_cap_fallback

    if req.processor_api_threshold_tokens is not None:
        config.PROCESSOR_API_THRESHOLD_TOKENS = req.processor_api_threshold_tokens  # type: ignore[assignment]
        config.settings.PROCESSOR_API_THRESHOLD_TOKENS = req.processor_api_threshold_tokens
        updated["processor_api_threshold_tokens"] = req.processor_api_threshold_tokens

    return updated


@router.patch("/settings", response_model=UpdateSettingsEndpointResponse)
async def update_settings_endpoint(
    req: SettingsUpdateRequest, request: Request = None,  # type: ignore[assignment]  # injected by FastAPI; None for direct callers
):
    """Update a subset of settings at runtime.

    Only settings that make sense to change without a restart are accepted.
    """
    # Shortening the Trash window erases every user's Trash at the next
    # maintenance run, so in multi-user mode it is an admin's call.
    state = getattr(request, "state", None)
    if req.forget_trash_days is not None and config.CERID_MULTI_USER and not (
        getattr(state, "is_admin", False) or getattr(state, "role", "") == "admin"
    ):
        raise HTTPException(status_code=403, detail="Changing the Trash window needs an admin in multi-user mode")
    updated = apply_settings_update(req)

    if not updated:
        raise HTTPException(
            status_code=400,
            detail="No valid fields provided. See API docs for updatable fields.",
        )

    # Persist to sync directory for cross-machine/restart durability.
    # Audit P1-11: macOS advisory lock collisions with Dropbox surface as
    # OSError(EDEADLK). Retry briefly (3x, 100/200/400ms) before giving up
    # so a transient lock does not silently drop the user's settings write.
    # WB-36: a False return (write never landed) must not report success.
    # await_sync_write_or_503 keeps that EDEADLK detail, and maps any other
    # OSError (permission denied, disk full) to a 503 with a short reason.
    synced = {k: v for k, v in updated.items() if k in SYNCED_SETTING_KEYS}
    host = {k: v for k, v in updated.items() if k in HOST_SETTING_KEYS}

    if host:
        from app.sync.user_state import write_host_settings
        try:
            write_host_settings(config.HOST_SETTINGS_PATH, host)
        except OSError as exc:
            logger.error("Host settings were not saved: %s", exc)
            raise HTTPException(
                status_code=503,
                detail="Settings were not saved to this machine's settings file.",
            ) from exc

    if synced and config.SYNC_DIR:
        from app.sync.user_state import write_settings_with_retry
        from app.sync.write_result import await_sync_write_or_503

        # EDEADLK (raised or retries exhausted) keeps the Dropbox message;
        # any other OSError is logged and returned as a short 503.
        await await_sync_write_or_503(
            write_settings_with_retry(config.SYNC_DIR, synced),
            edeadlk_detail=(
                "Settings were not saved to cloud sync — another process "
                "(likely Dropbox) held the file lock. Try again or pause "
                "Dropbox briefly."
            ),
            os_error_detail=(
                "Settings were not saved: the sync directory is not writable "
                "by the server. Fix ownership or permissions of the sync folder."
            ),
        )

    logger.info(f"Settings updated: {updated}")
    return {"status": "success", "updated": updated}


# Key for settings snapshots. Drawn once when this process loads the router
# (startup). A literal, a file, or a log line would let any caller mint a
# restore body. Do not log it, return it, or write it anywhere.
_SNAPSHOT_SECRET = secrets.token_bytes(32)
_SNAPSHOT_MAX_AGE = timedelta(minutes=15)
_SETTINGS_DOCUMENT_STAMP_KEYS = frozenset({"updated_at", "machine_id"})


def _canonical_snapshot(document: dict[str, Any], issued_at: str) -> bytes:
    """Canonical JSON of the document together with the time it was signed.

    Key order and whitespace are not part of the signed bytes, so a client
    can reserialize the snapshot and still restore it.
    """
    return json.dumps(
        {"document": document, "issued_at": issued_at},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _sign_settings_snapshot(document: dict[str, Any], issued_at: str) -> str:
    """HMAC-SHA256 hex digest. The key stays in this process."""
    return hmac.new(
        _SNAPSHOT_SECRET,
        _canonical_snapshot(document, issued_at),
        hashlib.sha256,
    ).hexdigest()


def _snapshot_signature_matches(document: dict[str, Any], issued_at: str, signature: str) -> bool:
    if not isinstance(signature, str) or not isinstance(issued_at, str):
        return False
    try:
        expected = _sign_settings_snapshot(document, issued_at)
    except (TypeError, ValueError):
        return False
    if len(signature) != len(expected):
        return False
    try:
        return hmac.compare_digest(expected, signature)
    except (TypeError, ValueError):
        return False


def _snapshot_issued_at(issued_at: str) -> datetime | None:
    try:
        issued = datetime.fromisoformat(issued_at)
    except ValueError:
        return None
    if issued.tzinfo is None:
        return None
    return issued.astimezone(timezone.utc)


def _unknown_document_key(document: dict[str, Any]) -> str | None:
    """A key restore may persist: a settings field, updated_at, or machine_id."""
    allowed = frozenset(SettingsUpdateRequest.model_fields) | _SETTINGS_DOCUMENT_STAMP_KEYS
    unknown = sorted(key for key in document if key not in allowed)
    if unknown:
        return unknown[0]
    return None


@router.get("/settings/snapshot", response_model=SettingsSnapshotResponse)
async def snapshot_settings_document():
    """Return the persisted settings document and a signature that can restore it.

    The signature is an HMAC over the canonical JSON of that document and
    an issued-at time. Restore refuses a snapshot older than 15 minutes.
    """
    if not config.SYNC_DIR:
        raise HTTPException(status_code=412, detail="Sync directory not configured")
    from app.sync.user_state import read_settings

    document = read_settings(config.SYNC_DIR)
    issued_at = datetime.now(timezone.utc).isoformat()
    return {
        "document": document,
        "issued_at": issued_at,
        "signature": _sign_settings_snapshot(document, issued_at),
    }


@router.post("/settings/restore", response_model=RestoreSettingsDocumentResponse)
async def restore_settings_document(req: RestoreSettingsDocumentRequest):
    """Replace user/settings.json with a snapshot this process signed.

    A normal PATCH cannot choose ``updated_at``, and a no-op PATCH does not
    move it either. This route can put a snapshot back, including its
    ``updated_at``, only when the signature matches, the snapshot is at most
    15 minutes old, and every document key is a settings field or a stamp.
    """
    if not _snapshot_signature_matches(req.document, req.issued_at, req.signature):
        raise HTTPException(status_code=403, detail="Settings snapshot signature is not valid.")
    issued = _snapshot_issued_at(req.issued_at)
    if issued is None or datetime.now(timezone.utc) - issued > _SNAPSHOT_MAX_AGE:
        raise HTTPException(status_code=403, detail="Settings snapshot has expired.")
    unknown = _unknown_document_key(req.document)
    if unknown is not None:
        raise HTTPException(status_code=400, detail=f"Unknown settings document key: {unknown}")
    if not config.SYNC_DIR:
        raise HTTPException(status_code=412, detail="Sync directory not configured")

    parsed_memory: SettingsUpdateRequest | None = None
    if req.memory:
        try:
            parsed_memory = SettingsUpdateRequest.model_validate(req.memory)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc

    from app.sync.user_state import replace_settings_document_with_retry
    from app.sync.write_result import await_sync_write_or_503

    await await_sync_write_or_503(
        replace_settings_document_with_retry(config.SYNC_DIR, req.document),
        edeadlk_detail=(
            "Settings were not restored to cloud sync — another process "
            "(likely Dropbox) held the file lock. Try again or pause "
            "Dropbox briefly."
        ),
        os_error_detail=(
            "Settings were not restored: the sync directory is not writable "
            "by the server. Fix ownership or permissions of the sync folder."
        ),
    )
    if parsed_memory is not None:
        apply_settings_update(parsed_memory)
    logger.info("Restored settings document from a signed snapshot")
    return {"restored": True}


# ── Private mode endpoints ──────────────────────────────────────────────────

# Moved to app.services.private_mode (Task 1.1) so the L1-enforcement gate
# in user_state.py / agents.py / feedback.py reads the same key. Aliased
# here — the name is part of this module's tested surface (test_private_mode_l4.py).
_PRIVATE_MODE_KEY = PRIVATE_MODE_KEY
# Full-ephemeral mode. At this level a session is tracked in the L4
# registry so the session-wipe endpoint can scope its flag-clear to the
# last session still holding the shared global flag up.
_PRIVATE_MODE_L4 = 4
# Per-tab/session level overrides — written when a tab declares its
# private level via the X-Cerid-Session header.  Used by the L4
# session-wipe endpoint to confirm a tab is in full-ephemeral mode
# before clearing its state.
_PRIVATE_MODE_SESSION_PREFIX = "cerid:private_mode:session:"
# Live L4 sessions, scored by expiry timestamp. The global private-mode flag
# is shared by every tab and every direct API/SDK/MCP caller, so the L4
# session-wipe can only drop it once the LAST session holding it up is gone —
# otherwise closing one private tab silently un-privates all the others.
# A crashed tab never fires its beacon, so entries carry a TTL and are pruned
# on read rather than pinning private mode on forever.
_PRIVATE_MODE_L4_SESSIONS_KEY = "cerid:private_mode:l4_sessions"
_L4_SESSION_TTL_SECONDS = 12 * 60 * 60


def _register_l4_session(redis: Any, conversation_id: str) -> None:
    """Record that ``conversation_id`` is holding the global flag at L4."""
    redis.zadd(
        l4_sessions_key(),
        {conversation_id: time.time() + _L4_SESSION_TTL_SECONDS},
    )


def _release_l4_session(redis: Any, conversation_id: str) -> int:
    """Release ``conversation_id`` and return how many live L4 sessions remain."""
    key = l4_sessions_key()
    redis.zrem(key, conversation_id)
    redis.zremrangebyscore(key, "-inf", time.time())
    return int(redis.zcard(key) or 0)


def _sync_dir() -> str:
    """Return the configured sync directory. Extracted for test patching."""
    return config.SYNC_DIR


@router.get("/settings/private-mode", response_model=dict[str, Any])
async def get_private_mode():
    """Return current private mode level (0 = disabled).

    WB-38: read through ``get_private_mode_level()`` — the last-known-level
    fail-safe in ``app.services.private_mode`` — instead of a hand-rolled
    Redis read that collapsed any exception to 0. Failing open to 0 here
    silently defeated the client's CR-020 "keep the local value on error"
    guard and every server-side ``private_blocks``/``saves_blocked``
    guarantee the same module already protects from a transient Redis blip.
    """
    body: dict[str, Any] = {"level": get_private_mode_level()}
    # The operator's floor is named only when it is what is being enforced
    # over the caller's own (lower) level.
    floor = operator_floor_above()
    if floor is not None:
        body["operator_floor"] = floor
    return body


class PrivateModeRequest(BaseModel):
    # Cycle 3.2 / v0.93.5 — L4 ("Full ephemeral") joins the validated
    # range.  The UI has rendered L4 since v0.92.1 but the backend
    # validator rejected it as 422, leaving the contract half-shipped.
    # Honoring L4 here means: backend accepts the level, surfaces it in
    # GET responses, and provides the session-wipe endpoint that lets
    # the frontend confirm the wipe-on-close lifecycle on the way out.
    level: int = Field(
        ..., ge=0, le=4,
        description="Private mode level (0=off, 1=skip saves, 2=skip KB, 3=skip audit, 4=full ephemeral)",
    )
    # Optional so every existing caller keeps working. A caller that sends it
    # joins the L4 session registry, which is what lets the session-wipe
    # endpoint tell "the last private tab closed" from "one of several did".
    conversation_id: str | None = Field(
        None, min_length=1, max_length=128,
        description="Caller's session/thread id, registered while this caller sits at level 4.",
    )
    session_id: str | None = Field(
        None, min_length=1, max_length=128,
        description="Alias of conversation_id for a caller (a browser tab) that is not one conversation.",
    )


@router.post("/settings/private-mode", response_model=SetPrivateModeResponse, response_model_exclude_none=True)
async def set_private_mode(req: PrivateModeRequest):
    """Set private mode level.

    When the caller identifies itself with ``conversation_id`` it is tracked
    in the L4 session registry for as long as it stays at level 4, so the
    session-wipe endpoint can scope its flag-clear to the last session out.
    """
    redis = get_redis()
    redis.set(level_key(), str(req.level))
    session_id = req.session_id or req.conversation_id
    if session_id:
        session_key = f"{_PRIVATE_MODE_SESSION_PREFIX}{session_id}"
        if req.level >= _PRIVATE_MODE_L4:
            redis.set(session_key, str(req.level))
            _register_l4_session(redis, session_id)
        else:
            redis.delete(session_key)
            _release_l4_session(redis, session_id)
    logger.info("Private mode set to level %d", req.level)
    # Reply with what is enforced (the higher of the user's level and the
    # operator's floor), the same value GET and the gates use.
    floor = operator_floor_above(req.level)
    return {"level": get_private_mode_level(), "operator_floor": floor}


@router.delete("/settings/private-mode", response_model=ResetPrivateModeResponse, response_model_exclude_none=True)
async def reset_private_mode():
    """Reset private mode to level 0 (disabled).

    E1 R13: store explicit ``0`` instead of deleting the key — key-deletion
    made seed_private_mode_from_env treat "off" as "unset" and re-apply the
    env level on restart, contradicting the runtime off choice.
    """
    redis = get_redis()
    redis.set(level_key(), "0")
    # The explicit off switch is authoritative: drop every L4 registration so a
    # later beacon from a since-closed tab cannot re-assert a live session.
    redis.delete(l4_sessions_key())
    logger.info("Private mode reset to 0")
    return {"level": get_private_mode_level(), "operator_floor": operator_floor_above(0)}


class SessionWipeRequest(BaseModel):
    """Body for the L4 session wipe, sent by a closing L4 tab.

    ``session_id`` is the id the tab registered with ``POST
    /settings/private-mode`` (so the wipe releases only that tab's hold on the
    global level); ``conversation_ids`` are the tab's private conversations,
    forgotten permanently. ``conversation_id`` is the older single-id form and
    counts as both.
    """

    session_id: str | None = Field(None, min_length=1, max_length=128)
    conversation_id: str | None = Field(None, min_length=1, max_length=128)
    conversation_ids: list[str] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _needs_a_session(self) -> SessionWipeRequest:
        if not (self.session_id or self.conversation_id):
            raise ValueError("session_id or conversation_id is required")
        return self


def _forget_private_conversations(cids: list[str]) -> tuple[str | None, bool]:
    """Forget the conversations permanently with everything the delete dialog
    checks by default (their memories, summary and verified memories; never a
    memory another conversation shares, never a cited document). Returns the
    forget id and whether every store finished."""
    from app.services.forget import engine as forget_engine
    from app.services.forget.preview import preview_conversation
    from core.forget.registry import Subject

    subjects: list[Subject] = []
    for cid in cids:
        subjects.append(Subject("conversation", cid))
        try:
            pv = preview_conversation(cid, forgetting=frozenset(cids))
        except Exception as exc:  # noqa: BLE001 — the conversation itself is still forgotten
            log_swallowed_error("session_wipe.preview", exc, context={"conversation_id": cid})
            continue
        for group in pv.get("groups") or []:
            if group.get("default") != "checked":
                continue
            subjects += [
                Subject(i["kind"], i["id"]) for i in group.get("items") or []
                if i.get("default", "checked") == "checked"
            ]
    if not subjects:
        return None, True
    try:
        receipt = forget_engine.forget_permanently(subjects, requested_by="private_wipe")
    except forget_engine.ForgetUnavailable as exc:
        log_swallowed_error("session_wipe.forget_unavailable", exc)
        return None, False
    done = all((a or {}).get("status") == "done" for a in (receipt.get("adapters") or {}).values())
    return receipt.get("forget_id"), done


@router.post("/settings/private-mode/session-wipe", status_code=200, response_model=WipePrivateSessionResponse)
async def wipe_private_session(
    req: SessionWipeRequest, request: Request = None,  # type: ignore[assignment]  # injected by FastAPI; None for direct callers
):
    """L4: erase what persisted for the closing tab's conversations.

    At L1 and above nothing new is saved, so this covers a conversation that
    was saved before the tab escalated to L4. Each conversation is forgotten
    permanently through the forget engine, with a receipt. The tab's session
    is released from the L4 registry, and the shared global level drops to an
    explicit "0" only when no other L4 session remains (``level_after``).
    Idempotent: a second wipe forgets nothing new.
    """
    from app.sync.user_state import validate_conversation_id

    session_id = req.session_id or req.conversation_id or ""
    raw = list(dict.fromkeys(req.conversation_ids + ([req.conversation_id] if req.conversation_id else [])))
    try:
        cids = [validate_conversation_id(c) for c in raw]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Multi-user mode: conversations carry no owner, so a member's wipe could
    # otherwise erase anyone's conversation by id (the forget routes are
    # admin-only there for the same reason). A member's wipe still releases
    # the tab's session; it forgets nothing.
    state = getattr(request, "state", None)
    refused = config.CERID_MULTI_USER and not (
        getattr(state, "is_admin", False) or getattr(state, "role", "") == "admin"
    )
    if refused:
        cids = []
    forget_id, wiped = await asyncio.to_thread(_forget_private_conversations, cids) if cids else (None, not refused)

    redis = get_redis()
    redis.delete(f"{_PRIVATE_MODE_SESSION_PREFIX}{session_id}")
    # F021: the global key is shared by every tab and direct caller; drop it
    # only when the last L4 session is gone.
    remaining_l4_sessions = _release_l4_session(redis, session_id)
    if remaining_l4_sessions:
        level_after = get_private_mode_level()
    else:
        redis.set(level_key(), "0")
        level_after = 0
    logger.info(
        "private_mode.l4_session_wiped",
        extra={"forgotten": len(cids), "forget_id": forget_id, "wiped": wiped},
    )
    return {"wiped": wiped, "level_after": level_after, "forgotten": len(cids), "forget_id": forget_id}


# ── Tier endpoint ───────────────────────────────────────────────────────────

class TierRequest(BaseModel):
    tier: str = Field(..., description="Feature tier: community, pro, or enterprise")


@router.post("/settings/tier", response_model=SetTierResponse)
async def set_tier(req: TierRequest):
    """Update feature tier at runtime and recalculate feature flags."""
    valid_tiers = ("community", "pro", "enterprise")
    if req.tier not in valid_tiers:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid tier: '{req.tier}'. Must be one of {valid_tiers}",
        )
    # The tier this server is actually entitled to — a valid key, an active
    # trial, or the operator's CERID_TIER floor. Without this ceiling the
    # endpoint is a self-service upgrade: it writes the very env var
    # license.py:_baseline_tier() reads back, so a caller could mint
    # enterprise without ever touching the license router.
    try:
        from app.routers.license import higher_tier, reconcile_license_state
        entitled = reconcile_license_state(get_redis())
    except Exception as exc:  # noqa: BLE001 — no Redis means no evidence of entitlement
        log_swallowed_error("app.routers.settings.tier_entitlement", exc)
        from app.routers.license import higher_tier
        entitled = os.getenv("CERID_TIER", "community")
    if req.tier != entitled and higher_tier(req.tier, entitled) == req.tier:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Tier '{req.tier}' exceeds this server's entitlement "
                f"('{entitled}'). Activate a license or start a trial via "
                f"/license first."
            ),
        )
    # Single mutation point — set_tier rebinds the canonical global, recomputes
    # FEATURE_FLAGS, and syncs the config-namespace copy so no reader goes stale.
    features_mod.set_tier(req.tier)
    # Persist across restarts: config.features boots FEATURE_TIER from the
    # CERID_TIER env var, so write the override through the setup router's
    # env-file writer (honours CERID_ENV_FILE — the file compose feeds back
    # into the container environment). Without this, a restart silently
    # reset the tier to the boot default (beta triage 2026-07-12 P0-B5:
    # an OOM restart wiped a live Pro override).
    try:
        from app.routers.setup import _update_env_file
        _update_env_file({"CERID_TIER": req.tier})
        os.environ["CERID_TIER"] = req.tier
    except OSError as exc:
        log_swallowed_error("app.routers.settings.persist_tier", exc)
        logger.warning(
            "Tier '%s' applied for this process but not persisted to the "
            "env file — it will reset on restart: %s",
            req.tier, exc,
        )
    logger.info("Feature tier updated to '%s', flags refreshed", req.tier)
    return {"tier": req.tier, "feature_flags": config.FEATURE_FLAGS}


# ── Egress transparency endpoint (Task 1.3b) ────────────────────────────────
#
# Status taxonomy used below (the 3-way enum the frontend maps to a badge
# colour): "local" = as currently configured, nothing on this channel
# reaches the network — either because a genuinely local backend is
# serving it (Ollama/Quenchforge), or because the code path structurally
# short-circuits before any network call (e.g. CATEGORIZE_MODE=manual,
# ENABLE_EXTERNAL_VERIFICATION=false). "external_off" is reserved for
# optional third-party integrations that simply have no credential/URL
# configured yet (Tavily/SearXNG, Sentry DSN, an un-cached HF model) —
# the destination exists and would receive traffic the moment it's
# configured. "external_on" = this channel is reaching an external
# destination right now, given the current settings.

def _hf_model_cached(repo_id: str, filenames: tuple[str, ...], cache_dir: str) -> bool:
    """Best-effort check: are all of ``filenames`` already in the local HF cache?

    Read-only, no network call (``try_to_load_from_cache`` only inspects the
    on-disk cache layout). Used instead of ``CERID_PRELOAD_MODELS`` because
    that var is a Dockerfile *build arg* consumed only during `docker build`
    (see config/settings.py's comment on ``_PRELOAD_MODELS_FOR_ENV_EXAMPLE``)
    — it is never present in the running container's environment, so reading
    it at request time would always report "not preloaded" even on images
    built with models baked in. Checking the cache directly reflects what
    will actually happen on next use. Falls back to "not cached" (i.e. would
    egress) on any error — under-claiming locality is the safe failure mode
    for a privacy-transparency endpoint.
    """
    try:
        from huggingface_hub import try_to_load_from_cache
        resolved_cache_dir = cache_dir or None
        return all(
            isinstance(
                try_to_load_from_cache(repo_id=repo_id, filename=fname, cache_dir=resolved_cache_dir),
                str,
            )
            for fname in filenames
        )
    except Exception as exc:
        log_swallowed_error("app.routers.settings.egress_model_cache", exc)
        return False


@router.get("/settings/egress", response_model=EgressReport)
async def get_egress_report():
    """Enumerate every outbound network path and whether it's active now.

    Backs the Settings → Privacy panel. Every status below is derived from
    reading the actual gating code path, not inferred from a setting's name
    — see the module comment above for the local/external_off/external_on
    taxonomy this endpoint commits to.
    """
    rows: list[dict[str, str]] = []

    # chat_llm — app/routers/chat.py hits OpenRouter directly for every
    # message; there is no local-chat code path. Without a key the call
    # 503s before any network attempt, so no egress actually occurs.
    chat_configured = bool(config.OPENROUTER_API_KEY)
    rows.append({
        "channel": "chat_llm",
        "destination": "OpenRouter (openrouter.ai)",
        "trigger": "every chat message",
        "payload_class": "query + conversation context",
        "status": "external_on" if chat_configured else "external_off",
        "setting_key": "OPENROUTER_API_KEY",
    })

    # internal_llm — core/utils/internal_llm.py::call_internal_llm dispatches
    # on INTERNAL_LLM_PROVIDER. Per-stage PROVIDER_STAGE_* overrides exist
    # but this row reports the global default, matching what the Settings
    # panel exposes as "the" internal LLM provider.
    internal_local = config.INTERNAL_LLM_PROVIDER in ("ollama", "quenchforge")
    rows.append({
        "channel": "internal_llm",
        "destination": (
            "local Ollama/Quenchforge endpoint" if internal_local
            else "OpenRouter (openrouter.ai)"
        ),
        "trigger": (
            "internal pipeline calls routed via call_internal_llm "
            "(memory, entity extraction, query decomposition, summarization, "
            "wiki refresh, etc. — NOT claim verification, which always uses "
            "OpenRouter directly; see external_verification)"
        ),
        "payload_class": "per-call context",
        "status": "local" if internal_local else "external_on",
        "setting_key": "INTERNAL_LLM_PROVIDER",
    })

    # ingest_enrichment — utils/metadata.py::ai_categorize. CATEGORIZE_MODE
    # "manual" returns {} before any model_id/call branch is reached (no
    # network path is even reachable); "smart"/"pro" then follow the same
    # INTERNAL_LLM_PROVIDER branch as internal_llm.
    if config.CATEGORIZE_MODE == "manual":
        ingest_status, ingest_destination = "local", "none (manual categorization, no AI call)"
    elif internal_local:
        ingest_status, ingest_destination = "local", "local Ollama/Quenchforge endpoint"
    else:
        ingest_status, ingest_destination = "external_on", "OpenRouter (openrouter.ai)"
    rows.append({
        "channel": "ingest_enrichment",
        "destination": ingest_destination,
        "trigger": "per ingested document (ai_categorize)",
        "payload_class": "document snippet (~1500 chars)",
        "status": ingest_status,
        "setting_key": "CATEGORIZE_MODE",
    })

    # external_verification — core/agents/hallucination/verification.py
    # always calls call_llm_raw (hardcoded OpenRouter, requires
    # OPENROUTER_API_KEY) — it does NOT route through call_internal_llm, so
    # it never follows INTERNAL_LLM_PROVIDER regardless of that setting.
    # When disabled the function returns a canned "uncertain" verdict before
    # any call is attempted.
    verification_on = bool(config.ENABLE_EXTERNAL_VERIFICATION)
    rows.append({
        "channel": "external_verification",
        "destination": (
            "OpenRouter (openrouter.ai) — cross-model verification pool"
            if verification_on else "none (verification skipped)"
        ),
        "trigger": "per verified response claim",
        "payload_class": "response claims",
        "status": "external_on" if verification_on else "local",
        "setting_key": "ENABLE_EXTERNAL_VERIFICATION",
    })

    # web_search — SOURCE the decision from the real factory
    # (utils/web_search.py::get_search_provider()) instead of hand-mirroring
    # its Tavily > SearXNG > OpenRouter priority chain here — a copy would
    # silently drift the moment the factory's priority order changes.
    # Construction is side-effect-free (env/config reads only, no I/O), so
    # calling it just to inspect which provider it picked is safe. It falls
    # back to OpenRouter's ":online" model when neither Tavily nor SearXNG is
    # configured ("always available as fallback" — see its docstring), so
    # this channel is external_on far more often than the setting names
    # alone suggest: it is only genuinely off when OPENROUTER_API_KEY is
    # also unset (the fallback provider can't actually reach the network
    # either — see core/utils/llm_client.py::call_llm, which raises before
    # any network call when the key is empty).
    try:
        web_search_provider = get_search_provider()
    except Exception as exc:  # noqa: BLE001 — fail toward reporting egress, not a false "local"
        log_swallowed_error("app.routers.settings.egress_web_search", exc)
        web_search_provider = None

    if web_search_provider is None:
        web_search_status, web_search_destination = "external_on", "unknown provider (construction failed — see logs)"
    elif web_search_provider.name == "tavily":
        web_search_status, web_search_destination = "external_on", "Tavily (api.tavily.com)"
    elif web_search_provider.name == "searxng":
        web_search_status, web_search_destination = "external_on", f"SearXNG ({config.SEARXNG_URL})"
    elif config.OPENROUTER_API_KEY:
        web_search_status, web_search_destination = "external_on", "OpenRouter (:online fallback model)"
    else:
        web_search_status, web_search_destination = "external_off", "none configured (no Tavily/SearXNG/OpenRouter key)"
    rows.append({
        "channel": "web_search",
        "destination": web_search_destination,
        "trigger": "RAG web-search tool invocation",
        "payload_class": "search queries",
        "status": web_search_status,
        "setting_key": "TAVILY_API_KEY / SEARXNG_URL",
    })

    # model_catalog_refresh — app/scheduler.py only registers the weekly
    # job when MODEL_AUTO_UPDATE_ENABLED is true; the OpenRouter models
    # listing endpoint itself is unauthenticated.
    catalog_on = bool(getattr(config, "MODEL_AUTO_UPDATE_ENABLED", False))
    rows.append({
        "channel": "model_catalog_refresh",
        "destination": "openrouter.ai/api/v1/models",
        "trigger": "weekly cron (model_auto_update)",
        "payload_class": "none (catalog fetch)",
        "status": "external_on" if catalog_on else "external_off",
        "setting_key": "MODEL_AUTO_UPDATE_ENABLED",
    })

    # model_downloads — CERID_PRELOAD_MODELS is a Dockerfile build-arg only
    # (never a runtime env var); see _hf_model_cached's docstring for why
    # this row checks the actual HuggingFace cache instead.
    models_cached = _hf_model_cached(
        config.RERANK_CROSS_ENCODER_MODEL,
        (config.RERANK_ONNX_FILENAME, "tokenizer.json"),
        config.RERANK_MODEL_CACHE_DIR,
    ) and _hf_model_cached(
        config.EMBEDDING_MODEL,
        (config.EMBEDDING_ONNX_FILENAME, "tokenizer.json"),
        config.EMBEDDING_MODEL_CACHE_DIR,
    )
    rows.append({
        "channel": "model_downloads",
        "destination": "HuggingFace Hub (huggingface.co)",
        "trigger": "first use of a reranker/embedding model not already cached",
        "payload_class": "none (model weight downloads)",
        "status": "local" if models_cached else "external_off",
        "setting_key": "CERID_PRELOAD_MODELS",
    })

    # error_reporting — mirrors init_sentry() exactly, which is the point of
    # this panel: it must report what the process DOES, not what a setting
    # suggests.
    #
    # The note that used to live here said ENABLE_SENTRY was read nowhere and
    # that reporting from it would misreport a DSN-configured deployment as
    # "off" while it was actually sending. That was true and is now fixed at
    # the source: init_sentry() honours an EXPLICIT false as a kill switch, so
    # the two conditions below are the two the init path applies, in the same
    # order. If one moves, the other must.
    _enable = os.getenv("ENABLE_SENTRY")
    _killed = _enable is not None and _enable.strip().lower() in ("false", "0", "no", "off")
    sentry_dsn = os.getenv("SENTRY_DSN_MCP") or os.getenv("SENTRY_DSN")
    rows.append({
        "channel": "error_reporting",
        "destination": "Sentry (configured DSN target)",
        "trigger": "on unhandled error/exception",
        "payload_class": "error events (PII-scrubbed)",
        "status": "external_on" if (sentry_dsn and not _killed) else "external_off",
        "setting_key": "SENTRY_DSN_MCP",
    })

    # kb_backup_sync — Cerid only ever writes to the local SYNC_DIR path;
    # any further replication (e.g. Dropbox) is the OS/client syncing that
    # directory, not something Cerid initiates.
    sync_dir = _sync_dir()
    rows.append({
        "channel": "kb_backup_sync",
        "destination": (
            f"{sync_dir} (local directory; may be OS-synced, e.g. Dropbox)"
            if sync_dir else "(sync disabled — SYNC_DIR unset)"
        ),
        "trigger": "on sync",
        "payload_class": "KB JSONL",
        "status": "local",
        "setting_key": "SYNC_DIR",
    })

    return {"egress": rows}
