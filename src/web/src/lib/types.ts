// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

export interface ChatMessage {
  id: string
  role: "user" | "assistant" | "system"
  content: string
  model?: string
  timestamp: number
  sourcesUsed?: SourceRef[]
  /** Non-empty when retrieval breached its time budget and the answer is ungrounded.
   * Populated from the backend `AgentQueryResponse.degraded_reason` field. */
  degradedReason?: string
  /** True for the app's own message that it will not answer without
   *  grounding. No model wrote it, so there is nothing in it to verify. */
  deferral?: boolean
}

export type RagMode = "smart" | "always" | "off"

/** Absolute on/off gates for each context source. Disabled sources skip retrieval entirely. */
export interface ContextSources {
  kb: boolean
  memory: boolean
  external: boolean
}

export interface SourceRef {
  artifact_id: string
  filename: string
  domain: string
  sub_category?: string
  relevance: number
  chunk_index: number
  tags?: string[]
  quality_score?: number
  source_type?: "kb" | "memory" | "external"
  /** Populated for external-source items (e.g. Wikipedia, DuckDuckGo) so the
   *  sources pane can render a link to the origin page. Empty/undefined for
   *  KB and memory items. */
  source_url?: string
}

export interface Conversation {
  id: string
  title: string
  messages: ChatMessage[]
  model: string
  createdAt: number
  updatedAt: number
  archived?: boolean
  /** Held while private mode was on: kept in memory only, never stored or synced. */
  private?: boolean
}

export interface ModelCapabilities {
  reasoning: number     // 0-100: logical reasoning, math, analysis
  coding: number        // 0-100: code generation, debugging, review
  creative: number      // 0-100: writing, brainstorming, storytelling
  factual: number       // 0-100: knowledge accuracy, recall
  webSearch: boolean    // native web search (e.g. Grok :online)
  vision: boolean       // image understanding
  knowledgeCutoff: string  // YYYY-MM approximate training data cutoff
}

export interface ModelOption {
  id: string
  label: string
  provider: string
  contextWindow: number
  effectiveContextWindow: number  // 80% of advertised (accounts for output + safety margin)
  maxOutputTokens: number
  inputCostPer1M: number   // USD per 1M input tokens
  outputCostPer1M: number  // USD per 1M output tokens
  capabilities?: ModelCapabilities
}

export const MODELS: ModelOption[] = [
  // Catalog-refreshed 2026-10-10 from OpenRouter (prices, windows). Knowledge
  // cutoffs are approximate (the catalog does not publish them). The server
  // also sends any older id of these families to the newest release.
  // --- Tier S: Frontier models ---
  { id: "openrouter/anthropic/claude-sonnet-5.5", label: "Claude Sonnet 5.5", provider: "Anthropic", contextWindow: 1_000_000, effectiveContextWindow: 800_000, maxOutputTokens: 128_000, inputCostPer1M: 2.0, outputCostPer1M: 10.0,
    capabilities: { reasoning: 93, coding: 96, creative: 88, factual: 90, webSearch: false, vision: true, knowledgeCutoff: "2026-05" } },
  { id: "openrouter/anthropic/claude-opus-5.5", label: "Claude Opus 5.5", provider: "Anthropic", contextWindow: 1_000_000, effectiveContextWindow: 800_000, maxOutputTokens: 128_000, inputCostPer1M: 4.0, outputCostPer1M: 20.0,
    capabilities: { reasoning: 97, coding: 96, creative: 94, factual: 95, webSearch: false, vision: true, knowledgeCutoff: "2026-05" } },
  { id: "openrouter/openai/gpt-6.1-sol", label: "GPT-6.1 Sol", provider: "OpenAI", contextWindow: 1_050_000, effectiveContextWindow: 840_000, maxOutputTokens: 128_000, inputCostPer1M: 2.0, outputCostPer1M: 10.0,
    capabilities: { reasoning: 94, coding: 94, creative: 86, factual: 90, webSearch: false, vision: true, knowledgeCutoff: "2026-06" } },
  { id: "openrouter/x-ai/grok-4.7", label: "Grok 4.7", provider: "xAI", contextWindow: 500_000, effectiveContextWindow: 400_000, maxOutputTokens: 128_000, inputCostPer1M: 2.0, outputCostPer1M: 6.0,
    capabilities: { reasoning: 91, coding: 88, creative: 80, factual: 91, webSearch: true, vision: true, knowledgeCutoff: "2026-06" } },
  // --- Tier A: Strong general-purpose ---
  { id: "openrouter/google/gemini-3.8-flash", label: "Gemini 3.8 Flash", provider: "Google", contextWindow: 1_048_576, effectiveContextWindow: 838_860, maxOutputTokens: 65_536, inputCostPer1M: 0.75, outputCostPer1M: 3.75,
    capabilities: { reasoning: 88, coding: 88, creative: 80, factual: 86, webSearch: false, vision: true, knowledgeCutoff: "2026-05" } },
  { id: "openrouter/openai/gpt-6-luna-pro", label: "GPT-6 Luna Pro", provider: "OpenAI", contextWindow: 1_050_000, effectiveContextWindow: 840_000, maxOutputTokens: 128_000, inputCostPer1M: 0.10, outputCostPer1M: 0.50,
    capabilities: { reasoning: 90, coding: 84, creative: 70, factual: 82, webSearch: false, vision: true, knowledgeCutoff: "2026-05" } },
  // --- Tier B: Budget ---
  { id: "openrouter/anthropic/claude-haiku-5.5", label: "Claude Haiku 5.5", provider: "Anthropic", contextWindow: 1_000_000, effectiveContextWindow: 800_000, maxOutputTokens: 128_000, inputCostPer1M: 0.10, outputCostPer1M: 0.50,
    capabilities: { reasoning: 82, coding: 85, creative: 78, factual: 82, webSearch: false, vision: true, knowledgeCutoff: "2026-06" } },
  { id: "openrouter/openai/gpt-6-luna", label: "GPT-6 Luna", provider: "OpenAI", contextWindow: 1_050_000, effectiveContextWindow: 840_000, maxOutputTokens: 128_000, inputCostPer1M: 0.10, outputCostPer1M: 0.50,
    capabilities: { reasoning: 80, coding: 80, creative: 76, factual: 80, webSearch: false, vision: true, knowledgeCutoff: "2026-05" } },
  { id: "openrouter/google/gemini-3.5-flash-lite", label: "Gemini 3.5 Flash Lite", provider: "Google", contextWindow: 1_048_576, effectiveContextWindow: 838_860, maxOutputTokens: 65_536, inputCostPer1M: 0.30, outputCostPer1M: 2.50,
    capabilities: { reasoning: 78, coding: 78, creative: 72, factual: 78, webSearch: false, vision: true, knowledgeCutoff: "2026-03" } },
  { id: "openrouter/meta-llama/llama-4-maverick", label: "Llama 4 Maverick", provider: "Meta", contextWindow: 1_048_576, effectiveContextWindow: 838_860, maxOutputTokens: 16_384, inputCostPer1M: 0.188, outputCostPer1M: 0.652,
    capabilities: { reasoning: 76, coding: 76, creative: 72, factual: 76, webSearch: false, vision: true, knowledgeCutoff: "2024-08" } },
]

