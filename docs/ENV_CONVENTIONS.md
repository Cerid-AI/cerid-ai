# Environment Variable Conventions

> **Last updated:** 2026-09-07
> **Reference:** `.env.example` (template), `src/mcp/config/settings.py` (reader)

## Naming Rules for New Variables

1. **App-level config** uses `CERID_` prefix: `CERID_STORAGE_MODE`, `CERID_SYNC_DIR`
2. **External service URLs** use the service name: `NEO4J_URI`, `REDIS_URL`, `CHROMA_URL`, `QUENCHFORGE_URL`
3. **Feature toggles** use `ENABLE_` prefix (no `CERID_`): `ENABLE_HALLUCINATION_CHECK`, `ENABLE_SELF_RAG`
4. **Cron schedules** use `SCHEDULE_` prefix: `SCHEDULE_RECTIFY`, `SCHEDULE_SYNC_EXPORT`
5. **Tuning parameters** are bare descriptive names: `HYBRID_VECTOR_WEIGHT`, `HALLUCINATION_THRESHOLD`
6. **Secrets** are bare service names: `NEO4J_PASSWORD`, `OPENROUTER_API_KEY`, `CERID_API_KEY`
7. **Port overrides** use `CERID_PORT_` prefix: `CERID_PORT_GUI`, `CERID_PORT_MCP`

## Known Inconsistencies

These exist for historical reasons and should **not** be renamed (would break existing deployments):

| Variable | Pattern | Expected | Notes |
|----------|---------|----------|-------|
| `CATEGORIZE_MODE` | Bare | Should be `CERID_CATEGORIZE_MODE` | Predates `CERID_` convention |
| `CHUNKING_MODE` | Bare | Should be `CERID_CHUNKING_MODE` | Predates `CERID_` convention |
| `TOMBSTONE_TTL_DAYS` | Bare | Should be `CERID_TOMBSTONE_TTL_DAYS` | Added with sync feature |
| `ENABLE_*` flags | `ENABLE_` | Could be `CERID_ENABLE_*` | Matches common convention without prefix |
| `CERID_STORAGE_MODE` | `CERID_` | Consistent | Correct |

**Rule:** Do not rename existing variables. For new variables, follow the patterns above.

## Current Inventory

### Secrets (required)

| Variable | Source | Default | Description |
|----------|--------|---------|-------------|
| `NEO4J_PASSWORD` | `.env` | *(none)* | Neo4j database password |
| `OPENROUTER_API_KEY` | `.env` | *(none)* | OpenRouter API key for LLM access |
| `OPENAI_API_KEY` | `.env` | *(none)* | OpenAI API key (optional provider) |
| ~~`CERID_USE_BIFROST`~~ | — | — | **Retired.** Bifrost was removed on 2026-04-17 (audit C-4); this variable is read by nothing. LLM calls go straight to OpenRouter. Only `BIFROST_TIMEOUT` survives, and only as the timeout name for verification + contextual chunking. |
| `INFERENCE_MODE` | `.env` | `auto` | Embedding provider: `auto` (detect best), `onnx-cpu`, `onnx-gpu`, `ollama`, `fastembed-sidecar` |
| `CERID_SIDECAR_PORT` | `.env` | `8889` | FastEmbed sidecar port for native GPU embeddings |

### Port Overrides (optional)

All services use sensible default ports. Override only when you have port conflicts or need custom port assignments (e.g., running multiple instances or behind a reverse proxy).

| Variable | Default | Description |
|----------|---------|-------------|
| `CERID_PORT_GUI` | `3000` | React GUI (host-side) |
| `CERID_PORT_MCP` | `8888` | MCP Server API (host-side) |
| `CERID_PORT_BIFROST` | `8080` | Bifrost LLM Gateway (host-side) |
| `CERID_PORT_NEO4J` | `7474` | Neo4j HTTP browser (host-side, bound to 127.0.0.1) |
| `CERID_PORT_NEO4J_BOLT` | `7687` | Neo4j Bolt protocol (host-side, bound to 127.0.0.1) |
| `CERID_PORT_CHROMA` | `8001` | ChromaDB (host-side, bound to 127.0.0.1) |
| `CERID_PORT_REDIS` | `6379` | Redis (host-side, bound to 127.0.0.1) |
| `CERID_PORT_TAILNET` | `8443` | Tailnet front-door hop (host-local HTTP; TLS terminated by `tailscale serve`) |

