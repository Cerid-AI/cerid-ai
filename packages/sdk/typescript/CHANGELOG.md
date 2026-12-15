# Changelog — `@cerid-ai/sdk`

Versioned independently of the Cerid AI product. `SDK_PROTOCOL_VERSION`
tracks the `/sdk/v1/` wire contract; the package version tracks this
client's release cadence.

## [0.4.0] — Unreleased — protocol 1.7.0

### Added

- `clientKey` (sent as `X-Client-Key` on every request) and `operatorKey` (sent as `X-Operator-Key` on `spans.unmask` only) client options.
- `SpanKind` drops `account` (account numbers are ordinary, 2026-12-08) and adds `pin` (token `[pin]`). ssn, tax-id, identity and card tokens always carry the last four.
- `client.spans.registryAdd(kind, value)`, `registryRemove(kind, value)` and `registryList()`: the operator's personal-data entry into the span registry (ssn, tax-id, identity, card, dob, pin; account is refused). The value is hashed server-side and never stored or echoed. Needs `span_registry_write` and the `operatorKey`.
- `client.spans.mask(texts)`: up to 32 texts masked in prompt form (`[kind ••••1234]`); nothing stored, each call audited by counts. Needs the `span_mask` grant. 503 means the span registry is unusable, 422 enumeration-shaped input, 429 a candidate cap.
- `client.spans`: `stats()`, `candidates({ limit })`, `settle({ candidate_id, verdict, by, reason })` and `unmask(spanIds, reason)` for protected key-PII spans. Unmask needs the `unmask_spans` grant and the operator key; the server audits the client, the ids and the reason.
- `client.hub`: `artifacts({ domain, limit, offset })` (held to the caller's read domains), `briefs(kind, limit)`, `automations()`, `customAgents()`, `workflows()` and `activityStream()` (raw SSE response), each under the caller's `hub_reads` grant.
- `client.conversations`: `write(conversation)` stores a client's own conversation turns (masked server-side; needs `conversation_write`) and `get(id)` reads one back with the sources the caller may read.
- `metadata_filter` on `QueryRequest`, and a `QuerySource` type: web rows carry `source_type: "external"`, `source_url`, `fetched_at` and `published_at`; documents stamped at ingest carry `repo_sig`, `importance` and `ts`.

These routes exist on estate (internal) deployments; a public server answers 404.

## [0.3.0] — Unreleased — protocol 1.5.0

### Added

- `embedding_vector_space` on the health response: the server's verdict on whether the serving embedder reproduces each collection's stored vectors (`status`, `checked_at`, counts, and `mismatched` and `collections` reports by collection name).
- `as_of` on `QueryRequest`, `SearchRequest` and `MemoryRecallRequest`: an ISO date or datetime returns the version of each memory and document in force then. Without it only current versions come back, and a result with earlier versions carries `history` (up to three `{value, valid_from, valid_to}`, newest first).
- Forgetting with a confirmation step: `kb.forgetPreview(subjects, { mode })` and `kb.forgetExecute(confirmToken)`.
  A preview names what would be removed (documents, passages) and returns a
  single-use `confirm_token` bound to exactly that set and mode, valid 15
  minutes. Execute runs only what the token covers, once, for the consumer
  it was issued to; a spent, expired or foreign token is a 409. A consumer
  limited to some domains may forget only documents and passages in the
  domains it may write. Types: `ForgetPreviewResponse` and `ForgetExecuteResponse`.

### Changed

- `SDK_PROTOCOL_VERSION` is `1.4.0` (two new endpoints, same major version).

## [0.2.2] — Unreleased — protocol 1.3.0

### Added

- Every `CeridSDKError` carries `errorCode`: the server's machine-readable
  name for the refusal (for example `CROSS_SITE_REQUEST_REFUSED` from the
  origin guard), read from the response body's `error_code` field. It is
  `null` when the body has none. The message also carries it, as
  `<detail> (<error_code>)`, so a logged error names its cause.

## [0.2.1] — Unreleased — protocol 1.3.0

### Changed

- `SDK_PROTOCOL_VERSION` is `"1.3.0"`. The server's hallucination `summary`
  carries an integer `agreed`: claims a second model agreed with and no source
  backs. `summary.verified` now counts only claims a source backs, so it can be
  lower than on a 1.2.0 server for the same response. A claim's own `status`
  is unchanged. `summary.agreed` is `undefined` on a report stored before the
  server sent it; do not read that as zero.
- The `HallucinationResponse.summary` doc comment names `agreed`. The type is
  unchanged (`Record<string, number>`).
- Same major version, so a 0.2.0 client against a 1.3.0 server passes the
  `ProtocolVersionError` check, and a 0.2.1 client against a 1.2.0 server
  does too.

## [0.2.0] — 2026-09-03 — protocol 1.2.0

A correctness release. Everything below was reachable from the documented
quickstart, so the practical advice is to upgrade rather than pin.

### Breaking

- **`memory.extract()` returns a union** of `MemoryExtractResponse` and the new
  `MemoryExtractAcceptedResponse`. On a server with the extraction queue
  enabled the call returns the 202 envelope; narrow with
  `isMemoryExtractAccepted()` and poll `memory.getJob(job_id)`. Previously the
  envelope was typed as a finished extraction that had stored 0 memories.
- **`HallucinationResponse.summary` is `Record<string, number>`**, not a fixed
  set of four counts — the server includes the float `overall_confidence` in
  the same object.

### Fixed

- The README quickstart called `cerid.query()`, which does not exist, and
  documented `CeridAPIError`, which the package never exported. Both READMEs'
  snippets are now compiled by `npm run typecheck` and executed by the tests.
- `exports` lists `types` before `import`, so strict resolvers find the type
  declarations instead of resolving the package untyped.

### Added

- `context_sources` on `QueryRequest` — e.g. `{ kb: true, memory: true,
  external: false }` keeps open-web rows out. It is the only request field that
  gates a whole retrieval surface: `strict_domains` narrows the KB's own domain
  bleed and never touches the web, and `source_config` only tunes weights under
  `rag_mode: "custom_smart"`. The server has always read it; `QueryRequest`
  exposed only `source_config`, so consumers set the field that does nothing.
- `categorize_mode` on `IngestFileRequest` — the route reads it.
- `retryAfter` on `RateLimitError` and `ServiceUnavailableError`, parsed from
  the server's `Retry-After` header (the Python client has always exposed it).
- `mode` and `nli_skipped` on `HallucinationResponse` — `nli_skipped` says
  whether to render a hedged or an authoritative verdict.
- `exclude_packs` on `SearchRequest` — personal-first retrieval.
- `SDK_PROTOCOL_VERSION` and `ProtocolVersionError`: `system.health()`,
  `healthDetailed()` and `settings()` now reject a server on a different
  wire-protocol major version instead of letting payload skew through.
- `engines.node` (>=18.17). The package is ESM-only and uses global `fetch`.