export const PROVIDER_COLORS: Record<string, string> = {
  Anthropic: "bg-amber-500/15 text-amber-700 dark:text-amber-400",
  OpenAI: "bg-emerald-500/15 text-emerald-700 dark:text-emerald-400",
  Google: "bg-blue-500/15 text-blue-700 dark:text-blue-400",
  xAI: "bg-slate-500/15 text-slate-700 dark:text-slate-300",
  Meta: "bg-indigo-500/15 text-indigo-700 dark:text-indigo-400",
}

export function findModel(modelId: string): ModelOption | undefined {
  return MODELS.find((m) => m.id === modelId)
}

/** Model-id tokens that read as acronyms, upper-cased whole. */
const MODEL_LABEL_ACRONYMS = new Set(["gpt", "ai", "llm"])

/**
 * Human label for a model id that isn't in MODELS — derived from the id tail
 * (last "/"-segment). Used by the chat selector so a registry-supplied id (a
 * catalog-refreshed tier slot absent from the static MODELS list) still shows
 * a readable name instead of the raw slug. Examples:
 *   "openrouter/openai/gpt-4o-mini"        -> "GPT-4o Mini"
 *   "openrouter/google/gemini-3.1-flash-lite" -> "Gemini-3.1 Flash Lite"
 * A version-ish token (starts with a digit) stays hyphen-attached to the
 * product name, matching how vendors write model names; other tokens are
 * space-joined.
 */
export function deriveModelLabel(modelId: string): string {
  const tail = modelId.split("/").pop() ?? modelId
  let out = ""
  for (const token of tail.split("-")) {
    if (!token) continue
    if (out === "") {
      out = MODEL_LABEL_ACRONYMS.has(token.toLowerCase())
        ? token.toUpperCase()
        : token.charAt(0).toUpperCase() + token.slice(1)
    } else if (/^\d/.test(token)) {
      out += `-${token}`
    } else {
      out += ` ${token.charAt(0).toUpperCase()}${token.slice(1)}`
    }
  }
  return out || tail
}

export interface ArtifactDetail {
  artifact_id: string
  title: string
  domain: string
  filename: string
  source_type: string
  chunk_count: number
  total_content: string
  chunks: { index: number; text: string }[]
  metadata: Record<string, unknown>
}

/**
 * Snapshot of observable system invariants reported by GET /health.
 * Critical fields (those that flip ``healthy_invariants`` to false) are
 * documented in src/mcp/app/startup/invariants.py — the most important
 * one is ``nli_model_loaded``. Other fields are dashboard-only.
 */
export interface HealthInvariants {
  /** Overall pass/fail rolled up from the critical invariants. */
  healthy_invariants?: boolean
  /** Critical: NLI verification model must be loaded. */
  nli_model_loaded?: boolean
  nli_error?: string
  /** Empty Chroma collections (informational; legitimate during early setup). */
  collections_empty?: string[]
  /** Verification reports missing provenance edges — m0001 backfilled history. */
  verification_report_orphans?: number
  /** Histogram of `log_swallowed_error` calls over the last hour, by module. */
  swallowed_errors_last_hour?: Record<string, number>
  /** Internal module fingerprints — diff watchpoint. */
  internal_modules?: Record<string, unknown>
  /** v0.92 — Phase E.5 TrustScore rolling summary. */
  trust_score_24h?: {
    score?: number
    samples?: number
    [k: string]: unknown
  }
  /** v0.92 — Phase 3b processor metrics. */
  processor_jobs_completed_24h?: number
  processor_cost_usd_7d?: number
  processor_throttled_ticks?: number
  /** v0.92 — Phase O.2 memory consolidation failure count. */
  memory_consolidation_failures_last_24h?: number
  /** Errors that occurred during snapshot collection itself. */
  errors?: string[]
  [k: string]: unknown
}

export interface HealthResponse {
  status: "healthy" | "degraded"
  /** Backend semver (e.g. "0.83.0") — surfaced in the sidebar footer. */
  version?: string
  services: {
    chromadb: "connected" | "error"
    redis: "connected" | "error"
    neo4j: "connected" | "error"
  }
  openrouter_credits_exhausted?: boolean
  openrouter_auth_ok?: boolean | null
  circuit_breakers?: Record<string, string>
  /** Operational invariants snapshot (added in v0.92). */
  invariants?: HealthInvariants
  /** Adaptive recommendation feed (C3.2, v0.93.3). */
  recommended_features?: RecommendedFeature[]
}

/**
 * One row in the /health.recommended_features array. The Settings-pane
 * banner polls /health and renders one card per entry.
 */
export interface RecommendedFeature {
  id: string
  label: string
  reason: string
  triggered_at: string
  corpus_size: number
  enable_payload: Record<string, unknown>
}

// ---------------------------------------------------------------------------
// Degradation tiers, pipeline routing, structured errors
// ---------------------------------------------------------------------------

export type DegradationTier = "full" | "lite" | "direct" | "cached" | "offline"

export type PipelineStage =
  | "claim_extraction"
  | "query_decomposition"
  | "topic_extraction"
  | "memory_resolution"
  | "verification_simple"
  | "verification_complex"
  | "reranking"
  | "chat_generation"

/** Provider id for a pipeline stage (backend may emit ollama, quenchforge, or cloud). */
export type PipelineProviderId = "ollama" | "quenchforge" | "openrouter" | "bifrost" | string

export type PipelineProviders = Partial<Record<PipelineStage, PipelineProviderId>>

/** E1 R5 / CR-024: stages on ollama or quenchforge count as local ($0, on-box). */
export function isLocalProvider(provider: string | null | undefined): boolean {
  const p = (provider ?? "").toLowerCase()
  return p === "ollama" || p === "quenchforge"
}

/** Inference provider status from tiered detection system. */
export type InferenceTier = "optimal" | "good" | "degraded" | "unknown"