Port overrides affect the host-side port mapping only. Container-internal ports remain unchanged. The `start-cerid.sh` script exports these with defaults and uses them in preflight checks, health checks, and access URL output.

### Network & Access (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `CERID_HOST` | *(auto-detected)* | LAN IP or hostname |
| `CERID_GATEWAY` | `false` | Enable Caddy HTTPS reverse proxy |
| `CERID_TAILSCALE` | `false` | Front the suite over the tailnet via host `tailscale serve` (dedicated HTTPS port, identity-trusted, serve-only). See LAN_REMOTE_ACCESS.md |
| `CLOUDFLARE_TUNNEL_TOKEN` | *(empty)* | Enable Cloudflare Tunnel for demos |

### MCP Application Config (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `CATEGORIZE_MODE` | `smart` | Categorization tier: manual, smart, pro |
| `BIFROST_URL` | `http://localhost:8080` | **Not the retired LLM gateway** — read only by the optional `plugins/vision/plugin.py`, which talks to its own Bifrost-compatible endpoint. |
| `BIFROST_TIMEOUT` | `30.0` | LLM gateway timeout (seconds) — survives as a timeout name only; see § Secrets above. |
| `CERID_API_KEY` | *(empty)* | Server API key for MCP auth (opt-in). Sibling **clients** use `{PRODUCT}_CERID_API_KEY`. |

### Sibling consumers (not server env)

| Variable | Product | Notes |
|----------|---------|-------|
| `TRADING_CERID_URL` / `TRADING_CERID_API_KEY` | trading-agent | Aliases: `CERID_MCP_URL` / `CERID_API_KEY` |
| `ANNEAL_CERID_URL` / `ANNEAL_CERID_API_KEY` | anneal | `ANNEAL_KB_*` URL/key/client-id deprecated |
| `BOARDROOM_CERID_MCP_URL` / `BOARDROOM_CERID_API_KEY` | boardroom | Do not fall back to `CERID_API_KEY` |
| Finance `cerid_url` / `cerid_api_key` | finance | Postgres settings, AES-GCM |
| `CORS_ORIGINS` | `*` | Allowed CORS origins |
| `WATCH_FOLDER` | `~/cerid-archive` | Host-side file watcher path |
| `DATA_DIR` | `data` | Data directory for BM25/tombstones |
| `ARCHIVE_PATH` | `/archive` | Container-side archive mount |

### Feature Toggles (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `ENABLE_FEEDBACK_LOOP` | `false` | Conversation feedback loop |
| `ENABLE_HALLUCINATION_CHECK` | `true` | Hallucination detection |
| `ENABLE_MEMORY_EXTRACTION` | `true` | Memory extraction from conversations |
| `SMART_ROUTING_ENABLED` | `true` | Automatic model routing. Not an `ENABLE_` variable: Settings shows it as the `enable_model_router` toggle, which writes this setting (`ENABLE_MODEL_ROUTER` is read from no environment variable) |
| `ENABLE_EXTERNAL_VERIFICATION` | `true` | Cross-model claim verification |
| `ENABLE_AUTO_INJECT` | `false` | Auto-inject high-confidence KB results |

### Retrieval Tuning (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `CHUNKING_MODE` | `semantic` | Chunking strategy: semantic or token |
| `HYBRID_VECTOR_WEIGHT` | `0.6` | Vector search weight in hybrid retrieval |
| `HYBRID_KEYWORD_WEIGHT` | `0.4` | BM25 keyword weight in hybrid retrieval |
| `RERANK_LLM_WEIGHT` | `0.6` | LLM reranker weight |
| `RERANK_ORIGINAL_WEIGHT` | `0.4` | Original score weight after reranking |
| `EMBEDDING_MODEL` | `Snowflake/snowflake-arctic-embed-m-v1.5` | Sentence embedding model (768-dim) |
| `EMBEDDING_DIMENSIONS` | `768` | Embedding vector dimensions |
| `QUALITY_MIN_RELEVANCE_THRESHOLD` | `0.15` | Minimum relevance for results |
| `CONTEXT_BOOST_WEIGHT` | `0.08` | Conversation context alignment boost |
| `AUTO_INJECT_THRESHOLD` | `0.82` | Min relevance for auto-injection |

