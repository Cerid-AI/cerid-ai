// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CeridClient — zero-dependency typed client for the Cerid AI SDK API.
 *
 * Uses native fetch() and groups endpoints into resource objects that
 * mirror the server-side SDK router structure:
 *
 *   client.kb.query()           — POST /sdk/v1/query
 *   client.kb.search()          — POST /sdk/v1/search
 *   client.kb.ingest()          — POST /sdk/v1/ingest
 *   client.kb.ingestFile()      — POST /sdk/v1/ingest/file
 *   client.kb.ingestExternal()  — POST /sdk/v1/ingest/external
 *   client.kb.forgetPreview()   — POST /sdk/v1/forget/preview
 *   client.kb.forgetExecute()   — POST /sdk/v1/forget/execute
 *   client.kb.collections()     — GET  /sdk/v1/collections
 *   client.kb.taxonomy()        — GET  /sdk/v1/taxonomy
 *   client.verify.check()       — POST /sdk/v1/hallucination
 *   client.memory.extract()     — POST /sdk/v1/memory/extract (200 sync | 202 queued)
 *   client.memory.getJob()      — GET  /sdk/v1/memory/extract/jobs/{job_id}
 *   client.llm.complete()       — POST /sdk/v1/llm/complete
 *   client.system.health()      — GET  /sdk/v1/health
 *   client.system.healthDetailed() — GET /sdk/v1/health/detailed
 *   client.system.settings()    — GET  /sdk/v1/settings
 *   client.system.plugins()     — GET  /sdk/v1/plugins
 *
 * Estate deployments (an internal server; a public one answers 404):
 *
 *   client.spans.stats()        — GET  /sdk/v1/spans/stats
 *   client.spans.mask()         — POST /sdk/v1/spans/mask         (grant span_mask; nothing stored)
 *   client.spans.candidates()   — GET  /sdk/v1/spans/candidates   (grant span_review)
 *   client.spans.settle()       — POST /sdk/v1/spans/settle       (grant span_review)
 *   client.spans.unmask()       — POST /sdk/v1/spans/unmask       (grant unmask_spans + operatorKey)
 *   client.spans.registryAdd() / registryRemove() — POST /sdk/v1/spans/registry (span_registry_write + operatorKey)
 *   client.spans.registryList() — GET  /sdk/v1/spans/registry     (span_registry_write + operatorKey)
 *   client.hub.artifacts()      — GET  /sdk/v1/artifacts          (the caller's read domains)
 *   client.hub.briefs()         — GET  /sdk/v1/briefs             (hub_reads: briefs)
 *   client.hub.automations()    — GET  /sdk/v1/automations        (hub_reads: automations)
 *   client.hub.customAgents()   — GET  /sdk/v1/custom-agents      (hub_reads: custom_agents)
 *   client.hub.workflows()      — GET  /sdk/v1/workflows          (hub_reads: workflows)
 *   client.hub.activityStream() — GET  /sdk/v1/agents/activity/stream (hub_reads: activity; SSE)
 *   client.conversations.write() — POST /sdk/v1/conversations    (grant conversation_write)
 *   client.conversations.get()  — GET  /sdk/v1/conversations/{id} (grant conversation_export)
 */

import { ProtocolVersionError, raiseForStatus } from "./errors.js";
import { SDK_PROTOCOL_VERSION } from "./version.js";
import type {
  CeridClientOptions,
  CollectionsResponse,
  DeleteArtifactResponse,
  ForgetExecuteResponse,
  ForgetMode,
  ForgetPreviewResponse,
  ForgetSubject,
  DetailedHealthResponse,
  HallucinationCheckRequest,
  HallucinationResponse,
  HealthResponse,
  IngestExternalRequest,
  IngestExternalResponse,
  IngestFileRequest,
  IngestRequest,
  IngestResponse,
  LLMCompleteRequest,
  LLMCompleteResponse,
  MemoryExtractAcceptedResponse,
  MemoryExtractJobStatus,
  MemoryExtractRequest,
  MemoryExtractResponse,
  MemoryRecallRequest,
  MemoryRecallResponse,
  PluginListResponse,
  QueryRequest,
  QueryResponse,
  RequestOptions,
  SearchRequest,
  SearchResponse,
  SettingsResponse,
  TaxonomyResponse,
  ArtifactListParams,
  ConversationExport,
  ConversationWrite,
  ConversationWriteResponse,
  SettleSpanRequest,
  SettleSpanResponse,
  SpanCandidate,
  SpanStatsResponse,
  UnmaskSpansResponse,
  RegistryEntryKind,
  RegistryEntryResponse,
  RegistryListResponse,
  MaskTextsResponse,
} from "./types.js";

// ---------------------------------------------------------------------------
// Internal helpers
// ---------------------------------------------------------------------------

const LOCAL_HOSTS = new Set(["localhost", "host.docker.internal"]);

/** A destination on this machine. A dotted host that is not loopback is not. */
export function isLocalServiceUrl(url: string): boolean {
  let host: string | null = null;
  try {
    host = new URL(url).hostname;
  } catch {
    return false;
  }
  host = host.toLowerCase().replace(/\.$/, "");
  if (LOCAL_HOSTS.has(host)) return true;
  if (host === "::1" || host === "[::1]") return true;
  if (/^\d{1,3}(\.\d{1,3}){3}$/.test(host)) {
    return host === "127.0.0.1" || host.startsWith("127.");
  }
  return !host.includes(".");
}

class BaseResource {
  constructor(
    protected readonly _baseUrl: string,
    protected readonly _headers: Record<string, string>,
    protected readonly _fetch: typeof globalThis.fetch,
    protected readonly _timeoutMs?: number,
    protected readonly _runId?: string,
  ) {}

  protected _withTracing(headers: Record<string, string>): Record<string, string> {
    const out: Record<string, string> = { ...headers, "X-Request-ID": crypto.randomUUID() };
    if (this._runId && isLocalServiceUrl(this._baseUrl)) {
      out["X-Anneal-Run"] = this._runId;
    }
    return out;
  }

  private _signal(opts?: RequestOptions): AbortSignal | undefined {
    const ms = opts?.timeoutMs ?? this._timeoutMs;
    return ms ? AbortSignal.timeout(ms) : undefined;
  }

  private _jsonHeaders(opts?: RequestOptions, write = false, extra?: Record<string, string>): Record<string, string> {
    const headers: Record<string, string> = { ...this._headers, ...extra, "Content-Type": "application/json" };
    if (write) {
      headers["Idempotency-Key"] = opts?.idempotencyKey ?? crypto.randomUUID();
    }
    return this._withTracing(headers);
  }

  protected async _get<T>(path: string, opts?: RequestOptions, extra?: Record<string, string>): Promise<T> {
    const response = await this._fetch(`${this._baseUrl}${path}`, {
      method: "GET",
      headers: this._withTracing({ ...this._headers, ...extra }),
      signal: this._signal(opts),
    });
    await raiseForStatus(response);
    return (await response.json()) as T;
  }

  protected async _post<T>(path: string, body: unknown, opts?: RequestOptions, write = false): Promise<T> {
    return (await this._postWithStatus<T>(path, body, opts, write)).data;
  }

  /** POST that keeps the HTTP status, for routes whose 2xx codes mean
   * different things (memory/extract answers 200 *or* 202). */
  protected async _postWithStatus<T>(
    path: string,
    body: unknown,
    opts?: RequestOptions,
    write = false,
    extra?: Record<string, string>,
  ): Promise<{ status: number; data: T }> {
    const response = await this._fetch(`${this._baseUrl}${path}`, {
      method: "POST",
      headers: this._jsonHeaders(opts, write, extra),
      body: JSON.stringify(body),
      signal: this._signal(opts),
    });
    await raiseForStatus(response);
    return { status: response.status, data: (await response.json()) as T };
  }

  protected async _delete<T>(path: string, opts?: RequestOptions): Promise<T> {
    const headers = this._withTracing({
      ...this._headers,
      "Idempotency-Key": opts?.idempotencyKey ?? crypto.randomUUID(),
    });
    const response = await this._fetch(`${this._baseUrl}${path}`, {
      method: "DELETE",
      headers,
      signal: this._signal(opts),
    });
    await raiseForStatus(response);
    return (await response.json()) as T;
  }
}

// ---------------------------------------------------------------------------
// Resource groups
// ---------------------------------------------------------------------------

export class KBResource extends BaseResource {
  /** Multi-domain knowledge base search with hybrid BM25+vector retrieval. */
  async query(params: QueryRequest, opts?: RequestOptions): Promise<QueryResponse> {
    return this._post<QueryResponse>("/sdk/v1/query", params, opts);
  }

  /** Direct vector search without agent orchestration. */
  async search(params: SearchRequest): Promise<SearchResponse> {
    return this._post<SearchResponse>("/sdk/v1/search", params);
  }

  /** Ingest raw text content into the knowledge base. */
  async ingest(params: IngestRequest, opts?: RequestOptions): Promise<IngestResponse> {
    return this._post<IngestResponse>("/sdk/v1/ingest", params, opts, true);
  }

  /** Ingest a file from the archive or an absolute path. */
  async ingestFile(params: IngestFileRequest, opts?: RequestOptions): Promise<IngestResponse> {
    return this._post<IngestResponse>("/sdk/v1/ingest/file", params, opts, true);
  }

  /** Multipart file ingest via POST /sdk/v1/ingest/upload. */
  async ingestBytes(
    filename: string,
    content: Blob | ArrayBuffer | Uint8Array,
    params?: { domain?: string; tags?: string; sub_category?: string; categorize_mode?: string },
    opts?: RequestOptions,
  ): Promise<IngestResponse> {
    const form = new FormData();
    const blob =
      content instanceof Blob
        ? content
        : new Blob([content as BlobPart]);
    form.append("file", blob, filename);
    const url = new URL(`${this._baseUrl}/sdk/v1/ingest/upload`);
    if (params?.domain) url.searchParams.set("domain", params.domain);
    if (params?.tags) url.searchParams.set("tags", params.tags);
    if (params?.sub_category) url.searchParams.set("sub_category", params.sub_category);
    if (params?.categorize_mode) url.searchParams.set("categorize_mode", params.categorize_mode);
    const headers = this._withTracing({
      ...this._headers,
      "Idempotency-Key": opts?.idempotencyKey ?? crypto.randomUUID(),
    });
    delete headers["Content-Type"];
    const ms = opts?.timeoutMs ?? this._timeoutMs;
    const response = await this._fetch(url.toString(), {
      method: "POST",
      headers,
      body: form,
      signal: ms ? AbortSignal.timeout(ms) : undefined,
    });
    await raiseForStatus(response);
    return (await response.json()) as IngestResponse;
  }

  /** Multipart document ingest via POST /sdk/v1/ingest/document.
   * The bytes are the upload. The server keeps what `verdict` allows. */
  async ingestDocument(
    filename: string,
    content: Blob | ArrayBuffer | Uint8Array,
    params: {
      domain: string;
      permanodeId: string;
      sensitivity: string;
      decision: string;
      reason: string;
      verdict: string;
      title?: string;
    },
    opts?: RequestOptions,
  ): Promise<IngestResponse> {
    const form = new FormData();
    const blob =
      content instanceof Blob
        ? content
        : new Blob([content as BlobPart]);
    form.append("file", blob, filename);
    form.append("domain", params.domain);
    form.append("permanode_id", params.permanodeId);
    form.append("sensitivity", params.sensitivity);
    form.append("decision", params.decision);
    form.append("reason", params.reason);
    form.append("verdict", params.verdict);
    form.append("title", params.title ?? "");
    const headers = this._withTracing({
      ...this._headers,
      "Idempotency-Key": opts?.idempotencyKey ?? crypto.randomUUID(),
    });
    delete headers["Content-Type"];
    const ms = opts?.timeoutMs ?? this._timeoutMs;
    const response = await this._fetch(`${this._baseUrl}/sdk/v1/ingest/document`, {
      method: "POST",
      headers,
      body: form,
      signal: ms ? AbortSignal.timeout(ms) : undefined,
    });
    await raiseForStatus(response);
    return (await response.json()) as IngestResponse;
  }

  /** Delete one artifact if the consumer is allowed its domain. */
  async deleteArtifact(artifactId: string, opts?: RequestOptions): Promise<DeleteArtifactResponse> {
    return this._delete<DeleteArtifactResponse>(
      `/sdk/v1/artifacts/${encodeURIComponent(artifactId)}`,
      opts,
    );
  }

  /**
   * Preview forgetting documents or passages. Nothing changes: show the groups
   * to a person and call `forgetExecute` with the returned `confirm_token` only
   * after they confirm. `mode` is "trash" (restorable) or "permanent".
   */
  async forgetPreview(
    subjects: ForgetSubject[],
    params: { mode?: ForgetMode } = {},
    opts?: RequestOptions,
  ): Promise<ForgetPreviewResponse> {
    return this._post<ForgetPreviewResponse>(
      "/sdk/v1/forget/preview",
      { subjects, mode: params.mode ?? "trash" },
      opts,
    );
  }

  /** Forget what a preview's `confirm_token` covers, in the previewed mode. The token works once. */
  async forgetExecute(confirmToken: string, opts?: RequestOptions): Promise<ForgetExecuteResponse> {
    return this._post<ForgetExecuteResponse>("/sdk/v1/forget/execute", { confirm_token: confirmToken }, opts, true);
  }

  /**
   * Adapter-shaped ingest for external services (Readwise, Pocket,
   * Telegram-bot, …). The caller supplies a `field_mappings` config that
   * declares how to extract canonical fields from the raw `payload`.
   * See `docs/INTEGRATION_GUIDE.md` for per-service mapping examples.
   */
  async ingestExternal(params: IngestExternalRequest): Promise<IngestExternalResponse> {
    return this._post<IngestExternalResponse>("/sdk/v1/ingest/external", params);
  }

  /** List all knowledge base collections. */
  async collections(): Promise<CollectionsResponse> {
    return this._get<CollectionsResponse>("/sdk/v1/collections");
  }

  /** Get the domain taxonomy tree. */
  async taxonomy(): Promise<TaxonomyResponse> {
    return this._get<TaxonomyResponse>("/sdk/v1/taxonomy");
  }
}

export class VerifyResource extends BaseResource {
  /** Verify factual claims in a response against the KB. */
  async check(params: HallucinationCheckRequest, opts?: RequestOptions): Promise<HallucinationResponse> {
    return this._post<HallucinationResponse>("/sdk/v1/hallucination", params, opts);
  }
}

export class MemoryResource extends BaseResource {
  /**
   * Extract memories from conversation text and store as KB artifacts.
   *
   * Resolves to a `MemoryExtractResponse` when the server ran the extraction
   * inline (200), or a `MemoryExtractAcceptedResponse` when it enqueued the
   * work (202 — the default on servers with `MEMORY_QUEUE_MODE=async`).
   * Narrow with `isMemoryExtractAccepted` and poll `getJob(job_id)`:
   *
   * ```ts
   * const result = await client.memory.extract({ response_text, conversation_id });
   * if (isMemoryExtractAccepted(result)) {
   *   const job = await client.memory.getJob(result.job_id);
   * }
   * ```
   */
  async extract(
    params: MemoryExtractRequest,
    opts?: RequestOptions,
  ): Promise<MemoryExtractResponse | MemoryExtractAcceptedResponse> {
    const { status, data } = await this._postWithStatus<
      MemoryExtractResponse | MemoryExtractAcceptedResponse
    >("/sdk/v1/memory/extract", params, opts, true);
    return status === 202
      ? (data as MemoryExtractAcceptedResponse)
      : (data as MemoryExtractResponse);
  }

  /** Salience-aware memory recall. */
  async recall(params: MemoryRecallRequest, opts?: RequestOptions): Promise<MemoryRecallResponse> {
    return this._post<MemoryRecallResponse>("/sdk/v1/memory/recall", params, opts);
  }

  /**
   * Poll an async memory_extract job by `job_id`. When the server is in
   * `MEMORY_QUEUE_MODE=async`, `extract()` may return a 202 Accepted
   * envelope with a `job_id`; use this method to poll for completion.
   * Status transitions: queued → started → finished | failed.
   */
  async getJob(jobId: string): Promise<MemoryExtractJobStatus> {
    return this._get<MemoryExtractJobStatus>(`/sdk/v1/memory/extract/jobs/${encodeURIComponent(jobId)}`);
  }
}

export class LLMResource extends BaseResource {
  /**
   * Smart-routed LLM completion. The server's `smart_router` selects a
   * model tier (FREE / CHEAP / CAPABLE / RESEARCH / EXPERT) based on
   * `task_type`, `query` complexity, and `cost_sensitivity` (how sensitive
   * you are to spend: `high` is cheapest, `low` most capable). When
   * `slo_budget_ms` is set, tiers whose empirical p95 exceeds the budget
   * are filtered out — if none fits, the response is HTTP 503 with a
   * `Retry-After` header carrying the floor p95.
   */
  async complete(params: LLMCompleteRequest, opts?: RequestOptions): Promise<LLMCompleteResponse> {
    return this._post<LLMCompleteResponse>("/sdk/v1/llm/complete", params, opts);
  }
}

export class SystemResource extends BaseResource {
  /**
   * Compare the server's stated wire protocol against this client's pin.
   * These three responses are the only place the server states it, so the
   * check costs no extra round trip. A server that states no usable version
   * is unknown, not incompatible.
   */
  private _assertProtocolCompatible(serverVersion: unknown): void {
    if (typeof serverVersion !== "string" || serverVersion.length === 0) return;
    if (serverVersion.split(".")[0] === SDK_PROTOCOL_VERSION.split(".")[0]) return;
    throw new ProtocolVersionError(
      `Server wire protocol ${serverVersion} is incompatible with this SDK, `
        + `which was built against ${SDK_PROTOCOL_VERSION}. Upgrade @cerid-ai/sdk `
        + "to a release that targets the server's major version.",
      serverVersion,
    );
  }

  /** Service health with feature flags. */
  async health(opts?: RequestOptions): Promise<HealthResponse> {
    const result = await this._get<HealthResponse>("/sdk/v1/health", opts);
    this._assertProtocolCompatible(result.version);
    return result;
  }

  /** Extended health check with circuit breaker states and uptime. */
  async healthDetailed(): Promise<DetailedHealthResponse> {
    const result = await this._get<DetailedHealthResponse>("/sdk/v1/health/detailed");
    this._assertProtocolCompatible(result.version);
    return result;
  }

  /** Read-only server configuration: version, tier, and feature flags. */
  async settings(): Promise<SettingsResponse> {
    const result = await this._get<SettingsResponse>("/sdk/v1/settings");
    this._assertProtocolCompatible(result.version);
    return result;
  }

  /** List all loaded plugins with status and capabilities. */
  async plugins(): Promise<PluginListResponse> {
    return this._get<PluginListResponse>("/sdk/v1/plugins");
  }
}

function queryString(params: Record<string, string | number | undefined>): string {
  const pairs = Object.entries(params).filter(([, v]) => v !== undefined) as Array<[string, string | number]>;
  return pairs.length ? `?${new URLSearchParams(pairs.map(([k, v]) => [k, String(v)])).toString()}` : "";
}

/** Protected spans: counts, the review ladder's candidates and verdicts, and audited unmask. */
export class SpansResource extends BaseResource {
  private _operatorKey?: string;

  /** @internal */
  withOperatorKey(key?: string): this {
    this._operatorKey = key;
    return this;
  }

  /** Counts by kind, certainty and state; no value and no context. */
  async stats(opts?: RequestOptions): Promise<SpanStatsResponse> {
    return this._get<SpanStatsResponse>("/sdk/v1/spans/stats", opts);
  }

  /**
   * Mask up to 32 texts (64k characters each) in prompt form before a cloud
   * prompt. Nothing is stored; each call is audited by counts. Needs the
   * `span_mask` grant. A 503 means the registry is unusable (do not send the
   * text to a cloud model); 422 is enumeration-shaped input; 429 a candidate cap.
   */
  async mask(texts: string[], opts?: RequestOptions): Promise<MaskTextsResponse> {
    return this._post<MaskTextsResponse>("/sdk/v1/spans/mask", { texts }, opts);
  }

  /** Open candidates, oldest first. Needs the `span_review` grant. */
  async candidates(params: { limit?: number } = {}, opts?: RequestOptions): Promise<SpanCandidate[]> {
    return this._get<SpanCandidate[]>(`/sdk/v1/spans/candidates${queryString({ limit: params.limit })}`, opts);
  }

  /** Settle one candidate. Needs the `span_review` grant. */
  async settle(params: SettleSpanRequest, opts?: RequestOptions): Promise<SettleSpanResponse> {
    return this._post<SettleSpanResponse>("/sdk/v1/spans/settle", params, opts, true);
  }

  /**
   * Values for span ids, after the server writes an audit row naming this
   * client, the ids and `reason` (a Deck unmask passes "operator deck").
   * Needs the `unmask_spans` grant and the client's `operatorKey`.
   */
  async unmask(spanIds: string[], reason: string, opts?: RequestOptions): Promise<UnmaskSpansResponse> {
    const extra: Record<string, string> = {};
    if (this._operatorKey) extra["X-Operator-Key"] = this._operatorKey;
    const { data } = await this._postWithStatus<UnmaskSpansResponse>(
      "/sdk/v1/spans/unmask", { span_ids: spanIds, reason }, opts, true, extra,
    );
    return data;
  }

  private _operatorHeaders(): Record<string, string> {
    return this._operatorKey ? { "X-Operator-Key": this._operatorKey } : {};
  }

  /**
   * Register a known value the operator entered (the Deck's personal-data
   * entry). The server hashes it at once and never stores, logs or echoes it;
   * a bad shape is a 422 whose reason never quotes the value. Account numbers
   * are refused (they are ordinary). Needs `span_registry_write` and the
   * client's `operatorKey`.
   */
  async registryAdd(kind: RegistryEntryKind, value: string, opts?: RequestOptions): Promise<RegistryEntryResponse> {
    const { data } = await this._postWithStatus<RegistryEntryResponse>(
      "/sdk/v1/spans/registry", { kind, value, action: "add" }, opts, true, this._operatorHeaders(),
    );
    return data;
  }

  /** Remove a registered value of this kind. Same grant and key as `registryAdd`. */
  async registryRemove(kind: RegistryEntryKind, value: string, opts?: RequestOptions): Promise<RegistryEntryResponse> {
    const { data } = await this._postWithStatus<RegistryEntryResponse>(
      "/sdk/v1/spans/registry", { kind, value, action: "remove" }, opts, true, this._operatorHeaders(),
    );
    return data;
  }

  /** Counts by kind and source, and each operator-added entry; no hash and no value. */
  async registryList(opts?: RequestOptions): Promise<RegistryListResponse> {
    return this._get<RegistryListResponse>("/sdk/v1/spans/registry", opts, this._operatorHeaders());
  }
}

/** The orchestrator hub's reads, scoped to the calling consumer. */
export class HubResource extends BaseResource {
  /** Artifacts in the caller's read domains, newest first. */
  async artifacts(params: ArtifactListParams = {}, opts?: RequestOptions): Promise<Array<Record<string, unknown>>> {
    const qs = queryString({ domain: params.domain, limit: params.limit, offset: params.offset });
    return this._get<Array<Record<string, unknown>>>(`/sdk/v1/artifacts${qs}`, opts);
  }

  async briefs(kind: "daily" | "weekly", limit = 1, opts?: RequestOptions): Promise<Array<Record<string, unknown>>> {
    return this._get<Array<Record<string, unknown>>>(`/sdk/v1/briefs${queryString({ kind, limit })}`, opts);
  }

  async automations(opts?: RequestOptions): Promise<unknown[]> {
    return this._get<unknown[]>("/sdk/v1/automations", opts);
  }

  async customAgents(params: { limit?: number; offset?: number } = {}, opts?: RequestOptions): Promise<Record<string, unknown>> {
    const qs = queryString({ limit: params.limit, offset: params.offset });
    return this._get<Record<string, unknown>>(`/sdk/v1/custom-agents${qs}`, opts);
  }

  async workflows(opts?: RequestOptions): Promise<Record<string, unknown>> {
    return this._get<Record<string, unknown>>("/sdk/v1/workflows", opts);
  }

  /** The agent activity SSE stream, as the raw response for the caller to read. */
  async activityStream(signal?: AbortSignal): Promise<Response> {
    const response = await this._fetch(`${this._baseUrl}/sdk/v1/agents/activity/stream`, {
      method: "GET",
      headers: this._withTracing({ ...this._headers, Accept: "text/event-stream" }),
      signal,
    });
    await raiseForStatus(response);
    return response;
  }
}

/** A client's own conversations, stored masked in Cerid. */
export class ConversationsResource extends BaseResource {
  /** Store or replace one of this client's conversations. Needs `conversation_write`. */
  async write(conversation: ConversationWrite, opts?: RequestOptions): Promise<ConversationWriteResponse> {
    return this._post<ConversationWriteResponse>("/sdk/v1/conversations", conversation, opts, true);
  }

  /** One conversation and the sources this caller may read. Needs `conversation_export`. */
  async get(conversationId: string, opts?: RequestOptions): Promise<ConversationExport> {
    return this._get<ConversationExport>(`/sdk/v1/conversations/${encodeURIComponent(conversationId)}`, opts);
  }
}

// ---------------------------------------------------------------------------
// Main client
// ---------------------------------------------------------------------------

export class CeridClient {
  public readonly kb: KBResource;
  public readonly verify: VerifyResource;
  public readonly memory: MemoryResource;
  public readonly system: SystemResource;
  public readonly llm: LLMResource;
  public readonly spans: SpansResource;
  public readonly hub: HubResource;
  public readonly conversations: ConversationsResource;

  constructor(options: CeridClientOptions) {
    const baseUrl = options.baseUrl.replace(/\/+$/, "");
    const fetchFn = options.fetch ?? globalThis.fetch;

    const headers: Record<string, string> = {
      "X-Client-ID": options.clientId,
    };
    if (options.apiKey) {
      headers["X-API-Key"] = options.apiKey;
    }
    if (options.clientKey) {
      headers["X-Client-Key"] = options.clientKey;
    }

    const runId = options.runId;
    this.kb = new KBResource(baseUrl, headers, fetchFn, options.timeoutMs, runId);
    this.verify = new VerifyResource(baseUrl, headers, fetchFn, options.timeoutMs, runId);
    this.memory = new MemoryResource(baseUrl, headers, fetchFn, options.timeoutMs, runId);
    this.system = new SystemResource(baseUrl, headers, fetchFn, options.timeoutMs, runId);
    this.llm = new LLMResource(baseUrl, headers, fetchFn, options.timeoutMs, runId);
    this.spans = new SpansResource(baseUrl, headers, fetchFn, options.timeoutMs, runId).withOperatorKey(
      options.operatorKey,
    );
    this.hub = new HubResource(baseUrl, headers, fetchFn, options.timeoutMs, runId);
    this.conversations = new ConversationsResource(baseUrl, headers, fetchFn, options.timeoutMs, runId);
  }
}
