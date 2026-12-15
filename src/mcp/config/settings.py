# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Core settings — chunking, categorization, service URLs, scheduling, and search tuning."""
from __future__ import annotations

import logging as _logging
import os
import re as _re

from config.constants import CHUNK_MAX_TOKENS  # noqa: F401  # re-exported
from utils.model_registry import get_model

# ---------------------------------------------------------------------------
# Sentry (opt-in error monitoring)
# ---------------------------------------------------------------------------
ENABLE_SENTRY = os.getenv("ENABLE_SENTRY", "false").lower() in ("true", "1", "yes")

# ---------------------------------------------------------------------------
# Network / auth (LAN exposure) — see docs/LAN_REMOTE_ACCESS.md
# ---------------------------------------------------------------------------
# Surfaced here so they appear in the generated .env.example. The values are
# read dynamically at their call sites (app/middleware/auth.py and the CORS
# middleware in app/main.py call os.getenv directly, so changes apply without
# re-import); these mirror the defaults for documentation + drift coverage.
#
# Shared API key. Empty = auth disabled (localhost-only). start-cerid.sh
# hard-requires this in LAN mode and forwards it to the web UI as
# VITE_CERID_API_KEY so the browser/desktop client can send X-API-Key.
CERID_API_KEY = os.getenv("CERID_API_KEY", "")
# Allowed CORS origins (comma-separated). Same-origin access via the nginx /
# Caddy "/api/mcp" proxy needs no change; set this only for cross-origin browser
# access. "*" disables credentialed CORS.
CORS_ORIGINS = os.getenv("CORS_ORIGINS", "http://localhost:3000,http://localhost:5173,http://localhost:8888")
# Public host[:port] (optionally with scheme) clients reach this server on.
# URLs handed out for external callers — the webhook receiver share URL — are
# built from it, never from the request's Host header.
MCP_EXTERNAL_HOST = os.getenv("MCP_EXTERNAL_HOST", "localhost:8888")

# ---------------------------------------------------------------------------
# PDF Parsing (memory-safe chunked extraction)
# ---------------------------------------------------------------------------
PDF_MAX_PAGES = int(os.getenv("PDF_MAX_PAGES", "200"))
PDF_MEMORY_LIMIT_MB = int(os.getenv("PDF_MEMORY_LIMIT_MB", "1024"))  # 1GB per PDF
PDF_LITE_THRESHOLD_PAGES = int(os.getenv("PDF_LITE_THRESHOLD_PAGES", "50"))

# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------

CHUNK_OVERLAP = 0.2  # 20% overlap between chunks
CHUNKING_MODE = os.getenv("CHUNKING_MODE", "semantic")  # "token" or "semantic"

# Contextual chunking — LLM-generated situational summaries prepended to each chunk.
# Uses a lightweight model via Bifrost during ingestion.  Toggle: ENABLE_CONTEXTUAL_CHUNKS.
# Model choice is routed through call_internal_llm(stage="contextual_chunks") —
# see core/utils/contextual.py — not through a hardcoded vendor model name here.
# The operator-facing lever is PROVIDER_STAGE_CONTEXTUAL_CHUNKS (per-stage
# override pattern documented near PROVIDER_STAGE_LONGMEMEVAL_SCORE below).
# Declared here under its own name so it surfaces in .env.example.
_PROVIDER_STAGE_CONTEXTUAL_CHUNKS_EXAMPLE = os.getenv("PROVIDER_STAGE_CONTEXTUAL_CHUNKS", "")

# ---------------------------------------------------------------------------
# Categorization tiers
#   manual = domain from folder name only, no AI call
#   smart  = free model (Llama) via Bifrost
#   pro    = premium model (Claude Sonnet) via Bifrost
# ---------------------------------------------------------------------------
CATEGORIZE_MODE = os.getenv("CATEGORIZE_MODE", "smart")

CATEGORIZE_MODELS = {
    # Was llama-3.3-70b:free until 2026-08-27. OpenRouter retired that slug —
    # it now answers 404 "This model is unavailable for free. The paid version
    # is available now" — so every claim extraction (which leads its fallback
    # chain with this entry, see agents/hallucination/extraction.py) burned a
    # round trip before falling through.
    #
    # NOT retargeted to another :free slug: that pool is shared and
    # rate-limited upstream (gemma-4 and glm-5.2 both answer 429 on probe), so
    # it would only trade a 404 for a 429 — the same reason the internal
    # default moved off free models, see the note above BIFROST_TIMEOUT.
    #
    # And NOT to gpt-4o-mini, which is what LLM_INTERNAL_MODEL and
    # VERIFICATION_MODEL both already resolve to. Putting it here re-creates
    # CR-071: call_internal_llm tries that model, fails, and the first
    # "external fallback" is the same model again. A fallback chain whose
    # entries share a provider does not fall back — if OpenAI is degraded,
    # retrying OpenAI helps nothing. Gemini Flash Lite is a different
    # provider at a comparable price (0.0003 vs 0.0001 per 1K for GPT-6 Luna,
    # the default since 2026-10-10), and it leaves the deduped chain as
    # [gemini-flash, gpt-4o-mini slot]. Categorization
    # sends ~400 tokens per document, so the delta is cents per corpus pass.
    "smart": "openrouter/google/gemini-3.5-flash-lite",
    "pro": "openrouter/anthropic/claude-sonnet-5.5",
}

# Max chars of document text sent to AI for classification (~400 tokens).
AI_SNIPPET_MAX_CHARS = 1500

# Phase 5.2 — classifier confidence floor. When ai_categorize returns a
# confidence below this, the domain is forced to DEFAULT_DOMAIN and a
# `needs-review` tag is attached instead of committing a confident-wrong
# domain (which would mis-route the artifact's chunks + skew every graph
# lens). The needs-review queue drives Track B domain corrections.
CATEGORIZE_CONFIDENCE_THRESHOLD = float(
    os.getenv("CATEGORIZE_CONFIDENCE_THRESHOLD", "0.55")
)

# ---------------------------------------------------------------------------
# LLM timeout (seconds)
# ---------------------------------------------------------------------------
# Bifrost was retired 2026-04-17 (audit C-4); the last pipeline callers that
# still hit a gateway URL were migrated to core.utils.llm_client.call_llm in
# the follow-up (2026-04-17). The name BIFROST_TIMEOUT is kept solely for
# binary backwards-compat — it is now a generic LLM call timeout and is read
# by verification and contextual chunking as such. Prefer BIFROST_TIMEOUT
# for any new callers that need a shared LLM timeout knob.
BIFROST_TIMEOUT = float(os.getenv("BIFROST_TIMEOUT", "20.0"))

# Default model for internal LLM calls (reranking, hallucination, memory extraction).
# Uses GPT-6 Luna by default — cheap ($0.10/$0.50 per 1M tokens), reliable, no rate limits.
# The free Llama model hits 429 rate limits frequently, causing 10s+ retry delays.
# Default sourced from model registry (utils/model_registry.py).
LLM_INTERNAL_MODEL = os.getenv("LLM_INTERNAL_MODEL", "") or get_model("internal", "default")

# ---------------------------------------------------------------------------
# Paths
# Cross-platform: os.path.expanduser handles ~ on all platforms (macOS, Linux, Windows).
# Windows users should set explicit paths in .env (e.g., WATCH_FOLDER=C:\Users\Name\cerid-archive)
# ---------------------------------------------------------------------------
ARCHIVE_PATH = os.getenv("ARCHIVE_PATH", "/archive")       # container-side mount
WATCH_FOLDER = os.getenv("WATCH_FOLDER", os.path.expanduser("~/cerid-archive"))  # host-side

# ---------------------------------------------------------------------------
# Lightweight Mode (8GB machines — skips Neo4j, graph features degrade)
# ---------------------------------------------------------------------------
CERID_LIGHTWEIGHT = os.getenv("CERID_LIGHTWEIGHT", "false").lower() in ("true", "1", "yes")