### Quenchforge / local GPU inference (optional)

Route LLM, embedding, and rerank calls to a local [Quenchforge](AMD_GPU_MODEL_RECOMMENDATIONS.md)
daemon (Ollama/OpenAI-compatible) instead of an external API. Each surface
opts in independently via its `*_PROVIDER` toggle.

| Variable | Default | Description |
|----------|---------|-------------|
| `INTERNAL_LLM_PROVIDER` | `openrouter` | Set to `quenchforge` to route chat/LLM calls to the local daemon |
| `EMBEDDINGS_PROVIDER` | `sidecar` | Set to `quenchforge` to route embeddings to the local daemon |
| `RERANK_PROVIDER` | `sidecar` | Set to `quenchforge` to route reranking to the local daemon |
| `QUENCHFORGE_URL` | `http://host.docker.internal:11434` | Quenchforge daemon base URL (falls back to `OLLAMA_URL`) |
| `QUENCHFORGE_EMBED_MODEL` | _(empty — required when `EMBEDDINGS_PROVIDER=quenchforge`)_ | Embedding model name the daemon serves |
| `QUENCHFORGE_RERANK_MODEL` | `bge-reranker-v2-m3` | Rerank model name the daemon serves |

> ⚠ **`QUENCHFORGE_EMBED_MODEL` has no default on purpose.** It must match
> the model your corpus was embedded with. Matching `EMBEDDING_DIMENSIONS`
> (768) is necessary but **not sufficient** — `nomic-embed-text-v1.5` and
> `Snowflake/snowflake-arctic-embed-m-v1.5` are both 768-dim but occupy
> different vector spaces; swapping one for the other without re-embedding
> silently collapses retrieval quality. The client raises rather than guess.
> Rerank is a cross-encoder score (no stored vectors), so a default is safe.
> Full model matrix: [`AMD_GPU_MODEL_RECOMMENDATIONS.md`](AMD_GPU_MODEL_RECOMMENDATIONS.md).

### Verification (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `VERIFICATION_MODEL` | `openrouter/openai/gpt-4o-mini` | Primary verification model |
| `VERIFICATION_CURRENT_EVENT_MODEL` | `openrouter/x-ai/grok-4-fast:online` | Web search model for current events |
| `EXTERNAL_VERIFY_MODEL` | `openrouter/openai/gpt-4o-mini` | Cross-model verification model |
| `EXTERNAL_VERIFY_MAX_CONCURRENT` | `5` | Max concurrent external verifications |
| `HALLUCINATION_THRESHOLD` | `0.75` | Confidence threshold for hallucination flagging |
| `HALLUCINATION_MIN_RESPONSE_LENGTH` | `50` | Min response length for verification |
| `HALLUCINATION_MAX_CLAIMS` | `10` | Max claims extracted per response |

### Schedule Overrides (optional, cron expressions)

| Variable | Default | Description |
|----------|---------|-------------|
| `SCHEDULE_RECTIFY` | `0 3 * * *` | Rectification agent (daily 3 AM) |
| `SCHEDULE_HEALTH_CHECK` | `0 */6 * * *` | Health check (every 6 hours) |
| `SCHEDULE_STALE_DETECTION` | `0 4 * * 0` | Stale artifact detection (Sunday 4 AM) |
| `SCHEDULE_STALE_DAYS` | `90` | Days before artifact is considered stale |
| `SCHEDULE_SYNC_EXPORT` | *(empty)* | Sync export cron (empty = disabled) |
| `SCHEDULE_MODEL_AUTO_UPDATE` | `0 6 * * 1` | Auto-adopt latest in-family model per role (Mon 6 AM) |

### Database URLs (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `NEO4J_URI` | `bolt://ai-companion-neo4j:7687` | Neo4j Bolt URI |
| `NEO4J_USER` | `neo4j` | Neo4j username |
| `REDIS_URL` | `redis://ai-companion-redis:6379` | Redis connection URL |
| `CHROMA_URL` | `http://ai-companion-chroma:8000` | ChromaDB server URL |

