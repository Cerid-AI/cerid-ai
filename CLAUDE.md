# Cerid AI (public repository)

The software a person runs on their own machine: a self-hosted, privacy-first AI knowledge companion. It is not a store and not a product roadmap; cerid.ai does not sell a subscription or issue a license key. A note about the work goes to hello@cerid.ai.

<!-- estate-core:begin -->
## Estate core

Shared by every repository and by both Claude Code and Grok Build. Anneal workers see only this repository's `CLAUDE.md`, so these rules are repeated here on purpose.

- **Purpose.** Development here serves one household and one operator, not a market. Each repository owns its own facts. Read the owner; do not copy its data or grow a second copy of its job. If a change serves no owner's purpose, stop and say so.
- Operator rulings: ~/dotfiles/docs/rulings is authoritative; cite a ruling by id, never restate it.
- **Act, inside authority.** Solve for yes: find the route and take it, and when none exists, name the missing tool, grant or decision. When something is broken, repair it with the access you hold, verify, and escalate once with what you tried. Ask first only for money, an outward send (mail, a post, a publish, a reply to someone outside the estate, a push or merge to a remote outside the delivery rule below), a destructive or irreversible act, personal data leaving the machine, or a house or git write outside the grant you were given.
- **No AI attribution** in commits, PR titles or bodies, issue comments, code comments, or committed files: no `Co-Authored-By` trailer, no "generated with" line. Naming a path such as `CLAUDE.md` or `.claude/` is ordinary subject matter.
- **Delivery.** Work is not done until it is committed. Commit verified work without asking, staging only the files the task changed. Batch a loop or poll into one commit. Anneal's supervisor, not the operator, settles a comment on an estate commit or pull request, a merge to main of an approved plan's work, and a push of an approved feature (ruling 2026-12-12). Any other push or merge to a remote, any push from a session the operator drives, and any reply to an outside contributor need the operator's yes. Push only through the repository's push path, never with `--no-verify`.
- **Verify.** Read code before describing it; grep before trusting a remembered path or flag. Run this repository's checks before calling work done, and say so plainly when there are none. A failing check is reported as failing. A push path judges only the code being pushed (lint, types, hermetic tests, dependency audits). A check that reads live data, a running service or feed freshness runs on a schedule and surfaces as an attention or Deck row; it never gates a push.
- **Scope.** Change what the task needs. A bug fix touches the bug; a refactor removes the root duplication. No drive-by cleanup, speculative abstraction, back-compat shim, or comment that narrates a change.
- **Inference ladder.** Script first, then the local model server on `:11434` (roles small, default, heavy), then a subscription model. Always send `num_predict` and treat `done_reason: "length"` as a failure. Escalate a local result only on a failed mechanical check (schema, test, empty or truncated output), never on the model's own say-so. Security judgements, final review verdicts and shipped code stay with the subscription model.
- **Corrections become mechanisms.** Fix the cause in code, then guard it with a test or hook, then skill text. A rule worth keeping is one line in this file. `tasks/lessons.md` is a short inbox, not a journal.
- **Task files.** `tasks/todo.md` holds open work only, as `- [ ]` lines (the Hub counts them). Delete finished items, since git keeps the history, and never log loop iterations there.
<!-- estate-core:end -->

## Project overview

