# Beta test harness

`./tests/beta/run.sh` orchestrates the Docker-stack test tiers (smoke,
functional, integration, performance, security, browser E2E, eval — see
the usage comment at the top of `run.sh`).

## Which stack: `BETA_TARGET`

Every tier reads the stack it tests from `lib/target.sh` (shell) or
`lib/target.py` (the conftests) — nothing else in this tree keeps a port, a
docker network or a container name. `./tests/beta/run.sh --help` prints the
same variables and the defaults below.

| `BETA_TARGET` | Stack | MCP / GUI (host) | Network | Containers |
|---|---|---|---|---|
| `live` (default) | personal, `scripts/start-cerid.sh` | `http://localhost:8888` / `http://localhost:3000` | `llm-network` | `ai-companion-mcp`, …, `cerid-web` |
| `isolated` | sandbox overlay, `scripts/start-sandbox.sh` | `http://localhost:8898` / `http://localhost:3010` | `cerid-sandbox-llm-network` | `ai-companion-mcp-sandbox`, …, `cerid-web-sandbox` |

```bash
./tests/beta/run.sh --smoke                       # the live stack
BETA_TARGET=isolated ./tests/beta/run.sh --smoke  # the sandbox stack
```

### Variables

Unset, or set equal to the default for the selected `BETA_TARGET`, is not an
override. `run.sh` exports the resolved values and each tier sources the
resolver again; that second source must not look like a new override.

| Variable | Default | What it sets |
|---|---|---|
| `BETA_TARGET` | `live` | `live` or `isolated`. `isolated` is always an override. |
| `BETA_CONTAINER_PREFIX` | `ai-companion` | `${PREFIX}-mcp`, `-neo4j`, `-chroma`, `-redis`, plus the suffix (`""` or `-sandbox`). |
| `BETA_WEB_PREFIX` | `cerid-web` | Web container `${BETA_WEB_PREFIX}${SUFFIX}`. Does not follow `BETA_CONTAINER_PREFIX` — the personal stack's web container is not an `ai-companion` name. |
| `BETA_WEB_CONTAINER` | (derived) | When set, replaces the web name above. |
| `BETA_DOCKER_NETWORK` | `llm-network` / `cerid-sandbox-llm-network` | Network the MCP container is attached to. |
| `BETA_MCP_URL` | `http://localhost:${BETA_MCP_PORT}` | Host API base. |
| `BETA_GUI_BASE` | `http://localhost:${BETA_GUI_PORT}` | Host GUI base. `BETA_GUI_URL` is an alias: if only `BETA_GUI_URL` is set, it is the base; if both are set, `BETA_GUI_BASE` wins and `BETA_GUI_URL` is exported equal to it. |
| `BETA_MCP_BASE` | `http://ai-companion-mcp:8888` | In-network URL the docker tiers use. |
| `CERID_PORT_MCP` | `8888` / `8898` | Host MCP port. |
| `CERID_PORT_GUI` | `3000` / `3010` | Host GUI port. |
| `CERID_PORT_NEO4J` | `7474` / `7484` | Host Neo4j port. |
| `CERID_PORT_CHROMA` | `8001` / `8011` | Host Chroma port. |
| `CERID_PORT_REDIS` | `6379` / `6389` | Host Redis port. |

Derived, not inputs: `BETA_CONTAINER_SUFFIX`, the four service container
names, `BETA_CHROMA_URL`, `BETA_NEO4J_URL`, `BETA_START_HINT`,
`COMPOSE_PROJECT_NAME` (`cerid-sandbox` when isolated, otherwise untouched),
and `BETA_ON_LIVE_STACK`.

`BETA_ON_LIVE_STACK` is `1` only when no override is set (the pure live
stack). It is `0` for `BETA_TARGET=isolated` and for any real override.
`smoke.sh` runs `scripts/validate-env.sh` only when it is `1`, because that
script probes the live stack by its own container names.

`BETA_MCP_BASE` stays `http://ai-companion-mcp:8888` on every stack. Each
overlay aliases its own MCP container as `ai-companion-mcp` on its own
bridge, and the container port does not move. That alias reaches the
personal stack only when `BETA_DOCKER_NETWORK` is `llm-network`. On any
other network it is the sandbox's MCP.

### Fail-closed

When any override is set and a resolved value would still reach the personal
stack, both resolvers stop. The error names each variable and the value:

- a host URL (`BETA_MCP_URL`, `BETA_GUI_BASE` / `BETA_GUI_URL`,
  `BETA_CHROMA_URL`, `BETA_NEO4J_URL`) whose origin is `localhost` or
  `127.0.0.1` on port `8888` or `3000` (`http` or `https`, any case, with or
  without a path)
- a container name equal to `ai-companion-mcp`, `ai-companion-neo4j`,
  `ai-companion-chroma`, `ai-companion-redis`, or `cerid-web`
- `BETA_DOCKER_NETWORK` equal to `llm-network`

The in-network alias is allowed when the network is not `llm-network`. It is
named in the same error when an override leaves the network on
`llm-network`, because on that bridge the alias is the personal stack's MCP.

A half-override is the usual mistake: `BETA_DOCKER_NETWORK` pointed at a
sandbox bridge while the host URLs and container names are still the live
ones, or `BETA_TARGET=isolated` with the network forced back to
`llm-network`. The pure live defaults are not an override, so a normal
`./tests/beta/run.sh` still reaches the personal stack.