export interface InferenceStatus {
  provider: string
  tier: InferenceTier
  gpu: boolean
  gpu_name: string
  platform: string
  onnx_providers: string[]
  ollama_available: boolean
  sidecar_available: boolean
  /** null until a call has been timed. */
  embed_latency_ms: number | null
  rerank_latency_ms: number | null
  message: string
  expectations?: LocalExpectations
}

/** Per-function latency projection from the boot-time local throughput probe. */
export interface StageExpectation {
  seconds?: number
  basis: "measured" | "unmeasured"
}

/** `utils.inference_config.expectations_for` — same shape on /setup/system-check
    and /health/status.inference.expectations. */
export interface LocalExpectations {
  memory_extract: StageExpectation
  entity_extraction: StageExpectation
  wiki_summary: StageExpectation
  claim_extraction: StageExpectation
  topic_extraction: StageExpectation
  chat_turn_tail_s: number | null
}

export interface LocalThroughput {
  prompt_tok_s: number | null
  gen_tok_s: number | null
  probe_at: number | null
  expectations: LocalExpectations
}

export type EnvironmentProfile = "cloud-first" | "hybrid" | "local-only"

/** "Measured" means the boot probe produced a real generation rate — the only
    field `expectations_for` derives every per-stage `basis` from. */
export function isLocalThroughputMeasured(
  throughput: LocalThroughput | null | undefined,
): throughput is LocalThroughput {
  return (
    typeof throughput?.gen_tok_s === "number" && throughput.gen_tok_s > 0 &&
    typeof throughput?.prompt_tok_s === "number" && throughput.prompt_tok_s > 0
  )
}

/** Extended health from GET /health/status — includes degradation + pipeline routing. */
export interface HealthStatusResponse extends HealthResponse {
  degradation_tier?: DegradationTier
  can_retrieve?: boolean
  can_verify?: boolean
  can_generate?: boolean
  feature_tier?: string
  pipeline_providers?: PipelineProviders
  /** CR-023: per-role routing snapshot from get_routing_snapshot (llm/embed/rerank). */
  inference_routing?: Record<string, unknown>
  internal_llm_provider?: string
  internal_llm_model?: string
  /** The server behind the Ollama-compatible port, named from what it reports. */
  local_model_server?: { name: string; version: string | null; url: string }
  inference?: InferenceStatus
}

/** Structured error response from CeridError hierarchy. */
export interface CeridErrorResponse {
  error_code: string
  message: string
  details: Record<string, unknown> | null
}

/** Metamorphic verification score (Pro tier). */
export interface MetamorphicScore {
  score: number
  factoid_count: number
  suspicious_count: number
  details: Array<{
    factoid: string
    synonym_entailed: boolean
    antonym_entailed: boolean
    status: "ok" | "suspicious" | "likely_hallucinated"
  }>
  skipped?: boolean
}

export interface OpenRouterCredits {
  available: boolean
  credits_remaining?: number | null
  credits_used?: number | null
  is_free_tier?: boolean
  top_up_url?: string
  warning?: string
  error?: string
}

export interface ProviderCredits {
  configured: boolean
  provider?: string
  balance?: number
  total_credits?: number
  total_usage?: number
  usage_daily?: number
  usage_weekly?: number
  usage_monthly?: number
  is_free_tier?: boolean
  status?: "ok" | "low" | "exhausted" | "error" | "invalid_key"
  warning?: string
  top_up_url?: string
  account_url?: string
  signup_url?: string
  error?: string
}

export type Theme = "dark" | "light"

export const DOMAINS = ["coding", "finance", "projects", "personal", "general", "conversations"] as const

export interface TaxonomySubCategory {
  name: string
  artifact_count: number
}

export interface TaxonomyDomain {
  description: string
  icon: string
  sub_categories: TaxonomySubCategory[]
  artifact_count: number
}

export interface TaxonomyResponse {
  domains: Record<string, TaxonomyDomain>
}

export interface TagSuggestion {
  name: string
  source: "vocabulary" | "existing"
  usage_count: number
}

export type ArtifactSourceType =
  | "upload"
  | "watcher"
  | "webhook"
  | "email"
  | "rss"
  | "bookmark"
  | "clipboard"

export interface Artifact {
  id: string
  filename: string
  domain: string
  sub_category?: string
  tags?: string[]
  keywords: string // JSON string array
  summary: string
  chunk_count: number
  chunk_ids: string // JSON string array
  ingested_at: string
  recategorized_at: string | null
  quality_score?: number
  source_type?: ArtifactSourceType
  client_source?: string
  total_tokens?: number
}

// --- Ingestion progress ---

export type IngestionStep = "parsing" | "chunking" | "embedding" | "indexing"

export interface IngestionFileProgress {
  filename: string
  step: IngestionStep
  progress: number // 0-100
  status: "pending" | "processing" | "done" | "error"
  error?: string
}

export interface IngestionProgress {
  files: IngestionFileProgress[]
  total_files: number
  completed_files: number
}

// --- Near-duplicate detection ---

export interface DuplicateArtifact {
  id: string
  filename: string
  domain: string
  summary: string
  quality_score?: number
  ingested_at: string
  chunk_count: number
}

export interface DuplicateGroup {
  content_hash_prefix: string
  similarity: number
  artifacts: DuplicateArtifact[]
}

export interface DuplicatesResponse {
  groups: DuplicateGroup[]
  total_groups: number
}

export interface KBQueryResult {
  content: string
  relevance: number
  artifact_id: string
  filename: string
  domain: string
  sub_category?: string
  tags?: string[]
  keywords?: string // JSON string array — backend never parses this before returning it (query_agent.py)
  chunk_index: number
  chunk_count?: number
  /** The chunk's row id; absent on browse rows built from an artifact. */
  chunk_id?: string
  /** Set on a child chunk: the parent whose text was shown in its place when
   *  ``parent_substituted`` is true. */
  parent_chunk_id?: string
  parent_substituted?: boolean
  collection: string
  ingested_at: string
  graph_source?: boolean
  relationship_type?: string
  cross_domain?: boolean
  quality_score?: number
  quality_scores?: Record<string, number>
  summary?: string
  source_url?: string
  source_name?: string
  /** Phase 1.1: source class — "kb" | "pack" | "memory" | "wiki" | "external".
   *  May be absent on older cached payloads; treat as "kb" when missing. */
  source_type?: "kb" | "pack" | "memory" | "wiki" | "external"
  /** Phase 1.1: ISO date/datetime string or null. Used for date= attribute in
   *  the <document> header and for temporal staleness checks. */
  created_at?: string | null
  /** Phase 1.1: non-empty string when this chunk belongs to a knowledge pack. */
  pack_id?: string
  starred?: boolean
  evergreen?: boolean
  retrieval_count?: number
  /** Earlier versions of what this result says, newest first (forget phase 5). */
  history?: HistoryEntry[]
}

