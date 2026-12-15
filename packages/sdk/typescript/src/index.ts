// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * @cerid-ai/sdk — Zero-dependency typed client for the Cerid AI SDK API.
 *
 * @example
 * ```ts
 * import { CeridClient } from "@cerid-ai/sdk";
 *
 * const client = new CeridClient({
 *   baseUrl: "http://localhost:8888",
 *   clientId: "my-app",
 * });
 *
 * const result = await client.kb.query({ query: "What is RAG?" });
 * console.log(result.context);
 * ```
 *
 * @packageDocumentation
 */

// Client
export {
  CeridClient,
  KBResource,
  VerifyResource,
  MemoryResource,
  SystemResource,
  LLMResource,
  SpansResource,
  HubResource,
  ConversationsResource,
} from "./client.js";

// Types
export type {
  CeridClientOptions,
  QueryRequest,
  QueryResponse,
  QuerySource,
  SpanKind,
  SpanStatsResponse,
  SpanCandidate,
  SettleSpanRequest,
  SettleSpanResponse,
  UnmaskSpansResponse,
  MaskTextsResponse,
  RegistryEntryKind,
  RegistryEntryResponse,
  RegistryListResponse,
  ArtifactListParams,
  ConversationTurn,
  ConversationWrite,
  ConversationWriteResponse,
  ConversationExport,
  HallucinationCheckRequest,
  HallucinationResponse,
  MemoryExtractRequest,
  MemoryExtractResponse,
  MemoryExtractAcceptedResponse,
  MemoryExtractJobStatus,
  MemoryRecallRequest,
  MemoryRecallResponse,
  DeleteArtifactResponse,
  ForgetSubject,
  ForgetMode,
  ForgetPreviewResponse,
  ForgetExecuteResponse,
  RequestOptions,
  HealthResponse,
  DetailedHealthResponse,
  IngestRequest,
  IngestFileRequest,
  IngestResponse,
  IngestExternalRequest,
  IngestExternalResponse,
  LLMCompleteRequest,
  LLMCompleteResponse,
  CollectionsResponse,
  TaxonomyResponse,
  SettingsResponse,
  SearchRequest,
  SearchResponse,
  PluginListResponse,
} from "./types.js";

// Protocol pin
export { SDK_PROTOCOL_VERSION } from "./version.js";

// Runtime helpers
export { isMemoryExtractAccepted } from "./types.js";

// Errors
export {
  CeridSDKError,
  AuthenticationError,
  DomainRestrictedError,
  RateLimitError,
  ValidationError,
  NotFoundError,
  ServiceUnavailableError,
  ProtocolVersionError,
  raiseForStatus,
} from "./errors.js";
