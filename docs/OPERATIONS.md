# Cerid AI — Operations Guide

> **Created:** 2026-02-28 | **Updated:** 2026-03-21
> **Covers:** Startup, API key management, secrets rotation, rate limiting, branch protection, CI pipeline, Ollama, observability, plugins.

---

## Unified Docker Compose

A single root `docker-compose.yml` defines all services (Infrastructure, MCP, React GUI) in one file with `depends_on` healthchecks ensuring correct startup order.

```bash
# Start everything (preferred)
docker compose up -d

# Or use the startup script (adds LAN detection, validation, etc.)
./scripts/start-cerid.sh
```

The startup script still provides value for LAN IP detection, pre-flight validation, and post-startup reachability checks, but the underlying orchestration now uses the unified compose file.

---

## Local LLM via Ollama

Ollama enables air-gapped deployment by routing pipeline intelligence tasks to a local LLM server.

### Setup

**Option A — GUI Setup Wizard (recommended):**
1. Navigate to Settings → System → Ollama → Set Up Ollama
2. Follow install instructions (macOS/Linux)
3. Click "Continue" — Cerid auto-detects Ollama and shows model selection
4. The wizard recommends a model based on your hardware (RAM/CPU/GPU):
   - **8GB+ RAM**: Llama 3.2 3B (2GB, lightweight)
   - **16GB+ RAM**: Llama 3.1 8B (4.7GB, balanced — recommended for most)
   - **32GB+ RAM**: Phi-4 14B (9.1GB, performance)
5. Select model → wizard pulls and enables automatically

**Option B — Manual:**
```bash
# Install Ollama (macOS)
brew install ollama && open -a Ollama

# Pull a model
ollama pull llama3.1:8b

# Enable in .env:
OLLAMA_ENABLED=true
OLLAMA_URL=http://host.docker.internal:11434  # Docker-to-host bridge
OLLAMA_DEFAULT_MODEL=llama3.1:8b
INTERNAL_LLM_PROVIDER=ollama
INTERNAL_LLM_MODEL=llama3.1:8b
```

**Option C — Apple silicon, the MLX server:**
```bash
stacks/mlx-inference/install.sh --write-env .env   # picks models by memory, installs a launchd agent
./scripts/start-cerid.sh
```
It serves on the Ollama port with the Ollama API, adds tool calling and a
co-resident small model, and appends only the unset settings to `.env`. Quit
Ollama first if it holds port 11434. Manual:
[`stacks/mlx-inference/README.md`](../stacks/mlx-inference/README.md).

### Post-Setup Model Management

Change the active model at any time from Settings → System → Ollama → Change button. The model management panel shows:
- All 3 catalog models with compatibility status based on your hardware
- Any additional models you've pulled manually
- One-click "Use" for installed models, "Install & Use" for new models

### Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/ollama/chat` | POST | Streaming chat completion via local model |
| `/ollama/models` | GET | List available local models |
| `/ollama/pull` | POST | Pull a new model from Ollama registry (streaming NDJSON) |
| `/providers/ollama/status` | GET | Ollama status, models, reachability |
| `/providers/ollama/recommendations` | GET | Hardware-aware model recommendations |
| `/providers/ollama/enable` | POST | Enable Ollama (optional `{"model": "..."}` body) |
| `/providers/ollama/disable` | POST | Disable Ollama, fall back to cloud |

Ollama proxy includes a circuit breaker (5 failures → 60s open). When `OLLAMA_ENABLED=false` (default), proxy endpoints return 503.

### Verification Timeouts

Tuned for local inference speed (Ollama is slower than cloud APIs):
- `STREAMING_PER_CLAIM_TIMEOUT` — 10s per claim (default)
- Extraction timeout — 30s (internal, not env-configurable)
- `STREAMING_TOTAL_TIMEOUT` — 90s total verification deadline (default)

### Configuration

- `OLLAMA_ENABLED` — Enable/disable Ollama integration (default: `false`)
- `OLLAMA_URL` — Ollama server URL (default: `http://localhost:11434`; use `http://host.docker.internal:11434` for Docker)
- `OLLAMA_DEFAULT_MODEL` — Default model (auto-recommended if not set; fallback: `llama3.2:3b`)
- `INTERNAL_LLM_PROVIDER` — `ollama` or `openrouter` (default: `openrouter`)
- `INTERNAL_LLM_MODEL` — Model override (empty = use `OLLAMA_DEFAULT_MODEL`)