/** One earlier version: what it said and when it was in force. */
export interface HistoryEntry {
  value: string
  valid_from: string
  valid_to: string
}

export interface MemoryRecallResult {
  content: string
  relevance: number
  memory_type: string
  age_days: number
  summary: string
  memory_id: string
  source_authority: number
  base_similarity: number
  access_count: number
  source_type: "memory"
  /** Provenance: "verification" for promoted verified facts, undefined for standard memories */
  memory_source_type?: string
  /** How the forget engine names this memory: a verified memory is a "memory",
   *  any other is the "artifact" it was stored as. */
  forget_kind?: "artifact" | "memory"
  /** Earlier versions of this memory, newest first. */
  history?: HistoryEntry[]
}

export interface ExternalSourceResult {
  content: string
  relevance: number
  source_url: string
  source_name?: string
  source_type: "external"
  /** Stable per-row id from the backend (CRAG and smart-mode rows). */
  guid?: string
}

export interface SourceBreakdown {
  kb: KBQueryResult[]
  memory: MemoryRecallResult[]
  external: ExternalSourceResult[]
}

export interface AgentQueryResponse {
  context?: string
  sources?: SourceRef[]
  confidence: number
  domains_searched?: string[]
  total_results: number
  token_budget_used?: number
  graph_results?: number
  results: KBQueryResult[]
  /**
   * Generated answer, when the envelope carries one (`QueryEnvelope.answer`).
   * `POST /agent/query` does not synthesize one: the retrieval return omits
   * this key, a degraded envelope leaves it blank, and no request option
   * (including `rag_mode`) fills it. Missing or blank means retrieval only.
   */
  answer?: string
  /** Elapsed wall-clock time for the query pipeline (ms). */
  execution_time_ms?: number
  source_breakdown?: SourceBreakdown
  rag_mode?: RagMode
  /** Non-empty string when the retrieval pipeline exceeded its time budget and
   *  returned an ungrounded answer. Empty string when not degraded. */
  degraded_reason?: string
  /** Timing breakdown (only present when X-Debug-Timing header is sent). */
  _timings?: Record<string, number>
}

export interface RelatedArtifact {
  id: string
  filename: string
  domain: string
  summary: string
  keywords: string
  relationship_type: string
  relationship_depth: number
  relationship_reason: string | null
}

export interface MaintenanceHealth {
  overall: string
  services: Record<string, string>
  data: {
    collections: number
    total_chunks: number
    collection_sizes: Record<string, number>
    artifacts: number
    domains: number
    audit_log_entries: number
  }
}

export interface DigestArtifact {
  id: string
  filename: string
  domain: string
  summary: string
  ingested_at: string
}

export interface DigestErrorItem {
  timestamp?: string | null
  filename?: string | null
  artifact_id?: string | null
  domain?: string | null
  detail?: string | null
}

export interface DigestResponse {
  period_hours: number
  generated_at: string
  artifacts: {
    count: number
    items: DigestArtifact[]
    by_domain: Record<string, number>
  }
  relationships: { new_count: number }
  health: MaintenanceHealth
  recent_events: number
  errors?: {
    count: number
    items: DigestErrorItem[]
  }
}

export interface MaintenanceCollections {
  collections: Record<string, { chunks: number }>
  total_chunks: number
  empty_collections: string[]
  missing_collections: string[]
  extra_collections: string[]
  recommendations: string[]
}

export interface MaintenanceResponse {
  timestamp: string
  actions_run: string[]
  health?: MaintenanceHealth
  collections?: MaintenanceCollections
  stale_artifacts?: { id: string; filename: string; domain: string; ingested_at: string; chunk_count: number }[]
  orphan_cleanup?: { orphaned_chunks: number; cleaned: number }
}

export interface RectifyResponse {
  timestamp: string
  checks_run: string[]
  auto_fix: boolean
  findings: {
    duplicates?: { count: number; details: { content_hash: string; artifacts: { id: string; filename: string; domain: string }[] }[] }
    stale?: { count: number; threshold_days: number; artifacts: { id: string; filename: string; domain: string; ingested_at: string; chunk_count: number }[] }
    orphans?: { count: number; by_domain: Record<string, number> }
    distribution?: { distribution: Record<string, { artifacts: number; chunks: number }>; total_artifacts: number; total_chunks: number; domain_count: number }
  }
  actions: { type: string; [key: string]: unknown }[]
}

export interface SchedulerStatus {
  status: "running" | "not_running"
  jobs: { id: string; name: string; next_run: string | null; trigger: string }[]
}

export interface SchedulerRun {
  event: string
  job: string
  status: string
  duration_s: number
  detail: string
  timestamp: string
}

// Run-now is honest about duplicates (SF-2): a queue-backed job with a live
// pending/running equivalent answers "collapsed_into_pending", not "started".
export type SchedulerJobRunResult =
  | {
      status: "started"
      id: string
      name: string
      invalidates: string[]
    }
  | {
      status: "collapsed_into_pending"
      id: string
      name: string
      existing_job_id: string
      detail: string
    }

export interface IngestLogEntry {
  event: string
  artifact_id: string
  domain: string
  filename: string
  timestamp: string
  [key: string]: unknown
}

export interface IngestLogResponse {
  total: number
  entries: IngestLogEntry[]
}

export interface AuditActivity {
  time_window_hours: number
  total_events: number
  event_breakdown: Record<string, number>
  domain_breakdown: Record<string, number>
  hourly_timeline: Record<string, number>
  hourly_by_type?: Record<string, Record<string, number>>
  recent_failures: IngestLogEntry[]
  scanned_entries: number
}

export interface AuditIngestion {
  total_ingests: number
  total_duplicates: number
  duplicate_rate: number
  recategorizations: number
  domain_distribution: Record<string, number>
  file_type_distribution: Record<string, number>
  avg_chunks_per_file: number
}

export interface AuditCosts {
  time_window_hours: number
  operations: Record<string, number>
  estimated_tokens: Record<string, number>
  estimated_cost_usd: Record<string, number>
}

export interface AuditQueries {
  total_queries: number
  domain_frequency: Record<string, number>
  avg_results_per_query: number
}