# ---------------------------------------------------------------------------
# Database URLs
# ---------------------------------------------------------------------------
CHROMA_URL = os.getenv("CHROMA_URL", "http://ai-companion-chroma:8000")
NEO4J_URI = os.getenv("NEO4J_URI", "bolt://ai-companion-neo4j:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "")
# docker-compose.yml uses required-form ${REDIS_PASSWORD:?...} so an empty
# value fails boot. Ship a non-empty dev default so `cp .env.example .env`
# followed by `docker compose up` works out of the box. Rotate in production.
_redis_password = os.getenv("REDIS_PASSWORD", "changeme-redis")
# OpenRouter API key — required unless running Ollama-only. Declared here so
# scripts/gen_env_example.py surfaces it in .env.example (the generator only
# scans this file). Actual reads happen in core/utils/llm_client.py and the
# /providers, /health, /setup routers.
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
REDIS_URL = os.getenv(
    "REDIS_URL",
    f"redis://:{_redis_password}@ai-companion-redis:6379"
    if _redis_password
    else "redis://ai-companion-redis:6379",
)

# ---------------------------------------------------------------------------
# Environment profile
# ---------------------------------------------------------------------------
# A named bundle of knobs already declared further down this file — see
# config/environment_profiles.py for the table and the measurements behind it.
# Applied HERE, above every knob it covers, as os.environ defaults, so an
# operator pin already present in the environment always wins and the per-stage
# PROVIDER_STAGE_* overrides (read from os.environ at call time by
# core.utils.internal_llm) see the same values the module constants below do.
CERID_ENVIRONMENT_PROFILE = os.getenv("CERID_ENVIRONMENT_PROFILE", "")


def _apply_environment_profile_defaults() -> None:
    from config.environment_profiles import apply_environment_profile, classify_hardware
    from utils.host_info import get_host_hardware

    # Private Mode's live level lives in Redis and is not knowable at import,
    # so the boot posture (the same env pair PRIVATE_MODE_ENABLED /
    # PRIVATE_MODE_LEVEL read further down) stands in for it here.
    # /setup/system-check recomputes the active profile against the live level.
    boot_private_level = (
        int(os.getenv("CERID_PRIVATE_MODE_LEVEL", "1"))
        if os.getenv("CERID_PRIVATE_MODE", "false").lower() == "true"
        else 0
    )
    hardware = get_host_hardware()
    defaults = apply_environment_profile(
        CERID_ENVIRONMENT_PROFILE,
        classify_hardware(hardware),
        bool(OPENROUTER_API_KEY),
        boot_private_level,
        hardware.recommended_local_backend,
    )
    for key, value in defaults.items():
        os.environ.setdefault(key, value)


_apply_environment_profile_defaults()

# ---------------------------------------------------------------------------
# Temporal Awareness
# ---------------------------------------------------------------------------
TEMPORAL_HALF_LIFE_DAYS = 30         # exponential decay half-life for recency boost
TEMPORAL_RECENCY_WEIGHT = 0.1        # max boost from recency (added to relevance)

# ---------------------------------------------------------------------------
# Hybrid Search
# ---------------------------------------------------------------------------
HYBRID_VECTOR_WEIGHT = float(os.getenv("HYBRID_VECTOR_WEIGHT", "0.5"))
HYBRID_KEYWORD_WEIGHT = float(os.getenv("HYBRID_KEYWORD_WEIGHT", "0.5"))
BM25_DATA_DIR = os.path.join(os.getenv("DATA_DIR", "data"), "bm25")

# Hybrid fusion mode (Workstream E Phase 3a wire-in 2026-05-03 — REVERTED).
# RRF was tested as the default against the seeded eval-corpus v1 and
# regressed every IR metric by 0.22-0.30 absolute (recall@10 0.84→0.57,
# MRR 0.90→0.60, NDCG@10 0.85→0.57) plus latency p95 +33%. Likely cause:
# rank-based fusion of CHUNK-level rankings rewards chunks of the same
# artifact over diversity, hurting artifact-level recall@K after the
# chunk→artifact dedup. RRF remains opt-in (set HYBRID_FUSION_MODE=rrf).
# Re-evaluate after Phase 4 (artifact-level rankings before fusion) or
# with a corpus large enough to dilute the chunk-redundancy effect.
# "weighted_sum" is the legacy behaviour and the validated default
# (HYBRID_VECTOR_WEIGHT * vec + HYBRID_KEYWORD_WEIGHT * bm25).
# "rrf" uses Reciprocal Rank Fusion (Cormack/Clarke/Buettcher 2009 — the
# 2026 default in Elastic, OpenSearch, Azure AI Search, neo4j-graphrag).
# "tri_rrf" (Cycle 3.2 / v0.93.3) extends RRF to three ranking lists —
# vector + BM25 + SPLADE++ learned-sparse. Opt-in via this knob; auto-picked
# when the sparse retrieval toggle flips on in the Settings pane.
HYBRID_FUSION_MODE = os.getenv("HYBRID_FUSION_MODE", "weighted_sum")
HYBRID_RRF_K = int(os.getenv("HYBRID_RRF_K", "60"))
HYBRID_RRF_VECTOR_WEIGHT = float(os.getenv("HYBRID_RRF_VECTOR_WEIGHT", "1.0"))
HYBRID_RRF_BM25_WEIGHT = float(os.getenv("HYBRID_RRF_BM25_WEIGHT", "1.0"))
HYBRID_RRF_SPARSE_WEIGHT = float(os.getenv("HYBRID_RRF_SPARSE_WEIGHT", "1.0"))

# SPLADE++ sparse retrieval (C3.2; model swapped to the Apache-2.0
# Qdrant/Splade_PP_en_v1 2026-07-10). RETRIEVAL_SPARSE_ENABLED is read
# directly in core/retrieval/sparse.py (mirror of the HyPE /
# parent-child pattern). The settings below are infrastructure knobs.
SPLADE_MODEL_PATH = os.getenv("SPLADE_MODEL_PATH", "data/models/splade-pp-en-v1")
SPLADE_ONNX_FILENAME = os.getenv("SPLADE_ONNX_FILENAME", "model.onnx")
SPLADE_TOP_K_TERMS = int(os.getenv("SPLADE_TOP_K_TERMS", "256"))
SPARSE_DATA_DIR = os.path.join(os.getenv("DATA_DIR", "data"), "sparse")

# Adaptive recommendation engine (Cycle 3.2). Cron expression for the
# ConfigRecommenderJob that scans the corpus + flag state and writes
# the cerid:recommendations Redis hash consumed by /health. Off-peak
# every 6h by default — the job is read-only against Neo4j so even
# at sub-cron interval it can't deadlock with ingest.
SCHEDULE_CONFIG_RECOMMENDER = os.getenv("SCHEDULE_CONFIG_RECOMMENDER", "0 */6 * * *")

# Graph/memory freshness sweeps (Cerid v1.0 enablement). Each is gated — set the
# env var empty to disable the in-process cron (operators may prefer host cron).
# Cadences are GPU/cost-conscious on a single-GPU host:
#  - Community re-detection (GDS Leiden, cheap) + summaries (LLM, but
#    skip-existing bounds it) — weekly, Sunday 02:00 UTC.
#  - Constellation 3D coords (fallback layout, no LLM) — nightly 03:30 UTC.
#  - Memory archival sweep (safe, no LLM re-abstraction) — weekly, Sunday 05:00.
SCHEDULE_COMMUNITY_REFRESH = os.getenv("SCHEDULE_COMMUNITY_REFRESH", "0 2 * * sun")

# The five graph-pipeline stages below (entity embeddings -> similarity edges
# -> umap -> trust state -> domains) run as ONE chain, awaited stage by stage
# (app.scheduler._run_graph_pipeline_chain), not on five independent crons —
# stacking them minutes apart raced each predecessor's completion whenever it
# overran. Only SCHEDULE_COMPUTE_ENTITY_EMBEDDINGS' cron still schedules
# anything: it fires the whole chain. Each remaining value is now purely an
# on/off switch — set it empty and the chain skips that stage, keeping the
# "empty disables" contract, while its cron expression is ignored.
SCHEDULE_COMPUTE_ENTITY_EMBEDDINGS = os.getenv("SCHEDULE_COMPUTE_ENTITY_EMBEDDINGS", "15 3 * * *")
SCHEDULE_COMPUTE_UMAP_3D = os.getenv("SCHEDULE_COMPUTE_UMAP_3D", "30 3 * * *")
SCHEDULE_COMPUTE_TRUST_STATE = os.getenv("SCHEDULE_COMPUTE_TRUST_STATE", "31 3 * * *")
# Domain backbone derivation — independent of umap: still runs when
# SCHEDULE_COMPUTE_UMAP_3D is empty.
SCHEDULE_DERIVE_DOMAINS = os.getenv("SCHEDULE_DERIVE_DOMAINS", "32 3 * * *")
SCHEDULE_MEMORY_CONSOLIDATION = os.getenv("SCHEDULE_MEMORY_CONSOLIDATION", "0 5 * * sun")
# Cap LLM summaries generated per community-refresh run so a first run on a
# large corpus can't issue an unbounded GPU batch. skip-existing already bounds
# steady state; this bounds the cold-start. 0 / unset = no cap.
COMMUNITY_SUMMARY_MAX_PER_RUN = int(os.getenv("COMMUNITY_SUMMARY_MAX_PER_RUN", "200"))
# Wall-clock budget (seconds) for the L1 community-summary batch inside
# compute_umap_3d — issuing up to COMMUNITY_SUMMARY_MAX_PER_RUN serial local-LLM
# calls took 40min-3h, well past the stage's own completion window, so the batch
# now stops issuing new calls once this elapses; whatever's left is picked up
# on the next nightly run (it's still unsummarised, so selection is unchanged).
COMMUNITY_SUMMARY_WALL_CLOCK_S = float(os.getenv("COMMUNITY_SUMMARY_WALL_CLOCK_S", "480"))

# Semantic kNN edges (SIMILAR_TO) — Task 3.2.
# Runs inside the nightly compute_umap_3d cadence after entity embeddings
# are computed but before layout so force-layout springs include semantic edges.
SEMANTIC_EDGE_ENABLED: bool = os.getenv("SEMANTIC_EDGE_ENABLED", "true").lower() in ("1", "true")
SEMANTIC_EDGE_K: int = int(os.getenv("SEMANTIC_EDGE_K", "10"))
SEMANTIC_EDGE_THRESHOLD: float = float(os.getenv("SEMANTIC_EDGE_THRESHOLD", "0.66"))
# Down-weight factor applied to SIMILAR_TO edge weights in the force layout so
# co-mention co-occurrence structure stays dominant over semantic similarity.
SEMANTIC_EDGE_SPRING_SCALE: float = float(os.getenv("SEMANTIC_EDGE_SPRING_SCALE", "0.6"))
# SIMILAR_TO kNN edge materialisation — second stage of the graph-pipeline
# chain above, so it runs after entity embeddings and before umap by
# construction rather than by cron placement. Empty string disables the stage.
SCHEDULE_BUILD_SIMILARITY_EDGES = os.getenv("SCHEDULE_BUILD_SIMILARITY_EDGES", "22 3 * * *")

# Webhook-inbox drain: the receiver (POST /sdk/v1/ingest/webhook/{token}) returns
# 202 and rpush'es normalized artifacts onto cerid:webhook_inbox:{source_id};
# this consumer routes them into the KB (without it, payloads were stranded).
# Every 2 min so inbound webhooks land promptly. Empty disables.
SCHEDULE_WEBHOOK_DRAIN = os.getenv("SCHEDULE_WEBHOOK_DRAIN", "*/2 * * * *")
WEBHOOK_DRAIN_MAX_PER_RUN = int(os.getenv("WEBHOOK_DRAIN_MAX_PER_RUN", "200"))

# Connector polling: drives SourceConnector.fetch_since on a cadence for active
# pollable sources (rss, url_watch, …), advancing the sync cursor only after a
# successful ingest (crash-safe resume). Empty disables. This cron (consumed by
# scheduler.py's _run_source_poll) is the ONLY real cadence lever across all
# connector kinds — no per-source interval field is wired to anything; every
# source polls on this single global tick.
SCHEDULE_SOURCE_POLL = os.getenv("SCHEDULE_SOURCE_POLL", "*/15 * * * *")
SOURCE_POLL_MAX_ARTIFACTS_PER_SOURCE = int(os.getenv("SOURCE_POLL_MAX_ARTIFACTS_PER_SOURCE", "50"))

# IMAP mailbox polling: drives poll_email() on a cadence to ingest new unseen
# mail. Self-skips when no mailbox is configured (legacy /data-sources/email).
# Empty disables.
SCHEDULE_EMAIL_POLL = os.getenv("SCHEDULE_EMAIL_POLL", "*/15 * * * *")

# CRAG-style retrieval quality gate — if the KB's answer strength is below this,
# external sources are added. Answer strength is the best cross-encoder score
# when the reranker judged the rows, else the best relevance
# (core.agents.crag.kb_answer_strength). It is not the blended relevance:
# RERANK_CE_WEIGHT * cross-encoder + RERANK_ORIGINAL_WEIGHT * retrieval keeps a
# chunk the cross-encoder rejects near 0.5 on its cosine alone and a compiled
# wiki page at 0.6 or more. On the live corpus (2026-10-10) the cross-encoder's
# best score was 0.52-1.0 (median 1.0) on questions the KB answers and 0-0.6
# on most it cannot.
RETRIEVAL_QUALITY_THRESHOLD = float(os.getenv("RETRIEVAL_QUALITY_THRESHOLD", "0.6"))

# Staleness FLOOR for time-scoped queries — when the query names a window
# ("today", "this week", "this month") and the freshest KB result is older than
# that window, fire external regardless of relevance score (Phase 3.2 —
# answerability over relevance). The window used is the longer of this floor and
# the query's own, so "this month" is held to 30 days, not 7.
CRAG_STALENESS_WINDOW_DAYS = int(os.getenv("CRAG_STALENESS_WINDOW_DAYS", "7"))

# Staleness window for claim VERIFICATION (Phase 4.2). When a temporal
# (recency / current-event) claim is supported only by KB evidence older
# than this window AND external web verification was inconclusive, the
# verdict is downgraded to ``uncertain`` with reason ``stale_evidence``
# rather than rubber-stamped ``verified`` on stale data. Defaults to the
# CRAG window (same staleness notion, different surface) but is separately
# tunable for operators who want verification stricter/looser than retrieval.
# `or CRAG_STALENESS_WINDOW_DAYS` (not a getenv default) so an *empty* env value
# falls back too — a getenv default only applies when the var is unset. CI seeds
# .env from .env.example, where this lands blank (its default is the non-literal
# str(CRAG_STALENESS_WINDOW_DAYS), which the generator can't resolve), and a bare
# int("") would crash MCP startup.
VERIFICATION_STALENESS_WINDOW_DAYS = int(
    os.getenv("VERIFICATION_STALENESS_WINDOW_DAYS") or CRAG_STALENESS_WINDOW_DAYS
)

# Wall-clock ceiling for a single agent_query() call. Two competing
# constraints pick this value:
#
#   1. Must stay well under the event-loop watchdog's 45s heartbeat
#      threshold so a single slow query can't trip the process kill.
#   2. Must stay SHORT so the app.concurrency.KB_POOL queue drains
#      fast — every /agent/query holds a KB_POOL slot for up to this
#      many seconds, which blocks other KB queries and makes the chat
#      experience feel hung even when /chat/stream itself is fast.
#      (Pre-Task-8 this was _QUERY_SEMAPHORE(2); now path-partitioned
#      so /health and /observability are immune to the queue depth.)
#
# 20s is the post-0.84 sweet spot: the previous 10s ceiling was too tight
# for cold caches + external sources (Wikipedia, DuckDuckGo, per-source
# 5s timeouts) to complete before tripping the budget on the happy path,
# which surfaced as "retrieval budget exceeded" even on healthy queries.
# 20s leaves headroom under the 45s event-loop watchdog and still returns
# a degraded response in time for the user. Increase via env var if
# your hardware is slow enough that this isn't enough budget.
AGENT_QUERY_BUDGET_SECONDS = float(os.getenv("AGENT_QUERY_BUDGET_SECONDS", "20.0"))

# CH4: follow-up (conversation) retrieval fans out across every domain with a
# conversation-enriched query; on CPU inference that all-domain rerank blows the
# budget above. Cap the fan-out to the most-likely domains and trim per-domain
# candidate depth so follow-ups stay within budget while partial retrieval stays
# coherent. Both apply ONLY to follow-ups with no explicit domain filter; set to
# 0 to disable. Fresh (non-conversation) queries still search all domains.
AGENT_QUERY_FOLLOWUP_MAX_DOMAINS = int(os.getenv("AGENT_QUERY_FOLLOWUP_MAX_DOMAINS", "6"))
AGENT_QUERY_FOLLOWUP_TOP_K = int(os.getenv("AGENT_QUERY_FOLLOWUP_TOP_K", "5"))

# ---------------------------------------------------------------------------
# Storage Monitoring
# ---------------------------------------------------------------------------
STORAGE_WARN_PCT = int(os.getenv("CERID_STORAGE_WARN_PCT", "60"))
STORAGE_CRITICAL_PCT = int(os.getenv("CERID_STORAGE_CRITICAL_PCT", "80"))
STORAGE_LIMIT_MB = int(os.getenv("CERID_STORAGE_LIMIT_MB", "2048"))

# AF-042: gates the ingest backpressure check in app/services/ingestion.py
# (reject new ingest once STORAGE_CRITICAL_PCT is reached). The read-only
# GET /system/storage report above is unaffected by this flag either way —
# this only controls whether ingest itself is allowed to enforce it.
STORAGE_BACKPRESSURE_ENABLED = os.getenv("CERID_STORAGE_BACKPRESSURE_ENABLED", "true").lower() == "true"

# External data source health (GET /data-sources). A source whose last
# DATA_SOURCE_DEAD_CALLS relevant queries inside DATA_SOURCE_DEAD_WINDOW_S all
# returned zero results is reported "degraded": the sources swallow their own
# failures and return [], so the datasource-* breakers never see them.
DATA_SOURCE_DEAD_CALLS = int(os.getenv("CERID_DATA_SOURCE_DEAD_CALLS", "5"))
DATA_SOURCE_DEAD_WINDOW_S = int(os.getenv("CERID_DATA_SOURCE_DEAD_WINDOW_S", "86400"))

QUERY_CONTEXT_MAX_CHARS = 40_000    # default max chars assembled for LLM context

# Model-aware context char budgets — use larger budgets for large-context models.
# Keys are model family prefixes (matched via startswith on the model ID).
MODEL_CONTEXT_CHAR_BUDGETS: dict[str, int] = {
    "claude": 120_000,      # Claude: 1M context — use more of it
    "gemini": 120_000,      # Gemini: 1M context
    "gpt-4o": 40_000,       # GPT-4o: 128K context
    "gpt-4o-mini": 20_000,  # GPT-4o-mini: 128K but cheaper
    "gpt-6": 120_000,       # GPT-6 Luna / Sol / Astra: 1M context
    "llama": 16_000,        # Llama: 32K–128K context
    "grok": 60_000,         # Grok: 2M context — generous budget
}


def get_context_budget_for_model(model: str | None) -> int:
    """Return the context char budget for a given model ID.

    Matches model family by prefix against MODEL_CONTEXT_CHAR_BUDGETS.
    Returns QUERY_CONTEXT_MAX_CHARS as default for unknown models.
    """
    if not model:
        return QUERY_CONTEXT_MAX_CHARS
    model_lower = model.lower().split("/")[-1]  # strip provider prefix
    # Longest matching prefix wins, so a specific family (gpt-4o-mini) is not
    # shadowed by a more general one (gpt-4o) that happens to be earlier in the
    # dict — insertion order must not decide the budget (CR-073).
    for prefix in sorted(MODEL_CONTEXT_CHAR_BUDGETS, key=len, reverse=True):
        if model_lower.startswith(prefix):
            return MODEL_CONTEXT_CHAR_BUDGETS[prefix]
    return QUERY_CONTEXT_MAX_CHARS
QUERY_RERANK_CANDIDATES = int(os.getenv("QUERY_RERANK_CANDIDATES", "15"))  # max candidates sent to reranker (GA P0.5 B2c: eval-tunable; default unchanged)
QUERY_CONTEXT_MESSAGES = 5          # max conversation messages used for query enrichment

# ---------------------------------------------------------------------------
# RAG Mode — controls automatic knowledge injection behavior
#   smart  = classify intent, inject for factual/code/analytical, skip for creative/conversational
#   always = always inject full KB context regardless of intent
#   manual = only inject when user explicitly requests it
# ---------------------------------------------------------------------------
RAG_MODE = os.getenv("RAG_MODE", "smart")

# Rerank mode: "cross_encoder" (fast local ONNX), "llm" (Bifrost), "none"
RERANK_MODE = os.getenv("RERANK_MODE", "cross_encoder")

# Cross-encoder model (HuggingFace repo ID)
RERANK_CROSS_ENCODER_MODEL = os.getenv(
    "RERANK_CROSS_ENCODER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2",
)
# ONNX filename within the repo — use quantized variants for faster inference:
#   onnx/model.onnx            (91 MB, float32, any CPU)
#   onnx/model_quint8_avx2.onnx (23 MB, int8, requires AVX2)
RERANK_ONNX_FILENAME = os.getenv("RERANK_ONNX_FILENAME", "onnx/model.onnx")
RERANK_MODEL_CACHE_DIR = os.getenv("RERANK_MODEL_CACHE_DIR", "")
# Max (query, chunk) pair length the IN-PROCESS ONNX cross-encoder tokenizer
# (core.retrieval.reranker) keeps before truncating. Must NOT exceed the
# configured model's positional limit: ms-marco-MiniLM (the default) caps at
# 512, so a parent chunk this large + the query overflows the budget and
# silently drops the chunk's tail from scoring (logged at debug level — see
# reranker._score_pairs). Raising this past a model's real limit makes ONNX
# inference fail on out-of-range position ids, not truncate further.
#
# This setting has NO effect on the RERANK_PROVIDER=quenchforge HTTP path
# (utils.quenchforge_client.quenchforge_rerank) — that wire call carries no
# max_length parameter; truncation there is handled server-side against the
# GGUF model's native context window. QUENCHFORGE_RERANK_MODEL already
# defaults to bge-reranker-v2-m3, which reads a full 512-token parent chunk +
# query without clipping when RERANK_PROVIDER=quenchforge is opted in — that
# is the production route to bge-reranker-v2-m3, not this setting. BAAI's
# upstream repo ships no ONNX export (model.safetensors only, verified via
# the HF hub file listing), so pointing RERANK_CROSS_ENCODER_MODEL at it for
# this in-process path fails at model-download time.
RERANK_MAX_LENGTH = int(os.getenv("RERANK_MAX_LENGTH", "512"))

# ---------------------------------------------------------------------------
# NLI Entailment (Natural Language Inference)
# ---------------------------------------------------------------------------
NLI_MODEL = os.getenv("NLI_MODEL", "cross-encoder/nli-deberta-v3-xsmall")
NLI_ONNX_FILENAME = os.getenv("NLI_ONNX_FILENAME", "onnx/model.onnx")
NLI_MODEL_CACHE_DIR = os.getenv("NLI_MODEL_CACHE_DIR", "")
# Both NLI thresholds are softmax class probabilities (0-1).
NLI_ENTAILMENT_THRESHOLD = float(os.getenv("NLI_ENTAILMENT_THRESHOLD", "0.7"))
NLI_CONTRADICTION_THRESHOLD = float(os.getenv("NLI_CONTRADICTION_THRESHOLD", "0.6"))
# Inline NLI gating: when true, the MCP answer-synthesis path streams tokens
# through core.agents.hallucination.inline_gate and SUPPRESSES any sentence the
# retrieved evidence contradicts (contradiction >= NLI_CONTRADICTION_THRESHOLD)
# mid-stream, instead of only verifying post-hoc. Default off — opt-in
# capability; the proven post-hoc path (verify_claim / check_hallucinations) is
# unchanged when this is false.
ENABLE_INLINE_NLI_GATING = os.getenv("ENABLE_INLINE_NLI_GATING", "false").lower() == "true"
# The retrieval NLI contradiction gate (query_agent Step 5.65) runs NLI on
# (doc, query) pairs — but a query is a question, not a declarative hypothesis,
# so DeBERTa-MNLI false-positives "contradiction" on definitional answers (it
# dropped a 0.93-relevance "Photosynthesis is…" doc for "what is photosynthesis",
# zeroing recall). The top-K retrieval matches are EXEMPT from the contradiction
# drop: a noisy (doc, question) signal must never override a strong retrieval
# rank. 0 disables the exemption (legacy behaviour). Eval-tunable.
NLI_GATE_EXEMPT_TOP_K = int(os.getenv("NLI_GATE_EXEMPT_TOP_K", "3"))

# Phase 6: decompose multi-fact heuristic claims into atomic sub-claims via
# an LLM call before scoring each independently against the premise. The
# v0.95.5 sliding-window scorer scored at sentence granularity; multi-fact
# sentences hide partial-support failures behind a single entailment label.
FAITHFULNESS_DECOMPOSE_CLAIMS = os.getenv("FAITHFULNESS_DECOMPOSE_CLAIMS", "true").lower() == "true"


# ---------------------------------------------------------------------------
# Verified Memory Promotion
# ---------------------------------------------------------------------------
# Automatically promote high-confidence verified claims to empirical memories.
ENABLE_VERIFIED_MEMORY_PROMOTION = os.getenv("ENABLE_VERIFIED_MEMORY_PROMOTION", "true").lower() == "true"
VERIFIED_MEMORY_MIN_CONFIDENCE = float(os.getenv("VERIFIED_MEMORY_MIN_CONFIDENCE", "0.8"))
VERIFIED_MEMORY_MIN_NLI = float(os.getenv("VERIFIED_MEMORY_MIN_NLI", "0.7"))
# NLI guard for memory consolidation — prevents semantic drift during merges.
MEMORY_CONSOLIDATION_NLI_GUARD = float(os.getenv("MEMORY_CONSOLIDATION_NLI_GUARD", "0.7"))

# ---------------------------------------------------------------------------
# Graph-Guided Verification & Authoritative Expert Verification
# ---------------------------------------------------------------------------
# Confidence boost when source artifacts have graph connections to verified artifacts.
GRAPH_VERIFICATION_BOOST = float(os.getenv("GRAPH_VERIFICATION_BOOST", "0.05"))
# Use authoritative external data sources (not just LLM) for expert verification.
EXPERT_VERIFY_USE_AUTHORITATIVE_SOURCES = os.getenv("EXPERT_VERIFY_USE_AUTHORITATIVE_SOURCES", "true").lower() == "true"
# Max authoritative sources queried per expert verification call.
EXPERT_VERIFY_MAX_SOURCES = int(os.getenv("EXPERT_VERIFY_MAX_SOURCES", "3"))

# Score blending weights (cross-encoder or LLM score vs original hybrid score)
RERANK_CE_WEIGHT = float(os.getenv("RERANK_CE_WEIGHT", "0.4"))
RERANK_LLM_WEIGHT = float(os.getenv("RERANK_LLM_WEIGHT", "0.4"))
RERANK_ORIGINAL_WEIGHT = float(os.getenv("RERANK_ORIGINAL_WEIGHT", "0.6"))
# Personal-first knowledge-pack ranking (Slice 7.2). Multiplier applied to the
# blended rerank score of chunks carrying a pack_id, AFTER the cross-encoder
# blend — a stable policy knob, not entangled with model scores. <1.0 makes
# personal data win ties; packs still surface when clearly the best answer.
# Operator-tunable at runtime via PATCH /settings (advanced/SERVER scope).
PACK_RELEVANCE_WEIGHT = float(os.getenv("PACK_RELEVANCE_WEIGHT", "0.7"))

# ---------------------------------------------------------------------------
# Knowledge Graph Traversal
# ---------------------------------------------------------------------------
GRAPH_TRAVERSAL_DEPTH = 2                     # max hops when traversing relationships
GRAPH_MAX_RELATED = 5                         # max related artifacts returned per query
GRAPH_RELATED_SCORE_FACTOR = 0.6              # score multiplier for graph-sourced results (vs direct hits)
GRAPH_MIN_KEYWORD_OVERLAP = 2                 # min shared keywords to create RELATES_TO

GRAPH_RELATIONSHIP_TYPES = [
    "RELATES_TO",       # shared metadata / same directory
    # AF-065: DEPENDS_ON was declared here and traversed by the graph-
    # corroboration boost (core/agents/hallucination/verification.py) but no
    # writer ever produced it — imports/references detected in content are
    # written as REFERENCES (see relationships.py's Strategy 3). Removed
    # rather than left as a dead promise; re-add alongside a real writer if
    # import-specific edges (distinct from generic file-mention REFERENCES)
    # are ever wanted.
    "SUPERSEDES",       # re-ingested file replacing an older version
    "REFERENCES",       # explicit filename mention in content
    "WIKILINKS_TO",     # Obsidian-style [[wikilink]] in markdown body (C2.1)
    "EMBEDS",           # Obsidian-style ![[embed]] / transclusion (C2.1)
    "HAS_ATTACHMENT",   # parent email → child artifact extracted from attachment (C2.4)
    "HAS_FACT",         # (:Entity)-[:HAS_FACT]->(:Fact) — bi-temporal fact layer (m0004/m0006)
    "FACT_OBJECT",      # (:Fact)-[:FACT_OBJECT]->(:Entity) — the fact's object entity, when binary
    "FACT",             # reserved: provenance edge from a source Artifact/Conversation to
                         # its extracted :Fact (m0004's earlier relationship-model exploration,
                         # not yet emitted by any writer — Phase C decides if it's needed)
]

# ---------------------------------------------------------------------------
# Entity Extraction Quality
# ---------------------------------------------------------------------------
# Minimum LLM-reported confidence for an extracted entity to be persisted.
# Entities below this threshold are silently dropped by _normalise_entities
# before any graph write. Raising this reduces single-mention noise;
# lowering it recovers more entities at the cost of graph pollution.
ENTITY_MIN_CONFIDENCE: float = float(os.getenv("ENTITY_MIN_CONFIDENCE", "0.5"))

# Alias-aware entity resolution (Task 2.2).
# ENTITY_RESOLUTION_EMBED: when True, Tier-C embedding comparison is run during
# ingestion (expensive — enable only for the reprocess job or targeted re-indexing).
# ENTITY_RESOLUTION_SIM: cosine similarity threshold for Tier-C merge (0.0–1.0).
ENTITY_RESOLUTION_EMBED: bool = os.getenv("ENTITY_RESOLUTION_EMBED", "false").lower() in ("true", "1", "yes")
ENTITY_RESOLUTION_SIM: float = float(os.getenv("ENTITY_RESOLUTION_SIM", "0.92"))

# Phase 4.2 — embedding-based entity RESOLUTION (real merges, not just
# connectivity). The candidate generator buckets high-similarity entity pairs
# into three bands:
#   sim >= ENTITY_MERGE_AUTO_SIM          → auto-merge (no LLM cost)
#   ENTITY_MERGE_ADJUDICATE_SIM <= sim
#                       < ENTITY_MERGE_AUTO_SIM → LLM adjudication (merge/keep)
#   sim <  ENTITY_MERGE_ADJUDICATE_SIM     → no action (SIMILAR_TO connectivity
#                                            already links them; not a merge)
# The adjudication band is bounded per run so a large graph cannot blow the
# per-run LLM budget: at most ENTITY_MERGE_ADJUDICATION_MAX_PAIRS pairs are
# sent, in batches of ENTITY_MERGE_ADJUDICATION_BATCH per call.
ENTITY_MERGE_AUTO_SIM: float = float(os.getenv("ENTITY_MERGE_AUTO_SIM", "0.94"))
ENTITY_MERGE_ADJUDICATE_SIM: float = float(os.getenv("ENTITY_MERGE_ADJUDICATE_SIM", "0.86"))
ENTITY_MERGE_ADJUDICATION_MAX_PAIRS: int = int(os.getenv("ENTITY_MERGE_ADJUDICATION_MAX_PAIRS", "50"))
ENTITY_MERGE_ADJUDICATION_BATCH: int = int(os.getenv("ENTITY_MERGE_ADJUDICATION_BATCH", "5"))
# Chunk size for the merge/unmerge edge-repoint UNWINDs. A heavily-connected
# entity can carry >10k adjacent edges (~250k SIMILAR_TO at k=5 graph-wide);
# re-pointing them in one UNWIND transaction risks OOM, so every repoint is
# paginated at this batch size (fixes the >10k UNWIND TODO called out by the
# Phase-4 audit before ENTITY_RESOLUTION_EMBED can be flipped on).
ENTITY_MERGE_UNWIND_CHUNK: int = int(os.getenv("ENTITY_MERGE_UNWIND_CHUNK", "5000"))

# Validate the resolution bands are ordered and in range so a misconfigured
# env cannot invert the auto/adjudicate split (which would auto-merge the
# band that was meant for human/LLM review).
assert 0.0 <= ENTITY_MERGE_ADJUDICATE_SIM <= ENTITY_MERGE_AUTO_SIM <= 1.0, (
    "ENTITY_MERGE thresholds must satisfy "
    "0 <= ADJUDICATE_SIM <= AUTO_SIM <= 1: "
    f"adjudicate={ENTITY_MERGE_ADJUDICATE_SIM} auto={ENTITY_MERGE_AUTO_SIM}"
)
assert ENTITY_MERGE_UNWIND_CHUNK > 0, "ENTITY_MERGE_UNWIND_CHUNK must be positive"

# Validate relationship type names are safe for Cypher injection
for _rt in GRAPH_RELATIONSHIP_TYPES:
    assert _re.fullmatch(r"[A-Z_]+", _rt), f"Invalid GRAPH_RELATIONSHIP_TYPE: {_rt!r} — must match ^[A-Z_]+$"

# ---------------------------------------------------------------------------
# Embedding Model
# ---------------------------------------------------------------------------
# HuggingFace repo ID.  "all-MiniLM-L6-v2" uses ChromaDB's built-in server-side
# embedding (backward compatible, no migration needed).  Any other model triggers
# client-side ONNX embedding via utils/embeddings.py.
# Default: Snowflake Arctic Embed M v1.5 (768d, 8192 ctx, client-side ONNX)
# With EMBEDDINGS_PROVIDER=quenchforge this is the in-process fallback, which may
# serve only if it is the model QUENCHFORGE_EMBED_MODEL names: for
# nomic-embed-text-v1.5 set nomic-ai/nomic-embed-text-v1.5, or a stalled model
# server leaves retrieval with no embedder.
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "Snowflake/snowflake-arctic-embed-m-v1.5")
# Target dimensions (0 = use model's native output).  Matryoshka-capable models
# support truncation (e.g. 768→256 for speed).  Defaulting to 768 matches the
# native dim of the default Snowflake/arctic-embed-m model and prevents the
# fresh-install dim-mismatch where ChromaDB locks the collection at a
# truncated dim before the embedder reports its native size.
EMBEDDING_DIMENSIONS = int(os.getenv("EMBEDDING_DIMENSIONS", "768"))
EMBEDDING_ONNX_FILENAME = os.getenv("EMBEDDING_ONNX_FILENAME", "onnx/model.onnx")
# The weight file the local model server loads for the pinned embedder. When the
# server's /api/tags exposes no digest, the chunk version stamp is the sha256 of
# this file (core/utils/embeddings.py::serving_embedding_version).
EMBEDDING_WEIGHTS_PATH = os.getenv(
    "EMBEDDING_WEIGHTS_PATH", "/Volumes/Cache/models/retrieval/nomic-embed-text-v1.5.gguf",
)
EMBEDDING_MODEL_CACHE_DIR = os.getenv("EMBEDDING_MODEL_CACHE_DIR", "")
# ONNX Runtime execution providers (shared by embedding model and cross-encoder
# reranker).  Empty = auto-detect best available; otherwise comma-separated
# list in priority order (e.g. "CUDAExecutionProvider,CPUExecutionProvider").
# CPU is always appended as the universally-available fallback.
ONNX_EXECUTION_PROVIDERS = os.getenv("ONNX_EXECUTION_PROVIDERS", "")

