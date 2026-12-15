# Model Preload Trade-off

> **Workstream E Phase E.6 — UX wiring around `CERID_PRELOAD_MODELS`.**
> The cerid stack uses two ONNX models for retrieval enhancement:
> a cross-encoder reranker and a sentence embedder. This doc covers
> how they're delivered and how to control the trade-off.

## What's at stake

Two ONNX models that drive cerid's retrieval quality:

| Model | Size (uncompressed) | Used for |
|---|---|---|
| `cross-encoder/ms-marco-MiniLM-L-6-v2` (+ quantised int8 variant) | ~75 MB | Reranking the top-N retrieval candidates |
| `Snowflake/snowflake-arctic-embed-m-v1.5` | ~300 MB | Sentence embedding (768-dim) |
| `Qdrant/Splade_PP_en_v1` (optional, Cycle 3.2; Apache-2.0 swap 2026-07-10) | ~507 MB FP32 | SPLADE++ learned-sparse retrieval (third retriever for `tri_rrf` fusion). Download: `huggingface-cli download Qdrant/Splade_PP_en_v1 --local-dir data/models/splade-pp-en-v1` |

Combined Docker image overhead with the reranker + embedder pre-baked: **~3 GB** (incl. HuggingFace cache metadata + tokenisers + the int8 reranker variant). The sparse model is OPT-IN — downloaded by the operator when enabling `RETRIEVAL_SPARSE_ENABLED=true` (the sidecar auto-downloads; the in-process path uses the command above). The encoder lazy-loads on first query/ingest so a cold install pays a one-time stall but never blocks startup. See `core/retrieval/sparse.py` for the lazy-init contract and the full-model-vs-bolted-head branch picker.

## The two ways to deliver them

### Pre-baked (today's default — `CERID_PRELOAD_MODELS=true`)

The Dockerfile's `models` stage downloads both via `huggingface_hub.hf_hub_download()` at build time, into `/home/cerid/.cache/huggingface/`. The runtime stage copies the cache forward.

**Pros:**
- First semantic query is fast — no download stall
- Image is hermetic; works offline / in CI / behind air-gapped firewalls
- Reproducible — model weights are fixed at image build

**Cons:**
- ~3 GB image overhead even for users who haven't run a query yet
- CI/CD pulls/pushes more bytes per cycle
- Forces Docker rebuild to pick up upstream model updates

### Lazy (`CERID_PRELOAD_MODELS=false`)

The Dockerfile's `models` stage prints `Skipping model preload (CERID_PRELOAD_MODELS=false)` and copies a sentinel forward. The runtime image is ~3 GB lighter.

On first call to `core/retrieval/reranker.py:_load_model` or `core/utils/embeddings.py:OnnxEmbeddingFunction._load`, the model downloads from HuggingFace synchronously (5–15s on typical broadband, longer on slow links). A thread-safe singleton lock (`reranker.py` lines 42–44) prevents concurrent downloads. Subsequent calls use the in-memory model.

**Pros:**
- ~3 GB lighter image; faster CI cycles, less storage burn
- Models update independently of the cerid release — pull the latest on first call after a fresh container start
- Works for embedded / low-bandwidth deployments where the operator wants tight control over what gets downloaded

**Cons:**
- First semantic query stalls 5–15s (silent — no UX indication today)
- Requires HuggingFace reachability at runtime (offline deployments break)
- Per-container cold-start cost on each replica

## How to switch

Set `CERID_PRELOAD_MODELS` in `.env` and rebuild the image:

```bash
# Lean image (Workstream E Phase E.6.5 default):
docker compose build --no-cache mcp-server
docker compose up -d
# Models download on first query OR explicitly via the setup wizard /
# Settings GUI / `curl -X POST http://localhost:8888/setup/models/preload`