export interface AuditConversations {
  total_conversations: number
  total_turns: number
  models: Record<string, {
    turns: number
    input_tokens: number
    output_tokens: number
    avg_latency_ms: number
    cost_usd: number
  }>
  total_cost_usd: number
}

export interface AuditVerification {
  total_checks: number
  avg_accuracy: number
  by_model: Record<string, {
    checks: number
    accuracy: number
    verified: number
    unverified: number
    uncertain: number
  }>
  hourly_accuracy: Record<string, number>
}

export interface AuditResponse {
  timestamp: string
  reports_generated: string[]
  activity?: AuditActivity
  ingestion?: AuditIngestion
  costs?: AuditCosts
  queries?: AuditQueries
  conversations?: AuditConversations
  verification?: AuditVerification
}

export interface CurateResponse {
  timestamp: string
  mode: string
  artifacts_scored: number
  artifacts_stored: number
  synopses_generated: number
  avg_quality_score: number
  score_distribution: Record<string, number>
  domains_scored: string[]
  low_quality_artifacts: {
    artifact_id: string
    filename: string
    domain: string
    quality_score: number
    breakdown: Record<string, number>
    issues: string[]
  }[]
}

/** Shared fields across streaming and completed claim types. */
export interface BaseClaim {
  claim: string
  // Keep in sync with ClaimType in core/agents/hallucination/models.py — the
  // backend has always been able to emit "recency" on claim_extracted /
  // claim_verified, but it was missing from this union until 2026-07-30.
  claim_type?: "factual" | "evasion" | "ignorance" | "citation" | "recency"
  source_artifact_id?: string
  source_domain?: string
  source_snippet?: string
  source_urls?: string[]
  reason?: string
  verification_method?: "kb" | "cross_model" | "cross_model_failed" | "web_search" | "web_search_failed" | "kb_nli" | "timeout" | "kb_only_timeout" | "none"
  verification_model?: string
  verification_answer?: string
  consistency_issue?: string
  /** True when the claim was verified against KB artifacts that were injected into the LLM prompt (circular evidence). */
  circular_source?: boolean
  nli_entailment?: number      // NLI entailment score (0-1)
  nli_contradiction?: number   // NLI contradiction score (0-1)
  memory_source?: boolean      // Whether verified against user memory
}

export interface HallucinationClaim extends BaseClaim {
  status: "verified" | "unverified" | "uncertain" | "error" | "skipped"
  similarity: number
  source_filename?: string
  user_feedback?: "correct" | "incorrect"
}

export interface StreamingClaim extends BaseClaim {
  index: number
  status?: "verified" | "unverified" | "uncertain" | "error" | "pending" | "skipped"
  similarity?: number
  source?: string
  metamorphic_score?: MetamorphicScore
}

export interface HallucinationReport {
  conversation_id: string
  timestamp: string
  skipped: boolean
  threshold?: number
  extraction_method?: string
  claims: HallucinationClaim[]
  summary: {
    total: number
    verified: number
    /** Claims a second model agreed with and no source backs. Absent on a report stored before the server sent it. */
    agreed?: number
    unverified: number
    uncertain: number
    error?: number
    skipped?: number
  }
  reason?: string
}

export interface MemoryExtractionResult {
  conversation_id: string
  timestamp: string
  memories_extracted: number
  memories_stored: number
  results: {
    memory_type: string
    summary: string
    status: string
    artifact_id?: string
    error?: string
  }[]
}

export type RoutingMode = "manual" | "recommend" | "auto"

export interface ModelRecommendation {
  model: ModelOption
  estimatedCost: number
  reasoning: string
  savingsVsCurrent: number
  /** True when the switch is a correctness upgrade (a temporal query routed to a
   *  web-search model), not a cost saving — so a zero/negative-savings switch
   *  still surfaces in the recommendation banner (CR-054). */
  correctnessUpgrade?: boolean
}

export type SwitchStrategy = "continue" | "summarize" | "fresh"

export interface SwitchCostEstimate {
  replayCost: number           // Cost to replay full history on target model
  currentNextTurnCost: number  // Cost of next turn on current model (comparison)
  summarizeCost: number        // Cost to summarize + switch
  historyTokens: number        // Token count of full history
  summarizedTokens: number     // Estimated tokens after summarization
  exceedsTargetContext: boolean // True if history > 80% of target's window
}

export interface ModelSwitchOptions {
  targetModel: ModelOption
  costEstimate: SwitchCostEstimate
  strategies: SwitchStrategy[]
  recommended: SwitchStrategy
}

export interface ServerSettings {
  categorize_mode: string
  chunk_max_tokens: number
  chunk_overlap: number
  cost_sensitivity: string
  enable_encryption: boolean
  enable_feedback_loop: boolean
  enable_hallucination_check: boolean
  enable_memory_extraction: boolean
  enable_model_router: boolean
  hallucination_threshold: number
  enable_auto_inject: boolean
  auto_inject_threshold: number
  auto_inject_max: number
  /** Days a forgotten item stays in the Trash; 0 = never emptied automatically. */
  forget_trash_days?: number
  feature_tier: string
  feature_flags: Record<string, boolean>
  domains: string[]
  taxonomy: Record<string, {
    description: string
    icon: string
    sub_categories: string[]
  }>
  storage_mode: string
  sync_backend: string
  machine_id: string
  version: string
  memory_config?: {
    min_response_length: number
    memory_types: string[]
    retention_days: number
    storage_domain: string
    extraction_model: string
  }
  enable_self_rag?: boolean
  multi_user?: boolean
  // Sprint 1 governance flags (read-only — env-var-controlled at deploy time)
  mcp_client_mode?: "permissive" | "allowlist" | "disabled"
  mcp_client_allowlist?: string[]
  strict_agents_only?: boolean
  // Infrastructure (read-only)
  bifrost_url?: string
  bifrost_timeout?: number
  chroma_url?: string
  neo4j_uri?: string
  redis_url?: string
  archive_path?: string
  chunking_mode?: string
  rag_mode?: string  // KB injection mode: "smart" | "always" | "manual"
  // Search tuning (read-write)
  hybrid_vector_weight?: number
  hybrid_keyword_weight?: number
  rerank_llm_weight?: number
  rerank_original_weight?: number
  pack_relevance_weight?: number
  // Task 1.2e — sensitive-domain retrieval opt-in (independent of Private Mode)
  temporal_half_life_days?: number
  temporal_recency_weight?: number
  // Advanced RAG pipeline (read-write)
  enable_contextual_chunks?: boolean
  enable_adaptive_retrieval?: boolean
  adaptive_retrieval_light_top_k?: number
  enable_query_decomposition?: boolean
  query_decomposition_max_subqueries?: number
  enable_mmr_diversity?: boolean
  mmr_lambda?: number
  enable_intelligent_assembly?: boolean
  enable_late_interaction?: boolean
  late_interaction_top_n?: number
  late_interaction_blend_weight?: number
  enable_semantic_cache?: boolean
  semantic_cache_threshold?: number
  enable_memory_consolidation?: boolean
  enable_context_compression?: boolean
  // Cycle 3.2 — SPLADE-v3 sparse retrieval + tri_rrf fusion
  enable_sparse_retrieval?: boolean
  hybrid_fusion_mode?: "weighted_sum" | "rrf" | "tri_rrf"
  hybrid_rrf_sparse_weight?: number
  // v0.93.8 — per-workload GPU routing for Quenchforge
  embeddings_provider?: "sidecar" | "quenchforge" | "in-process"
  rerank_provider?: "sidecar" | "quenchforge" | "in-process"
  quenchforge_embed_model?: string
  quenchforge_rerank_model?: string
  // Ollama add-on (local LLM for pipeline tasks)
  pipeline_providers?: PipelineProviders
  ollama_enabled?: boolean
  ollama_url?: string
  // v0.93.9 — internal LLM routing now also mutable via PATCH /settings.
  // The provider is constrained to the three values the settings router
  // accepts; using a union here gives the GPU acceleration UI's <select>
  // proper autocomplete + a compile-time check.
  internal_llm_provider?: "openrouter" | "ollama" | "quenchforge"
  internal_llm_model?: string
}