# ---------------------------------------------------------------------------
# Hallucination Detection
# ---------------------------------------------------------------------------
# Verified / unverified floors on the KB retrieval-relevance scale (0-1), not NLI.
HALLUCINATION_THRESHOLD = float(os.getenv("HALLUCINATION_THRESHOLD", "0.65"))
HALLUCINATION_UNVERIFIED_THRESHOLD = float(os.getenv("HALLUCINATION_UNVERIFIED_THRESHOLD", "0.4"))
HALLUCINATION_MIN_RESPONSE_LENGTH = int(os.getenv("HALLUCINATION_MIN_RESPONSE_LENGTH", "25"))
HALLUCINATION_MAX_CLAIMS = int(os.getenv("HALLUCINATION_MAX_CLAIMS", "10"))

# ---------------------------------------------------------------------------
# Verification Pipeline (claim extraction, Q-conversion, cross-model check)
# ---------------------------------------------------------------------------
# Primary model for ALL verification LLM calls — must be non-rate-limited.
# GPT-4o-mini: 1000 RPM, $0.15/$0.60 per 1M tokens.
# Defaults sourced from model registry (utils/model_registry.py).
VERIFICATION_MODEL = os.getenv("VERIFICATION_MODEL", "") or get_model("verification", "default")

# Pool of non-rate-limited models for cross-model diversity selection.
# _pick_verification_model() picks from this pool, preferring a different
# model family than the generator to avoid correlated hallucinations.
from utils.model_registry import ACTIVE_MODELS as _ACTIVE_MODELS  # noqa: E402

VERIFICATION_MODEL_POOL = _ACTIVE_MODELS["verification"]["pool"]

# Model with live web search for current-event claim verification.
# The `:online` suffix enables OpenRouter's native web search plugin
# which uses xAI's built-in web_search tool for Grok models.
VERIFICATION_CURRENT_EVENT_MODEL = os.getenv(
    "VERIFICATION_CURRENT_EVENT_MODEL", "",
) or get_model("verification", "web_search")

# Stronger model for consistency checking (cross-turn contradiction detection).
# Needs better reasoning than GPT-4o-mini; Gemini 2.5 Flash is 10x cheaper than
# Sonnet but significantly better at nuanced multi-text comparison.
VERIFICATION_CONSISTENCY_MODEL = os.getenv(
    "VERIFICATION_CONSISTENCY_MODEL", "",
) or get_model("verification", "consistency")

# Stronger model for complex factual claims (causal, comparative, multi-hop).
# Falls back to VERIFICATION_MODEL pool for simple factual claims.
VERIFICATION_COMPLEX_MODEL = os.getenv(
    "VERIFICATION_COMPLEX_MODEL", "",
) or get_model("verification", "complex")