# Pre-baked image (offline / air-gapped / CI):
echo "CERID_PRELOAD_MODELS=true" >> .env
docker compose build --no-cache mcp-server
docker compose up -d
```

The compose file's `build.args.CERID_PRELOAD_MODELS: ${CERID_PRELOAD_MODELS:-false}` propagates the env var to the Dockerfile. No flag wrangling.

## Pre-downloading after the image is built

When the lean image is running and you want to warm models without waiting for the first query:

```bash
curl -X POST http://localhost:8888/setup/models/preload
# {
#   "status": "ok",
#   "reranker_status": "loaded", "reranker_ms": 8200,
#   "embedder_status": "loaded", "embedder_ms": 12100,
#   "total_ms": 20300
# }
```

The Settings → System → **Inference Models** card in the React GUI surfaces the same endpoint with a one-click "Download models (~38 MB)" button + per-model timing. Cached state flips badges to "cached" and switches the button to "Re-warm cache" so operators can refresh after a model upgrade.

## Status check

```bash
curl http://localhost:8888/setup/models/status
# {
#   "reranker": {"loaded": true,  "size_mb": 75,  "cached_at": "2026-04-29T..."},
#   "embedder": {"loaded": false, "size_mb": null, "cached_at": null}
# }
```

The `/health` endpoint also reports inference provider availability + measured first-call latency, see `inference_config.py` `inference_health_payload()`.

## What happens if HuggingFace is unreachable

| Path | Behaviour |
|---|---|
| Reranker download fails | `core/agents/query_agent.py:545-611` rerank step records `reranker_status="onnx_failed_no_fallback"` and returns vector+BM25 results in their original blended order. Query succeeds; result quality degrades by the cross-encoder's expected lift. |
| Embedder download fails | The first ingest / first query that needs to embed a chunk raises an exception. Currently no graceful fallback — operator must restart with HuggingFace reachable, or pre-bake via `CERID_PRELOAD_MODELS=true`. |

Operators in air-gapped environments should keep `CERID_PRELOAD_MODELS=true` OR mirror the HuggingFace cache to an internal artifact store (set `HF_ENDPOINT` to point at the mirror).

## GPU sidecar (Phase E.6.4 — wired)

The sidecar is `scripts/cerid-sidecar.py`. `_detect_providers()` appends CoreML on macOS arm64, and CUDA and ROCm on Linux, when `onnxruntime` lists those providers, then CPU. The default listen port is `8889` (`CERID_SIDECAR_PORT`). The app calls `POST /embed`, `POST /rerank`, and `POST /encode/sparse`. There is no `cerid-sidecar` command and no `--daemon` flag. `scripts/start-cerid.sh` launches `python3 scripts/cerid-sidecar.py` in the background when `onnxruntime` and `fastapi` import and `/health` is not already up. See `docs/TIERED_INFERENCE_ARCHITECTURE.md` §2.4.

Every call site below reads `utils.inference_config.get_inference_config()` and continues only when `provider == "fastembed-sidecar"` and `sidecar_available` is true. `EMBEDDINGS_PROVIDER` and `RERANK_PROVIDER` do not open that gate. `EMBEDDINGS_PROVIDER=quenchforge` and `RERANK_PROVIDER=quenchforge` are separate branches tried first. A returned result skips the sidecar. On the embed path, a Quenchforge failure whose fallback model is a different vector space raises from `_maybe_embed_via_quenchforge` and the sidecar is not called.

- Embeddings. `core/utils/embeddings.py` `OnnxEmbeddingFunction.__call__` sends cache misses to `_embed_uncached`, which calls `_maybe_embed_via_sidecar`. That method calls `utils.inference_sidecar_client.sidecar_embed` through `core.utils.async_bridge.run_async` (one persistent event-loop thread). The comment in `_embed_uncached` still says ThreadPoolExecutor; the method it calls does not use one. `sidecar_embed` raises `ValueError` when a vector's length is not `EMBEDDING_DIMENSIONS` (or 768 when that setting is 0). Any exception is logged with `log_swallowed_error` (`core.utils.embeddings.sidecar_fallthrough`) and the method returns `None`, so `_embed_uncached` calls `_load()` and runs local ONNX. A successful sidecar result does not call `_load()` for that batch.
- Rerank. `core/agents/query_agent.py` `_rerank_cross_encoder` calls `_maybe_rerank_via_sidecar` after the Quenchforge attempt. The helper awaits `utils.inference_sidecar_client.sidecar_rerank`. When the score list has the same length as the rows, `_apply_rerank_scores` sets each row's `reranker_status` to `"sidecar"`. A length mismatch raises, and any exception is logged with `log_swallowed_error` (`core.agents.query_agent.sidecar_rerank`), recorded with `inference_health.record_fallback`, and the helper returns `None`. `_rerank_cross_encoder` then calls `core.retrieval.reranker.rerank` on a worker thread. `RERANK_PROVIDER=sidecar` does not select this branch. `sidecar_rerank_requested()` is true only for that env value, and `_maybe_rerank_via_sidecar` uses it to record a fallback when the provider is not `fastembed-sidecar` or `sidecar_available` is false.
- Sparse. `core/retrieval/sparse.py` `encode_batch` calls `_try_sidecar_encode_batch`, which calls `utils.inference_sidecar_client.sidecar_encode_sparse`. This path does use a per-call `ThreadPoolExecutor` and a fresh event loop. On failure it logs `log_swallowed_error` (`core.retrieval.sparse.sidecar_fallthrough`) and returns `None`, and `encode_batch` uses the in-process encoder.

`detect_embedding_provider` in `utils/inference_config.py` accepts `INFERENCE_MODE` values `auto`, `onnx-cpu`, `onnx-gpu`, `ollama`, and `fastembed-sidecar`. Unset and `auto` both skip the override. When the `/health` probe succeeds, that auto path sets `provider` to `fastembed-sidecar`. `INFERENCE_MODE=fastembed-sidecar` sets `provider` to that name even if the probe failed, but the call sites still require `sidecar_available`, so the override does not send a request to a sidecar the probe missed. `INFERENCE_MODE=onnx-cpu`, `onnx-gpu`, or `ollama` sets `provider` to that value and the sidecar branches do not run, even when `sidecar_available` is true.

`CERID_PRELOAD_MODELS` is a Docker build arg (`src/mcp/Dockerfile`, compose `build.args`). `config/settings.py` copies it into `_PRELOAD_MODELS_FOR_ENV_EXAMPLE` and does not consult it when choosing a sidecar branch. It does not start the host sidecar.

## See also

- Driver doc: `tasks/2026-04-28-workstream-e-rag-modernization.md`
- Dockerfile: `src/mcp/Dockerfile` (stages: builder → models → runtime)
- Runtime loaders: `src/mcp/core/retrieval/reranker.py`, `src/mcp/core/utils/embeddings.py`
- Sidecar: `scripts/cerid-sidecar.py`
- Compose: `docker-compose.yml` `mcp-server.build.args`