RAG-powered retrieval, agents, and an extensible SDK. Licensed FSL-1.1-ALv2 (source-available, becomes Apache-2.0 at two years); the SDKs and client integrations are Apache-2.0 and the plugin trees are BUSL-1.1. The per-path table is in [`CONTRIBUTING.md`](CONTRIBUTING.md#license).

Changes: [`CHANGELOG.md`](CHANGELOG.md) · Docs: [`docs/`](docs/) · SDK: [`docs/SDK_GUIDE.md`](docs/SDK_GUIDE.md) · Conventions: [`docs/CONVENTIONS.md`](docs/CONVENTIONS.md). The version is in `pyproject.toml`.

## Quick start

```bash
cp .env.example .env                        # configure (set OPENROUTER_API_KEY)
./scripts/start-cerid.sh                    # start stack
./scripts/start-cerid.sh --build            # rebuild after code changes
curl http://localhost:8888/health           # verify
```

`--force` bypasses the pre-flight checks, `--legacy` uses the older four-step compose startup, and `--reclaim` takes over container names held by a foreign project directory.

## Architecture

| Service | Port | Path | Notes |
|---------|------|------|-------|
| MCP Server (API) | 8888 | `src/mcp/` | |
| React GUI | 3000 | `src/web/` | container serves on 80 |
| ChromaDB | 8001 | `stacks/infrastructure/` | container 8000 |
| Neo4j | 7474 / 7687 | `stacks/infrastructure/` | HTTP / Bolt |
| Redis | 6379 | `stacks/infrastructure/` | |
| Ollama | 11434 | — | `ollama` compose profile only |
| SearXNG | 8080 | — | `searxng` compose profile only |

Every published port binds `127.0.0.1` by default; `CERID_BIND_ADDR` widens that, deliberately and never by accident. Each port is overridable (`CERID_PORT_MCP`, `CERID_PORT_GUI`, …).

Chat and smart-router traffic goes straight from `core/utils/llm_client.py` to OpenRouter. There is no proxy layer.

## Key patterns

| Concern | Pattern | Location |
|---------|---------|----------|
| Error handling | `@handle_errors()` | `utils/error_handler.py` |
| Feature gating | `@require_feature()` | `config/features.py` |
| Circuit breakers | `circuit_breaker(name)` | `core/utils/circuit_breaker.py` |
| Graceful degradation | `DegradationManager` | `utils/degradation.py` |
| Inference detection | `detect_embedding_provider()` | `utils/inference_config.py` |
| Stage classification | `INTERACTIVE_STAGES`, `is_background_stage()` | `config/stage_profiles.py` |
| NLI entailment | `nli_entailment()` | `core/utils/nli.py` |
| Swallowed-error observability | `log_swallowed_error(module, exc)` | `core/utils/swallowed.py` |

Rules:
- Typed errors only (`CeridError` subclasses). No `raise HTTPException` in business logic.
- `@require_feature()` is the only tier gate. No inline tier checks.
- Constants live in `config/constants.py`. No magic numbers.
- Every `except` logs and degrades, or raises a typed error.
- The HTTP client is `httpx` everywhere; `requests` is not a dependency.

## Local inference: tier, profile, priority

Three separate mechanisms. They are easy to conflate and they answer different questions.

**Tier: what hardware is here.** `detect_embedding_provider()` picks the embedding and rerank backend at startup:

| Tier | Provider | When |
|------|----------|------|
| Optimal | `fastembed-sidecar` or `onnx-gpu` | GPU available (Metal/CUDA/ROCm) |
| Good | `ollama` or CPU sidecar | Ollama running or native sidecar without GPU |
| Degraded | `onnx-cpu` | Docker CPU (default) |

```bash
curl http://localhost:8888/health | jq .inference     # check tier
bash scripts/install-sidecar.sh                        # install GPU sidecar
python scripts/cerid-sidecar.py                        # run sidecar (outside Docker)
```

**Profile: what routing defaults suit that hardware.** `CERID_ENVIRONMENT_PROFILE` is `cloud-first`, `hybrid`, or `local-only` (`config/environment_profiles.py`, documented in [`docs/ENVIRONMENT_PROFILES.md`](docs/ENVIRONMENT_PROFILES.md)). An operator-pinned value always wins over the profile's default. Without a cloud key, or under Private Mode L1 and above, the profile degrades to `local-only`, at settings load and again at call time, because the key can go away between the two. `INTERNAL_LLM_MODEL_BACKGROUND` names a smaller model for background stages.

**Priority: who gets the local model first.** `_PriorityGate` (`core/utils/internal_llm.py`) admits interactive stages (chat, memory extraction, claim extraction, MCP tools) ahead of ingest, streaming included. The interactive and background lists derive from one classification in `config/stage_profiles.py`, so they cannot drift apart.

A boot-time probe (`probe_local_throughput`, `utils/inference_config.py`) measures the local chat model's real prompt and generation rates and derives the per-function expectations shown in the setup wizard and Settings → System. It is retaken on every recheck, and a probe taken under load never overwrites a quiet one.

On a Mac with an AMD discrete GPU (where stock Ollama stays CPU-bound), use [quenchforge](https://github.com/Cerid-AI/quenchforge), an Ollama- and OpenAI-compatible inference server tuned for that hardware: `brew install cerid-ai/tap/quenchforge`. Cerid talks to it on the standard `:11434` port with no configuration changes.

On an Apple-silicon Mac, `stacks/mlx-inference/install.sh --write-env .env` installs the MLX server: the same Ollama and OpenAI APIs on `:11434`, models picked by memory, tool calling, and a launchd agent. Manual: [`stacks/mlx-inference/README.md`](stacks/mlx-inference/README.md).

## Dependencies

Direct runtime dependencies are in `src/mcp/requirements.txt`. Each pin carries a comment saying why it sits where it does (CVE floor, license constraint, API break); preserve that comment when you move a pin. Lock files are generated: edit `requirements.txt`, then `make lock-python`.

Optional extras (not installed by default):
```bash
pip install pytesseract Pillow    # OCR plugin (+ apt install tesseract-ocr)
pip install bcrypt PyJWT          # Multi-user JWT auth (CERID_MULTI_USER=true)
```

Protected dependencies, which look removable and are not:
- `langgraph`: the real conditional routing graph in `app/agents/triage.py`, not a wrapper
- `pandas`: CSV enrichment in `app/parsers/structured.py` (auto-delimiter, encoding fallback, `df.describe()`)
- `react-syntax-highlighter`: PrismLight with the registered language set (~200KB runtime chunk)

## SDK, MCP tools, plugins

- **SDK (`/sdk/v1`).** See [`docs/SDK_GUIDE.md`](docs/SDK_GUIDE.md). The contract is [`docs/openapi-sdk-v1.json`](docs/openapi-sdk-v1.json), generated by `scripts/gen_sdk_openapi.py` and re-checked by `make drift-check`. The wire version lives in `src/mcp/app/routers/sdk_version.py`. The client libraries wrap the routes except voice-note upload and the webhook receiver, which stay HTTP-only.
- **MCP tools.** Most register through `@register_tool` in `app/tool_registry.py`, with implementations under `app/mcp_tools/`; the rest are the legacy `MCP_TOOLS` list in `app/tools.py`. `tools/list` at the MCP handshake is the always-current inventory; `docs/API_REFERENCE.md` is representative, not exhaustive. `test_tool_inventory_matches_the_shipped_palette` pins the names in `CORE_TOOL_NAMES`, so a tool cannot appear or disappear without that test changing.
- **Plugins.** Base classes in `src/mcp/plugins/base.py`, all extending `CeridPlugin`: `ParserPlugin`, `AgentPlugin`, `ToolPlugin`, `ConnectorPlugin`, `SyncBackendPlugin`. Bundled plugins live under `plugins/`. See [`docs/PLUGIN_DEVELOPMENT.md`](docs/PLUGIN_DEVELOPMENT.md).

## Tests and local gates

The `make` targets assume a local `.venv` on Python 3.12.

```bash
make test            # backend suite, fast tier
make test-all        # the whole suite, no marker filter, eval tier included
make ci-local        # ruff + mypy + import contracts + tests + eslint/tsc/vitest + secrets + supply-chain guard
make drift-check     # generated docs and manifests match their generators (NOT in ci-local)
make prepush         # full parity with remote CI; run this before every push
make mutation-check  # do the tests detect faults? survivors are blind spots, not percentages
make push            # validates first, then pushes (scripts/safe-push.sh)
```

Without a venv, the backend suite runs in Docker:

```bash
docker run --rm -v "$(pwd)/src/mcp:/work" -w /work python:3.12-slim \
  bash -c "pip install -q -r requirements.txt -r requirements-dev.txt && python -m pytest tests/ -v"

cd src/web && npx vitest run      # frontend
```

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md); security policy in [`SECURITY.md`](SECURITY.md).

Sync points when making changes:
- New MCP tool → `@register_tool` in `app/tool_registry.py` (implementation under `app/mcp_tools/`), the tool count in README, and the floor in `test_mcp_tool_schema_fidelity.py`
- New endpoint → `main.py` and `docs/API_REFERENCE.md`; SDK routes also regenerate `docs/openapi-sdk-v1.json`
- New env var → `settings.py` and `.env.example` (generated by `scripts/gen_env_example.py`; `make drift-check` catches a missed one)
- Python deps → `requirements.txt`, then `make lock-python`

## CI

`.github/workflows/ci.yml`, aggregated by the `ci-ok` job; a separate `supply-chain-guard` workflow is a required check on `main`, and the SDK release workflows publish the Python and TypeScript clients. Every gate runs on `pull_request` and on `push: main`. No merge queue is configured on this repository, so nothing may be scheduled onto `merge_group` alone: `scripts/lint-ci-gate-shape.py` fails a job reachable only that way and pins the rest of the workflow's shape. See `CONTRIBUTING.md` (CI gates).