---

## Redis Configuration

Redis is configured with memory limits to prevent Docker OOM:

```
maxmemory 1gb
maxmemory-policy allkeys-lru
```

Container memory limit: 2GB. Socket timeout: 10s. Authentication via `REDIS_PASSWORD` env var.

---

## Graceful Degradation

The system automatically degrades through 5 tiers based on service health:

| Tier | Name | Condition | Capabilities |
|------|------|-----------|--------------|
| 1 | **FULL** | All services healthy | Full RAG pipeline, verification, graph traversal |
| 2 | **LITE** | Non-critical service degraded | RAG without graph traversal or advanced reranking |
| 3 | **DIRECT** | Redis-only failure | Direct LLM queries, no caching, no query history |
| 4 | **CACHED** | Multiple services degraded | Serve from cache only, no new retrievals |
| 5 | **OFFLINE** | Critical services unreachable | Static responses, health endpoint only |

Redis-only failure results in DIRECT tier (not OFFLINE), since core retrieval via ChromaDB and Neo4j remains available.

### Circuit Breakers

Circuit breakers prevent cascading failures. Registered breakers:

| Breaker | Service | Failure Threshold | Recovery Timeout |
|---------|---------|-------------------|-----------------|
| `chromadb` | ChromaDB vector store | 5 failures | 60s |
| `neo4j` | Neo4j graph database | 5 failures | 60s |
| `redis` | Redis cache | 5 failures | 60s |
| `ollama` | Ollama local LLM | 5 failures | 60s |

Client locks prevent concurrent connection attempts during recovery. States: CLOSED (healthy) -> OPEN (failing, fast-fail) -> HALF_OPEN (testing recovery).

### Health Check Endpoints

| Endpoint | Purpose |
|----------|---------|
| `GET /health` | Full health check with circuit breaker states (cached 10s) |
| `GET /health/live` | Liveness probe (always 200 unless process crashed) |
| `GET /health/ready` | Readiness probe (503 when critical deps unreachable) |
| `GET /health/status` | Degradation report with circuit breaker states, pipeline providers, per-capability flags |

---

## Observability Dashboard

The observability system collects 8 Redis time-series metrics and exposes them via API.

### Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/observability/metrics` | GET | Current metric values + sparkline data |
| `/observability/health-score` | GET | Weighted A-F health grade |

### Metrics Collected

Latency (P50/P95), LLM cost, NDCG retrieval quality, cache hit rate, verification accuracy, error rate, throughput, memory usage. All stored as Redis time-series with configurable retention.

---

## Pro Upgrade Path

Pro features (audio transcription, OCR, vision, metamorphic verification, visual workflows) can be activated via **Settings > Pro tab** using a license key or Stripe checkout. The upgrade flow is self-serve within the running application — no external portal required.

---

## Plugin Management

Plugins extend cerid-ai functionality without modifying core code.

### API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/plugins` | GET | List all plugins with status |
| `/plugins/{id}/enable` | POST | Enable a plugin |
| `/plugins/{id}/disable` | POST | Disable a plugin |
| `/plugins/scan` | POST | Scan for new plugins |

### Configuration

```bash
# In .env
CERID_TIER=community          # baseline tier floor; see docs/LICENSING.md
CERID_PLUGIN_DIR=plugins      # Plugin directory
CERID_ENABLED_PLUGINS=        # Comma-separated plugin IDs to auto-enable
```

---

## API Key Authentication

API key auth is **opt-in**. When `CERID_API_KEY` is set in `.env`, all non-exempt endpoints require the key via `X-API-Key` header. When unset, all requests pass through.

**Exempt paths:** `/health/ping`, `/health/live`, `/`. On a loopback bind only: `/health`, `/docs`, `/openapi.json`, `/redoc`, `/mcp/*` (these require the key on a LAN bind).

**LAN exposure:** by default services bind to `127.0.0.1`. To reach the service
from another machine on the network, set `CERID_LAN_MODE=true` — the start
script then binds the API and GUI to all interfaces but **requires
`CERID_API_KEY`** (it refuses to start without one) and defaults the Caddy HTTPS
gateway on. The datastores always stay on `127.0.0.1`. The start script forwards
the key to the web UI as `VITE_CERID_API_KEY` so the served client can
authenticate.

### Key Rotation