# Expert-tier verification model — high-capability reasoning model for
# users who want maximum verification quality at higher cost.
# Catalog-refreshed 2026-10-10: grok-4.7 ($2/$6 per 1M tokens); grok-4.20
# is an older release despite its number. Note: this default is for
# non-online (no web search) expert verification; the
# smart_router.VERIFICATION_EXPERT branch uses the :online variant.
VERIFICATION_EXPERT_MODEL = os.getenv(
    "VERIFICATION_EXPERT_MODEL",
    "openrouter/x-ai/grok-4.7",
)

# Web-search-enabled expert verification model (the `:online` variant) used by
# the smart_router VERIFICATION_EXPERT branch when live search is desired. Kept
# separate from VERIFICATION_EXPERT_MODEL (non-online) so the router has an
# env-overridable, catalog-visible default instead of a hardcoded literal.
VERIFICATION_EXPERT_WEB_MODEL = os.getenv(
    "VERIFICATION_EXPERT_WEB_MODEL",
    "openrouter/x-ai/grok-4.7:online",
)

# ---------------------------------------------------------------------------
# Cloud egress on a local-provider install
# ---------------------------------------------------------------------------
# False keeps all content on the box: no cloud LLM call (internal stages, their
# fallback, chat and its fallback pool, verification, the SDK completion
# route), no external data source, no web search. The local-only profile sets
# it at boot. Every outbound chokepoint reads it through
# core.routing.egress.cloud_egress_refused, never directly. Default ON.
ALLOW_CLOUD_EGRESS_WHEN_LOCAL = (
    os.getenv("ALLOW_CLOUD_EGRESS_WHEN_LOCAL", "true").lower() == "true"
)

# ---------------------------------------------------------------------------
# External (Cross-Model) Verification
# ---------------------------------------------------------------------------
ENABLE_EXTERNAL_VERIFICATION = os.getenv("ENABLE_EXTERNAL_VERIFICATION", "true").lower() == "true"
EXTERNAL_VERIFY_MODEL = os.getenv("EXTERNAL_VERIFY_MODEL", "") or get_model("verification", "default")
# Below this KB retrieval relevance (0-1), the claim goes to external verification.
EXTERNAL_VERIFY_KB_THRESHOLD = float(os.getenv("EXTERNAL_VERIFY_KB_THRESHOLD", "0.5"))
EXTERNAL_VERIFY_MAX_TOKENS = 250
EXTERNAL_VERIFY_TEMPERATURE = 0.0
EXTERNAL_VERIFY_MAX_CONCURRENT = int(os.getenv("EXTERNAL_VERIFY_MAX_CONCURRENT", "8"))
# Max concurrent claim verifications (KB search + reranking + external LLM).
# Each verification loads BM25 indices and runs ONNX cross-encoder inference,
# which is memory-intensive.  With 10+ claims, unbounded parallelism can OOM
# a 2 GB container.  Default 3 keeps peak memory manageable on most setups.
VERIFY_CLAIM_MAX_CONCURRENT = int(os.getenv("VERIFY_CLAIM_MAX_CONCURRENT", "3"))
# Concurrent lightweight_kb_query → multi_domain_query children. Wraps only
# the retrieval hop so verification cannot stampede Chroma/BM25.
VERIFY_KB_MAX_CONCURRENT = int(os.getenv("VERIFY_KB_MAX_CONCURRENT", "2"))
# Minimum available container memory (MB) before allowing a new claim verification.
# Uses cgroup v2 files — no-op when running outside a memory-limited container.
VERIFY_MEMORY_FLOOR_MB = int(os.getenv("VERIFY_MEMORY_FLOOR_MB", "512"))
EXTERNAL_VERIFY_RETRY_ATTEMPTS = 3
EXTERNAL_VERIFY_RETRY_BASE_DELAY = 2.0  # seconds — defense-in-depth (1000 RPM models)
VERIFICATION_MIN_RELEVANCE = float(os.getenv("VERIFICATION_MIN_RELEVANCE", "0.35"))

# ---------------------------------------------------------------------------
# Streaming Verification Timeouts
# ---------------------------------------------------------------------------
# Extended timeout for expert-tier models (Grok 4 with :online web search)
STREAMING_EXPERT_CLAIM_TIMEOUT = float(os.getenv("STREAMING_EXPERT_CLAIM_TIMEOUT", "30"))
# CH5: cross-model + web claim verification run on OpenRouter (call_llm_raw).
# The old hardcoded 12s cross-model cap was too tight for cloud latency under
# the verify semaphore — claims timed out and were regenerated. More generous
# and env-tunable; STREAMING_TOTAL_TIMEOUT below still backstops total runtime.
STREAMING_CROSS_MODEL_CLAIM_TIMEOUT = float(os.getenv("STREAMING_CROSS_MODEL_CLAIM_TIMEOUT", "18"))
STREAMING_WEB_CLAIM_TIMEOUT = float(os.getenv("STREAMING_WEB_CLAIM_TIMEOUT", "25"))
# Total deadline for the entire streaming verification loop (all claims).
STREAMING_TOTAL_TIMEOUT = float(os.getenv("STREAMING_TOTAL_TIMEOUT", "90"))

# ---------------------------------------------------------------------------
# Web Search — agentic web search fallback
# ---------------------------------------------------------------------------
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")
SEARXNG_URL = os.getenv("SEARXNG_URL", "")  # e.g. http://localhost:8080
ENABLE_AUTO_LEARN = os.getenv("ENABLE_AUTO_LEARN", "false").lower() == "true"
WEB_SEARCH_MAX_RESULTS = int(os.getenv("WEB_SEARCH_MAX_RESULTS", "5"))
WEB_SEARCH_RATE_LIMIT = int(os.getenv("WEB_SEARCH_RATE_LIMIT", "10"))  # per minute
# When a real web-search provider (Tavily/SearXNG) is configured, also fold it
# into the RAG external-source path (not just the pkb_web_search tool). Escape
# hatch: set false to keep web search out of retrieval. No effect without a
# configured provider — a default install is unchanged either way.
ENABLE_WEB_SEARCH_IN_RAG = os.getenv("ENABLE_WEB_SEARCH_IN_RAG", "true").lower() == "true"

# ---------------------------------------------------------------------------
# Self-RAG (retrieval-augmented generation validation loop)
# ---------------------------------------------------------------------------
SELF_RAG_MAX_ITERATIONS = int(os.getenv("SELF_RAG_MAX_ITERATIONS", "2"))
SELF_RAG_WEAK_CLAIM_THRESHOLD = float(os.getenv("SELF_RAG_WEAK_CLAIM_THRESHOLD", "0.5"))
SELF_RAG_MAX_REFINED_QUERIES = int(os.getenv("SELF_RAG_MAX_REFINED_QUERIES", "3"))
SELF_RAG_REFINED_TOP_K = int(os.getenv("SELF_RAG_REFINED_TOP_K", "5"))

# ---------------------------------------------------------------------------
# Auto-Injection
# ---------------------------------------------------------------------------
AUTO_INJECT_THRESHOLD = float(os.getenv("AUTO_INJECT_THRESHOLD", "0.15"))
AUTO_INJECT_MAX = int(os.getenv("AUTO_INJECT_MAX", "3"))

# ---------------------------------------------------------------------------
# Context Budget
# ---------------------------------------------------------------------------
CONTEXT_MAX_CHUNKS_PER_ARTIFACT = 5  # max chunks from same artifact in assembled context

# ---------------------------------------------------------------------------
# Quality Scoring
# ---------------------------------------------------------------------------
# QUALITY_WEIGHT_FRESHNESS lives in config/constants.py — the v2 scorer
# (core/utils/quality.py) imports it from there; this module must not
# shadow it with a divergent value.
QUALITY_SUMMARY_MIN_CHARS = 50      # below this: linear ramp to 0
QUALITY_SUMMARY_MAX_CHARS = 500     # above this: gentle penalty
QUALITY_KEYWORDS_OPTIMAL = 5        # keyword count for max score

QUALITY_BOOST_FACTOR = 0.4          # max relevance multiplier from quality
QUALITY_BOOST_BASE = 0.8            # base multiplier (score=0 → 0.8x, score=0.5 → 1.0x, score=1.0 → 1.2x)

QUALITY_METADATA_TAG_BOOST = 0.05   # per-matching-tag relevance boost
QUALITY_METADATA_SUBCAT_BOOST = 0.08  # sub_category match relevance boost
QUALITY_METADATA_MAX_BOOST = 0.15   # cap on total metadata boost
QUALITY_MIN_RELEVANCE_THRESHOLD = float(os.getenv("QUALITY_MIN_RELEVANCE_THRESHOLD", "0.35"))

# ---------------------------------------------------------------------------
# Conversation Context Alignment
# ---------------------------------------------------------------------------
CONTEXT_BOOST_WEIGHT = float(os.getenv("CONTEXT_BOOST_WEIGHT", "0.08"))

# ---------------------------------------------------------------------------
# Synopsis Generation (AI-generated artifact summaries via curator)
# ---------------------------------------------------------------------------
SYNOPSIS_MODEL = CATEGORIZE_MODELS["smart"]   # free Llama model via Bifrost
SYNOPSIS_MAX_INPUT_CHARS = 2000
SYNOPSIS_MAX_TOKENS = 100

# Synopsis model options — user-selectable, with cost and throttle info.
# Catalog-refreshed 2026-05-20 against OpenRouter live pricing.
# gemini-2.5-flash → gemini-3.1-flash-lite (newer + cheaper).
# gpt-5-nano removed: reasoning model — max_tokens consumed as reasoning
# budget, yielding 0 output chars (OPT-14). Old non-broken IDs kept as
# legacy entries because operators may have them pinned in their persisted
# Settings doc and a sudden removal would break their synopsis route on
# next regenerate.
SYNOPSIS_MODEL_OPTIONS = {
    # Key retained for back-compat with persisted Settings docs (see the note
    # above), but OpenRouter no longer serves this slug — it 404s. Relabelled
    # so the picker stops presenting a dead route as the free option.
    "openrouter/meta-llama/llama-3.3-70b-instruct:free": {
        "label": "Llama 3.3 Free (retired — no longer served)",
        "input_per_1m": 0.0,
        "output_per_1m": 0.0,
        "rpm": 8,
        "throttle": 8.0,
    },
    # Catalog-refreshed 2026-10-10. A legacy id below still works: every call
    # resolves to the newest release of its family (model_catalog.current_model_id).
    "openrouter/openai/gpt-6-luna": {
        "label": "GPT-6 Luna",
        "input_per_1m": 0.10,
        "output_per_1m": 0.50,
        "rpm": 1000,
        "throttle": 0.5,
    },
    "openrouter/google/gemini-3.5-flash-lite": {
        "label": "Gemini 3.5 Flash Lite",
        "input_per_1m": 0.30,
        "output_per_1m": 2.50,
        "rpm": 1000,
        "throttle": 0.5,
    },
    "openrouter/google/gemini-3.8-flash": {
        "label": "Gemini 3.8 Flash",
        "input_per_1m": 0.75,
        "output_per_1m": 3.75,
        "rpm": 1000,
        "throttle": 0.5,
    },
    "openrouter/anthropic/claude-sonnet-5.5": {
        "label": "Claude Sonnet 5.5",
        "input_per_1m": 2.0,
        "output_per_1m": 10.0,
        "rpm": 1000,
        "throttle": 0.5,
    },
    "openrouter/openai/gpt-4o-mini": {
        "label": "GPT-4o Mini (legacy — runs as GPT-6 Luna)",
        "input_per_1m": 0.10,
        "output_per_1m": 0.50,
        "rpm": 1000,
        "throttle": 0.5,
    },
    "openrouter/google/gemini-3.1-flash-lite": {
        "label": "Gemini 3.1 Flash Lite (legacy — runs as 3.5)",
        "input_per_1m": 0.30,
        "output_per_1m": 2.50,
        "rpm": 1000,
        "throttle": 0.5,
    },
    "openrouter/google/gemini-2.5-flash": {
        "label": "Gemini 2.5 Flash (legacy — runs as 3.8)",
        "input_per_1m": 0.75,
        "output_per_1m": 3.75,
        "rpm": 1000,
        "throttle": 0.5,
    },
    "openrouter/anthropic/claude-sonnet-4.6": {
        "label": "Claude Sonnet 4.6 (legacy — runs as 5.5)",
        "input_per_1m": 2.0,
        "output_per_1m": 10.0,
        "rpm": 1000,
        "throttle": 0.5,
    },
}

# ---------------------------------------------------------------------------
# Memory Extraction
# ---------------------------------------------------------------------------
MEMORY_RETENTION_DAYS = int(os.getenv("MEMORY_RETENTION_DAYS", "180"))

# Memory Conflict Detection & Decay
MEMORY_CONFLICT_THRESHOLD = float(os.getenv("MEMORY_CONFLICT_THRESHOLD", "0.85"))
MEMORY_HALF_LIFE_DAYS = float(os.getenv("MEMORY_HALF_LIFE_DAYS", "30.0"))  # legacy fallback
MEMORY_MIN_RECALL_SCORE = float(os.getenv("MEMORY_MIN_RECALL_SCORE", "0.3"))
MEMORY_MIN_RECALL_BY_TYPE: dict[str, float] = {
    "empirical": 0.4,
    "decision": 0.4,
    "preference": 0.4,
    "project_context": 0.45,
    "temporal": 0.5,
    "conversational": 0.55,
}

# Memory Salience — per-type stability and scoring
# Stability (S) = decay scale in days. Higher = slower fade.
# NOTE on the effective half-life (the age at which decay = 0.5):
#   - exponential types (2^(-t/S)):           half-life = S days exactly.
#   - power-law types ((1 + t/(9S))^-0.5):     half-life = 27·S days (solve
#     (1+t/(9S))^-0.5 = 0.5 → t = 27S). So "decision" S=90 ≈ a 2430-day
#     half-life, not 90. Tune power-law S with the 27× factor in mind.
# "empirical" is a large-but-FINITE stability: verification-promoted facts must
# eventually decay so a single verdict can't self-reinforce forever. As a
# power-law type its effective half-life is 27×S (see note above), so 180 days
# still yields a multi-year half-life for genuine durable facts — finite, not
# permanent. (float("inf") previously made these immortal.)
EMPIRICAL_MEMORY_STABILITY_DAYS = float(
    os.getenv("EMPIRICAL_MEMORY_STABILITY_DAYS", "180")
)
MEMORY_TYPE_STABILITY: dict[str, float] = {
    "empirical": EMPIRICAL_MEMORY_STABILITY_DAYS,  # durable facts — slow finite decay
    "decision": 90.0,                # "Chose Postgres over Mongo" — slow power-law
    "preference": 60.0,              # "User prefers Rust" — moderate power-law
    "project_context": 14.0,         # "Working on feature X" — fast exponential
    "temporal": 0.0,                 # "Meeting on Tuesday" — event-based step function
    "conversational": 3.0,           # Casual chat, small talk — very fast exponential
}
# Power-law decay types get long-tail preservation; all other types fall
# through to exponential decay in calculate_memory_score.
MEMORY_POWER_LAW_TYPES = {"empirical", "decision", "preference"}

# Source authority weights — how much to trust different memory sources.
SOURCE_AUTHORITY_WEIGHTS: dict[str, float] = {
    "user_stated": 1.0,
    "user_document": 0.9,
    "llm_extracted": 0.7,
    "agent_inferred": 0.5,
    "web_search": 0.4,
}
# Default source authority for memories without an explicit source type.
DEFAULT_SOURCE_AUTHORITY = 0.7

# All valid memory types (6 types).
MEMORY_TYPES = {"empirical", "decision", "preference", "project_context", "temporal", "conversational"}

# Mapping from legacy types to current types (for migration).
MEMORY_TYPE_MIGRATION: dict[str, str] = {
    "fact": "empirical",
    "action_item": "project_context",
    # "decision" and "preference" remain unchanged
}