/** Ollama add-on status from GET /providers/ollama/status */
export interface OllamaStatus {
  enabled: boolean
  url: string
  reachable: boolean
  models: string[]
  default_model: string
  default_model_installed: boolean
}

/** Model recommendation from GET /providers/ollama/recommendations */
export interface OllamaModelOption {
  id: string
  name: string
  origin: string
  size_gb: number
  min_ram_gb: number
  description: string
  strengths: string
  tier: "lightweight" | "balanced" | "performance"
  compatible: boolean
  recommended: boolean
}

export interface OllamaRecommendations {
  hardware: {
    ram_gb: number
    cpu: string
    gpu: string
    /** Classified GPU bucket from detect-gpu.sh — see {@link GpuType}. */
    gpu_type?: GpuType
    platform: string
  }
  models: OllamaModelOption[]
  recommended: string
}

export interface SettingsUpdate {
  categorize_mode?: string
  enable_feedback_loop?: boolean
  enable_hallucination_check?: boolean
  enable_memory_extraction?: boolean
  enable_model_router?: boolean
  hallucination_threshold?: number
  cost_sensitivity?: string
  enable_auto_inject?: boolean
  auto_inject_threshold?: number
  auto_inject_max?: number
  forget_trash_days?: number
  enable_self_rag?: boolean
  storage_mode?: string
  hybrid_vector_weight?: number
  hybrid_keyword_weight?: number
  rerank_llm_weight?: number
  rerank_original_weight?: number
  pack_relevance_weight?: number
  // Task 1.2e — sensitive-domain retrieval opt-in (independent of Private Mode)
  // Advanced RAG pipeline
  enable_contextual_chunks?: boolean
  enable_adaptive_retrieval?: boolean
  adaptive_retrieval_light_top_k?: number
  enable_query_decomposition?: boolean
  query_decomposition_max_subqueries?: number
  enable_mmr_diversity?: boolean
  mmr_lambda?: number
  enable_intelligent_assembly?: boolean
  enable_late_interaction?: boolean
  late_interaction_top_n?: number
  late_interaction_blend_weight?: number
  enable_semantic_cache?: boolean
  semantic_cache_threshold?: number
  enable_memory_consolidation?: boolean
  enable_context_compression?: boolean
  // Cycle 3.2 — SPLADE-v3 sparse retrieval + tri_rrf fusion
  enable_sparse_retrieval?: boolean
  hybrid_fusion_mode?: "weighted_sum" | "rrf" | "tri_rrf"
  hybrid_rrf_sparse_weight?: number
  // v0.93.8 — per-workload GPU routing for Quenchforge
  embeddings_provider?: "sidecar" | "quenchforge" | "in-process"
  rerank_provider?: "sidecar" | "quenchforge" | "in-process"
  quenchforge_embed_model?: string
  quenchforge_rerank_model?: string
  rag_mode?: string  // KB injection mode in SettingsUpdate
  // v0.93.9 — internal LLM provider/model now mutable via PATCH /settings.
  internal_llm_provider?: "openrouter" | "ollama" | "quenchforge"
  internal_llm_model?: string
  // Task 2.5d — background-processor mode + monthly spend cap
  processor_mode?: "local" | "hybrid" | "disabled"
  processor_monthly_cap_usd?: number
}

/** One outbound network path Cerid may take, and whether it's active now
    (GET /settings/egress — Task 1.3b). Mirrors the backend `EgressRow` model. */
export interface EgressRow {
  channel: string
  destination: string
  trigger: string
  payload_class: string
  status: "local" | "external_off" | "external_on"
  setting_key: string
}

export interface EgressReport {
  egress: EgressRow[]
}

export interface Memory {
  id: string
  type: string // empirical, decision, preference, project_context, temporal, conversational
  content: string
  conversation_id: string
  created_at: string
  source_filename: string
}

export interface UploadResult {
  status: string
  artifact_id: string
  domain: string
  filename: string
  chunks: number
  categorize_mode: string
  metadata?: Record<string, string>
  /** Quick mode only: whether the enrichment job was queued after the persist. */
  enrichment?: "queued" | "unavailable"
}

export interface SynopsisEstimate {
  candidate_count: number
  model: string
  model_label: string
  estimated_cost_usd: number
  estimated_time_display: string
  rpm_limit: number
  is_free_model: boolean
}

export const SYNOPSIS_MODELS = [
  { id: "openrouter/openai/gpt-6-luna", label: "GPT-6 Luna" },
  { id: "openrouter/google/gemini-3.5-flash-lite", label: "Gemini 3.5 Flash Lite" },
  { id: "openrouter/google/gemini-3.8-flash", label: "Gemini 3.8 Flash" },
  { id: "openrouter/anthropic/claude-sonnet-5.5", label: "Claude Sonnet 5.5" },
] as const

export interface LiveMetrics {
  inputTokens: number
  outputTokens: number
  contextPct: number
  sessionCost: number
  messageCost: number
  messagesCount: number
}

