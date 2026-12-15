# Tiered Inference Architecture

> Automatic detection and selection of the fastest available inference provider for embeddings, reranking, and LLM pipeline stages across all supported platforms.

**Version:** 1.1 | **Date:** 2026-04-05 · **Updated:** 2026-09-30 | **Status:** Implemented (Quenchforge + ONNX options live; AMD-discrete GPU shipped in Quenchforge v0.8.0-rc2; MLX server on Apple silicon)

---

## Table of Contents

1. [Provider Decision Tree](#1-provider-decision-tree)
2. [FastEmbed Sidecar (Option 3)](#2-fastembed-sidecar-option-3)
3. [Degraded Mode (Option 4)](#3-degraded-mode-option-4)
4. [Function Offloading Matrix](#4-function-offloading-matrix)
5. [Self-Optimization Logic](#5-self-optimization-logic)
6. [Implementation Phases](#6-implementation-phases)

---

## Status (2026-09-07)

This is a design document; parts of it now exist in code, under different
names than the design used. See `docs/ENVIRONMENT_PROFILES.md` for the
current operator-facing reference (hardware classes, measured numbers,
profile knobs) — this note only maps design section → implementation.

- **Local throughput probe + per-function expectations** (§4.3, §5.3 below):
  `src/mcp/utils/inference_config.py::probe_local_throughput` and
  `expectations_for`, exposed at `/health/status.inference.expectations` and
  `/setup/system-check.local_throughput`.
- **Environment profiles** (not designed here — added by a later branch):
  `src/mcp/config/environment_profiles.py`
  (`CERID_ENVIRONMENT_PROFILE` = `cloud-first` / `hybrid` / `local-only`),
  wired into `src/mcp/config/settings.py::_apply_environment_profile_defaults`.
- **Background model slot**: `INTERNAL_LLM_MODEL_BACKGROUND`
  (`src/mcp/config/settings.py`), resolved per-stage by
  `src/mcp/core/utils/internal_llm.py::_local_model_for_stage`.
  Selects a smaller local model for `config/stage_profiles.py::
  BACKGROUND_STAGES` — the "smart-router"-adjacent idea this document leaves
  as future work in §5 is now class-A hardware's biggest lever.
- **UI surface**: setup wizard local-LLM step
  (`src/web/src/components/setup/local-llm-step.tsx`) and Settings → System
  (`src/web/src/components/settings/categories/system.tsx`) render the
  measured tok/s and per-function seconds — see §4.3 and §5.3 below for what
  they replace.

§4.3 and §5.3 are marked superseded inline where the numbers they show are
now measured rather than estimated. §2 matches `scripts/cerid-sidecar.py`,
`scripts/install-sidecar.sh`, and the sidecar block in `scripts/start-cerid.sh`.
The provider decision tree (§1), the degraded-mode panel in §3, and the
phase tables other than the Phase 2 sidecar rows are still the design record.

---

## 1. Provider Decision Tree

At startup the system probes the host environment and selects the best available inference provider for each workload class. The decision tree runs once during `main.py` initialization and again on periodic re-check.

### 1.1 Embedding Provider Selection

```
                        ┌──────────────────┐
                        │  Detect Platform  │
                        └────────┬─────────┘
                                 │
              ┌──────────────────┼──────────────────┐
              ▼                  ▼                   ▼
         ┌─────────┐      ┌──────────┐        ┌──────────┐
         │  macOS   │      │  Linux   │        │ Windows  │
         └────┬────┘      └────┬─────┘        └────┬─────┘
              │                │                    │
       ┌──────┴──────┐   ┌────┴─────┐         ┌───┴────┐
       ▼             ▼   ▼          ▼         ▼        ▼
   Apple Silicon   Intel  NVIDIA  AMD/CPU   WSL2+GPU  WSL2 CPU
       │             │      │       │          │        │
       ▼             ▼      ▼       ▼          ▼        ▼
   (see below)   (see below) ...   ...        ...      ...
```

### 1.2 Per-Platform Fallback Chains

Each platform follows a strict priority order. The system tries Option 1 first; if unavailable, falls through to the next.

**Local backend by chip type.** On a Mac the host daemon on `:11434` follows the chip: Intel/AMD hosts run **Quenchforge**; Apple-silicon hosts run the **MLX server** (`stacks/mlx-inference`). Both speak the Ollama and OpenAI wire formats.

#### macOS — Apple Silicon (M1/M2/M3/M4)

| Priority | Provider | Backend | Expected Perf | Detection |
|----------|----------|---------|---------------|-----------|
| **Option 1** | MLX server (`stacks/mlx-inference`, installed by its `install.sh`) | Metal GPU via MLX; Ollama `/api/*` and OpenAI `/v1/*` | — (not benchmarked here) | `curl -s http://127.0.0.1:11434/api/version` serves version (`cerid-mlx-<revision>`) and source_sha (the git sha the running copy was installed from, null when unknown) |
| **Option 1 (alt)** | Ollama | Metal GPU via `/api/embed` | ~3ms/batch-10 (768-dim) | `curl -s http://{OLLAMA_URL}/api/tags` returns 200 |
| **Option 2** | FastEmbed sidecar | `onnxruntime` (CoreML if listed; not the `onnxruntime-silicon` package) | ~5ms/batch-10 | Sidecar health check at `http://localhost:8889/health` |
| **Option 3** | ONNX in-process (host) | `CoreMLExecutionProvider` | ~5ms/batch-10 | `ort.get_available_providers()` includes `CoreMLExecutionProvider` |
| **Option 4** | ONNX Docker CPU | `CPUExecutionProvider` | ~15-25ms/batch-10 | Always available (current default) |

**Env matrix for an Apple-silicon host on the MLX server:**

| Variable | Value | Note |
|----------|-------|------|
| `INTERNAL_LLM_PROVIDER` / `OLLAMA_URL` | `ollama` / `http://host.docker.internal:11434` | Pin `INTERNAL_LLM_MODEL` to a name `/api/tags` lists. MLX serves several chat models; with no served pin the router cannot choose one and sends local work to OpenRouter |
| `EMBEDDINGS_PROVIDER` | `quenchforge` | The setting names the client, not the daemon: it calls the OpenAI-compatible `/v1/embeddings`, which MLX serves |
| `QUENCHFORGE_EMBED_MODEL` | `nomic-embed-text-v1.5` | Must match the model the index was built with |
| `RERANK_PROVIDER` | `in-process` | MLX has no `/v1/rerank` (404); reranking runs on CPU in the API container |
| `EMBEDDING_MODEL` | Snowflake pin | Only the in-process fallback. When it differs from the served embedder, a failed MLX embed is refused rather than served from a different vector space |
| contextplus code-embed | unavailable | MLX does not serve `jina-embeddings-v2-base-code` |

#### macOS — Intel + AMD Radeon

| Priority | Provider | Backend | Expected Perf | Detection |
|----------|----------|---------|---------------|-----------|
| **Option 1** | Quenchforge | Metal GPU on AMD discrete (patched llama.cpp) | ~38ms/batch-10 embed; the ~118ms/8-doc rerank figure is a target — measure it on your own box | See **Quenchforge readiness** below. A 200 from `/health` is NOT sufficient: the gateway answers it whenever the process is up, including with no embed or rerank slot serving |
| **Option 2** | Ollama | CPU (stock Ollama doesn't reach AMD discrete on Intel Mac per [ollama/ollama#1016](https://github.com/ollama/ollama/issues/1016)) | ~20ms/batch-10 | Health check |
| **Option 3** | FastEmbed sidecar | `onnxruntime` (`CPUExecutionProvider` only) | ~12ms/batch-10 | Sidecar health |
| **Option 4** | ONNX in-process | `CPUExecutionProvider` | ~15ms/batch-10 | Always available |
| **Option 5** | ONNX Docker CPU | `CPUExecutionProvider` | ~20-30ms/batch-10 | Always available |

**Quenchforge** ([github.com/cerid-ai/quenchforge](https://github.com/cerid-ai/quenchforge), Apache-2.0; install with `brew install cerid-ai/tap/quenchforge`) is the option-1 provider on Intel Mac + AMD discrete (Vega Pro, W6800X, RDNA1, RDNA2). It supervises patched `llama-server` slots per workload (chat / embed / code-embed / rerank) plus a `whisper.cpp` STT slot, fronting both the Ollama and OpenAI HTTP APIs on `127.0.0.1:11434`. **As of Quenchforge v0.8.0-rc2 (2026-05-25), AMD-discrete GPU is the default for all four production slots** — the two Metal-on-AMD crash classes are fixed: the `0002-metal-staging-buffer-pool` kernel patch (a bounded MTLBuffer pool replacing the per-call `newBufferWithBytesNoCopy` that exhausted the AMD IOMMU mapping pool under sustained load) plus `GGML_METAL_CONCURRENCY_DISABLE=1` for deterministic BERT embeddings. Correctness (cos_sim 1.0) and 30-minute sustained-load benches pass on Vega II. The gateway translates Ollama-wire `/api/chat` + `/api/embeddings` to llama-server's OpenAI wire so existing Ollama clients work unchanged. (Quenchforge also ships experimental `sd.cpp` image-gen + `bark.cpp` TTS slots and a `quenchforge pull/list/rm` model registry; cerid does not route to those.)

Hardware-aware chat-slot flags on AMD profiles dodge a flash-attention CPU-fallback throttle and the prompt-cache state-save `GGML_ASSERT(buf_dst)` crash (`--flash-attn off --cache-ram 0 --no-cache-prompt`). The embed / code-embed / rerank slots additionally get `GGML_METAL_CONCURRENCY_DISABLE=1` and a 1024 ubatch cap on AMD discrete (v0.8.0) to keep Metal staging-buffer pressure bounded under sustained load.

For vetted GGUF model picks by VRAM tier see [`docs/AMD_GPU_MODEL_RECOMMENDATIONS.md`](AMD_GPU_MODEL_RECOMMENDATIONS.md). Cerid honours the routing via three env vars: `INTERNAL_LLM_PROVIDER=quenchforge`, `EMBEDDINGS_PROVIDER=quenchforge`, `RERANK_PROVIDER=quenchforge` — all live-mutable via `PATCH /settings` as of v0.93.9.

#### Quenchforge readiness

**Two independent configuration surfaces have to line up.** Setting the three
Cerid env vars only says where to send the request; whether the daemon can
answer it is configured in the daemon.

1. **Daemon side** — the LaunchAgent (or your service manager) sets
   `QUENCHFORGE_DEFAULT_MODEL`, `QUENCHFORGE_EMBED_MODEL` and
   `QUENCHFORGE_RERANK_MODEL`, and the matching GGUF files must be present in
   the models directory. A slot whose model is unset or whose file is missing
   simply does not come up — and the gateway still answers `/health` with 200.
2. **Cerid side** — the three `*_PROVIDER` env vars above.

**Verify per slot, not per daemon:**

```bash
# Which slots are actually configured and serving?
curl -s http://127.0.0.1:11434/ | jq '.slots | with_entries(select(.value.configured))'

# Exercise the rerank slot itself — this is the one that fails silently,
# because the rerank lane falls back to an in-process CPU cross-encoder.
curl -s -X POST http://127.0.0.1:11434/v1/rerank \
  -H 'content-type: application/json' \
  -d '{"model":"bge-reranker-v2-m3","query":"ping","documents":["pong"]}'
```

**Then check what Cerid observed, not what it was told:**

```bash
curl -s -H "X-API-Key: $CERID_API_KEY" http://localhost:8888/health \
  | jq '{status, degraded_lanes, rerank: .inference_routing.rerank}'
```

* `status: "degraded"` with `degraded_lanes: ["rerank"]` means the lane has
  fallen back. Transports are fine, so the HTTP code stays 200 — the status
  field and the lane list are the signal, not the response code.
* `inference_routing.<lane>.serving` names what actually answered last and
  `fallback_count` how often; `degraded_detail` carries the upstream error
  while the lane is degraded. Once a later success clears `degraded`, the
  detail is hidden, so every lane that has ever fallen back also reports
  `last_fallback_target`, `last_fallback_reason` and `last_fallback_at`
  (ISO-8601 UTC). These persist after recovery until the process restarts, so
  a non-zero `fallback_count` on a healthy lane can always be traced to what
  served instead, why, and when. The reason is `ExceptionType: message`, so
  an httpx timeout (whose message is empty) is still named.
* Boot warm-up (`core.utils.embeddings.warm_primary_embedder`, from the
  lifespan, before the vector-space probe) gives a cold embed server one
  90s read and a few fast retries for a refused connection or a 503. Those
  attempts are not fallbacks — ONNX has not served them, and the host
  server is still loading the model on the socket it already accepted.
  The embed after that wait is the one `/health` counts. A server that
  answers inside the wait leaves `fallback_count` at 0. A server that
  never answers still records the ONNX fallback. A later user request
  does not get this wait: its first failure is still a fallback.
* `pipeline_providers` reports the serving provider per stage;
  `pipeline_providers_configured` is the intent. When they disagree, the
  first one is the truth.
* `GET /models/doctor` raises a `not_served` finding when a pinned local
  model is absent from the daemon's `/api/tags`.

A degraded lane is not cosmetic: the in-process fallback is a different, CPU
cross-encoder, so ranking quality and latency both change. Its ONNX weights
must be cached whatever provider is configured — `/setup/models/status`
reports them with `role: "fallback"`.

#### Linux — NVIDIA GPU

| Priority | Provider | Backend | Expected Perf | Detection |
|----------|----------|---------|---------------|-----------|
| **Option 1** | Ollama | CUDA | ~2ms/batch-10 | Health check + `nvidia-smi` exits 0 |
| **Option 2** | FastEmbed sidecar | `onnxruntime-gpu` (CUDA) | ~3ms/batch-10 | Sidecar health |
| **Option 3** | ONNX in-process | `CUDAExecutionProvider` | ~3ms/batch-10 | `ort.get_available_providers()` includes `CUDAExecutionProvider` |
| **Option 4** | ONNX Docker CPU | `CPUExecutionProvider` | ~15-25ms/batch-10 | Always available |

#### Linux — AMD GPU (ROCm)

| Priority | Provider | Backend | Expected Perf | Detection |
|----------|----------|---------|---------------|-----------|
| **Option 1** | Ollama | ROCm | ~4ms/batch-10 | Health check + `rocm-smi` exits 0 |
| **Option 2** | FastEmbed sidecar | `onnxruntime-rocm` (ROCm if listed; not MIGraphX) | ~6ms/batch-10 | Sidecar health |
| **Option 3** | ONNX in-process | `MIGraphXExecutionProvider` | ~6ms/batch-10 | Provider available check |
| **Option 4** | ONNX Docker CPU | `CPUExecutionProvider` | ~15-25ms/batch-10 | Always available |

#### Linux — CPU-only

| Priority | Provider | Backend | Expected Perf | Detection |
|----------|----------|---------|---------------|-----------|
| **Option 1** | Ollama | CPU (AVX2/AVX-512) | ~18ms/batch-10 | Health check |
| **Option 2** | FastEmbed sidecar | `onnxruntime` (CPU) | ~12ms/batch-10 | Sidecar health |
| **Option 3** | ONNX in-process | `CPUExecutionProvider` | ~15ms/batch-10 | Always available |
| **Option 4** | ONNX Docker CPU | `CPUExecutionProvider` | ~20-30ms/batch-10 | Always available |

#### Windows WSL2 — NVIDIA GPU

| Priority | Provider | Backend | Expected Perf | Detection |
|----------|----------|---------|---------------|-----------|
| **Option 1** | Ollama | CUDA via WSL2 GPU passthrough | ~3ms/batch-10 | Health check + `nvidia-smi` in WSL |
| **Option 2** | FastEmbed sidecar | `onnxruntime-gpu` when `nvidia-smi` is on PATH (WSL is Linux to the installer). No DirectML | ~4ms/batch-10 | Sidecar health |
| **Option 3** | ONNX in-process | `DmlExecutionProvider` | ~5ms/batch-10 | Provider available check |
| **Option 4** | ONNX Docker CPU | `CPUExecutionProvider` | ~20-30ms/batch-10 | Always available |

#### Windows WSL2 — CPU-only

| Priority | Provider | Backend | Expected Perf | Detection |
|----------|----------|---------|---------------|-----------|
| **Option 1** | FastEmbed sidecar | `onnxruntime` (CPU) | ~12ms/batch-10 | Sidecar health |
| **Option 2** | ONNX in-process | `CPUExecutionProvider` | ~15ms/batch-10 | Always available |
| **Option 3** | ONNX Docker CPU | `CPUExecutionProvider` | ~20-30ms/batch-10 | Always available |

> **Note:** Ollama is not listed for Windows CPU-only because without GPU passthrough the benefit over in-process ONNX is marginal and adds HTTP overhead.

### 1.3 Detection Pseudocode

```python
def detect_embedding_provider() -> InferenceProvider:
    """Run at startup. Returns best available provider."""

    platform = detect_platform()  # -> Platform enum

    # Option 1: Ollama (except Windows CPU-only)
    if platform != Platform.WINDOWS_CPU:
        if probe_ollama_health():
            gpu = detect_gpu(platform)
            if gpu or platform in (Platform.MACOS_ARM, Platform.LINUX_CPU):
                return InferenceProvider(
                    name="ollama",
                    backend=gpu.backend if gpu else "cpu",
                    url=OLLAMA_URL,
                    tier="gpu" if gpu else "cpu",
                )

    # Option 2: FastEmbed sidecar
    if probe_sidecar_health():
        return InferenceProvider(
            name="fastembed-sidecar",
            backend=_sidecar_backend(platform),
            url="http://localhost:8889",
            tier="gpu" if _sidecar_has_gpu() else "cpu",
        )

    # Option 3: In-process ONNX with best available EP
    best_ep = _best_onnx_provider(platform)
    if best_ep != "CPUExecutionProvider":
        return InferenceProvider(
            name="onnx-local",
            backend=best_ep,
            url=None,  # in-process
            tier="gpu",
        )

    # Option 4: Docker CPU fallback
    return InferenceProvider(
        name="onnx-docker-cpu",
        backend="CPUExecutionProvider",
        url=None,
        tier="cpu-degraded",
    )


def _best_onnx_provider(platform: Platform) -> str:
    """Return highest-performance ONNX EP available on this platform."""
    import onnxruntime as ort
    available = ort.get_available_providers()
    priority = {
        Platform.MACOS_ARM:     ["CoreMLExecutionProvider"],
        Platform.MACOS_INTEL:   [],  # CPU only
        Platform.LINUX_NVIDIA:  ["CUDAExecutionProvider", "TensorrtExecutionProvider"],
        Platform.LINUX_AMD:     ["MIGraphXExecutionProvider", "ROCMExecutionProvider"],
        Platform.LINUX_CPU:     [],
        Platform.WINDOWS_NVIDIA:["DmlExecutionProvider", "CUDAExecutionProvider"],
        Platform.WINDOWS_CPU:   ["DmlExecutionProvider"],
    }
    for ep in priority.get(platform, []):
        if ep in available:
            return ep
    return "CPUExecutionProvider"
```

---

## 2. FastEmbed Sidecar (Option 3)

`scripts/cerid-sidecar.py` is a host-side FastAPI process. It runs ONNX embedding, cross-encoder reranking, and SPLADE sparse encoding outside Docker. It does not import FastEmbed. Nothing in `pyproject.toml` installs a `cerid-sidecar` console script, and the process accepts no command-line flags (`--daemon` and `--port` are not defined). The listen port is `CERID_SIDECAR_PORT` (default `8889`).

`scripts/start-cerid.sh` starts that process in the background when `python3` can import `onnxruntime` and `fastapi` and `GET` of the sidecar `/health` URL does not already succeed. If the health check succeeds, the script leaves the running process alone. The full condition is in §2.4.

### 2.1 What It Is

- One Python file. Under `__main__` it calls `uvicorn.run(app, host="0.0.0.0", port=PORT)` with `PORT = int(os.getenv("CERID_SIDECAR_PORT", "8889"))`.
- ONNX sessions are `onnxruntime.InferenceSession` plus `tokenizers.Tokenizer`. Weights come from `huggingface_hub.hf_hub_download` (the Hugging Face hub cache). The script has no `~/.cache/cerid-models/` path.
- Endpoints: `POST /embed`, `POST /rerank`, `POST /encode/sparse`, `GET /health`.
- `_detect_providers()` appends `CoreMLExecutionProvider` on macOS arm64 when onnxruntime lists it, and on Linux appends `CUDAExecutionProvider` and `ROCMExecutionProvider` when onnxruntime lists them. Every platform then appends `CPUExecutionProvider`. It does not select MIGraphX, TensorRT, or DirectML.

### 2.2 Installation

From the repo root:

```bash
bash scripts/install-sidecar.sh
python3 scripts/cerid-sidecar.py
```

A different port is the environment variable, not a flag:

```bash
CERID_SIDECAR_PORT=8890 python3 scripts/cerid-sidecar.py
```

`scripts/install-sidecar.sh` pip-installs `fastapi`, `uvicorn`, `httpx`, `huggingface-hub`, `tokenizers`, `onnxruntime`, and `numpy`. On Linux, `nvidia-smi` on `PATH` selects `onnxruntime-gpu`. Otherwise `rocm-smi` on `PATH` selects `onnxruntime-rocm`. macOS (arm64 and Intel) and every other OS keep `onnxruntime`. The script does not install `fastembed`, `onnxruntime-silicon`, `onnxruntime-directml`, or a package named `cerid-inference`. When it finishes it prints `python <repo>/scripts/cerid-sidecar.py`.

Provider selection is `_detect_providers()` in §2.1, not a per-OS package name. macOS Intel, Windows, and any host whose onnxruntime build lacks CoreML, CUDA, or ROCm get `CPUExecutionProvider` only.

The 2026-04 design estimated these speedups against Docker CPU. They are not re-measured against the current process:

| Host in that design | Embed batch-10 | Rerank 15 candidates |
|---------------------|----------------|----------------------|
| macOS arm64 (CoreML) | ~15ms → ~3-5ms | ~50ms → ~10-15ms |
| macOS Intel | ~1.5-2× | ~1.5-2× |
| Linux NVIDIA (CUDA) | ~15ms → ~2-3ms | ~50ms → ~5-8ms |
| Linux AMD | ~4-8× | ~4-8× |
| Windows | ~3-6× | ~3-6× |

### 2.3 Sidecar API Contract

Shapes below are the Pydantic models and the `/health` dict in `scripts/cerid-sidecar.py`.

```
POST /embed
  Request:  { "texts": ["str", ...], "is_query": false }
  Response: { "embeddings": [[float, ...], ...], "latency_ms": 0.0 }
```

`is_query: true` prefixes each text with `Represent this sentence for searching relevant passages: `. There is no `model` field. The response has no `dimensions` field.

```
POST /rerank
  Request:  { "query": "str", "documents": ["str", ...] }
  Response: { "scores": [float, ...], "latency_ms": 0.0 }
```

There is no `top_k`. Scores are the sigmoid of the cross-encoder logits, one per document, in request order.

```
POST /encode/sparse
  Request:  { "texts": ["str", ...], "is_query": false }
  Response: { "vectors": [{ "<token_id>": 0.0 }], "latency_ms": 0.0, "branch": "full_model" }
```

`is_query` is accepted and ignored. `branch` is `full_model` or `bolted_head`. Token ids are JSON strings.

```
GET /health
  Response: {
    "status": "healthy",
    "embedding_model": "Snowflake/snowflake-arctic-embed-m-v1.5",
    "rerank_model": "cross-encoder/ms-marco-MiniLM-L-6-v2",
    "sparse_model": "Qdrant/Splade_PP_en_v1",
    "sparse_loaded": false,
    "sparse_branch": null,
    "providers": ["CPUExecutionProvider"],
    "platform": "<system> <machine>"
  }
```

The three model ids are `SIDECAR_EMBEDDING_MODEL`, `SIDECAR_RERANK_MODEL`, and `SIDECAR_SPARSE_MODEL`, with the defaults shown. `providers` is the list from `_detect_providers()`. `platform` is `platform.system()` plus `platform.machine()`. There is no `provider`, `gpu`, or `models` key. `scripts/start-cerid.sh` reads the `platform` field.

### 2.4 Startup Integration

`scripts/start-cerid.sh` does launch the sidecar. The block is the comment `[0/4] Inference Sidecar`. It sets `SIDECAR_PORT` from `CERID_SIDECAR_PORT` (default `8889`) and `SIDECAR_URL` from `CERID_SIDECAR_URL` (default `http://localhost:$SIDECAR_PORT`). It does not look up a `cerid-sidecar` binary.

1. If `curl -sf "$SIDECAR_URL/health"` succeeds, the script prints that the sidecar is already running (including the `"platform"` field) and does not start another process.
2. Else if `python3 -c "import onnxruntime; import fastapi"` succeeds, it starts the process and waits two seconds, then curls `/health` again:

```bash
CERID_SIDECAR_PORT="$SIDECAR_PORT" nohup python3 "$CERID_ROOT/scripts/cerid-sidecar.py" \
    > "$CERID_ROOT/logs/sidecar.log" 2>&1 &
```

3. Else the imports failed. The script offers an install only when Ollama is not reachable at `http://localhost:11434/api/tags` or `http://host.docker.internal:11434/api/tags`, and `--force` was not passed. An interactive shell asks `Install embedding sidecar for faster ingestion? [Y/n]`. The script lowercases the answer and installs unless that string is exactly `n`. An empty answer is replaced with `n` first, so Enter skips. The word `no` is not `n`, so that reply installs. A non-interactive shell leaves the answer empty (skip) unless `CERID_INSTALL_SIDECAR=1`, which sets the answer to `y`. The install path runs `bash "$CERID_ROOT/scripts/install-sidecar.sh"`, `mkdir -p "$CERID_ROOT/logs"`, and the same `nohup python3 .../cerid-sidecar.py` launch. The skip path prints `Install later: bash scripts/install-sidecar.sh` and does not start the process. If Ollama is reachable, or `--force` is set, the script does not start the sidecar either. It prints `Install with: bash scripts/install-sidecar.sh`.

`scripts/start-cerid.sh` sources `scripts/lib/healthcheck.sh` and `scripts/detect-gpu.sh`. Neither file launches `cerid-sidecar.py`.

---

## 3. Degraded Mode (Option 4)

When neither Ollama, FastEmbed sidecar, nor host-side GPU ONNX is available, the system falls back to ONNX on Docker CPU. This is functional but significantly slower.

### 3.1 User Messaging

#### Setup Wizard (Step 4 — Ollama Configuration)

The box below is the 2026-04 design mock. `src/web` has no screen that shows it. Option B uses the commands that exist: `bash scripts/install-sidecar.sh`, then `python3 scripts/cerid-sidecar.py`.

```
┌─────────────────────────────────────────────────────────────┐
│  ⚠ CPU-Only Inference Mode                                  │
│                                                             │
│  Embedding generation is running on Docker CPU, which is    │
│  approximately 5-20x slower than GPU-accelerated mode.      │
│                                                             │
│  For significantly faster performance:                      │
│                                                             │
│  Option A: Install Ollama (recommended)                     │
│    brew install ollama && ollama serve                       │
│    ollama pull snowflake-arctic-embed:xs                     │
│                                                             │
│  Option B: Install the Cerid inference sidecar              │
│    bash scripts/install-sidecar.sh                          │
│    python3 scripts/cerid-sidecar.py                         │
│                                                             │
│  After installing either, restart Cerid to auto-detect.     │
│                                                             │
│  [ Continue with CPU mode ]  [ Re-check now ]               │
└─────────────────────────────────────────────────────────────┘
```

#### Settings UI — Provider Status Section

The Settings > Essentials > Provider Status section gains a new **Inference Tier** row:

| State | Display |
|-------|---------|
| Ollama GPU | `Inference: Ollama (Metal GPU) — Optimal` with green indicator |
| Ollama CPU | `Inference: Ollama (CPU) — Good` with yellow indicator |
| FastEmbed sidecar (GPU) | `Inference: Sidecar (CoreML) — Optimal` with green indicator |
| FastEmbed sidecar (CPU) | `Inference: Sidecar (CPU) — Good` with yellow indicator |
| ONNX in-process GPU | `Inference: ONNX (CoreML) — Optimal` with green indicator |
| ONNX Docker CPU | `Inference: Docker CPU — Degraded (5-20x slower)` with red indicator |

#### Chat Degradation Banner

When `tier == "cpu-degraded"`, the existing degradation banner system (from `DegradationManager`) shows:

> "Running in CPU-only inference mode. Embedding and reranking operations are slower than usual. [Learn more](docs/TIERED_INFERENCE_ARCHITECTURE.md)"

This banner appears once per session (dismissed via localStorage, 24h expiry matching wizard pattern).

#### Health Endpoint

`GET /health` response gains an `inference` field:

```json
{
  "status": "healthy",
  "inference": {
    "provider": "onnx-docker-cpu",
    "tier": "cpu-degraded",
    "gpu": false,
    "embed_model": "snowflake-arctic-embed-m-v1.5",
    "rerank_model": "ms-marco-MiniLM-L-6-v2",
    "embed_latency_ms": 22.4,
    "rerank_latency_ms": 48.7,
    "message": "Running in CPU-only mode. Install Ollama or the Cerid inference sidecar for 5-20x faster embeddings."
  }
}
```

---

## 4. Function Offloading Matrix

Nine compute-heavy functions benefit from tiered acceleration. The table maps each function to its optimal provider per platform.

Paths are relative to `src/mcp/` and carry no line numbers — line pins rot
faster than the code moves; grep the symbol.

### 4.1 Complete Matrix

| # | Function | File | Workload | Current Provider |
|---|----------|------|----------|-----------------|
| 1 | `OnnxEmbeddingFunction` | `core/utils/embeddings.py` | Bi-encoder embedding (768-dim) | ONNX CPUExecutionProvider |
| 2 | `_score_pairs` | `core/retrieval/reranker.py` | Cross-encoder scoring | ONNX CPUExecutionProvider |
| 3 | `_extract_claims_llm` | `core/agents/hallucination/extraction.py` | Claim extraction (LLM) | OpenRouter |
| 4 | `decompose_query` | `core/retrieval/query_decomposer.py` | Query decomposition (LLM) | OpenRouter |
| 5 | `extract_memories` | `core/agents/memory.py` | Memory extraction (LLM) | OpenRouter |
| 6 | `resolve_memory_conflict` | `core/agents/memory.py` | Conflict resolution (LLM) | OpenRouter |
| 7 | `ai_categorize` | `utils/metadata.py` | Document classification (LLM) | OpenRouter |
| 8 | `contextualize_chunks` | `core/utils/contextual.py` | Chunk context generation (LLM) | OpenRouter |
| 9 | `_rerank_llm` | `core/agents/query_agent.py` | LLM reranking (fallback) | OpenRouter |

HyDE generation was removed; HyPE (`core/retrieval/hype_index.py`) replaced it
and is indexed offline rather than per query.

### 4.2 Provider Selection Per Platform

**Functions 1-2 (ONNX inference — embeddings + reranking):**

| Platform | Option 1 | Option 2 | Option 3 | Fallback |
|----------|----------|----------|----------|----------|
| macOS ARM | Ollama `/api/embed` | Sidecar (CoreML) | ONNX CoreML in-process | Docker CPU |
| macOS Intel | Ollama (CPU) | Sidecar (CPU) | ONNX CPU in-process | Docker CPU |
| Linux NVIDIA | Ollama (CUDA) | Sidecar (CUDA) | ONNX CUDA in-process | Docker CPU |
| Linux AMD | Ollama (ROCm) | Sidecar (MIGraphX) | ONNX ROCm in-process | Docker CPU |
| Linux CPU | Ollama (CPU) | Sidecar (CPU) | ONNX CPU in-process | Docker CPU |
| Windows NVIDIA | Ollama (CUDA/WSL) | Sidecar (DirectML) | ONNX DML in-process | Docker CPU |
| Windows CPU | Sidecar (CPU) | ONNX CPU in-process | Docker CPU | — |

> **Note:** Ollama supports embeddings via `/api/embed` but does NOT support cross-encoder reranking. For function #2, Ollama is skipped and the sidecar/ONNX path is used regardless.

**Functions 3-10 (LLM pipeline stages):**

| Platform | Option 1 | Fallback |
|----------|----------|----------|
| Any + Ollama GPU | Ollama (GPU-accelerated) | OpenRouter |
| Any + Ollama CPU | Ollama (CPU) | OpenRouter |
| Any without Ollama | OpenRouter | — |

These are controlled by `INTERNAL_LLM_PROVIDER` and the per-stage `PIPELINE_PROVIDERS` dict in `config/settings.py:510`.

### 4.3 Expected Performance Summary

> **Superseded for functions 3-10** (the LLM pipeline stages). These were
> design-time estimates in milliseconds; `utils/inference_config.py::
> probe_local_throughput` now measures actual per-function latency in
> seconds from a live completion, not a guess from hardware tier. See
> `docs/ENVIRONMENT_PROFILES.md` §2-3 for the measured reference numbers
> (e.g. entity extraction ≈ 64 s on the reference class-A host, not the
> 50-150ms this table estimates — the gap is this document's ms-scale
> per-token-batch estimate vs. a full extraction call's real token budget).
> Functions 1-2 (ONNX embedding/reranking latency) are a different
> measurement path and are not superseded by this branch.

| Function | Docker CPU | Ollama GPU (M1) | Sidecar GPU | Speedup |
|----------|-----------|-----------------|-------------|---------|
| Embedding (batch 10) | ~15-25ms | ~3ms | ~3-5ms | **5-8x** |
| Reranking (15 docs) | ~50ms | N/A (no CE support) | ~10-15ms | **3-5x** |
| Claim extraction | 200-500ms | 50-150ms | N/A | **2-4x** |
| Query decomposition | 200-400ms | 50-100ms | N/A | **2-4x** |
| Memory extraction | 150-300ms | 40-80ms | N/A | **2-4x** |
| AI categorization | 200-500ms | 50-150ms | N/A | **2-4x** |
| Contextual chunking | 200-500ms/batch | 50-150ms/batch | N/A | **2-4x** |
| LLM reranking | 200-400ms | 50-100ms | N/A | **2-4x** |
| HyDE generation | 200-400ms | 50-100ms | N/A | **2-4x** |

**Per-query aggregate (embed + rerank + decompose + claim extraction):**
- Docker CPU baseline: ~480-1275ms
- Fully accelerated: ~113-335ms
- **End-to-end speedup: 3-4x**

---

## 5. Self-Optimization Logic

The system automatically detects, selects, and communicates its inference tier without manual configuration.

### 5.1 Startup Detection Sequence

Runs during `main.py` `lifespan()` startup, after infrastructure health checks but before the first request is served.

```
[1] Platform detection
    → os.uname(), platform.machine(), sys.platform
    → Classify into Platform enum (MACOS_ARM, LINUX_NVIDIA, etc.)

[2] GPU probe (platform-specific)
    → macOS: ioreg -l | grep -i "apple.*gpu" (ARM) or system_profiler SPDisplaysDataType (Intel)
    → Linux NVIDIA: nvidia-smi --query-gpu=name --format=csv,noheader
    → Linux AMD: rocm-smi --showproductname
    → Windows: wmic path win32_VideoController get name (via WSL bridge)

[3] Ollama probe
    → HTTP GET {OLLAMA_URL}/api/tags (2s timeout)
    → If 200: check for embedding model availability
    → If timeout/error: mark Ollama unavailable

[4] Sidecar probe
    → HTTP GET http://localhost:{CERID_SIDECAR_PORT}/health (1s timeout)
    → If 200: read provider and GPU status from response
    → If timeout/error: mark sidecar unavailable

[5] In-process ONNX probe
    → import onnxruntime; ort.get_available_providers()
    → Select best EP per platform priority list

[6] Provider selection
    → Walk the platform's fallback chain (Section 1.2)
    → Select first available provider
    → Store in global InferenceConfig singleton

[7] Warmup
    → Run 1 dummy embedding + 1 dummy rerank to pre-load models
    → Measure actual latency for health endpoint reporting

[8] Log result
    → INFO: "Inference provider: ollama (Metal GPU) — embed: 3.1ms, rerank: via sidecar 11.2ms"
    → or WARN: "Inference provider: onnx-docker-cpu (degraded) — embed: 22.4ms, rerank: 48.7ms"
```

### 5.2 Periodic Re-Check

A background task re-runs the detection sequence to catch provider changes (Ollama started/stopped, sidecar installed, GPU driver update).

**Interval:** Every 5 minutes (300 seconds).

**Behavior:**

```python
async def _inference_recheck_loop():
    """Background task: re-probe inference providers every 5 min."""
    while True:
        await asyncio.sleep(300)
        new_provider = detect_embedding_provider()
        current = get_inference_config()

        if new_provider.name != current.provider.name:
            if _is_upgrade(new_provider, current.provider):
                logger.info(
                    "Inference upgrade detected: %s → %s",
                    current.provider.name, new_provider.name,
                )
                update_inference_config(new_provider)
                await _warmup_provider(new_provider)
                # Notify GUI via SSE event
                await broadcast_event("inference_provider_changed", {
                    "previous": current.provider.name,
                    "current": new_provider.name,
                    "tier": new_provider.tier,
                })
            elif _is_downgrade(new_provider, current.provider):
                logger.warning(
                    "Inference downgrade detected: %s → %s (provider unavailable)",
                    current.provider.name, new_provider.name,
                )
                update_inference_config(new_provider)
                await broadcast_event("inference_provider_changed", {
                    "previous": current.provider.name,
                    "current": new_provider.name,
                    "tier": new_provider.tier,
                    "degraded": True,
                })
```

**Upgrade vs downgrade logic:**

```
Provider tiers (best → worst):
  ollama-gpu > sidecar-gpu > onnx-gpu > ollama-cpu > sidecar-cpu > onnx-cpu > docker-cpu

Auto-switch rules:
  - Upgrade: always switch immediately (better provider appeared)
  - Downgrade: switch only if current provider health check fails
    (don't downgrade just because a lower-priority provider was probed)
  - Ollama restart: if Ollama was the active provider and goes down,
    fall through to next available (sidecar → ONNX → Docker CPU)
  - Sidecar restart: same fallthrough logic
```

### 5.3 Settings UI — Current Inference Mode

> **Superseded.** The mockup below was never built as drawn. The shipped
> surface is Settings → System (`src/web/src/components/settings/
> categories/system.tsx`): it shows measured tok/s, projected background
> enrichment and memory-extraction seconds, and an "Active: *X* · Suggested:
> *Y*" environment-profile line, rather than the embed/rerank-latency panel
> below. See `docs/ENVIRONMENT_PROFILES.md` §3.

The Settings > Essentials page shows the current inference configuration:

```
┌─────────────────────────────────────────────────────────────┐
│  Inference Engine                                           │
│                                                             │
│  Provider:     Ollama (Metal GPU)         ● Optimal         │
│  Embed model:  snowflake-arctic-embed-m-v1.5 (768-dim)     │
│  Rerank model: ms-marco-MiniLM-L-6-v2 (cross-encoder)     │
│  Embed latency:  3.1 ms/batch                              │
│  Rerank latency: 11.2 ms/15-candidates                     │
│  Last checked:   2 minutes ago                              │
│                                                             │
│  [ Re-check now ]                                           │
└─────────────────────────────────────────────────────────────┘
```

When degraded:

```
┌─────────────────────────────────────────────────────────────┐
│  Inference Engine                                           │
│                                                             │
│  Provider:     Docker CPU                 ● Degraded        │
│  Embed model:  snowflake-arctic-embed-m-v1.5 (768-dim)     │
│  Rerank model: ms-marco-MiniLM-L-6-v2 (cross-encoder)     │
│  Embed latency:  22.4 ms/batch                             │
│  Rerank latency: 48.7 ms/15-candidates                     │
│  Last checked:   1 minute ago                               │
│                                                             │
│  ⚠ Running 5-20x slower than GPU mode.                     │
│  Install Ollama or the Cerid sidecar for faster inference.  │
│                                                             │
│  [ Install guide ]  [ Re-check now ]                        │
└─────────────────────────────────────────────────────────────┘
```

### 5.4 Auto-Switch Communication

When the system detects a provider change, it communicates via:

1. **Server log:** INFO/WARN level message with old → new provider
2. **SSE event:** `inference_provider_changed` event on the existing `/events` stream
3. **GUI toast:** React GUI listens for the SSE event and shows a transient toast:
   - Upgrade: "Inference upgraded to Ollama (Metal GPU). Queries will be faster."
   - Downgrade: "Ollama unavailable. Falling back to Docker CPU inference."
4. **Health endpoint:** `/health` response reflects the new provider immediately

---

## 6. Implementation Phases

> Historical plan, kept for the reasoning. Phases other than Phase 2 use
> file paths from before the `core/` split, and their line numbers are long
> gone — §4.1 and Appendix B are the maps of the current tree. Phase 2 lists
> the sidecar files that shipped.

### Phase 1: Infrastructure — InferenceConfig + Detection (Week 1)

**New files:**

| File | Purpose |
|------|---------|
| `utils/inference_config.py` | `InferenceConfig` singleton, `InferenceProvider` dataclass, `detect_embedding_provider()`, platform detection, provider probing |
| `utils/inference_sidecar_client.py` | HTTP client for sidecar `/embed` and `/rerank` endpoints with circuit breaker |

**Modified files:**

| File | Change |
|------|--------|
| `config/settings.py` | Add `CERID_SIDECAR_PORT`, `CERID_SIDECAR_URL`, `INFERENCE_RECHECK_INTERVAL` env vars |
| `main.py` | Call `detect_embedding_provider()` during lifespan startup; start `_inference_recheck_loop()` background task |
| `routers/health.py` | Add `inference` field to health response |

**Exact code changes in `utils/embeddings.py`:**

```python
# Line 94 — BEFORE:
providers=["CPUExecutionProvider"],

# Line 94 — AFTER:
providers=get_inference_config().onnx_providers,
```

**Exact code changes in `utils/reranker.py`:**

```python
# Line 60 — BEFORE:
providers=["CPUExecutionProvider"],

# Line 60 — AFTER:
providers=get_inference_config().onnx_providers,
```

**Exact code changes in `config/settings.py`:**

```python
# After line 496 (OLLAMA_DEFAULT_MODEL) — ADD:
CERID_SIDECAR_PORT = int(os.getenv("CERID_SIDECAR_PORT", "8889"))
CERID_SIDECAR_URL = os.getenv("CERID_SIDECAR_URL", f"http://localhost:{CERID_SIDECAR_PORT}")
INFERENCE_RECHECK_INTERVAL = int(os.getenv("INFERENCE_RECHECK_INTERVAL", "300"))
```

---

### Phase 2: Sidecar Service + Startup Integration (Week 2)

What shipped. The week-2 plan's `cerid-sidecar` command and a sidecar branch in `utils/reranker.py` are not in the tree.

| File | What the code does |
|------|--------------------|
| `scripts/cerid-sidecar.py` | Host FastAPI server. Run with `python3 scripts/cerid-sidecar.py`. No console script and no flags. See §2. |
| `scripts/install-sidecar.sh` | Pip-installs the deps in §2.2. Prints `python <repo>/scripts/cerid-sidecar.py`. |
| `scripts/start-cerid.sh` | Background-starts `python3 scripts/cerid-sidecar.py` when `onnxruntime` and `fastapi` import and `/health` is down. See §2.4. |
| `src/mcp/core/utils/embeddings.py` | `OnnxEmbeddingFunction._maybe_embed_via_sidecar` calls `utils.inference_sidecar_client.sidecar_embed` when `get_inference_config().provider == "fastembed-sidecar"` and `sidecar_available`. Local ONNX runs when that method returns `None`. |
| `src/mcp/core/agents/query_agent.py` | `_rerank_cross_encoder` calls `_maybe_rerank_via_sidecar`, which calls `sidecar_rerank`. `core/retrieval/reranker.py` is the in-process ONNX fallback and does not call the sidecar. |
| `src/mcp/core/retrieval/sparse.py` | `encode_batch` calls `_try_sidecar_encode_batch`, which calls `sidecar_encode_sparse`. |
| `.env.example` | `CERID_SIDECAR_PORT=8889` |

The installer ends with:

```bash
echo "Start the sidecar:"
echo "  python $CERID_ROOT/scripts/cerid-sidecar.py"
```

`start-cerid.sh` invokes the same file with `python3`. Wiring details for the three call sites are in `docs/MODEL_PRELOAD.md`.

---

### Phase 3: GUI Integration + Degradation Messaging (Week 3)

**Modified files:**

| File | Change |
|------|--------|
| `src/web/src/components/settings/ProviderStatus.tsx` | Add Inference Tier row with green/yellow/red indicator |
| `src/web/src/components/setup/OllamaStep.tsx` | Add degraded-mode warning panel with install instructions |
| `src/web/src/components/chat/DegradationBanner.tsx` | Handle `inference_provider_changed` SSE event; show CPU-only banner |
| `src/web/src/hooks/use-settings.ts` | Parse new `inference` field from `/health` response |
| `src/web/src/lib/types.ts` | Add `InferenceStatus` type with provider/tier/latency fields |
| `routers/health.py` | Include `inference` object in health response (provider, tier, gpu, latency, message) |

---

### Phase 4: Periodic Re-Check + Auto-Switch (Week 4)

**Modified files:**

| File | Change |
|------|--------|
| `utils/inference_config.py` | Add `_inference_recheck_loop()` coroutine, upgrade/downgrade logic |
| `main.py` | Start recheck loop as `asyncio.create_task()` during lifespan |
| `routers/observability.py` | Add `inference_provider_switch` metric to `MetricsCollector` |
| `src/web/src/hooks/use-chat.ts` | Listen for `inference_provider_changed` SSE event, show toast notification |

---

### Phase 5: Ollama Embedding + LLM Stage Routing (Week 5)

**Modified files:**

| File | Change |
|------|--------|
| `utils/embeddings.py` | Add Ollama embed path: if `inference_config.provider == "ollama"`, call `/api/embed` instead of local ONNX. Dimension must match (768 for Arctic). |
| `utils/internal_llm.py:61` | `call_internal_llm()` already supports Ollama routing — no changes needed for LLM stages |
| `config/settings.py:510` | `PIPELINE_PROVIDERS` already supports per-stage Ollama override — no changes needed |
| `utils/metadata.py:182` | Ensure `ai_categorize()` uses `call_internal_llm()` which routes through `INTERNAL_LLM_PROVIDER` |
| `utils/contextual.py:34` | Ensure `contextualize_chunks()` uses `call_internal_llm()` for provider-agnostic LLM routing |

**Critical constraint for Ollama embeddings:** The Ollama embedding model must produce vectors of the same dimension as the configured `EMBEDDING_DIMENSIONS` (768 for Arctic). Mismatched dimensions corrupt the ChromaDB collection. The detection logic must validate dimensions match before activating Ollama embed.

---

### Phase 6: Validation + Documentation (Week 6)

**New tests:**

| Test file | Coverage |
|-----------|----------|
| `tests/test_inference_config.py` | Platform detection, provider fallback chains, upgrade/downgrade logic |
| `tests/test_inference_sidecar.py` | Sidecar HTTP client, embed/rerank contract, health check |
| `tests/test_inference_recheck.py` | Periodic re-check, auto-switch on Ollama start/stop |

**Benchmarks:**

| Benchmark | Method |
|-----------|--------|
| Embedding latency per provider | 100 batch-10 calls, measure p50/p95/p99 |
| Reranking latency per provider | 100 rerank-15 calls, measure p50/p95/p99 |
| End-to-end query latency | 50 queries through full pipeline, compare CPU vs GPU |

**Documentation updates:**

| File | Change |
|------|--------|
| `CLAUDE.md` | Add Tiered Inference section referencing this doc |
| `docs/OPERATIONS.md` | Add sidecar startup/troubleshooting |
| `.env.example` | Add `CERID_SIDECAR_PORT`, `INFERENCE_RECHECK_INTERVAL` |
| `docs/ROADMAP.md` | Mark tiered inference as completed |

---

## Appendix A: Environment Variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `INTERNAL_LLM_PROVIDER` | `openrouter` | Global LLM provider for pipeline stages (`openrouter` / `ollama`) |
| `OLLAMA_URL` | `http://localhost:11434` | Ollama API endpoint |
| `OLLAMA_DEFAULT_MODEL` | `llama3.2:3b` | Default Ollama model for LLM stages |
| `OLLAMA_ENABLED` | `false` | Enable Ollama integration |
| `CERID_SIDECAR_PORT` | `8889` | FastEmbed sidecar listen port |
| `CERID_SIDECAR_URL` | `http://localhost:8889` | FastEmbed sidecar base URL |
| `INFERENCE_RECHECK_INTERVAL` | `300` | Seconds between provider re-checks |
| `EMBEDDING_MODEL` | `Snowflake/snowflake-arctic-embed-m-v1.5` | Embedding model name (ONNX) |
| `RERANK_CROSS_ENCODER_MODEL` | `cross-encoder/ms-marco-MiniLM-L-6-v2` | Cross-encoder model name (ONNX) |
| `PROVIDER_CLAIM_EXTRACTION` | (global) | Per-stage provider override |
| `PROVIDER_QUERY_DECOMPOSITION` | (global) | Per-stage provider override |
| `PROVIDER_TOPIC_EXTRACTION` | (global) | Per-stage provider override |
| `PROVIDER_MEMORY_RESOLUTION` | (global) | Per-stage provider override |
| `PROVIDER_VERIFICATION_SIMPLE` | (global) | Per-stage provider override |
| `PROVIDER_RERANKING` | (global) | Per-stage provider override |

## Appendix B: File Reference Map

All source files referenced in this document:

Paths are relative to `src/mcp/` (`scripts/` to the repo root).

| File | Role |
|------|------|
| `config/settings.py` | Provider config, model IDs, stage routing |
| `core/utils/embeddings.py` | ONNX embedding function, execution providers |
| `core/retrieval/reranker.py` | ONNX cross-encoder, execution providers |
| `core/utils/internal_llm.py` | Internal LLM router, local-daemon caller |
| `core/utils/llm_client.py` | External LLM dispatch |
| `core/utils/inference_routing.py` | Per-workload routing snapshot served on `/health` |
| `core/utils/inference_health.py` | Live serving/degraded state recorded by the call sites |
| `utils/metadata.py` | Metadata extraction, AI categorization |
| `core/utils/contextual.py` | Contextual chunk generation |
| `core/retrieval/query_decomposer.py` | Query decomposition |
| `core/retrieval/hype_index.py` | HyPE index (replaced HyDE) |
| `core/agents/hallucination/extraction.py` | Claim extraction |
| `core/agents/hallucination/verification.py` | Claim verification |
| `core/agents/hallucination/streaming.py` | Verification orchestrator |
| `core/agents/memory.py` | Memory extraction, conflict resolution |
| `core/agents/query_agent.py` | Rerank dispatch, multi-domain query execution |
| `utils/quenchforge_client.py` | Quenchforge embed/rerank transport + provider predicates |
| `main.py` | Startup detection, background recheck (lifespan) |
| `app/routers/health.py` | Inference status reporting |
| `scripts/start-cerid.sh` | Sidecar startup integration (phase 0) |