# ---------------------------------------------------------------------------
# Memory Recall
# ---------------------------------------------------------------------------
MEMORY_RECALL_TOP_K = int(os.getenv("MEMORY_RECALL_TOP_K", "5"))
MEMORY_RECALL_MIN_SCORE = float(os.getenv("MEMORY_RECALL_MIN_SCORE", "0.4"))
MEMORY_RECALL_TIMEOUT_MS = int(os.getenv("MEMORY_RECALL_TIMEOUT_MS", "200"))

# ---------------------------------------------------------------------------
# Scheduled Maintenance — cron expressions
# ---------------------------------------------------------------------------
SCHEDULE_RECTIFY = os.getenv("SCHEDULE_RECTIFY", "0 3 * * *")         # daily 3 AM
SCHEDULE_HEALTH_CHECK = os.getenv("SCHEDULE_HEALTH_CHECK", "0 */6 * * *")  # every 6h
# Seconds between ingest_recovery passes (scan Chroma for chunks left
# "pending" by a half-done ingest). Pending chunks are hidden from retrieval,
# so the cost of waiting is only the time until a failed ingest's document
# becomes searchable; the retry budget is two attempts, so this is also half
# the Neo4j outage an in-flight ingest survives before it is dead-lettered
# (10 min at the default). The old 60 s ran 1,440 scans a day for nothing.
INGEST_RECOVERY_INTERVAL_S = int(os.getenv("CERID_INGEST_RECOVERY_INTERVAL_S", "300"))
SCHEDULE_STALE_DETECTION = os.getenv("SCHEDULE_STALE_DETECTION", "0 4 * * sun")  # Sunday 4 AM
SCHEDULE_STALE_DAYS = int(os.getenv("SCHEDULE_STALE_DAYS", "90"))
# UX-14/20 — purge of crashed test runs' leftovers (e2e-marker-*,
# preservation-probe-* etc., namespace in core/utils/test_residue.py). The
# sweep skips anything written in the last hour so an in-flight live-stack
# test run keeps its probes. Off by default (empty disables the cron): it
# runs unattended with apply=True and hard-deletes across Neo4j, Chroma and
# the lexical indexes, so an operator opts in per install. The manual,
# dry-runnable trigger is POST /admin/kb/purge-test-residue.
SCHEDULE_TEST_RESIDUE_SWEEP = os.getenv("SCHEDULE_TEST_RESIDUE_SWEEP", "")
# AF-030 (CL-8) — background KB quality re-scoring. curate() in audit mode is
# cheap (local scoring + one graph write per artifact, NO LLM calls; synopsis
# generation stays off), but it is never re-run after ingest, so quality scores
# go stale as artifacts accrue edits and relationships. Weekly Sunday 4:30 AM by
# default. Empty string disables the cron; the job is ALSO gated off by default
# behind CERID_CURATOR_CRON_ENABLED (read in app/scheduler.py) so an operator
# opts in explicitly — mirrors the SCHEDULE_BACKFILL_ENRICHMENT convention.
SCHEDULE_CURATOR = os.getenv("SCHEDULE_CURATOR", "30 4 * * sun")  # Sunday 4:30 AM
# AF-032 (CL-8) — entity embedding-merge sweep. Ingest runs only Tiers A+B of
# resolve_canonical (alias-table + string-normalize) to stay lean; the Tier-C
# embedding-based merge is this deliberate maintenance sweep (the same
# `scripts/merge_entity_aliases.py --mode embedding --apply` an operator would
# run by hand). Weekly Sunday 5:30 AM by default (after compute_entity_embeddings
# at 3:15 has produced fresh vectors). DOUBLE-gated: registered only when
# CERID_ENTITY_MERGE_CRON_ENABLED opts in AND the sweep no-ops unless
# ENTITY_RESOLUTION_EMBED is on. Empty string disables the cron.
SCHEDULE_ENTITY_MERGE = os.getenv("SCHEDULE_ENTITY_MERGE", "30 5 * * sun")  # Sunday 5:30 AM
# Phase E (bi-temporal memory plan) — once-per-session summarization scan
# cadence. Default every 15 min; empty string disables the cron. The scan is
# dark behind ENABLE_SESSION_SUMMARIZATION (config/features.py, default OFF), so
# this cron is a no-op until the flag flips. Idle threshold + per-scan cap are
# read at scan time via SESSION_SUMMARY_IDLE_MIN / SESSION_SUMMARY_SCAN_LIMIT.
SCHEDULE_SESSION_SUMMARIES = os.getenv("SCHEDULE_SESSION_SUMMARIES", "*/15 * * * *")
# Phase S4 of the unified GA program — K-program metrics snapshot.
# Default midnight UTC. Empty string disables (operator may prefer a
# host-side cron / launchd plist over the in-process scheduler).
# Six metrics emitted: wiki coverage, p95 staleness, faithfulness,
# chunks-per-answer, memory→entity linkage, contradiction p95 — each
# appended to tasks/<monday>-k-program-metrics.md via --cron.
# Empty by default: `scripts/k_program_metrics.py` is a HOST-side operator tool.
# It resolves its own repo root, puts `<root>/src/mcp` on sys.path, reads the
# repo `.env` and appends to `tasks/` — none of which exist inside the container,
# where `/app` *is* `src/mcp`. Scheduled in-container it failed every midnight.
# Operators run it from a checkout (or a bind-mounted repo) and may set this cron
# there; see docs/RUNBOOK_PRODUCTION.md.
SCHEDULE_K_PROGRAM_METRICS = os.getenv("SCHEDULE_K_PROGRAM_METRICS", "")
# Daily Knowledge Stats snapshot for the Sources pane hero card's
# sparklines. Default midnight UTC. One MERGE per day; idempotent
# across reruns.
SCHEDULE_KNOWLEDGE_STATS_SNAPSHOT = os.getenv(
    "SCHEDULE_KNOWLEDGE_STATS_SNAPSHOT", "0 0 * * *",
)

# Nightly per-source retention enforcement. Walks every (:Source)
# and applies its retention_policy. Default 2 AM UTC.
SCHEDULE_RETENTION_ENFORCE = os.getenv(
    "SCHEDULE_RETENTION_ENFORCE", "0 2 * * *",
)
# Wiki refresh crons (Phase K). Empty string disables (matches sibling SCHEDULE_*).
SCHEDULE_WIKI_STALE_SWEEP = os.getenv("SCHEDULE_WIKI_STALE_SWEEP", "0 3 * * *")
# Daily (was weekly): the lint is both the contradiction resolver and the
# summary backfill, and a weekly cadence at 50/run could not keep up with
# findings arriving faster than that.
SCHEDULE_WIKI_DRIFT_LINT = os.getenv("SCHEDULE_WIKI_DRIFT_LINT", "0 4 * * *")
# One definition of an "active" entity (mention_count >= this). /health's
# wiki_freshness and the lint's backfill pass both read it, so the entities
# health calls active are exactly the ones the scheduler backfills.
WIKI_ACTIVE_MIN_MENTIONS = int(os.getenv("WIKI_ACTIVE_MIN_MENTIONS", "5"))
# Per-run cap on the summary backfill (active entities with no summary).
WIKI_BACKFILL_LIMIT = int(os.getenv("WIKI_BACKFILL_LIMIT", "100"))
# A refresh that raises this many times in a row without writing a summary
# leaves its contradiction as needing a human instead of retrying forever.
WIKI_REFRESH_MAX_FAILURES = int(os.getenv("WIKI_REFRESH_MAX_FAILURES", "3"))
# Wall-clock budget (seconds) for wiki_stale_sweep's enqueue loop — up to 100
# candidates with no cap could run unbounded; the sweep now stops enqueueing
# once this elapses, logging how many were enqueued vs skipped. Skipped
# candidates re-qualify on tomorrow's sweep (their summary state is untouched).
WIKI_STALE_SWEEP_WALL_CLOCK_S = float(os.getenv("WIKI_STALE_SWEEP_WALL_CLOCK_S", "1800"))
# Hard-delete of quarantine-expired artifacts. Empty string disables.
SCHEDULE_QUARANTINE_PURGE = os.getenv("SCHEDULE_QUARANTINE_PURGE", "0 3 * * *")

# Auto-adopt the latest in-family model per role from the OpenRouter catalog.
# Dark by default. A weight shipping is not a reason to move the corpus.
# Set MODEL_AUTO_UPDATE_ENABLED=true to register the weekly job. The pinned
# assignments stay until then. Same-family + must-exist-in-catalog bounds
# the drift; model_config.json stays revertible via PUT /models/assignments.
MODEL_AUTO_UPDATE_ENABLED = os.getenv("MODEL_AUTO_UPDATE_ENABLED", "false").lower() in ("true", "1")
SCHEDULE_MODEL_AUTO_UPDATE = os.getenv("SCHEDULE_MODEL_AUTO_UPDATE", "0 6 * * mon")  # Mon 6 AM

# Routing-tiers overlay: a JSON map {original_tier_id: resolved_id} written by
# the weekly model_auto_update job (app/routers/models.py::apply_latest_assignments)
# after the role-assignment pass. The smart_router reads it lazily at lookup time
# to keep the FREE/CHEAP/CAPABLE/RESEARCH/EXPERT tier ids current without editing
# the source tables. Lives next to model_config.json (app/data/) by default;
# env-overridable. core/ reads this path from config — it never imports app/.
# Missing/invalid overlay → tier tables are used as-is (fail soft).
ROUTING_TIERS_OVERLAY_PATH = os.getenv(
    "ROUTING_TIERS_OVERLAY_PATH",
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "app", "data", "routing_tiers.json",
    ),
)
# The OpenRouter catalog's ``{id: created}``, written by the weekly job and the
# boot validation; every OpenRouter call resolves its model through it to the
# newest release of the same family (core/routing/model_catalog.current_model_id).
MODEL_CATALOG_SNAPSHOT_PATH = os.path.join(os.path.dirname(ROUTING_TIERS_OVERLAY_PATH), "openrouter_catalog.json")

# ---------------------------------------------------------------------------
# Folder Scanning
# ---------------------------------------------------------------------------
SCAN_PATHS = os.getenv("SCAN_PATHS", ARCHIVE_PATH)  # colon-separated directories to scan
# Legacy-path only: honored by _run_folder_scan()'s SCAN_PATHS fallback
# branch (no watched folders registered). Folders registered via the
# watched-folders store bypass these two filters entirely.
SCAN_MIN_QUALITY = float(os.getenv("SCAN_MIN_QUALITY", "0.4"))  # min quality score (0-1)
SCAN_MAX_FILE_SIZE_MB = int(os.getenv("SCAN_MAX_FILE_SIZE_MB", "50"))
SCHEDULE_FOLDER_SCAN = os.getenv("SCHEDULE_FOLDER_SCAN", "")  # cron expr, empty=disabled
# Phase J — inbox triage cadence. Default every 15 minutes; empty disables.
# Also gated by CERID_INBOX_TRIAGE_ENABLED so the operator opts in
# explicitly. Set INBOX_TRIAGE_MAX_PER_SOURCE to cap LLM cost.
SCHEDULE_INBOX_TRIAGE = os.getenv("SCHEDULE_INBOX_TRIAGE", "*/15 * * * *")


def inbox_actions_enabled() -> bool:
    """Live mailbox writes. Default off. Dry-run does not read this."""
    return os.getenv("CERID_INBOX_ACTIONS_ENABLED", "false").strip().lower() in ("true", "1")


# Import-time snapshot. Call inbox_actions_enabled() when the process may have
# changed the variable, and keep the connector command on --read-only until
# the same variable is true there. This never selects a send scope.
CERID_INBOX_ACTIONS_ENABLED = inbox_actions_enabled()


def inbox_review_redact() -> tuple[str, ...]:
    """Substrings that keep a from, to, or subject out of the review printout.

    CERID_INBOX_REVIEW_REDACT is comma-separated and case-insensitive. Empty
    by default, so nothing is redacted. Read at call time: the review script
    runs outside the API process and must see the operator's .env value.
    """
    raw = os.getenv("CERID_INBOX_REVIEW_REDACT", "")
    return tuple(part.strip().casefold() for part in raw.split(",") if part.strip())
# Phase K — daily digest cadence. Default 7 AM UTC; empty disables.
# Also gated by CERID_DAILY_DIGEST_ENABLED so operator opts in.
# Per-user timezone resolution tracked for Phase K.2 (currently
# everyone gets server-UTC-7am).
SCHEDULE_DAILY_DIGEST = os.getenv("SCHEDULE_DAILY_DIGEST", "0 7 * * *")
# Phase 5.3 — Track A enrichment backfill. Gated OFF by default: the job
# calls the classifier per artifact, so the operator opts in once after
# Slice 5.1/5.2 land (CERID_BACKFILL_ENRICHMENT_ENABLED=true). Nightly until
# the bare-tag backlog drains, then it self-idles (scan returns 0). Pace +
# batch size cap LLM cost; metadata-only writes (no domain/collection moves).
SCHEDULE_BACKFILL_ENRICHMENT = os.getenv("SCHEDULE_BACKFILL_ENRICHMENT", "0 3 * * *")  # 3 AM UTC
BACKFILL_ENRICHMENT_BATCH = int(os.getenv("BACKFILL_ENRICHMENT_BATCH", "100"))
BACKFILL_ENRICHMENT_PACE_S = float(os.getenv("BACKFILL_ENRICHMENT_PACE_S", "0.5"))

# ---------------------------------------------------------------------------
# Pipeline Tuning — latency vs quality trade-offs
# ---------------------------------------------------------------------------
# Semantic cache: threshold for embedding similarity match (0.0-1.0)
SEMANTIC_CACHE_THRESHOLD = float(os.getenv("SEMANTIC_CACHE_THRESHOLD", "0.92"))
# NOTE: SEMANTIC_CACHE_TTL is defined in config/features.py (canonical location, 600s).

# Reranking: prefer local cross-encoder over LLM for speed
RERANK_PREFER_LOCAL = os.getenv("RERANK_PREFER_LOCAL", "true").lower() == "true"

# ---------------------------------------------------------------------------
# Ingestion control plane (Workstream E Phase 0)
# ---------------------------------------------------------------------------
# Concurrent ingestion limit (semaphore). Replaces hardcoded `Semaphore(3)`
# in both app/routers/ingestion.py (single-item endpoints, and now the
# /ingest_batch admission gate too) and app/services/ingestion.py's internal
# batch limiter. Increase when scaling ingestion workers; keep
# low on memory-constrained hosts (each in-flight ingest holds parser +
# embedder + Neo4j + ChromaDB connections).
INGEST_CONCURRENCY = int(os.getenv("INGEST_CONCURRENCY", "3"))

# Parent/child chunking tunables (Workstream E Phase 0.5). The actual
# read-points live in utils/chunker.py to avoid a config↔chunker import
# cycle; these are mirrored here for callsites (e.g. the markdown
# header-hierarchy chunker) that read sizing via the ``config`` package.
PARENT_CHUNK_TOKENS = int(os.getenv("PARENT_CHUNK_TOKENS", "512"))
CHILD_CHUNK_TOKENS = int(os.getenv("CHILD_CHUNK_TOKENS", "128"))
CHILD_CHUNK_OVERLAP_PCT = float(os.getenv("CHILD_CHUNK_OVERLAP_PCT", "0.1"))
# RAG C2.6 — feature-flag re-export. The canonical read is in
# ``config/features.py`` (with the rest of the ENABLE_* toggles); this
# duplicate getenv call exists solely so ``scripts/gen_env_example.py``
# (which only walks settings.py) picks the variable up and surfaces it in
# ``.env.example``. Default mirrors the feature flag default (off).
ENABLE_PARENT_CHILD_RETRIEVAL = os.getenv(
    "ENABLE_PARENT_CHILD_RETRIEVAL", "false"
).lower() in ("true", "1")