`scripts/tests/test_beta_target.py` holds the two resolvers to the same
values, including the text of a refusal, and fails on any literal port or
`ai-companion-*` service name elsewhere under `tests/beta`.
`scripts/tests/test_beta_sandbox_reach.py` runs `run.sh`, `smoke.sh`,
`performance.sh` and `security.sh` with sandbox overrides and no docker
daemon: stand-ins for `docker`, `curl`, `npx`, `npm` and `python3` log every
argument, and the log must not contain `8888`, `3000`, or a live container
name. Both files are collected by `pytest scripts/tests/`, which the `test`
job runs via `scripts/ci/test.sh`.

## Desktop smoke (packaged app)

`--desktop` is a separate, opt-in tier: a first-run smoke of the
**packaged** macOS app (`/Applications/Cerid AI.app`, or `$CERID_APP` to
point at another build), driven over the Chrome DevTools Protocol rather
than a dev server. It is not part of the Docker-stack tiers and not run
by `--full`.

```bash
./tests/beta/run.sh --desktop            # smoke the installed app
./tests/beta/run.sh --desktop --reset    # also wipe this Mac's saved
                                          # connection and setup-complete
                                          # state first, to force the
                                          # first-run flow
```

Equivalently: `./tests/beta/desktop-smoke.sh [--reset]`.

**Needs:**
- Cerid AI.app installed (or `$CERID_APP` pointing at a build).
- The personal stack reachable at `http://localhost:8888`.
- `CERID_API_KEY` set in the environment or in the repo's `.env`.

**What it does:** launches the app with `--remote-debugging-port=9222`,
drives it through first-run (typing the key from `.env`, testing and
saving the connection, checking the macOS-permissions step, sending one
chat message), quits and relaunches it to confirm the setup persisted,
then deletes the one conversation it created and quits the app. Each
check prints a `PASS`/`FAIL`/`SKIP <name>` line. If the Mac was already
set up when the run started, the script says so and skips the checks
that would otherwise re-run first-run against a real, already-configured
install — pass `--reset` to force a clean first-run instead (it removes
`connection.json`, `secrets/`, and `Local Storage` — the last of which
holds the "already set up" flag, independent of the connection itself).

App and check logs land under `tests/beta/reports/` (gitignored).

The parts of the smoke that need no packaged app — argument handling, the
app-absent failure, and the ordering that keeps `--reset` away from real state
when the app is missing — are pinned by
`tests/beta/desktop/smoke-args.test.sh`, which runs anywhere:

```bash
bash tests/beta/desktop/smoke-args.test.sh
```

## Smoke tests

`smoke.sh` is the P0 gate for `run.sh` — it must pass before any other tier
runs. Each check is host-side (no container exec beyond `docker inspect` /
`docker exec`) and writes one line to `reports/smoke.results`.

| ID | Checks |
|----|--------|
| S-01 | Docker containers running (`ai-companion-mcp`, `ai-companion-neo4j`, `ai-companion-chroma`, `ai-companion-redis`) |
| S-02 | MCP `/health` returns `status: healthy` |
| S-03 | ChromaDB v2 heartbeat |
| S-04 | Neo4j HTTP reachable |
| S-05 | Redis ping |
| S-06 | Frontend reachable |
| S-07 | MCP `/collections` endpoint |
| S-08 | `scripts/validate-env.sh --quick` (containers, configured sidecar, rerank provider, embedding pair) |
| S-09 | Gateway `/api/bifrost/*` returns 404 |

S-08 runs that `--quick` probe. Besides container health it checks a configured
sidecar `GET /health`, the configured rerank provider, and that `EMBEDDING_MODEL`
matches `EMBEDDINGS_PROVIDER` (and `QUENCHFORGE_EMBED_MODEL` when the provider
is quenchforge). The Ollama probe only checks that `OLLAMA_URL` answers `/api/tags`.

## S-09: Bifrost route removed

`stacks/gateway/Caddyfile` used to proxy `/api/bifrost/*` to a `bifrost`
service that no compose file has defined since 2026-04-17 — every request
502'd against a dead upstream. The block is gone from the Caddyfile.
Unknown API paths return 404 at the gateway: a `handle /api/*` block after
every specific `/api/...` handle answers unmatched `/api/*` paths with 404
before Caddy's routing reaches the SPA catch-all, so `/api/bifrost/*` (and
any other unrecognized `/api/*` path) no longer falls through to `cerid-web`'s
`index.html`.

The check:

- Skips with a reason when the `cerid-gateway` container isn't running.
- Otherwise sends `GET https://127.0.0.1:443/api/bifrost/x` with `-k` (the
  gateway's public site uses Caddy's self-signed `local_certs`) and an
  `X-API-Key` header (clears the gateway's SSO `forward_auth`, same as any
  programmatic client — see `stacks/sso/sso.py`), asserting **404**.
- Reads `CERID_API_KEY` from the shell, falling back to the repo `.env`,
  same convention as `REDIS_PASSWORD` above it in `smoke.sh`.

This check only turns green once `cerid-gateway` is restarted onto the
edited Caddyfile — see the task report for the current (old-Caddyfile) run.

## Compose project targeting

`tests/beta/lib/assert.sh` — the shared lib every tier sources — exports
`COMPOSE_PROJECT_NAME` once, derived from the main checkout's directory name
via `git rev-parse --git-common-dir`, not the caller's cwd. Every `docker
compose` call in `tests/beta/*.sh` (currently S-01's `docker compose ps` in
`smoke.sh`) inherits it, so the harness finds the running stack's containers
even when it's invoked from a worktree whose own basename compose would
otherwise default to.

`tests/beta/test_compose_project.sh` proves this: it creates a throwaway
worktree with `git worktree add`, runs S-01 from inside it, asserts PASS,
and removes the worktree with `git worktree remove` afterward.