// -- Sync types --------------------------------------------------------------

export interface SyncManifest {
  machine_id: string
  timestamp: string
  sync_format_version: number
  last_exported_at: string
  is_incremental: boolean
  domains: string[]
  files: Record<string, { exists: boolean; count?: number; sha256: string }>
}

export interface SyncCounts {
  neo4j_artifacts: number
  neo4j_domains: number
  neo4j_relationships: number
  neo4j_memories: number
  neo4j_entities: number
  chroma_chunks: Record<string, number>
  redis_entries: number
}

export interface SyncStatus {
  sync_dir: string
  manifest: SyncManifest | null
  local: SyncCounts
  sync: SyncCounts
  diff: SyncCounts
}

export interface SyncExportResult {
  neo4j: { artifacts: number; domains: number; relationships: number }
  chroma: Record<string, number>
  bm25: Record<string, number>
  redis: number
  tombstones: number
  manifest: SyncManifest
}

export interface SyncImportResult {
  neo4j: {
    artifacts_created: number
    artifacts_updated: number
    artifacts_skipped: number
    artifacts_conflict: number
    conflicts: Array<{
      artifact_id: string
      filename: string
      domain: string
      resolution: string
    }>
  }
  chroma: Record<string, number>
  bm25: Record<string, number>
  redis: number
  tombstones: number
  consistency_warnings: string[]
}

// -- Auth types --------------------------------------------------------------

export interface AuthUser {
  id: string
  email: string
  display_name: string
  role: string
  tenant_id: string
  has_api_key: boolean
  usage_queries: number
  usage_ingestions: number
  created_at: string
  last_login: string | null
}

export interface AuthTokens {
  access_token: string
  refresh_token: string
  token_type: string
  expires_in: number
  user: AuthUser
}

export interface UsageInfo {
  queries: number
  ingestions: number
  month: string
}

export type ConflictStrategy = "remote_wins" | "local_wins" | "keep_both" | "manual_review"

export const CONFLICT_STRATEGIES: { value: ConflictStrategy; label: string; description: string }[] = [
  { value: "remote_wins", label: "Remote Wins", description: "Remote version replaces local on conflict" },
  { value: "local_wins", label: "Local Wins", description: "Keep local version on conflict" },
  { value: "keep_both", label: "Keep Both", description: "Create duplicate entries for conflicts" },
  { value: "manual_review", label: "Manual Review", description: "Flag conflicts for manual resolution" },
]

export interface ChatSettings {
  temperature?: number
  top_p?: number
}

export interface ChatModelInfo {
  requested_model: string
  resolved_model: string
  actual_model?: string
  fallback_model?: string
  original_error?: number
}

// -- Setup Wizard types (first-run) -------------------------------------------

export interface SetupStatus {
  configured: boolean
  setup_required: boolean
  missing_keys: string[]
  optional_keys: string[]
  configured_providers: string[]
  services?: Record<string, string>
  /** Server-side first-run flag; optional so older backends still parse. */
  onboarding_complete?: boolean
}

/** Response of POST /setup/validate-key (KeyValidationResponse in setup.py). */
export interface KeyValidation {
  valid: boolean
  error?: string
  models_available?: number
}

export interface SetupConfig {
  keys: Record<string, string>
  archive_path?: string
  domains?: string[]
  lightweight_mode?: boolean
  watch_folder?: boolean
  ollama_enabled?: boolean
  ollama_model?: string
  inference_backend?: RecommendedLocalBackend
}

export interface SetupConfigRequest {
  keys?: Record<string, string>
  archive_path?: string
  domains?: string[]
  lightweight_mode?: boolean
  watch_folder?: boolean
  ollama_enabled?: boolean
  ollama_model?: string
}

export type RecommendedLocalBackend = "ollama" | "quenchforge" | "cloud"

/**
 * Authoritative GPU classification produced by ``scripts/detect-gpu.sh`` and
 * cached in the FastAPI container's environment as ``HOST_GPU_TYPE``. The set
 * mirrors the shell script so the API response remains pin-compatible with
 * the detection source of truth.
 */
export type GpuType =
  | ""           // detection skipped or container started without HOST_*
  | "nvidia"     // discrete CUDA-capable
  | "amd"        // discrete AMD on Linux (ROCm path)
  | "amd-mac"    // discrete AMD on Intel Mac (the Quenchforge gap case)
  | "metal"      // Apple Silicon or Intel Mac iGPU
  | "cpu"        // no GPU acceleration

export interface SystemCheckResponse {
  ram_gb: number
  docker_running: boolean
  env_exists: boolean
  env_keys_present: string[]
  ollama_detected: boolean
  ollama_url: string | null
  ollama_models: string[]
  /** The model the instance already names, when the server serves it. */
  ollama_configured_model?: string | null
  /** What the detected server calls itself; a neutral name when it does not say. */
  local_server_name?: string
  local_server_version?: string | null
  lightweight_recommended: boolean
  archive_path_exists: boolean
  default_archive_path: string
  os: string
  cpu: string
  cpu_cores: number | null
  gpu: string
  gpu_acceleration: string
  /** Classified GPU bucket from detect-gpu.sh. Empty when detection did not run. */
  gpu_type?: GpuType
  /**
   * Recommended local inference backend for the detected hardware. Drives the
   * Backend Recommendation step in the setup wizard. ``"quenchforge"`` is
   * surfaced for Intel Mac + AMD discrete GPU; ``"ollama"`` for everything
   * else that supports a local model; ``"cloud"`` when no local path is viable.
   */
  recommended_local_backend?: RecommendedLocalBackend
  /** Boot-time local throughput probe result, absent when the probe never ran. */
  local_throughput?: LocalThroughput | null
  suggested_profile?: EnvironmentProfile
  active_profile?: EnvironmentProfile | ""
  /**
   * The profile the operator configured via CERID_ENVIRONMENT_PROFILE. Empty
   * when unset. Differs from ``active_profile`` when Private Mode or the
   * hardware class forced a downgrade.
   */
  configured_profile?: EnvironmentProfile | ""
}

export interface SetupServiceHealth {
  name: string
  status: "healthy" | "degraded" | "error" | "connected" | "starting" | "setup_mode"
  /** Published host port; 0 or absent for a service with none. */
  port?: number
}

export interface SetupHealth {
  all_healthy: boolean
  services: SetupServiceHealth[]
}

// -- Automations types --------------------------------------------------------

export interface Automation {
  id: string
  name: string
  description: string
  prompt: string
  schedule: string
  action: "notify" | "digest" | "ingest"
  domains: string[]
  enabled: boolean
  created_at: string
  updated_at: string
  last_run_at: string | null
  last_status: string | null
  run_count: number
}