# Layout-aware parser dispatch (Workstream E Phase 2b — default flipped
# 2026-05-03 after eval validation against seeded eval-corpus v1; headline
# numbers incl. the delta vs the legacy chunker are published in
# docs/EVAL_BASELINES_PUBLIC.md).
# When true, ingest_file + ingest_content (when caller pre-dispatches)
# route supported extensions (.csv, .md, .markdown, .py) through the
# core/ingest/parsers/ + chunker registry — each CSV row, Markdown
# section, and Python function/class becomes its own chunk with
# structural metadata (column_headers, heading_path,
# file:start_line:end_line) stamped on the chunk. Consumers (AF-059):
# ``heading_path`` is read by markdown_strategy during chunking; the
# table fields (``sheet_name``/``row_idx``/``column_headers``) are read
# back at answer time by ``query_agent.assemble_context``, which renders
# them as a provenance header on the chunk text and threads them onto
# ``sources[]``. The code fields (``language``/``start_line``/
# ``end_line``) remain provenance-only — stamped, no store-side reader.
# Set ENABLE_LAYOUT_AWARE_PARSING=false to revert to the legacy
# flat-text chunker.
ENABLE_LAYOUT_AWARE_PARSING = os.getenv(
    "ENABLE_LAYOUT_AWARE_PARSING", "true",
).lower() in ("true", "1", "yes")

# Memory-extract mode. "sync" (default — preserves the existing response
# envelope inline) runs the full extract → consolidate → store pipeline on the
# request thread. "async" hands the work to the canonical background processor
# (``app.processor`` / RedisJobQueue, always running with the app), returning
# 202 + job_id immediately and exposing the result via
# ``GET /sdk/v1/memory/extract/jobs/{job_id}``. Also auto-enables on
# local-inference installs where inline extraction blows the interactive SLO
# (see ``app.routers.sdk._memory_async_enabled``).
MEMORY_QUEUE_MODE = os.getenv("MEMORY_QUEUE_MODE", "sync").lower()

# The per-chunk ``embedding_model_version`` stamp is NOT a setting: it is the
# serving artifact, resolved at write time by
# core/utils/embeddings.py::serving_embedding_version (ruling D13-A). The
# former EMBEDDING_MODEL_VERSION label defaulted to the ONNX model name
# whatever leg served, which mislabeled every chunk the local server embedded.

# Managed re-embed job (Phase 4.4 — ReembedChunksJob, the processor-job
# promotion of scripts/reembed_collection.py's in-place re-embed logic).
# Mirrors the BACKFILL_ENRICHMENT_BATCH / _PACE_S knob pair.
REEMBED_JOB_BATCH_SIZE = int(os.getenv("REEMBED_JOB_BATCH_SIZE", "200"))
REEMBED_JOB_PACE_S = float(os.getenv("REEMBED_JOB_PACE_S", "0.0"))

# HyPE backfill job (AF-049 — HypeBackfillJob, indexes existing chunks after
# RETRIEVAL_HYPE_ENABLED flips on; ingest only ever covers new chunks). Each
# indexed chunk is an LLM call, so MAX_CHUNKS caps a single run's spend — a
# capped run logs the cap and re-running skips already-indexed chunks, so
# repeated runs converge. BATCH_SIZE is the Chroma page size; PACE_S throttles
# between per-chunk LLM calls.
HYPE_BACKFILL_BATCH_SIZE = int(os.getenv("HYPE_BACKFILL_BATCH_SIZE", "200"))
HYPE_BACKFILL_MAX_CHUNKS = int(os.getenv("HYPE_BACKFILL_MAX_CHUNKS", "500"))
HYPE_BACKFILL_PACE_S = float(os.getenv("HYPE_BACKFILL_PACE_S", "0.0"))

# Smart routing: when enabled, "auto" model selection in chat uses the smart
# router to pick the best model based on query complexity and availability.
SMART_ROUTING_ENABLED = os.getenv("SMART_ROUTING_ENABLED", "true").lower() == "true"

# Internal LLM: model to use for pipeline intelligence operations
# (categorization, decomposition, contextual chunks, claim extraction)
# Options:
#   "openrouter" (default, direct calls)
#   "ollama"     (local, host-native on most platforms)
#   "quenchforge" (local, Mac+AMD inference service that speaks the Ollama
#                  HTTP protocol identically — github.com/cerid-ai/quenchforge,
#                  Apache-2.0; recommended on Intel Mac + AMD discrete GPU
#                  where stock Ollama falls back to CPU per ollama/ollama#1016)
#   or a specific model ID
INTERNAL_LLM_PROVIDER = os.getenv("INTERNAL_LLM_PROVIDER", "openrouter")
INTERNAL_LLM_MODEL = os.getenv("INTERNAL_LLM_MODEL", "")  # empty = provider default
# Second local slot for the background (enrichment) tail — a smaller model
# than the chat slot. On class-A hardware a 3B is ~2.5x faster than the 7B at
# equal extraction recall, and nobody is waiting on these calls. Applies only
# to config.stage_profiles.BACKGROUND_STAGES, and only when the local gateway
# actually serves the name; empty = use the same model as everything else.
INTERNAL_LLM_MODEL_BACKGROUND = os.getenv("INTERNAL_LLM_MODEL_BACKGROUND", "")
# Display default surfaced by /providers when INTERNAL_LLM_MODEL is unset
# (Slice 2.2 — model ids live in config, never as call-site literals).
INTERNAL_LLM_MODEL_DEFAULT = os.getenv(
    "INTERNAL_LLM_MODEL_DEFAULT", "meta-llama/llama-4-scout"
)
# JSON-mode fallback model for internal-LLM calls that must return strict JSON.
INTERNAL_LLM_JSON_FALLBACK_MODEL = os.getenv(
    "INTERNAL_LLM_JSON_FALLBACK_MODEL", "openai/gpt-6-luna"
)
# Chat fallback pool — models tried when the primary chat model hits a
# retryable error. Comma-separated env override; defaults to the v1 chain.
CHAT_FALLBACK_POOL = [
    m.strip()
    for m in os.getenv(
        "CHAT_FALLBACK_POOL",
        "openai/gpt-6-luna,google/gemini-3.8-flash,x-ai/grok-4.7,anthropic/claude-sonnet-5.5",
    ).split(",")
    if m.strip()
]

# Retry budget + backoff for the `_call_ollama` transient-back-pressure
# loop (5xx / 429 / timeout / ConnectError). Mirrors the embed-side
# retry pattern that shipped in 51d7cc9 — eliminates the 10-15%
# Quenchforge fall-through rate observed during sustained-load ablations.
INTERNAL_LLM_MAX_RETRIES = int(os.getenv("INTERNAL_LLM_MAX_RETRIES", "3"))
INTERNAL_LLM_RETRY_BACKOFF = float(os.getenv("INTERNAL_LLM_RETRY_BACKOFF", "0.5"))

# Bounded concurrency on non-streaming LOCAL calls — the pacing gate in
# core.utils.internal_llm. A local chat slot serves 1-2 sequences; beyond that
# every extra request queues server-side until the client's timeout fires.
# Declared here (rather than read from bare os.environ at the gate, as it was
# through 2026-09-06) so it reaches .env.example and the profile table.
INTERNAL_LLM_MAX_CONCURRENCY = int(os.getenv("INTERNAL_LLM_MAX_CONCURRENCY", "2"))

# Per-stage provider override pattern: setting
# PROVIDER_STAGE_<NORMALIZED_STAGE> (e.g.
# `PROVIDER_STAGE_LONGMEMEVAL_SCORE=openrouter`) routes that specific
# call site to a different provider, leaving privacy-sensitive stages
# (`memory_resolution`, `claim_extraction`) on the global default.
# Wildcard env pattern — declared here for .env.example surfacing only;
# the actual lookup happens in `core.utils.internal_llm._resolve_stage_provider`.
# Example below uses the LongMemEval scorer stage:
_PROVIDER_STAGE_EXAMPLE = os.getenv("PROVIDER_STAGE_LONGMEMEVAL_SCORE", "")

# ---------------------------------------------------------------------------
# Embedding cache
#   Bounded in-process LRU keyed on (namespace, sha256(text)). Optional
#   SQLite disk tier when CERID_EMBED_CACHE_PATH is set. Both layers are
#   namespace-isolated so a config flip cannot mix vector spaces.
# ---------------------------------------------------------------------------
CERID_EMBED_CACHE_SIZE = int(os.getenv("CERID_EMBED_CACHE_SIZE", "50000"))
CERID_EMBED_CACHE_PATH = os.getenv("CERID_EMBED_CACHE_PATH", "")

# ---------------------------------------------------------------------------
# LongMemEval runtime knobs
#   Declared here for .env.example surfacing; the eval CLI re-reads
#   them via os.environ.get so an operator can toggle without restarting
#   the MCP server.
# ---------------------------------------------------------------------------
LONGMEMEVAL_INGEST_PARALLEL = int(os.getenv("LONGMEMEVAL_INGEST_PARALLEL", "4"))
LONGMEMEVAL_SCORER = os.getenv("LONGMEMEVAL_SCORER", "llm")

# Default Ollama model for pipeline tasks — lightweight, runs on CPU or GPU
OLLAMA_DEFAULT_MODEL = os.getenv("OLLAMA_DEFAULT_MODEL", "llama3.2:3b")

# Quenchforge URL — local Mac+AMD inference service speaking the Ollama HTTP
# protocol on the same port. Defaults to OLLAMA_URL so a pure provider/URL swap
# is sufficient to migrate. Override explicitly when running both side-by-side
# on different ports.
QUENCHFORGE_URL = os.getenv(
    "QUENCHFORGE_URL",
    os.getenv("OLLAMA_URL", "http://host.docker.internal:11434"),
)

# Model names the Quenchforge client sends in /v1/embeddings + /v1/rerank
# requests (the gateway dispatches to the matching slot by this name). Only
# read when EMBEDDINGS_PROVIDER / RERANK_PROVIDER = quenchforge.
#
# QUENCHFORGE_EMBED_MODEL has NO default ON PURPOSE: it must match the model
# your corpus was embedded with (see EMBEDDING_MODEL above). Matching the output
# dimension is necessary but NOT sufficient — e.g. nomic-embed-text-v1.5 and
# Snowflake/snowflake-arctic-embed-m-v1.5 are both 768-dim but live in different
# vector spaces; querying one against a corpus embedded by the other silently
# collapses retrieval. Switching the embed model requires re-embedding the corpus.
# Leaving it empty makes the client raise + fall back to the ONNX embedder.
QUENCHFORGE_EMBED_MODEL = os.getenv("QUENCHFORGE_EMBED_MODEL", "")
# Nomic's trained pair (search_document: on a passage, search_query: on a
# question). Default off. The embedder reads the environment live. Turn it
# on only after Cerid and Anneal have both re-embedded; one side on is a
# different vector space. Anneal follows the same pair.
NOMIC_EMBED_PREFIX = os.getenv("NOMIC_EMBED_PREFIX", "false").lower() in {
    "1", "true", "yes", "on",
}
# QUENCHFORGE_RERANK_MODEL has NO default either, for a different reason than
# the embed model: Quenchforge's own RerankModel defaults to "" ("empty disables
# /v1/rerank"), so a friendly default here guarantees we POST a model name at a
# daemon that is not serving rerank — a permanent silent fallback instead of the
# loud "operator must set it" the client raises when the value is empty. Must be
# a reranking model Quenchforge is actually serving.
QUENCHFORGE_RERANK_MODEL = os.getenv("QUENCHFORGE_RERANK_MODEL", "")

# Cached hardware-profile token, read by the setup wizard / /system-check and
# by the model-compatibility gate (core.routing.model_compat). One of:
#   nvidia | amd | amd-mac | metal | cpu | "" (empty = re-detect on next call)
# Not authoritative; the source of truth is a fresh detect-gpu.sh invocation.
#
# The producer is scripts/start-cerid.sh, which re-exports detect-gpu.sh's
# CERID_GPU_TYPE as HOST_GPU_TYPE (same vocabulary) and persists it for the
# container. Nothing ever exported CERID_HARDWARE_PROFILE itself, so the gate
# saw "" — and is_incompatible is fail-open on an empty profile — meaning the
# amd-mac denylist never fired on the hardware it was written for. Read the
# variable the launcher actually sets, keeping the explicit name as an override.
CERID_HARDWARE_PROFILE = os.getenv("CERID_HARDWARE_PROFILE") or os.getenv("HOST_GPU_TYPE", "")

# ---------------------------------------------------------------------------
# Advanced RAG feature flags (per docs/TIERED_INFERENCE_ARCHITECTURE.md and
# the Quenchforge integration plan). All default off pending per-flag rollout
# in PR-4 / PR-5. Per-flag rationale lives in the architecture doc.
# ---------------------------------------------------------------------------
ENABLE_CASCADE_RERANK = os.getenv("ENABLE_CASCADE_RERANK", "false").lower() == "true"
# Original-relevance cut below which a candidate skips the cross-encoder when
# ENABLE_CASCADE_RERANK=true. Tuned at 0.3 from internal eval — most
# hybrid-search systems produce a long tail under 0.3 that the cross-encoder
# is unlikely to promote.
CASCADE_RERANK_PRE_THRESHOLD = float(os.getenv("CASCADE_RERANK_PRE_THRESHOLD", "0.3"))
ENABLE_SENTENCE_WINDOW = os.getenv("ENABLE_SENTENCE_WINDOW", "false").lower() == "true"
# Number of surrounding sentences (±) captured in each chunk's `window`
# metadata when ENABLE_SENTENCE_WINDOW=true. 3 is the LlamaIndex default and
# the value used in the Anthropic contextual-retrieval evals.
SENTENCE_WINDOW_SIZE = int(os.getenv("SENTENCE_WINDOW_SIZE", "3"))
ENABLE_PROMPT_PREFIX_CACHE = os.getenv("ENABLE_PROMPT_PREFIX_CACHE", "false").lower() == "true"
# Ollama / Quenchforge keep_alive value when prefix cache is enabled. Accepts
# any duration string the backend understands: "30s", "5m", "1h", "-1" for
# never-unload, "0" for immediate unload. Default 30m holds the model warm
# through typical session bursts without permanently pinning VRAM.
PROMPT_PREFIX_KEEP_ALIVE = os.getenv("PROMPT_PREFIX_KEEP_ALIVE", "30m")

ENABLE_MODEL_CASCADE = os.getenv("ENABLE_MODEL_CASCADE", "false").lower() == "true"

# E1 CR-029: opt-in escalation of COMPLEX + low-cost-sensitivity queries to the
# EXPERT tier (smart_router.EXPERT_MODELS). Off by default so "low cost
# sensitivity" doesn't silently 10x spend — but the tier is now actually
# reachable (it was maintained, weekly-refreshed, and SDK-advertised with no
# route() branch that could ever select it).
ENABLE_EXPERT_ESCALATION = os.getenv("ENABLE_EXPERT_ESCALATION", "false").lower() == "true"

ENABLE_SPECULATIVE_DECODE = os.getenv("ENABLE_SPECULATIVE_DECODE", "false").lower() == "true"
# Smaller draft model that proposes tokens for the main model to accept/reject
# when speculative decoding is enabled. Empty = let the backend default apply.
INTERNAL_LLM_DRAFT_MODEL = os.getenv("INTERNAL_LLM_DRAFT_MODEL", "")

ENABLE_CONSTRAINED_DECODE = os.getenv("ENABLE_CONSTRAINED_DECODE", "false").lower() == "true"