### Sync Config (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `CERID_SYNC_DIR` | `~/Dropbox/cerid-sync` | Sync directory path |
| `CERID_MACHINE_ID` | *(hostname)* | Machine identifier for sync |
| `CERID_SYNC_BACKEND` | `local` | Sync backend type |
| `CERID_STORAGE_MODE` | `extract_only` | Storage mode: extract_only or archive |
| `SCHEDULE_SYNC_EXPORT` | *(disabled)* | Cron string for the sync-export job — the only export trigger; there is no per-ingest export (RA-54) |
| `TOMBSTONE_TTL_DAYS` | `90` | Days before tombstones expire |

**Conflict strategy is not an env var.** There is no `.env` route to set the
default conflict-resolution strategy — `CERID_CONFLICT_STRATEGY` was removed
(RA-52) because nothing ever read it; the sync importer's default was a Python
literal, not the env var. Choose the strategy per-import via the sync panel
in Settings (persisted to `localStorage`) or the CLI's `--conflict-strategy`
flag (`scripts/cerid-sync.py import --conflict-strategy local_wins`).

### Paths & Storage (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `ARCHIVE_PATH` | `/archive` | Container-side archive mount |
| `WATCH_FOLDER` | `~/cerid-archive` | Host-side watcher path |
| `CERID_STORAGE_MODE` | `extract_only` | Storage mode |

### Plugin System (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `CERID_TIER` | `community` | Baseline feature tier. Normally set by license activation (Settings → Plan & Billing); operators pin it directly only for air-gapped or enterprise deployments. A license elevates above this floor, never below it. |
| `CERID_PLUGIN_DIR` | `plugins` | Plugin directory |
| `CERID_ENABLED_PLUGINS` | *(empty)* | Enabled plugin list |
| `CERID_CUSTOM_DOMAINS` | *(empty)* | JSON registering **built-in-like** custom domains (with descriptions/icons). Optional — external clients can ingest to and query **any** ad-hoc domain name without registering it here; this var is only for domains you want treated like built-ins. |

### Multi-User Auth (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `CERID_MULTI_USER` | `false` | Enable multi-user JWT authentication |
| `CERID_JWT_SECRET` | *(none)* | JWT signing secret (required when multi-user enabled) |
| `CERID_JWT_ACCESS_TTL` | `1800` | Access token TTL in seconds (30 min) |
| `CERID_JWT_REFRESH_TTL` | `604800` | Refresh token TTL in seconds (7 days) |
| `CERID_DEFAULT_TENANT` | `default` | Default tenant ID for single-tenant mode |

### Encryption (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `CERID_ENCRYPTION_KEY` | *(generated by `scripts/setup.sh` / the setup wizard when absent or empty; never overwritten)* | Read from the repo-root `.env` (compose `env_file`; the wizard writes the same file via `CERID_ENV_FILE`). Existing install with no key: generate one, add it to `.env`, restart, confirm `invariants.encryption_key.ok` on `/health` — see [`OPERATIONS.md`](OPERATIONS.md#fresh-installs-and-installs-with-no-key). Fernet key; when set, encrypts per-user API keys, the user-state sync files (`CERID_ENCRYPT_SYNC` — settings/preferences/conversations only, not the KB export bundle), and the Chroma chunk `summary` field. An unusable key with encryption requested fails startup. Full KB at-rest protection requires volume/disk encryption — see [`OPERATIONS.md`](OPERATIONS.md#field-level-encryption). |

### Memory (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `ENABLE_MEMORY_EXTRACTION` | `true` | Enable memory extraction |
| `MEMORY_RETENTION_DAYS` | `180` | Memory retention period |

### Cost Management (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `SMART_ROUTING_ENABLED` | `true` | Automatic model routing. Not an `ENABLE_` variable: Settings shows it as the `enable_model_router` toggle, which writes this setting (`ENABLE_MODEL_ROUTER` is read from no environment variable) |
| `MODEL_AUTO_UPDATE_ENABLED` | `false` | Weekly OpenRouter auto-latest. Off unless set. A weight shipping is not a reason to move the corpus. Gates the `model_auto_update` scheduled job. |
| `COST_SENSITIVITY` | `medium` | Cost sensitivity level: low, medium, high |