1. Generate a new key: `openssl rand -hex 32`
2. Update `CERID_API_KEY` in `.env`
3. Re-encrypt: `./scripts/env-lock.sh`
4. Restart MCP container: `./scripts/start-cerid.sh --build`
5. Update all clients using the old key

**Security notes:**
- Uses HMAC constant-time comparison (prevents timing attacks)
- Auth failures log a SHA-256 hash prefix of the client IP (not raw IP)

**File:** `src/mcp/middleware/auth.py`

---

## Secrets Management

All secrets live in `.env` (git-ignored) and are encrypted as `.env.age` (committed) using [age](https://age-encryption.org/).

### Commands

| Action | Command |
|--------|---------|
| Decrypt | `./scripts/env-unlock.sh` |
| Encrypt | `./scripts/env-lock.sh` |
| Generate age key | `age-keygen -o ~/.config/cerid/age-key.txt` |

### Key Location

- **Private key:** `~/.config/cerid/age-key.txt` (or `$CERID_AGE_KEY` env var override)
- **Public key:** Hardcoded in `scripts/env-lock.sh`

### Rotation Policy

**Rotate immediately if:**
- A secret is accidentally committed or exposed
- A team member's access is revoked
- A third-party API key is compromised

**Rotate periodically (recommended quarterly):**
- `CERID_API_KEY` — regenerate with `openssl rand -hex 32`
- `CERID_ENCRYPTION_KEY` — regenerate Fernet key (note: existing encrypted fields must be re-encrypted with the old key first)
- `NEO4J_PASSWORD` — update in `.env` and Neo4j config, restart infrastructure stack
- `OPENROUTER_API_KEY` / `OPENAI_API_KEY` — rotate via provider dashboards

**After any rotation:**
1. Update `.env` with new values
2. Run `./scripts/env-lock.sh` to re-encrypt
3. Restart affected services: `./scripts/start-cerid.sh --build`
4. Commit `.env.age`: `git add .env.age && git commit -m "chore: rotate secrets"`

---

## Multi-User Authentication

Multi-user JWT auth is **opt-in**. When enabled, all non-exempt endpoints require a Bearer token. Users register, login, and manage per-user API keys.

### Enable

```bash
# In .env
CERID_MULTI_USER=true
CERID_JWT_SECRET=$(openssl rand -hex 64)
```

Rebuild MCP after setting: `./scripts/start-cerid.sh --build`

### JWT Token Flow

1. **Register:** `POST /auth/register` → returns `access_token` + `refresh_token`
2. **Login:** `POST /auth/login` → returns `access_token` + `refresh_token`
3. **Access:** Include `Authorization: Bearer <access_token>` on all requests
4. **Refresh:** `POST /auth/refresh` with `refresh_token` → new `access_token`
5. **Logout:** `POST /auth/logout` → blacklists refresh token in Redis

### Token TTLs

| Token | Default | Env Var |
|-------|---------|---------|
| Access | 15 minutes | `CERID_JWT_ACCESS_TTL` |
| Refresh | 7 days | `CERID_JWT_REFRESH_TTL` |

### JWT Secret Rotation

1. Generate new secret: `openssl rand -hex 64`
2. Update `CERID_JWT_SECRET` in `.env`
3. Re-encrypt: `./scripts/env-lock.sh`
4. Restart MCP: `./scripts/start-cerid.sh --build`
5. **Note:** All existing tokens are immediately invalidated. Users must re-login.

### Per-User API Keys

Users can generate personal API keys via `PUT /auth/me/api-key`. Keys are encrypted with Fernet (`CERID_ENCRYPTION_KEY`) before storage in Neo4j. When multi-user is enabled, the `X-API-Key` header resolves to the owning user for rate limiting and audit logging.

### Usage Metering

Redis tracks per-user request counts with hourly buckets:
- Key pattern: `usage:{user_id}:{YYYY-MM-DD-HH}`
- Query via `GET /auth/me/usage` (returns last 24h + totals)
- TTL: 90 days auto-expiry

### Files

| File | Purpose |
|------|---------|
| `middleware/jwt_auth.py` | JWT creation/validation, Bearer extraction |
| `middleware/tenant_context.py` | ContextVar propagation (tenant_id, user_id) |
| `routers/auth.py` | 9 auth endpoints |
| `models/user.py` | User/Tenant Pydantic schemas |
| `db/neo4j/users.py` | User/Tenant Neo4j CRUD |
| `utils/usage.py` | Redis usage metering |

---

## Rate Limiting

In-memory sliding window rate limiter. Buckets are keyed on client ID
(`X-Client-ID`, default `gui`) + resolved client IP + path prefix, from
`config.settings.CONSUMER_REGISTRY`. GET requests are exempt except on
the `/admin/*` and `/observability/*` polling surfaces.

### Limits (`gui` / unknown-client default)

| Path | Max Requests | Window |
|------|-------------|--------|
| `/agent/*`, `/sdk/*` | 120 | 60 seconds |
| `/ingest*` | 10 | 60 seconds |
| `/recategorize*` | 10 | 60 seconds |
| `/setup/*`, `/admin/*` | 20 | 60 seconds |
| `/observability/*` | 120 | 60 seconds |

The `cli-ingest` consumer gets `/ingest*` 60 req/min and `/recategorize*`
30 req/min; other consumers (trading-agent, cerid-finance, webhook, …)
carry their own budgets in the registry.

### Response Headers (IETF standard)

All rate-limited responses include:
- `RateLimit-Limit` — max requests allowed
- `RateLimit-Remaining` — requests left in window
- `RateLimit-Reset` — seconds until window resets

429 responses also include `Retry-After`.

### Proxy Support

Set `TRUSTED_PROXIES` (comma-separated CIDRs) to extract real client IP from `X-Forwarded-For`. Without this, the direct peer IP is used.

Browsers reach the API through the cerid-web container's same-origin
`/api/mcp/` proxy (`VITE_MCP_URL=/api/mcp`, the LAN/gateway default). That
proxy forwards `X-Forwarded-For` and `X-Real-IP`, but the API ignores both
until `TRUSTED_PROXIES` lists the network the proxy sits on — set it to the
Docker bridge network (`TRUSTED_PROXIES=172.16.0.0/12`), or to `127.0.0.1`
when the proxy is loopback-only. Until you do, every GUI user shares one
rate-limit bucket and one redacted identity in the auth log: the `/auth/`
budget documented above as brute-force protection (5 requests / 60s) becomes
a lockout any LAN user can trigger for everyone.

`TRUSTED_PROXIES` governs `X-Forwarded-For` and nothing else. The API does not
read `X-Forwarded-Host` or `X-Forwarded-Proto`: when it decides whether a write
comes from its own origin it compares the browser's `Origin` with the `Host`
header, which the proxy forwards with its port.

The proxy adds the key only for a caller the sign-in service (`cerid-sso`)
accepts: one with a session cookie from `/__auth/login`, or one that sends
`X-API-Key` itself. Anyone else gets `401`; if the service does not answer,
`503`. With `CERID_PORTAL_PASSWORD` unset the gateway still accepts everyone,
but port 3000 does not. The GUI on localhost, `127.0.0.1` or `[::1]` is given
a `cerid_portal_local` cookie; a bare request gets `401`, and a script must
send the key itself. `start-cerid.sh` allows that only on a loopback bind.
The proxy forwards for
`localhost`, `127.0.0.1`, `[::1]`, `cerid-web` and `CERID_HOST`, and gives an
API call under any other `Host` a `421`; static files are served under any
name. The sign-in script is `stacks/sso/sso.py`.

### Known Limitations

- **In-memory only:** Rate limit state is lost on container restart. No warm-up period — limits reset to zero.
- **Single instance:** No distributed rate limiting. If running multiple MCP instances behind a load balancer, each tracks limits independently.
- **Client-ID + IP keyed:** requests sharing the same `X-Client-ID` and IP share one counter per path prefix. Unknown client IDs collapse onto the shared `_default` budget so header rotation cannot mint fresh buckets.

**File:** `src/mcp/middleware/rate_limit.py`

---

## Branch Protection

Branch protection is repository configuration, not code, so it is not checked
in. This is the exact state `main` is meant to be in, as a command rather than
a description — it is idempotent, so running it is also how you verify it.

### Two required checks, and no merge queue

`main` requires exactly two contexts:

| Context | Workflow | Covers |
|---------|----------|--------|
| `ci / all-required-gates-ran` | `ci.yml` (`ci-ok`) | every one of the 12 CI jobs — see [CONTRIBUTING.md](../CONTRIBUTING.md#ci-gates) |
| `no AI-authored commits` | `supply-chain-guard.yml` | commit-trailer and IOC scan |

The individual CI jobs are deliberately **not** required contexts. A required
context that never reports blocks the pull request forever, which is what
happens the moment a job is skipped by a path filter — so `ci-ok` aggregates
them all into one check that always reports, and fails when a gate was skipped
on a code change.

There is no merge queue: none is configured here (`rulesets` returns `[]`),
and the canonical private tree cannot have one at all — a merge queue on a
private repository requires GitHub Enterprise Cloud and this org is on GitHub
Team, where the API rejects the rule with `422 Invalid rule 'merge_queue'`. Do
not add `merge_group`-only gates on the strength of the trigger existing in
`ci.yml` — the event never fires. CI blocks on the pull request instead;
`scripts/lint-ci-gate-shape.py` enforces that.

### Apply it

```bash
gh api -X PUT repos/Cerid-AI/cerid-ai/branches/main/protection --input - <<'JSON'
{
  "required_status_checks": {
    "strict": true,
    "checks": [
      { "context": "ci / all-required-gates-ran" },
      { "context": "no AI-authored commits" }
    ]
  },
  "required_pull_request_reviews": {
    "required_approving_review_count": 0,
    "dismiss_stale_reviews": true,
    "require_code_owner_reviews": false
  },
  "enforce_admins": false,
  "restrictions": null,
  "required_linear_history": false,
  "allow_force_pushes": false,
  "allow_deletions": false,
  "required_conversation_resolution": false
}
JSON

# verify
gh api repos/Cerid-AI/cerid-ai/branches/main/protection \
  --jq '{checks: [.required_status_checks.checks[].context], strict: .required_status_checks.strict, reviews: .required_pull_request_reviews.required_approving_review_count, admins: .enforce_admins}'
gh api repos/Cerid-AI/cerid-ai/rulesets   # expected: []  (no merge queue)
```

Two settings are counter-intuitive and deliberate:

- **`required_approving_review_count: 0`.** The org has one seat, and GitHub
  does not let an author approve their own pull request. Requiring an approval
  would make every merge an admin bypass, which is a worse gate than none.
  Raise it to `1` the day a second maintainer exists.
- **`enforce_admins: false`.** `main` also takes direct pushes from the
  internal-tree mirror sync, which never opens a pull request. Enforcing
  protection on admins blocks that path entirely. This is why the heavy CI jobs
  still run on `push: main` as well as on the pull request — the sync commits
  are gated on the other side, and `ci-ok` passes `--enforce-ran` there.

---

## LAN Access (iPad / Other Devices)

Cerid AI can be accessed from any device on your local network (iPad, phone, second computer).

### Automatic Setup

The startup script auto-detects your LAN IP:

```bash
./scripts/start-cerid.sh
# Output: [net] CERID_HOST=192.168.1.42
# ...
# === LAN Access (iPad / other devices) ===
# React GUI: http://192.168.1.42:3000
# MCP API:   http://192.168.1.42:8888
```

### Manual Override

Set `CERID_HOST` in `.env` or export it before starting:

```bash
export CERID_HOST=192.168.1.42
./scripts/start-cerid.sh
```

### How It Works

1. `start-cerid.sh` detects the LAN IP via `ipconfig getifaddr en0` (macOS) or `ip addr` (Linux)
2. With `CERID_LAN_MODE=true`, binds the MCP API and GUI to `0.0.0.0` (otherwise `127.0.0.1`)
3. Exports `VITE_MCP_URL=/api/mcp` in every mode; the web container's `docker-entrypoint.sh` writes it into `/env-config.js`
4. The React GUI calls the API same-origin through the nginx `/api/mcp/` proxy, which injects `X-API-Key` server-side once the caller has signed in (`CERID_PORTAL_PASSWORD`, required in LAN mode)

### CORS Configuration

MCP server defaults to
`CORS_ORIGINS=http://localhost:3000,http://localhost:5173,http://localhost:8888`.
The list decides two things: which origins a browser may read responses from,
and which origins may send a write (`POST`, `PUT`, `PATCH`, `DELETE`). For
writes the server's own host and port are always allowed, so the GUI on
`http://192.168.1.42:3000` needs no entry. Add an origin only when a page
served from somewhere else must call the API:

```bash
# In .env
CORS_ORIGINS=http://localhost:3000,https://tools.example.internal
```

### Troubleshooting

- **iPad can't connect:** Ensure both devices are on the same WiFi network. Check macOS firewall allows ports 3000 and 8888.
- **The app loads but API calls answer 421:** the address in the browser is not `CERID_HOST`. Set `CERID_HOST` to the name or IP you use.
- **MCP API errors on iPad:** Verify `CERID_LAN_MODE=true` and that `/env-config.js` (served by cerid-web) shows `VITE_MCP_URL: "/api/mcp"`.
- **After IP change:** Re-run `./scripts/start-cerid.sh` — it re-detects the IP and regenerates the config.

---

## Caddy Reverse Proxy (Local HTTPS)

For HTTPS access on your local network (required by some iOS features):

```bash
# Set in .env
CERID_GATEWAY=true

# Start stack (Caddy starts as step [6/6])
./scripts/start-cerid.sh
```

Access via `https://<hostname>.local` (Bonjour/mDNS). Caddy uses `tls internal` for automatic self-signed certificates.

**Files:** `stacks/gateway/docker-compose.yml`, `stacks/gateway/Caddyfile`

---

## Cloudflare Tunnel (Public Demos)

For sharing Cerid AI publicly without port forwarding:

```bash
# Set in .env
CLOUDFLARE_TUNNEL_TOKEN=<your-tunnel-token>

# Start stack (tunnel starts as step [7/7])
./scripts/start-cerid.sh
```

Access via your Cloudflare tunnel hostname. Configure email-based OTP access policies in the Cloudflare Zero Trust dashboard for security.

**Files:** `stacks/tunnel/docker-compose.yml`

---

## CI Pipeline Reference

**Trigger:** Push to `main` + pull requests
**File:** `.github/workflows/ci.yml`

### Tool Versions (pinned in CI)

| Tool | Version | Used In |
|------|---------|---------|
| Ruff | 0.15.4 | `lint` job |
| Bandit | 1.9.4 | `security` job |
| pip-audit | 2.10.0 | `security` job |
| pip-tools (pip-compile) | 7.5.3 | `lock-sync` job |
| Python | 3.11 | All Python jobs |
| Node.js | 22 (from `.nvmrc`) | `frontend` job |

---

## Feature Visibility Checklist

All features below are present in the codebase. Some require environment variables or runtime conditions to activate.

### Always Active (no env var needed)

| Feature | Phase | Description |
|---------|-------|-------------|
| Inline verification markup | 29 | Colored highlights, footnote markers, ClaimOverlay popovers on verified claims |
| 15 MD component overrides | 29 | Custom renderers for code, tables, links, headings, blockquotes, etc. |
| CollapsibleCodeBlock | 29 | Code blocks collapse when >15 lines |
| MessageTOC | 29 | Table of contents for long responses (>3 headings) |
| Drag-drop ingestion | 28 | Drop files on KB pane or chat input |
| Right-click context menus | 28 | Context actions on toolbar icons |
| Search tuning sliders | 28 | Adjustable weights in Settings |
| iPad/tablet responsive | 27 | Sidebar auto-collapse, bottom sheet KB, touch targets |
| Cross-encoder reranking | 32 | ONNX model, 3 modes (cross_encoder / hybrid / disabled) |
| Streaming verification | 29 | SSE-based claim verification with status bar |
| KB context injection | 28 | Select artifacts → inject into chat context |
| Verification status bar tooltips | 34 | Hover explanations for all metrics |
| KB method badge | 34 | Cyan "kb" badge on KB-verified claims |
| Source injection tooltip | 34 | Hover to see injected source names |
| KB Management GUI | 34 | Rebuild indexes, rescore, regen summaries, clear domains |
| Tag Manager | 34 | Merge/browse tags from Knowledge pane |

### Opt-In Features (env var required)

| Feature | Env Var | Default | Description |
|---------|---------|---------|-------------|
| Self-RAG validation | `ENABLE_SELF_RAG` | `true` | Iterative retrieval refinement for weak claims |
| Hallucination check | `ENABLE_HALLUCINATION_CHECK` | `true` | Post-response fact verification against KB |
| Feedback loop | `ENABLE_FEEDBACK_LOOP` | `false` | Save AI responses back to KB |
| Memory extraction | `ENABLE_MEMORY_EXTRACTION` | `true` | Extract facts/preferences from conversations |
| Contextual chunking | `ENABLE_CONTEXTUAL_CHUNKS` | `false` | LLM-generated situational summaries on chunks |
| Auto KB inject | `ENABLE_AUTO_INJECT` | `false` | Auto-inject relevant KB context into queries |
| Model router | `ENABLE_MODEL_ROUTER` | `false` | Smart model selection (recommend/auto modes) |
| Multi-user auth | `CERID_MULTI_USER` | `false` | JWT auth, tenant context, per-user API keys |
| API key auth | `CERID_API_KEY` | (unset) | X-API-Key header auth when set |

> **Note:** encryption has no `ENABLE_` toggle. Field-level Fernet encryption
> is on exactly when `CERID_ENCRYPTION_KEY` is set, and `GET /settings`
> reports that state as `enable_encryption`. See "Field-level encryption" below.

### Field-level encryption

Field-level Fernet encryption (`src/mcp/utils/encryption.py`) is opt-in via
`CERID_ENCRYPTION_KEY` — absent key, every encrypt/decrypt call is a no-op
and behavior is byte-identical to encryption being "off". When a key is
set, it covers exactly:

- Per-user API keys (stored in Neo4j, `PUT /auth/me/api-key`).
- User-state sync files — the settings, preferences and conversation JSON
  written by `app/sync/user_state.py` — via `CERID_ENCRYPT_SYNC`.
- The Chroma per-chunk `summary` metadata field (`CHROMA_ENCRYPTED_FIELDS`)
  — display-only chunk metadata with no query/filter targeting it.

`CERID_ENCRYPT_SYNC` does **not** cover the knowledge-base bundle. The
exporter (`app/sync/export.py`) writes artifact filenames and summaries,
full chunk text and embeddings, the entity graph, memories and the audit log
to the sync directory as plaintext JSONL. If that directory is a cloud-synced
folder, the KB leaves the machine in cleartext unless you encrypt the volume
itself (see "Full at-rest encryption" below).

Requesting sync encryption without a usable key is refused at startup: when
`CERID_ENCRYPT_SYNC` is on, or `CERID_ENCRYPTION_KEY` is set to something
Fernet cannot load, the process raises `ConfigError` and exits rather than
writing cleartext while reporting encryption as enabled.

#### Fresh installs and installs with no key

`scripts/setup.sh` and the setup wizard (`POST /setup/configure`) generate a
Fernet key into `.env` when `CERID_ENCRYPTION_KEY` is absent or empty. They
never overwrite, rotate or reformat an existing non-empty value, and a second
run changes nothing. The wizard writes the file only; the key takes effect at
the next restart. Running the wizard's configure on an install with no key
writes a new key to `.env` that takes effect at the next restart, and that key
must be backed up because losing it makes encrypted values unreadable. (`.env` is the file `docker-compose.yml` reads via
`env_file` and the file the wizard writes via `CERID_ENV_FILE=/host-env/.env`,
which is the same `./.env` bind-mounted.)

An install created before this has no key and runs with encryption off. The
server logs a startup WARNING naming `CERID_ENCRYPTION_KEY`, and `GET /health`
reports `invariants.encryption_key` with `ok: false` and `state` `absent`. That
invariant does **not** lower the overall `status` and does not return 503
(encryption is opt-in, and a restart cannot supply a key).

A key that is set but malformed is different: `config/settings.py` turns sync
encryption on whenever a key is set and raises `ConfigError` at import when no
usable encryptor can be built, so the server stops at startup and `/health`
never serves that state. The invariant's `malformed` state is only what a test,
or a process that loaded the config without that hard fail, would see.

To turn encryption on for an existing install:

1. Generate a key: `python3 src/mcp/utils/encryption_key.py generate`
   (standard library only), or the `cryptography` one-liner in the error text.
2. Put it in the env file the stack reads, the repo-root `.env`:
   `CERID_ENCRYPTION_KEY=<the key>` (or run
   `python3 src/mcp/utils/encryption_key.py ensure-env .env`, which fills it
   in only if absent/empty). If you keep `.env.age`, run `scripts/env-lock.sh`
   afterwards so the encrypted copy carries the key.
3. Restart the stack (`./scripts/start-cerid.sh`).
4. Confirm `GET /health` shows `invariants.encryption_key.ok: true`.
5. Back the key up separately. Losing it makes ciphertext unreadable.

What happens to data already stored in plaintext once a key is set (no
migration is performed, and there is no re-encrypt endpoint):

- `decrypt` returns any value without the `enc:v1:` prefix unchanged
  (`utils/encryption.py`, `FieldEncryptor.decrypt`), so old plaintext keeps
  reading correctly.
- Chroma chunk `summary` fields: stay plaintext until that document is
  re-ingested (the ingest path encrypts on write, `ingestion.py`
  `_encrypt_chroma_metadata`).
- Per-user API keys in Neo4j: stay plaintext until the user saves the key
  again with `PUT /auth/me/api-key`.
- User-state sync files (settings, preferences, conversations): rewritten
  encrypted on the next save of that file (`app/sync/user_state.py`
  read-decrypt/modify/write-encrypt); untouched files stay plaintext. The KB
  export bundle is never field-encrypted.
- Conversely, never remove or change the key afterwards: values already
  written as `enc:v1:` cannot be decrypted with another key.

It deliberately does **not** cover Neo4j or Redis fields
(`NEO4J_ENCRYPTED_FIELDS` / `REDIS_ENCRYPTED_FIELDS` are both empty lists).
Fernet ciphertext is non-deterministic, so encrypting a field that's
queried by value — Neo4j `filename`/`summary`/`keywords` (exact-match
dedup, indexed lookups, `STARTS/ENDS/CONTAINS`), or Redis `filename`/
`domain` (parsed and grouped by audit analytics) — would silently break
search, dedup, and analytics. Those stores keep those fields in cleartext
by design.

#### Full at-rest encryption

Because the graph and cache stores intentionally hold cleartext fields,
field-level encryption alone does not give full at-rest coverage. For
complete at-rest protection, encrypt the underlying storage instead of (or
in addition to) individual fields:

- Encrypt the Docker volumes backing Neo4j, Redis, and ChromaDB (e.g. a
  LUKS-encrypted volume group on Linux hosts, or an encrypted APFS volume
  via FileVault on macOS).
- On managed infrastructure, use the provider's encrypted-volume option
  (e.g. encrypted EBS on AWS).
- This is independent of `CERID_ENCRYPTION_KEY` and is the recommended
  baseline for any deployment handling sensitive content.

### Retrieval Tuning (env vars with defaults)

| Setting | Env Var | Default | Description |
|---------|---------|---------|-------------|
| Rerank mode | `RERANK_MODE` | `cross_encoder` | `cross_encoder` / `hybrid` / `disabled` |
| Vector weight | `HYBRID_VECTOR_WEIGHT` | `0.6` | Weight for vector similarity in hybrid search |
| Keyword weight | `HYBRID_KEYWORD_WEIGHT` | `0.4` | Weight for BM25 in hybrid search |
| Chunking mode | `CHUNKING_MODE` | `semantic` | `semantic` or `token` |

### Runtime Conditions

Some features only appear under specific conditions:

- **Inline verification markup**: Only visible after verification streaming completes. Requires a response with verifiable claims.
- **MessageTOC**: Only shown for responses with 3+ markdown headings.
- **CollapsibleCodeBlock**: Only triggers for code blocks with 15+ lines.
- **Model router banner**: Only shown when `ENABLE_MODEL_ROUTER=true` and routing mode is "recommend".
- **Verification re-runs**: Cached results persist across tab switches.

---

### Known CVE Ignores

Each list lives in one place, with a rationale and a re-eval date per entry
(`scripts/lint-suppression-expiry.py` fails on an expired one):

- **pip-audit:** the `IGNORES` array in `scripts/audit-python-deps.sh`, applied
  to both the pinned `src/mcp/requirements.lock` and a fresh resolution of
  `requirements.txt`.
- **Trivy:** the `trivyignore` heredoc in `scripts/ci/docker-gate.sh`. Empty as
  of 2026-10-01; unfixed OS findings are dropped by `--ignore-unfixed`, not
  listed.

---

## macOS Docker virtiofs Known Issue

**Symptom:** `[Errno 35] Resource deadlock avoided` during sync, ingestion, or file watching.

**Cause:** Docker Desktop for Mac uses the virtiofs filesystem for bind mounts. Concurrent file access from multiple processes (Dropbox sync, file watcher, manual uploads) across the host/container boundary can trigger `EDEADLK` (errno 35).

**Mitigations built into Cerid:**

1. **Automatic retry** — File parsing in the ingestion pipeline uses `@virtiofs_retry()` (3 attempts, exponential backoff: 0.5s → 1s → 2s).
2. **Friendly errors** — Sync status catches errno 35 and returns a user-facing message instead of a raw stack trace.
3. **Workaround** — Avoid running Dropbox sync + file watcher + manual uploads simultaneously. If you see persistent deadlocks, pause Dropbox sync during bulk ingestion.