export interface AutomationCreate {
  name: string
  description?: string
  prompt: string
  schedule: string
  action: "notify" | "digest" | "ingest"
  domains?: string[]
  enabled?: boolean
}

export interface AutomationRun {
  automation_id: string
  run_id: string
  started_at: string
  completed_at: string | null
  status: "running" | "success" | "error"
  result: Record<string, unknown> | null
  error: string | null
}

// ── Observability ────────────────────────────────────────────────────────────

export interface MetricAggregation {
  avg: number | null
  p50: number | null
  p95: number | null
  p99: number | null
  min: number | null
  max: number | null
  count: number
}

export interface AggregatedMetricsResponse {
  window_minutes: number
  timestamp: string
  metrics: Record<string, MetricAggregation>
}

export interface TimeSeriesPoint {
  timestamp: number
  value: number
  tags: Record<string, string>
}

export interface TimeSeriesResponse {
  name: string
  window_minutes: number
  points: TimeSeriesPoint[]
  count: number
}

export interface HealthScoreResponse {
  score: number
  grade: string
  factors: Record<string, Record<string, number | string | null>>
  timestamp: string
}

export interface CostBreakdownResponse {
  window_minutes: number
  total_cost_usd: number
  by_model: Record<string, number>
  timestamp: string
}

export interface QualityMetricsResponse {
  window_minutes: number
  retrieval_ndcg: MetricAggregation
  verification_accuracy: MetricAggregation
  cache_hit_rate: MetricAggregation
  timestamp: string
}

// ── Plugins ──────────────────────────────────────────────────────────────────

export type PluginStatus = "installed" | "active" | "error" | "disabled"

export interface Plugin {
  name: string
  /** Human-facing label served from the plugin manifest (`apple_mail` →
      "Apple Mail"). Optional so a client talking to an older server that
      predates the field still renders — fall back to `name`. */
  display_name?: string
  version: string
  description: string
  /** Manifest `type` (connector | parser | agent | …). Connector-backing
      packs cross-link to Sources → Connectors. Optional for older servers. */
  plugin_type?: string
  tier_required: string
  enabled: boolean
  status: PluginStatus
  file_types: string[]
  capabilities: string[]
  /** True when `enabled` is a choice the running server has not applied:
      plugins load once, at server start. Optional for older servers. */
  restart_required?: boolean
  // FEATURE_FLAGS keys the plugin's manifest declares (empty when none).
  // Optional so cached pre-upgrade payloads still type-check.
  feature_flags?: string[]
}

export interface PluginListResponse {
  plugins: Plugin[]
  total: number
}

// ── Workflows ───────────────────────────────────────────────────────────────

export type WorkflowNodeType = "agent" | "parser" | "tool" | "condition"
export type WorkflowRunStatus = "pending" | "running" | "completed" | "failed"

export interface WorkflowNodePosition {
  x: number
  y: number
}

export interface WorkflowNode {
  id: string
  type: WorkflowNodeType
  name: string
  config: Record<string, unknown>
  position: WorkflowNodePosition
}

export interface WorkflowEdge {
  source_id: string
  target_id: string
  label: string | null
  condition: string | null
}

export interface Workflow {
  id: string
  name: string
  description: string
  nodes: WorkflowNode[]
  edges: WorkflowEdge[]
  created_at: string
  updated_at: string
  enabled: boolean
}

export interface WorkflowCreate {
  name: string
  description?: string
  nodes: WorkflowNode[]
  edges: WorkflowEdge[]
  enabled?: boolean
}

export interface WorkflowRun {
  id: string
  workflow_id: string
  status: WorkflowRunStatus
  started_at: string
  finished_at: string | null
  results: Record<string, unknown>
  error: string | null
}

export interface WorkflowListResponse {
  workflows: Workflow[]
  total: number
}

export interface WorkflowTemplate {
  id: string
  name: string
  description: string
  nodes: WorkflowNode[]
  edges: WorkflowEdge[]
}

// KB parser capabilities
export interface ParserCapability {
  extension: string
  parser: string
  tier: "community" | "pro" | "enterprise"
  available?: boolean
}

// Artifact with client source
export interface ArtifactFilterParams {
  domain?: string
  client_source?: string
  since?: string
  min_quality?: number
  limit?: number
  offset?: number
}

// ---------------------------------------------------------------------------
// Storage Monitoring
// ---------------------------------------------------------------------------

export interface ServiceStorageMetrics {
  /** null when the store's size could not be measured; see disk_mb_reason. */
  disk_mb: number | null
  disk_mb_reason?: string
  error?: string
}

export interface ChromaDBStorage extends ServiceStorageMetrics {
  collections: number
  chunks: number
}

export interface Neo4jStorage extends ServiceStorageMetrics {
  nodes: number
  relationships: number
  status?: string
}

export interface RedisStorage {
  memory_mb: number
  peak_mb: number
  keys: number
  error?: string
}

export interface BM25Storage {
  disk_mb: number
  index_count: number
}

export interface StorageMetrics {
  chromadb: ChromaDBStorage
  neo4j: Neo4jStorage
  redis: RedisStorage
  bm25: BM25Storage
  total_mb: number
  /** Stores left out of total_mb because their size was not measured. */
  unmeasured?: string[]
  limit_mb: number
  usage_pct: number
  warn_pct: number
  critical_pct: number
  status: "healthy" | "warning" | "critical"
  timestamp: number
}

export interface IngestHistoryEntry {
  id: string
  filename: string
  source_type: string
  domain: string
  status: "success" | "failed" | "skipped"
  timestamp: string
  chunks: number
  error: string
}

// === Agent Communication Console ===

export interface AgentConsoleEvent {
  id: string
  agent: string
  message: string
  level: "info" | "success" | "warning" | "error"
  timestamp: number
  metadata: Record<string, unknown>
}

// === Storage Dashboard ===

export interface StorageServiceUsage {
  disk_mb: number
  collections?: number
  chunks?: number
  nodes?: number
  relationships?: number
  memory_mb?: number
  peak_mb?: number
  keys?: number
  index_count?: number
}

export interface StorageUsage {
  chromadb: StorageServiceUsage
  neo4j: StorageServiceUsage
  redis: StorageServiceUsage
  bm25: StorageServiceUsage
  total_mb: number
}

// === Private Mode ===

export interface PrivateModeStatus {
  enabled: boolean
  level: 1 | 2 | 3 | 4
}