# ---------------------------------------------------------------------------
# Per-Stage Pipeline Providers
#   Each pipeline stage can independently route to "ollama" or "bifrost".
#   Override per-stage via env vars: PROVIDER_CLAIM_EXTRACTION=bifrost
#   Backward compat: INTERNAL_LLM_PROVIDER=ollama sets ALL stages to ollama.
# ---------------------------------------------------------------------------
_global_provider = os.getenv("INTERNAL_LLM_PROVIDER", "openrouter")

# ---------------------------------------------------------------------------
# Inference Detection
#   INFERENCE_MODE controls how embedding/reranking models are loaded.
#   "auto" (default) = detect best provider at startup.
#   Manual: "onnx-cpu", "onnx-gpu", "ollama", "fastembed-sidecar"
# ---------------------------------------------------------------------------
INFERENCE_MODE = os.getenv("INFERENCE_MODE", "auto")
CERID_SIDECAR_PORT = int(os.getenv("CERID_SIDECAR_PORT", "8889"))
CERID_SIDECAR_URL = os.getenv("CERID_SIDECAR_URL", f"http://localhost:{CERID_SIDECAR_PORT}")
INFERENCE_RECHECK_INTERVAL = int(os.getenv("INFERENCE_RECHECK_INTERVAL", "300"))

# CERID_PRELOAD_MODELS is a Docker build-arg consumed by src/mcp/Dockerfile
# (stage 2: models). The Python app never reads it at runtime — model
# downloading is governed by the lazy-load paths in core/retrieval/reranker.py
# and core/utils/embeddings.py. The declaration here exists so
# scripts/gen_env_example.py surfaces it in .env.example, where
# docker-compose.yml's build.args block reads it via ${CERID_PRELOAD_MODELS:-true}.
# See docs/MODEL_PRELOAD.md for the trade-off.
_PRELOAD_MODELS_FOR_ENV_EXAMPLE = os.getenv("CERID_PRELOAD_MODELS", "false")

# E1 CR-006: keys MUST match the live call_internal_llm ``stage=`` literals
# (core.utils.internal_llm._resolve_stage_provider does an exact-match lookup) or
# the per-stage provider override is silently inert. Renamed to the real stage
# names; dropped verification_* / chat_generation (verification uses call_llm_raw,
# chat uses call_llm — neither routes through call_internal_llm, so no stage
# exists to override, and they defaulted to the retired 'bifrost').
PIPELINE_PROVIDERS: dict[str, str] = {
    "claim_extraction": os.getenv("PROVIDER_CLAIM_EXTRACTION", _global_provider),
    "query_decompose": os.getenv("PROVIDER_QUERY_DECOMPOSE", _global_provider),
    "topic_extraction": os.getenv("PROVIDER_TOPIC_EXTRACTION", _global_provider),
    "memory_conflict_resolve": os.getenv("PROVIDER_MEMORY_CONFLICT_RESOLVE", _global_provider),
    "rerank_llm": os.getenv("PROVIDER_RERANK_LLM", _global_provider),
}

# ---------------------------------------------------------------------------
# Email IMAP Poller
# ---------------------------------------------------------------------------
CERID_EMAIL_IMAP_HOST = os.getenv("CERID_EMAIL_IMAP_HOST", "")
CERID_EMAIL_IMAP_PORT = int(os.getenv("CERID_EMAIL_IMAP_PORT", "993"))
CERID_EMAIL_IMAP_USER = os.getenv("CERID_EMAIL_IMAP_USER", "")
CERID_EMAIL_IMAP_PASSWORD = os.getenv("CERID_EMAIL_IMAP_PASSWORD", "")
CERID_EMAIL_FOLDER = os.getenv("CERID_EMAIL_FOLDER", "INBOX")
CERID_EMAIL_POLL_INTERVAL = int(os.getenv("CERID_EMAIL_POLL_INTERVAL", "15"))  # minutes

# Trading config — public-safe stubs (overridden at runtime when enabled)
CERID_TRADING_ENABLED: bool = False

# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------
# List of webhook endpoints. Each entry: {"url": "...", "events": ["ingestion.complete", ...]}
# If "events" is omitted, all events are sent.
# Configure via WEBHOOK_URLS env var (comma-separated URLs for all events).
_webhook_urls = os.getenv("WEBHOOK_URLS", "")
WEBHOOK_ENDPOINTS = [
    {"url": u.strip()} for u in _webhook_urls.split(",") if u.strip()
]

# ---------------------------------------------------------------------------
# Redis keys
# ---------------------------------------------------------------------------
REDIS_INGEST_LOG = "ingest:log"
# Scheduled-job runs get their own list. Jobs run every minute or two, and
# in the shared list they filled the cap and pushed out the ingest events.
REDIS_SCHEDULER_LOG = "scheduler:log"
REDIS_LOG_MAX = 10_000

# ---------------------------------------------------------------------------
# Private Mode (Ephemeral Sessions)
#   The level contract is docs/PRIVATE_MODE.md (source:
#   src/web/src/lib/private-mode-levels.json; held to PrivateModeRequest by
#   tests/test_private_mode_contract.py). 0=off, 1=skip saves, 2=skip KB,
#   3=skip audit, 4=full ephemeral; no level blocks LLM egress.
# These knobs declare the BOOT posture; the live level is the Redis key
# cerid:private_mode:global, seeded from these at startup by
# app.services.private_mode.seed_private_mode_from_env (CR-011) and mutable at
# runtime via POST /settings/private-mode.
# ---------------------------------------------------------------------------
PRIVATE_MODE_ENABLED: bool = os.getenv("CERID_PRIVATE_MODE", "false").lower() == "true"
PRIVATE_MODE_LEVEL: int = int(os.getenv("CERID_PRIVATE_MODE_LEVEL", "1"))

# ---------------------------------------------------------------------------
# Privacy — Email Header Anonymization
# ---------------------------------------------------------------------------
# When true, From/To/Cc headers in .eml/.mbox files are redacted during
# ingestion to prevent PII leakage into vector/graph stores and LLM prompts.
# Domain is preserved for context (e.g. "[redacted]@example.com").
ANONYMIZE_EMAIL_HEADERS: bool = os.getenv("CERID_ANONYMIZE_EMAIL_HEADERS", "true").lower() == "true"

# ---------------------------------------------------------------------------
# mbox ingestion — cap on messages parsed per .mbox file
# ---------------------------------------------------------------------------
# Large .mbox archives (10k+ messages) blow up the body-text concatenation
# and overwhelm the chunker. The parser stops extracting after this many
# messages, surfaces the truncation as a structured field, and the ingest
# response forwards the flag so callers (UI) can warn the user.
MBOX_MESSAGE_CAP: int = int(os.getenv("MBOX_MESSAGE_CAP", "100"))

# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
# "extract_only" = parse text and discard the original file (default)
# "archive"      = copy uploaded files to archive/{domain}/ for Dropbox sync
STORAGE_MODE = os.getenv("CERID_STORAGE_MODE", "extract_only")

# ---------------------------------------------------------------------------
# Sync
# Cross-platform: os.path.expanduser handles ~ on all platforms.
# ---------------------------------------------------------------------------
SYNC_DIR = os.path.expanduser(os.getenv("CERID_SYNC_DIR", "~/Dropbox/cerid-sync"))
# CERID_SYNC_DIR_HOST is consumed by docker-compose.yml to parameterize the
# /sync bind mount's HOST-side path. The Python app never reads it — the
# declaration here exists so scripts/gen_env_example.py surfaces it in
# .env.example (see docs/SANDBOX_TESTING.md for parallel-install workflow).
_SYNC_DIR_HOST_FOR_ENV_EXAMPLE = os.getenv("CERID_SYNC_DIR_HOST", "~/Dropbox/cerid-sync")
MACHINE_ID = os.getenv("CERID_MACHINE_ID", os.uname().nodename.split(".")[0])
SYNC_BACKEND = os.getenv("CERID_SYNC_BACKEND", "local")
SCHEDULE_SYNC_EXPORT = os.getenv("SCHEDULE_SYNC_EXPORT", "")  # cron string, empty = disabled; the only sync-export trigger (RA-54)
# CERID_CONFLICT_STRATEGY was removed (RA-52): conflict strategy is chosen
# per-call via ImportRequest.conflict_strategy (UI: system settings sync
# panel) or the CLI's --conflict-strategy flag (scripts/cerid-sync.py); the
# env var was never read by either path.
TOMBSTONE_TTL_DAYS = int(os.getenv("TOMBSTONE_TTL_DAYS", "90"))
TOMBSTONE_LOG_PATH = os.path.join(os.getenv("DATA_DIR", "data"), "tombstones.jsonl")
# Forget engine (docs/superpowers/specs/2026-10-07-forget-engine-design.md): trashed
# subjects older than this many days are purged by the daily maintenance job; 0 = never.
FORGET_TRASH_DAYS = int(os.getenv("FORGET_TRASH_DAYS", "30"))
# A local copy of the forget registry, read when the sync folder is unreachable
# (unmounted, or access revoked) so forgotten things stay forgotten.
FORGET_REGISTRY_SNAPSHOT_PATH = os.path.join(os.getenv("DATA_DIR", "data"), "forget", "registry-snapshot.jsonl")
# Document versions (forget phase 5, spec §7): a re-ingested document keeps this
# many versions; passages only older versions held are erased through the forget
# engine, with a receipt. 0 keeps every version.
DOCUMENT_VERSIONS_KEPT = int(os.getenv("DOCUMENT_VERSIONS_KEPT", "5"))
# Settings that depend on what this machine has installed. Kept out of the
# sync directory, which is shared between machines.
HOST_SETTINGS_PATH = os.path.join(os.getenv("DATA_DIR", "data"), "host_settings.json")

# Auto-enable sync encryption when encryption key is available
ENCRYPT_SYNC: bool = os.getenv("CERID_ENCRYPT_SYNC", "").lower() in ("true", "1", "yes") or bool(
    os.getenv("CERID_ENCRYPTION_KEY", "")
)

if ENCRYPT_SYNC:
    # Fail closed. encrypt_field() returns its input unchanged when the
    # encryptor is None — a missing or malformed CERID_ENCRYPTION_KEY used to
    # leave ENCRYPT_SYNC reporting True while user state went to the sync
    # directory in cleartext, with one DEBUG line as the only trace.
    from errors import ConfigError as _ConfigError
    from utils.encryption import get_encryptor as _get_encryptor

    if _get_encryptor() is None:
        raise _ConfigError(
            "Sync encryption was requested (CERID_ENCRYPT_SYNC or "
            "CERID_ENCRYPTION_KEY is set) but no usable key is available. "
            "Set CERID_ENCRYPTION_KEY to a valid Fernet key — python -c "
            '"from cryptography.fernet import Fernet; '
            'print(Fernet.generate_key().decode())" — or unset '
            "CERID_ENCRYPT_SYNC. Refusing to write sync files in cleartext "
            "while reporting encryption as enabled."
        )

# HMAC key for sensitive-span ids (estate-spans contract): the same value gets
# the same id in every document. Boot refuses without it once field encryption
# is on (app.main), because the span store then holds real values.
CERID_SPAN_KEY: str = os.getenv("CERID_SPAN_KEY", "")

# ---------------------------------------------------------------------------
# Startup validation — normalize and warn on unrecognized values
# ---------------------------------------------------------------------------
_config_logger = _logging.getLogger("ai-companion.config")

CATEGORIZE_MODE = CATEGORIZE_MODE.strip().lower()
if CATEGORIZE_MODE not in ("manual", "smart", "pro"):
    _config_logger.warning(
        "Invalid CATEGORIZE_MODE=%r, defaulting to 'smart'", CATEGORIZE_MODE
    )
    CATEGORIZE_MODE = "smart"

# ---------------------------------------------------------------------------
# Consumer registry (keyed by X-Client-ID header value)
# ---------------------------------------------------------------------------
# Each consumer entry specifies:
#   rate_limits     — path prefix → (max_requests, window_seconds)
#   allowed_domains — list of KB domains the consumer may query (None = all)
#   strict_domains  — when True, disables cross-domain affinity bleed
#   memory_write    — whether the consumer may write memories (POST
#                     /sdk/v1/memory/extract, and verified-fact promotion from
#                     thorough POST /sdk/v1/hallucination). When the key is
#                     absent it is derived: True only if the consumer may
#                     write the conversations domain (allowed_domains is None,
#                     or conversations is writable and not a record-typed
#                     read). Set it explicitly to allow memory writes without
#                     adding conversations to allowed_domains — that would
#                     widen reads. _default is explicitly False.
#   write_domains   — optional list of corpus domains the consumer may write.
#                     Absent: writes follow allowed_domains minus record_types
#                     read grants (None = every domain). Present: that list
#                     intersected with those readable domains; when
#                     allowed_domains is None, the list itself. [] writes no
#                     corpus domain. It does not narrow reads, and it is not
#                     a memory-write grant (that stays memory_write).
#   write_only_domains — optional list of corpus domains the consumer may
#                     write and may not read. Unioned after the write_domains
#                     intersection, in its own order, skipping names already
#                     present. Absent or [] adds nothing. When that
#                     intersection is None (every domain), the union stays
#                     None. The read allow-list does not consult it, and it
#                     is not a memory-write grant. In these domains delete and
#                     forget reach only artifacts this consumer alone wrote
#                     (the artifact's recorded writers): the owner's corpus
#                     there, and content both wrote, stays out of reach.
#   sdk_credential_env — optional. The NAME of an env var, never the value.
#                     When set, a /sdk/v1 request that claims this X-Client-ID
#                     must also send that variable's value as X-Client-Key
#                     (hmac.compare_digest in app/middleware/sdk_client_credential.py).
#                     Missing, mismatched, or an unset/empty variable is 403
#                     consumer_credential_required or consumer_credential_invalid,
#                     never 200. Omit the key and the client stays self-asserted:
#                     that is the migration path, so there is no flag day.
#                     X-Operator-Key does not satisfy this check. It is the
#                     operator-record / LLM-passthrough credential, not the
#                     claim on the client id.
#
# "gui" is the default for the cerid-ai React GUI (no header sent).
# "_default" is the fallback for unrecognized consumer IDs, and is scoped to
# the "general" domain — an unregistered consumer must not read the whole KB.
# See docs/INTEGRATION_GUIDE.md for adding new cerid-series consumers.

CONSUMER_REGISTRY: dict[str, dict] = {
    "gui": {
        "rate_limits": {
            "/agent/": (120, 60),
            "/sdk/": (120, 60),
            "/ingest": (10, 60),
            "/recategorize": (10, 60),
            # Audit C-11: state-mutating setup + polling admin/observability surfaces
            # were previously unthrottled. Bound them to prevent abuse / tight loops.
            "/setup/": (20, 60),
            "/admin/": (20, 60),
            # OPEN-14: the Diagnostics → Status pane polls several read-only
            # /observability/ endpoints across 4 time windows with periodic
            # refetch; 30/min self-throttled into a spurious "LLM 429". These
            # are cheap idempotent reads — give the dashboard headroom.
            "/observability/": (120, 60),
        },
        "allowed_domains": None,     # Full access to all domains
        "strict_domains": False,     # Cross-domain affinity enabled
    },
    "cli-ingest": {
        "rate_limits": {
            "/ingest": (60, 60),
            "/recategorize": (30, 60),
        },
        "allowed_domains": None,     # Ingest into any domain
        "strict_domains": False,
    },
    "a2a-agent": {
        "rate_limits": {
            "/a2a/": (30, 60),
            "/agent/": (30, 60),
        },
        "allowed_domains": None,     # A2A peers get full domain access
        "strict_domains": False,
    },
    "cerid-finance": {
        "description": "Cerid Finance personal finance dashboard",
        "rate_limits": {
            "/agent/": (40, 60),     # 40 req/min — dashboard + AI chat
            "/sdk/": (40, 60),
        },
        # `inbox` is a READ of one record type: the financial card inbox triage
        # files there (core.agents.inbox_triage.FINANCIAL_CARD_RECORD_TYPE).
        # record_types narrows retrieval in that domain to those rows and makes
        # it read-only for this consumer (app/routers/sdk.py write resolution),
        # so cerid-finance sees the cards and no other mail. Spec:
        # docs/superpowers/specs/2026-09-17-suite-contracts-design.md.
        "allowed_domains": ["finance", "inbox"],
        "record_types": {"inbox": ["mail_financial_card"]},
        "strict_domains": True,      # No bleed into personal/trading/coding/general
        "allow_external": False,     # The book does not fall through to the web
    },
    "cerid-anneal": {
        "description": "cerid-anneal orchestrator — lessons/outcomes push (Lane A) and hub reads",
        "rate_limits": {
            "/sdk/": (40, 60),       # 40 req/min — lessons/outcomes push + hub reads
            "/agent/": (40, 60),
        },
        # ONE DOMAIN PER CORPUS KIND, because retrieval separates by domain and nothing else can.
        # Measured 2026-09-12 against this server: `metadata_filter` honours exactly ONE key.
        # {"kind": "lesson"} alone returns hits and {"source": "cerid-anneal"} alone returns hits,
        # but the two together return an EMPTY RESULT rather than an error — so a shared domain
        # cannot both separate the orchestrator's corpora and keep the `source` stamp its client
        # uses as containment. The separation has to be the domain.
        #
        # DELIBERATELY ABSENT FROM `config/taxonomy.py`, which is the same choice already standing
        # for `anneal_lessons` and is what keeps this safe. TAXONOMY feeds `config.DOMAINS`, which
        # drives `query_agent`'s cross-domain affinity, `rectify`, `self_rag`, and `maintenance`'s
        # expected Chroma collections — so registering these would let a PERSONAL query route into
        # an orchestrator's operational memory, and would put four more domains through every
        # rectify pass. Reachable by the consumer that names them explicitly; invisible to the
        # owner's own retrieval. The taxonomy note on `trading` records the same reasoning from the
        # other side: the 12-domain backbone assumes its set, so operational corpora stay out of it.
        "allowed_domains": [
            "anneal_lessons",
            "anneal_decisions",
            "anneal_runs",
            "anneal_conversations",
        ],
        # Writable, and not readable. The read list above stays the four
        # anneal_* domains. These names are unioned after that intersection.
        "write_only_domains": [
            "general",
            "personal",
            "calendar",
            "inbox",
            "key_pii",
            # Commercial media links. The book text is not stored here.
            "media",
        ],
        "strict_domains": True,      # No bleed into personal/finance/trading/coding data
        "allow_external": False,     # The executor does not fall through to the web
    },
    "folder_scanner": {
        "rate_limits": {
            "/ingest": (60, 60),     # 60 req/min — bulk ingestion
            "/admin/": (30, 60),
        },
        "allowed_domains": None,     # Scanner can write to all domains
        "strict_domains": False,
    },
    # X-Client-ID "webhook" on the /ingest prefix. This is not a gate on
    # POST /sdk/v1/ingest/webhook/{token}: that receiver authenticates with
    # the path token (and an optional HMAC) and does not read X-Client-ID.
    # A third-party sender has no consumer grant to enforce; the drain
    # writes whatever domain the Source config names.
    "webhook": {
        "rate_limits": {
            "/ingest": (60, 60),     # 60 req/min — callers that send this client id
        },
        "allowed_domains": None,
        "strict_domains": False,
    },
    # Desktop Apple bridge connectors (X-Client-ID sent by ingest-client.ts).
    # Unregistered they collapsed onto _default's 10/min ingest budget, so the
    # first real Mail sync (443 readable bodies, per-message POSTs) 429'd
    # 433 of them — found live in the 2026-08-12 beta the moment the parser
    # fix made bodies readable at scale. Bulk local sync like folder_scanner,
    # but a first sync arrives as one click: 120/min, paired with client-side
    # 429 backoff in ingest-client.ts.
    **{
        _kind: {
            "rate_limits": {"/ingest": (120, 60)},
            "allowed_domains": None,
            "strict_domains": False,
        }
        for _kind in (
            "apple_mail", "apple_notes", "imessage",
            "apple_calendar", "apple_photos", "apple_reminders",
        )
    },
    # The live eval harnesses (src/mcp/tests/eval/). They seed fixtures across
    # several domains and measure retrieval the way the GUI sees it, so they
    # need the GUI's scope; their baselines were measured with it. Unregistered,
    # _default scoped them to "general" and every nightly retrieval eval from
    # 2026-09-23 found 0 of 18 fixtures. Full scope here is no new capability:
    # the client ID is a scoping label, not a credential (X-API-Key is), and
    # "gui" already has the same scope.
    **{
        _harness: {
            "rate_limits": {
                "/agent/": (120, 60),
                "/sdk/": (120, 60),
                "/ingest": (60, 60),
            },
            "allowed_domains": None,
            "strict_domains": False,
        }
        for _harness in ("eval-live", "verdict-eval")
    },
    # The browser E2E harness (tests/beta/e2e). It writes one throwaway text
    # through /sdk/v1/ingest and reads it back through /sdk/v1/search; both
    # routes refuse a domain outside the consumer's scope with 403, so the
    # registration is the narrowest that lets the round trip run: the
    # non-personal general domain and nothing else. Pinned by
    # tests/test_e2e_consumer_registered.py, which also checks every spec
    # sends a registered id.
    "e2e-harness": {
        "rate_limits": {
            "/sdk/": (60, 60),
            "/agent/": (60, 60),
        },
        "allowed_domains": ["general"],
        "strict_domains": True,
    },
    # The latency SLO job (tests/test_latency_slo.py) sends this id. Left
    # unregistered it is _default, whose memory_write is False, so
    # POST /sdk/v1/memory/extract answers 403 and the budget never runs.
    # Reads stay on general, the scope _default already gave the probe.
    "slo-harness": {
        "rate_limits": {
            "/agent/": (120, 60),
            "/sdk/": (120, 60),
        },
        "allowed_domains": ["general"],
        "strict_domains": True,
        "memory_write": True,
    },
    "_default": {
        "rate_limits": {
            "/agent/": (120, 60),
            "/sdk/": (120, 60),
            "/ingest": (10, 60),
            "/recategorize": (10, 60),
            "/setup/": (20, 60),
            "/admin/": (20, 60),
            "/observability/": (120, 60),  # OPEN-14: read-only dashboard polls
            # Auth endpoints (only mounted when CERID_MULTI_USER=true). Tight
            # 5-per-60s budget stops brute-force credential guessing before
            # the password-equality work runs. /refresh shares the bucket so
            # a leaked refresh token can't be replayed at high rate either.
            "/auth/": (5, 60),
        },
        # Deny-by-default retrieval scope. None here would mean "every domain",
        # so any integration that forgot to register its X-Client-ID — or
        # typo'd it — read the whole knowledge base, mail and iMessage
        # included, while /sdk/v1/query documents results as scoped by the
        # consumer's allowed_domains. An unrecognized consumer gets the
        # non-personal general domain and nothing else; widening it is what
        # registering an entry above is for. The /sdk/v1 ingest routes apply
        # it to writes as well (an unregistered client writes to "general"),
        # except POST /sdk/v1/ingest/webhook/{token}. That receiver does not
        # read X-Client-ID — the path token is the credential — so the
        # allow-list is not a gate on it. Ingest outside /sdk/v1 does not
        # read it either.
        "allowed_domains": ["general"],
        "strict_domains": True,
        # Memory writes are a separate grant from the general-domain ingest
        # this fallback allows. An unregistered client does not extract or
        # promote memories. Derived value would also be False; set it so the
        # denial does not depend on the derivation.
        "memory_write": False,
    },
}

# POST /client-errors is the browser's local error log when Sentry has no DSN.
# sendBeacon cannot set X-Client-ID, so the SPA lands on "gui". A registered
# id whose map lacks this prefix would be unthrottled, so every consumer
# shares the cap. The browser itself sends at most 10 distinct messages a minute.
for _consumer in CONSUMER_REGISTRY.values():
    _consumer["rate_limits"].setdefault("/client-errors", (60, 60))

# Backward-compatible accessor — rate_limit.py reads this shape unchanged.
CLIENT_RATE_LIMITS: dict[str, dict[str, tuple[int, int]]] = {
    k: v["rate_limits"] for k, v in CONSUMER_REGISTRY.items()
}

# ---------------------------------------------------------------------------
# Alerting
# ---------------------------------------------------------------------------
ALERT_CHECK_INTERVAL_S: int = 60
ALERT_MAX_PER_METRIC: int = 5
ALERT_WEBHOOK_TIMEOUT_S: int = 10
ALERT_EVENTS_MAX: int = 1000  # Max stored alert events


# ---------------------------------------------------------------------------
# Enterprise Features (public-safe stubs only; forbidden wiring lives below
# the "-- Internal settings" hook marker so it's stripped from the public repo)
# ---------------------------------------------------------------------------
CLASSIFICATION_ENABLED = os.getenv("CERID_CLASSIFICATION", "false").lower() in ("1", "true")

# SAML 2.0 SP (sso_saml). Every field is required to serve the flow; the router
# refuses with 503 rather than half-configuring, because a blank IdP cert makes
# every signature fail in a way that reads as "SSO is broken" and a blank entity
# id makes the audience check compare against "" and pass for anything.
# The cert is PEM; an env var cannot hold real newlines, so a pasted PEM arrives
# with literal backslash-n and is unescaped at use.
SAML_SP_ENTITY_ID = os.getenv("CERID_SAML_SP_ENTITY_ID", "")
SAML_SP_ACS_URL = os.getenv("CERID_SAML_SP_ACS_URL", "")
SAML_IDP_ENTITY_ID = os.getenv("CERID_SAML_IDP_ENTITY_ID", "")
SAML_IDP_SSO_URL = os.getenv("CERID_SAML_IDP_SSO_URL", "")
SAML_IDP_X509_CERT = os.getenv("CERID_SAML_IDP_X509_CERT", "")
SAML_CLOCK_SKEW_SECONDS = int(os.getenv("CERID_SAML_CLOCK_SKEW_SECONDS", "60"))
# `AUDIT_STREAM_KEY = "cerid:audit:stream"` and
# `AUDIT_RETENTION_DAYS = CERID_AUDIT_RETENTION_DAYS` were removed on
# 2026-08-11. They were scaffolding for a Redis-stream audit log with
# time-based expiry that was never built, and nothing in the repo read either
# of them — but `CERID_AUDIT_RETENTION_DAYS=365` was in `.env.example`, so an
# operator reading it saw a retention policy that was enforced by nothing.
# The audit log that now exists (`core/utils/audit_log.py`) is an append-only
# hash-chained file that rotates by size and never auto-deletes; its one knob
# is CERID_AUDIT_LOG_MAX_SEGMENT_BYTES.

# ---------------------------------------------------------------------------
# WebSocket Sync
# ---------------------------------------------------------------------------
# WS_SYNC_ENABLED (CERID_WS_SYNC) removed — the /ws/sync router it gated
# (app/routers/ws_sync.py) was deleted (RA-39): single-user GA, collaborative
# sync not planned. WS_HEARTBEAT_INTERVAL_S, WS_PRESENCE_TIMEOUT_S,
# WS_PRESENCE_TIMEOUT_S / WS_HEARTBEAT_INTERVAL_S are still read by
# app/sync/presence.py — itself now unreachable after the ws_sync router (RA-39)
# and the useLiveSync/usePresence clients (RA-14) were removed; presence.py is a
# tracked follow-up deletion. WS_MAX_CONNECTIONS was read ONLY by the deleted
# ws_sync router, so it is removed here.
WS_HEARTBEAT_INTERVAL_S = 30
WS_PRESENCE_TIMEOUT_S = 90
SYNC_CRDT_ENABLED = True

# ---------------------------------------------------------------------------
# Pro-tier MCP cloud connectors (Phase F)
# ---------------------------------------------------------------------------
# Static bearer token shared between the Cerid backend and the sibling MCP
# servers (google-workspace-mcp, ms365-mcp). Both servers expect this in
# the inbound Authorization header.
CERID_CONNECTORS_BEARER = os.getenv("CERID_CONNECTORS_BEARER", "")
# Streamable-HTTP URLs for the sibling MCP servers. Defaults point at the
# Docker network DNS names that stacks/connectors/docker-compose.yml creates.
# Port 8810, not 8000: the sibling's OAuth redirect_uri is derived from its
# LISTEN port, so stacks/connectors publishes the same port inside and out
# (CERID_PORT_GOOGLE_MCP on both sides of the mapping) — otherwise the consent
# callback is sent to a port nothing listens on. Kept a literal so
# gen_env_example.py can render it; if you override CERID_PORT_GOOGLE_MCP, set
# GOOGLE_WORKSPACE_MCP_URL to match or the backend dials the wrong port.
GOOGLE_WORKSPACE_MCP_URL = os.getenv(
    "GOOGLE_WORKSPACE_MCP_URL", "http://cerid-google-workspace-mcp:8810/mcp",
)
MS365_MCP_URL = os.getenv("MS365_MCP_URL", "http://cerid-ms365-mcp:3000/mcp")
# OAuth client credentials for Google Workspace MCP single-user mode.
# Operator obtains these from Google Cloud Console → APIs & Services →
# Credentials → "Desktop app" OAuth client. The MCP server owns the OAuth
# flow + refresh-token rotation; Cerid backend never touches them.
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "")

# ---------------------------------------------------------------------------
# Background Processor — mode contract (docs/BACKGROUND_JOBS.md §9)
# ---------------------------------------------------------------------------
PROCESSOR_MODE = os.getenv("PROCESSOR_MODE", "local")  # local | hybrid | disabled
PROCESSOR_API_THRESHOLD_TOKENS = int(os.getenv("PROCESSOR_API_THRESHOLD_TOKENS", "4000"))
PROCESSOR_MONTHLY_CAP_USD = float(os.getenv("PROCESSOR_MONTHLY_CAP_USD", "5"))
PROCESSOR_API_CAP_FALLBACK = os.getenv("PROCESSOR_API_CAP_FALLBACK", "local")  # local | hold
# A pending job older than this is treated as an orphaned marker (e.g. left
# behind by a container restart) and is superseded rather than counted as an
# "already pending" duplicate (SF-2). Must be far below JOB_RECORD_TTL_S.
PROCESSOR_PENDING_STALE_TTL_S = int(os.getenv("PROCESSOR_PENDING_STALE_TTL_S", "21600"))
WORKER_LOAD_CEILING = os.getenv("WORKER_LOAD_CEILING", "auto")  # auto | <float>

# Wiki refresh — live-session fan-out cap (Task 3, 2026-09-06). At most this
# many WikiRefreshJob runs actually call the local LLM per rolling hour
# outside the nightly wiki_stale_sweep (origin="sweep" is exempt); beyond
# that, a live-triggered refresh defers to the sweep instead of competing
# with the next chat turn's verification + memory extraction for the same
# local chat slot. Read dynamically at its call site
# (app/processor/jobs/wiki_refresh.py) — this declaration exists so it
# appears in the generated .env.example.
WIKI_REFRESH_LIVE_MAX_PER_HOUR = int(os.getenv("WIKI_REFRESH_LIVE_MAX_PER_HOUR", "12"))

if not NEO4J_PASSWORD:
    _config_logger.warning(
        "NEO4J_PASSWORD is empty — Neo4j queries will fail with auth errors. "
        "Check that .env is loaded (env_file in docker-compose.yml)."
    )
