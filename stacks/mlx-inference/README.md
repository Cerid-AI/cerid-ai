# MLX inference server

`serve.py` is a local model server for Apple-silicon Macs. It runs models on
the GPU through [MLX](https://github.com/ml-explore/mlx) and answers on
`0.0.0.0:11434` with the Ollama API, plus the OpenAI chat-completions and
embeddings endpoints. Cerid AI talks to it exactly as it talks to Ollama. It
runs on the host, not in a container, because containers on macOS cannot
reach the GPU.

What it adds over a stock Ollama install:

- Tool calling on `/v1/chat/completions` and `/api/chat`, parsed from each
  model's own output and tested against captured replies.
- A small model that answers in about 0.2 s while a long generation runs on
  the default model: all generations interleave one token at a time.
- Prompt-cache reuse for agent loops: each turn prefills only its new
  messages.
- `nomic-embed-text-v1.5` embeddings that match llama.cpp's CLS vectors at
  0.9998 cosine or better, so an index built through quenchforge or llama.cpp
  keeps working.

It does not rerank: there is no `/v1/rerank`. A Cerid stack that uses it
leaves `RERANK_PROVIDER` at its default (`sidecar`, falling back to
in-process); never set it to `quenchforge` for this server.

## Install

On an Apple-silicon Mac with 16 GiB of memory or more, from the repo root:

```bash
stacks/mlx-inference/install.sh --write-env .env
./scripts/start-cerid.sh            # restart Cerid so it reads the new settings
```

install.sh needs [uv](https://docs.astral.sh/uv/) or `python3.12` on the
path. It:

1. builds a venv in `~/.local/share/cerid-mlx` from the pinned
   `requirements.txt`, and copies the server there;
2. picks a catalog by memory and downloads its weights from Hugging Face into
   `~/.local/share/cerid-mlx/models` (resumable; files with a published hash
   are verified);
3. installs and starts the launchd agent `com.cerid.mlx`, which restarts the
   server on crash and at login;
4. waits for it to load, runs `check.py` against it, and checks it can be
   reached from a container the way Cerid reaches it;
5. with `--write-env`, appends the Cerid settings below to `.env`. A setting
   that is already in the file is never changed; the installer prints it
   with the value it would have used.

Run it again to update: it is idempotent, keeps finished downloads, and keeps
the previous catalog as `models.json.<timestamp>` when it changes.

| Option | |
|---|---|
| `--profile compact\|standard` | override the choice by memory |
| `--heavy` | add gpt-oss-120b (59 GiB of weights; 128 GiB of memory) |
| `--models-dir DIR` | keep weights in `DIR/<org>/<repo>` instead |
| `--port N` | serve on another port (default 11434) |
| `--allow ADDR` | accept another peer address (see [Network](#network)) |
| `--write-env FILE` | append the unset Cerid settings to `FILE` |
| `--no-start`, `--no-check` | download only; skip `check.py` |
| `--uninstall [--purge]` | stop and remove the agent; `--purge` also removes the install directory |

If another server already holds the port, install.sh stops and says which.
Ollama is the usual one: quit it, or install on another port and point
`OLLAMA_URL` there.

### Catalogs

| Profile | For | Small | Default | Weights |
|---|---|---|---|---|
| `compact` | 16 to 47 GiB | `qwen3.5-4b-instruct` | `qwen3.5-9b-instruct` | about 9 GiB |
| `standard` | 48 GiB and up | `qwen3.5-4b-instruct` | `gemma-4-26b-a4b` | about 19 GiB |
| `heavy.json` (`--heavy`) | 128 GiB and up | | `gpt-oss-120b`, loaded when named | 59 GiB |

Both profiles add `nomic-embed-text-v1.5` (146 MB) and alias Cerid's default
local model name, `llama3.2:3b`, to the small model.

### Cerid settings

```bash
OLLAMA_ENABLED=true
INTERNAL_LLM_PROVIDER=ollama
OLLAMA_URL=http://host.docker.internal:11434
INTERNAL_LLM_MODEL=<the catalog's default row>
OLLAMA_DEFAULT_MODEL=<the catalog's small row>
```

`OLLAMA_ENABLED` turns on Cerid's local-model proxy and lists the server's
models in the GUI. `INTERNAL_LLM_MODEL` matters too: the server lists several
chat models on `/api/tags`, and Cerid only picks one it was told about or
recognises.

Cerid's setup wizard finds the server on its own: it answers the same
`/api/tags` probe Ollama does. Its "pull a model" step does not apply, since
the catalog decides what is loaded; pick from the models it lists.

**Embeddings are left alone.** Cerid embeds with its own embedder by default
(`EMBEDDINGS_PROVIDER=sidecar`, falling back to in-process; Snowflake
arctic-embed). To embed through this server instead, set
`EMBEDDINGS_PROVIDER=quenchforge` and
`QUENCHFORGE_EMBED_MODEL=nomic-embed-text-v1.5` (and `RERANK_PROVIDER=in-process`
if it was `quenchforge`). That is a different vector
space: do it on a new knowledge base, or re-embed an existing one, never by
flipping the setting under stored vectors.

## Network

The server binds `0.0.0.0` and accepts only `127.0.0.1`, `::1`, and the
Colima VM `192.168.5.1`; every other peer gets HTTP 403 before a model call.
`0.0.0.0` is required under Colima, which reaches the host at `192.168.5.2`
through a forward onto every host listener rather than onto loopback. The
allowlist keeps the LAN and any VPN address out.

A container runtime that connects from another address shows up in the
install's container check as `refused: <address>`, and in the access log as
a JSON record with `"status": 403` and that `"peer"`. Accept it with
`install.sh --allow <address>`.
`CERID_MLX_BIND` and `CERID_MLX_ALLOW` set the same things for a server run by
hand.

Each request is one JSON object (`event` `http.request`): `time` is RFC 3339
UTC with milliseconds and a `Z` suffix, then `level`, `msg` (for example
`POST /api/chat 200`), `method`, `path` with no query string, `status`, `ms`,
`model`, and `peer`. A field with no value is omitted (`model` when the
request named none, `ms` when the request was not timed). `run_id` is the
`X-Anneal-Run` header when that header is a valid id, and is omitted otherwise:
it is never read from the body or the environment. `request_id` is
`X-Request-ID`, or a new id when that header is absent or invalid, and the
response returns it. `client` is the caller's `X-Client-ID` (letters, digits,
`.`, `_` and `-`, up to 64), omitted when absent or invalid. `wait_ms`,
`accept_ms`, and `effort` are added when they are known, and `prompt_tokens`
and `completion_tokens` when the answer carried token counts. Successful
polls of `/api/activity`, `/api/ps`, `/health`, `/healthz`, and `/metrics` are not written unless
`CERID_MLX_LOG_LEVEL=debug`. `log_message` lines are JSON too (`level`
`warning`, `event` `http.server`). Older text lines
(`<time> <peer> "<request>" <status>`) still identify a refused peer.

## Model tiers

The catalog (`models.json` in the install directory, or `CERID_MLX_CONFIG`)
is the only place models are declared. A row's `path` is absolute,
`~`-relative, or relative to the catalog file. Every row has a tier:

- `small`, `default` and `embed` load at start and never unload.
- `heavy` rows share one slot. Naming a heavy model loads it. Naming a
  different heavy model swaps only that slot, after the requests using the
  current one finish. The other tiers are never evicted. A heavy load the
  host's memory cannot hold is refused, and an idle heavy model unloads (see
  [The heavy slot and host memory](#the-heavy-slot-and-host-memory)).
- A request with no `model` goes to the `default` row.
- Exactly one `small` and one `default` row are required.

### The heavy slot and host memory

A heavy model is tens of gigabytes. Loaded beside everything else on the
host, it pushes the machine into swap. The server measures before it loads,
and lets go when the model is not in use.

**Before a heavy load**, after any swap has unloaded the previous heavy
model, the server frees MLX's buffer cache and reads MLX's own memory and the
host's. The load goes ahead only when all four hold:

- MLX's active memory, plus what is still cached, plus the model's weights on
  disk, plus `CERID_MLX_HEAVY_MARGIN_GB`, is within MLX's memory limit (see
  [Memory budget](#memory-budget)).
- The host's available memory, less the weights, leaves at least
  `CERID_MLX_HEAVY_HOST_RESERVE_GB`. Available memory is free plus inactive
  pages: `vm_stat`'s free, speculative and inactive pages.
- The host is swapping out no faster than `CERID_MLX_SWAPOUT_MAX_GB_PER_MIN`,
  measured from `vm_statistics64`'s swap-out counter over the last 60 s
  (sampled every 5 s; `0` turns the check off).
- The memory pressure level (`kern.memorystatus_vm_pressure_level`: normal,
  warn or critical) is normal.

Otherwise the request is answered at once with a 503 and a `Retry-After: 60`
header, and the server logs a line beginning `heavy deferred: memory`. The
body names every check that failed:

```json
{"error": "heavy deferred: memory", "model": "gpt-oss-120b",
 "reason": "the host is swapping out 3.5 GiB a minute, over 1",
 "need_gb": 67.0, "mlx_used_gb": 18.2, "mlx_limit_gb": 150.0, "available_gb": 168.3,
 "host_reserve_gb": 24.0, "swapout_gb_per_min": 3.5, "pressure": "normal"}
```

On `/v1/chat/completions` the `error` member is an OpenAI error object
(`message` `heavy deferred: memory`, `code` `heavy_deferred`), and the other
fields are the same. A streamed request gets the same 503: the status of a
stream is sent with its first token, as Ollama sends it once the model has
loaded. A client that climbs to another model on a failed call falls back.
Nothing is queued, and the small, default and embed tiers keep answering. If
a value cannot be read (not macOS), that check is skipped.

How much swap is in use is not judged. macOS adds swap files as it needs them
and keeps them mostly full long after the swapping stopped: the Studio reads
91% used with 216 GiB free and normal pressure. The rate of swapping out is
what shows the host running short now.

**After a heavy load**, an idle heavy model is unloaded when any of these
happens. Idle means no request is using it or waiting for it.

- It has been idle for `CERID_MLX_HEAVY_IDLE_S`.
- The kernel reports warn or critical pressure, or the host swaps out faster
  than `CERID_MLX_SWAPOUT_MAX_GB_PER_MIN`. Both are read every 10 s while a
  heavy model sits idle.

The next request that names it loads it again. That costs a load: about 13 s
for gpt-oss-120b from a fast disk.

| Variable | Default | Meaning |
|---|---|---|
| `CERID_MLX_HEAVY_IDLE_S` | `600` | seconds an idle heavy model stays loaded; `0` keeps it until a swap, pressure or swapping out |
| `CERID_MLX_HEAVY_MARGIN_GB` | `8` | GiB inside MLX's limit a heavy load must leave beyond its weights, for KV caches and activations |
| `CERID_MLX_HEAVY_HOST_RESERVE_GB` | `24` | GiB of free + inactive host memory that must remain once the weights are in |
| `CERID_MLX_SWAPOUT_MAX_GB_PER_MIN` | `1` | GiB a minute of swapping out, over the last 60 s, above which a heavy load is refused and an idle heavy model unloads; `0` turns it off |

`GET /api/ps` and `GET /` carry a `memory` object, so a dashboard or a client
can show it. `memory.mlx` is in bytes, except `swapUsedPct` (reported, not
judged) and `swapOutGbPerMin` (`null` until 5 s are sampled); `peak` is MLX's
high-water mark since the server started, and `wired` is the wired limit set
at start:

```json
"memory": {"pressure": "normal", "available_gb": 168.3, "heavy_loaded": false, "heavy": null,
  "heavy_idle_unload_s": 600.0, "heavy_margin_gb": 8.0, "heavy_host_reserve_gb": 24.0, "swapout_max_gb_per_min": 1.0,
  "mlx": {"active": 19542315008, "cache": 171966464, "peak": 25769803776, "limit": 161061273600,
          "wired": 118111600640, "swapUsedPct": 91.0, "swapOutGbPerMin": 0.0}}
```

Every load and unload logs MLX's active, cached and peak memory against its
limit. With `CERID_MLX_DEBUG=1`, so does every finished generation and
embedding request; the peak there covers that request and whatever ran beside
it.

### Memory budget

MLX's defaults on a 256 GiB Mac Studio let it hold up to 243 GiB, keep as much
again as freed buffers in its cache, and wire 223 GiB, which can never be
swapped. Nothing stopped it short of the kernel: on 2026-10-23 jetsam killed
the server three times at a 213 GiB footprint. The server now sets three
limits once at start, in GiB:

| Variable | Default | Sets |
|---|---|---|
| `CERID_MLX_MEMORY_LIMIT_GB` | `150` | `mx.set_memory_limit`: what MLX may hold, arrays and cache together |
| `CERID_MLX_CACHE_LIMIT_GB` | `8` | `mx.set_cache_limit`: freed buffers MLX keeps for reuse; `0` keeps none |
| `CERID_MLX_WIRED_LIMIT_GB` | `110` | `mx.set_wired_limit`: memory kept resident |

The 150 GiB is the Studio's budget: 256 GiB less macOS and apps (20), spikes
(8), the Colima VM (24) and its `ci` profile (16), agent workers (24) and
headroom (12). A budget only ever lowers MLX's own limits: on a smaller Mac the
memory limit stays at MLX's default, and the wired limit is held to the
device's recommended working set (asking Metal for more is an error). The
launchd plist sets all three, so a host with a different budget changes them
there. The log says what was set:

```
memory budget: limit 150.0 GiB (MLX default 243.2 GiB), cache 8.0 GiB, wired 110.0 GiB, device recommends 222.7 GiB (asked 150/8/110 GiB)
wired limit pinned: mlx-lm 0.32.2 no longer resets it on each generation
```

**The wired limit and mlx-lm.** `stream_generate` runs inside
`mlx_lm.generate.wired_limit`, which raises the wired limit to the device's
recommended working set on entry and puts the old value back on exit, around
every generation. The server replaces that context with one that leaves the
limit alone, for the mlx-lm version it was read against (`WIRED_PATCH_MLX_LM`
in `serve.py`, 0.32.2). Under any other version, or if the function changed
shape, it leaves mlx-lm alone, sets the wired limit to the recommended size
that mlx-lm resets it to, and logs a line beginning `WARNING wired limit NOT
pinned`. After an mlx-lm bump, read the new `wired_limit`, then move
`WIRED_PATCH_MLX_LM`; `test_engine.py` fails until someone does.

**Other MLX processes are outside this budget.** The limits are per process.
MFLUX-WEBUI, or anything else that runs MLX, starts with MLX's defaults and can
take the memory this budget leaves for the host. Cap it the same way
(`mx.set_memory_limit`, `mx.set_cache_limit` and `mx.set_wired_limit` at its
start), or do not run it while a heavy model is loaded.

`aliases` map other names onto a tier (`small`, `default`) or a row. They
resolve on request and are **not** listed in `/api/tags`, so a client that
ranks the listed names never sees a name that does not match its weights.

### Adding a model

1. Download the MLX weights, for example
   `hf download mlx-community/<repo> --local-dir ~/.local/share/cerid-mlx/models/mlx-community/<repo>`.
2. Add one row to the catalog with `"tier": "heavy"`, a name without a slash,
   and `path`, `family`, `parameter_size`, `quantization`. Add `tool_format`
   only if its chat template writes calls in one of the three formats below,
   and capture a corpus for it (see [Tests](#tests)); a row without one
   answers requests with `tools` with 400.
3. Restart: `launchctl kickstart -k gui/$(id -u)/com.cerid.mlx`.

To make it the default instead, move `"tier": "default"` onto the new row and
set the old default row to `heavy`. Callers that name the old model keep
working. To replace the small model, change the `small` row's `path`. If you
rename a row, add the old name as an alias. The family name matters for two
families: `gpt-oss` gets `reasoning_effort` and the Harmony final channel,
and every family gets `enable_thinking=False` in the chat template. On
`/v1/chat/completions` and tool requests, `tool_format: "harmony"` is what
routes a row through openai-harmony instead of its chat template.

A catalog edited in place is replaced by the next install.sh run (the old one
is kept beside it). To keep your own, run the server with `CERID_MLX_CONFIG`
pointing elsewhere, or edit `catalogs/` in your checkout.

### gpt-oss and its vocabulary

`openai-harmony` renders and parses gpt-oss turns. It needs OpenAI's o200k
vocabulary. install.sh puts it in `tiktoken/` beside `serve.py` when the
catalog has a harmony row, checking its sha256
(`446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d`), so the
server never fetches it at run time.

## Chat completions and tools

`POST /v1/chat/completions` takes OpenAI's request shape:

| Field | Accepted |
|---|---|
| `model` | a row or alias; missing means the `default` row |
| `messages` | `system`, `developer` (read as system), `user`, `assistant`, `tool`. Content is a string or a list of text parts |
| `max_tokens` / `max_completion_tokens` | 1 to 8192; default 4096 |
| `temperature`, `top_p` | temperature defaults to 0 (greedy). A sampled turn keeps to the `top_k` and `top_p` in the model's `generation_config.json` (Gemma 4: 64 and 0.95); a request's `top_p` replaces the model's |
| `stream`, `stream_options.include_usage` | SSE chunks ending in `data: [DONE]`; not with tools |
| `stop` | a string or a list of up to 16; not with tools. Generation ends when the answer the client sees contains one (never gpt-oss's analysis or a Gemma thought); `content` is the text before it, `finish_reason` is `stop`. A stream holds back any tail that could begin one |
| `tools`, `tool_choice` | below |

The reply is a `chat.completion`: `choices[0].message` holds `content`, and
`tool_calls` (`id`, `type: "function"`, `function.name`, `function.arguments`
as a JSON string) when the model called something. `usage` carries
`prompt_tokens_details.cached_tokens`, the part of the prompt that came from
the prompt cache. Errors are `{"error": {"message", "type"}}` with 400 for a
request the server or the model's chat template cannot take, 404 for an
unknown model, 500 otherwise.

`finish_reason` is `stop`, `length`, `tool_calls`, or `invalid_tool_call`.
`invalid_tool_call` means the reply started a call that does not parse: an
unclosed marker, arguments that are not JSON or not an object, a value the
tool's schema types reject, or a call to a tool that was not offered. The
model's raw reply is then the `content`; the server never repairs a call. A
call cut off by `max_tokens` comes back the same way, with `length`.

| `tool_choice` | Effect |
|---|---|
| `auto` (default with tools) | the model decides |
| `none` | the turn is rendered without the tools |
| `required` | the reply is started with the model's call opener, so it is a call |
| `{"type": "function", "function": {"name": X}}` | the reply is started with a call to X |

gpt-oss reasons before it acts, so for it a forced call comes after the
analysis: generation stops at `<|end|>`, the server feeds the call header, and
the model writes the rest.

**Formats.** Each chat row's `tool_format` names how its template writes
calls. A row without one answers `tools` with 400.

| `tool_format` | Models | A call as the model writes it | Parsed by |
|---|---|---|---|
| `qwen3_coder` | Qwen3.5 | `<tool_call>` `<function=NAME>` `<parameter=K>` value `</parameter>` `</function>` `</tool_call>`, repeated for parallel calls | `mlx_lm.tool_parsers.qwen3_coder`; values are typed from the tool's JSON schema |
| `gemma4` | Gemma 4 | `<\|tool_call>call:NAME{k:<\|"\|>v<\|"\|>}<tool_call\|>`, repeated for parallel calls | `mlx_lm.tool_parsers.gemma4` |
| `harmony` | gpt-oss | `<\|channel\|>commentary to=functions.NAME <\|constrain\|>json<\|message\|>{...}<\|call\|>`, one per reply | `openai-harmony`, which also renders the prompt; generation stops at `<\|call\|>` |

Tool names must match `[A-Za-z0-9_-]{1,64}`. The gemma4 parser in mlx-lm
0.31.3 raises on text that holds no call (mlx-lm #1125; the fix in #1142 was
closed unmerged). Here the parsers only ever see the text between a call's
markers, so a plain reply is plain content.

**gpt-oss and its analysis.** The analysis channel comes back as
`message.reasoning_content`. Send it back on that assistant message (with its
`tool_calls`) in the next request: harmony renders it while the turn is still
calling tools, and drops it once the turn has a final answer, which is how the
model was trained. The final channel is `content`.

**Streaming with tools is refused (400).** A call can only be acted on once its
arguments are complete, and incremental parsers per format would be a second
implementation that can drift from the one tested against the corpus. Agent
loops read whole turns; the latency that matters is prefill, which the prompt
cache addresses.

**Ollama.** `/api/chat` with a non-empty `tools` takes the same path and answers
in Ollama's shape: `message.tool_calls: [{function: {name, arguments}}]` with
`arguments` an object, `message.thinking` for gpt-oss, and `done_reason`. It
needs `"stream": false`, since Ollama streams by default. Without `tools`,
`/api/chat` and `/api/generate` run exactly as before: same rendering, no
prompt cache, same bytes.

## Embeddings

`nomic-embed-text-v1.5` runs on MLX in `nomic_bert.py`. It reads the GGUF
that llama.cpp and quenchforge serve: `nomic-embed-text-v1.5.Q8_0.gguf` from
`nomic-ai/nomic-embed-text-v1.5-GGUF`, sha256
`3e24342164b3d94991ba9692fdc0dd08e3fd7362e0aacc396a9a5c54a544c3b7`. MLX loads
Q8_0 as 8-bit groups of 32, so the weights are the same values llama.cpp
uses. The tokenizer is a port of llama.cpp's WPM tokenizer. It keeps that
tokenizer's quirks. For example, NFD keeps only the first codepoint, so `é`
becomes `e`.

**Pooling is CLS, not mean.** quenchforge starts its embed slot with
`--pooling cls` and ignores the GGUF's own `pooling_type` (mean); this server
matches it. Mean pooling scores 0.81 to 0.94 cosine against CLS vectors, so
it is a different space. No `search_query:` or `search_document:` prefix is
added. Callers send raw text.

Against llama.cpp's CLS vectors for the same GGUF, token ids matched for 128
of 128 test texts (code, docs, CJK, RTL scripts, accents, emoji, control
characters), and cosine over 133 texts of up to 561 tokens was at least
0.99988. `check.py`
re-checks a sample of those vectors (`reference/`) on every run.

| Endpoint | Request | Response |
|---|---|---|
| `POST /api/embed` | `input`: string or list; `truncate` (default true) | `{model, embeddings, total_duration, load_duration, prompt_eval_count}` |
| `POST /api/embeddings` | `prompt`: string | `{embedding}` |
| `POST /v1/embeddings` | `input`: string or list; `encoding_format` float or base64 | `{object: "list", data: [{object, index, embedding}], model, usage}` |

**Limits per request.** A request may carry at most `CERID_MLX_EMBED_MAX_TEXTS`
texts (4096) and `CERID_MLX_EMBED_MAX_TOKENS` tokens (4194304, after
truncation). Memory is bounded per batch, so these bound latency and abuse;
callers send up to 2,000 texts in one request. Over either, the answer is a
413 that states both limits:

```json
{"error": "an embedding request may carry at most 4096 texts and 4194304 tokens; this one has 5000 texts. Split it into smaller requests.",
 "max_texts": 4096, "max_tokens": 4194304, "texts": 5000, "tokens": null}
```

The text count is checked before any work; the token count once every text
is tokenized, before any is evaluated. A request is evaluated
`CERID_MLX_EMBED_BATCH` texts at a time (16), and every generation in flight
takes a step between batches, so chat no longer waits for a whole request (a
2,000-text request held it 14-15 s). At most `CERID_MLX_EMBED_MAX_ACTIVE`
requests (2) are evaluated at once; the rest wait in order. Each one in
flight takes a batch before every generation step, so the cap bounds how long
a chat token waits. A client that disconnects stops its
request at the next batch. MLX's buffer cache is freed after every request:
one evaluation over 256 texts of 4 KiB used to leave 16.6 GiB in it. Vectors
are the same bytes as before micro-batching (`tests/test_embed.py`).

Vectors are L2-normalised on every endpoint, including the legacy one. That
matches quenchforge. Ollama itself returns unnormalised vectors on
`/api/embeddings`. The context is 2048 tokens. A longer input is truncated
unless the request sets `truncate: false`, which returns 400. An unknown
embedding name is 404. There is no catch-all, because quietly serving a
different model would mix vector spaces.

## Scheduling

All MLX work runs on one thread. Generations in flight advance one token at a
time in turn, and embeddings run between steps. A small-model call or an
embed during a long default-model generation returns in about 0.2 s and
0.02 s.

The `tiers` block in the catalog sets three knobs per chat tier:

| Knob | Meaning |
|---|---|
| `max_active` | generations stepping at once on the tier; the rest wait in order. `null` is no cap |
| `prompt_cache_gib` | memory for cached prompt KV, per loaded model of the tier; 0 turns reuse off |
| `prefill_chunk` | prompt tokens per step, for `/v1` and tool requests |
| `max_prompt_tokens` | the longest prompt a request may send, on every chat route. A longer one is a 400 that names the limit. It bounds the KV cache a turn builds. `null` is no cap |

| Tier | `standard` | `compact` | Built-in default |
|---|---|---|---|
| small | 4, 1 GiB, 512, 32768 | 4, 1 GiB, 512, 32768 | 4, 1 GiB, 512, 32768 |
| default | 2, 4 GiB, 512, 65536 | 2, 2 GiB, 512, 65536 | 2, 4 GiB, 512, 65536 |
| heavy | 1, 8 GiB, 512, 131072 (`heavy.json`) | | 1, 8 GiB, 512, 131072 |

The cap counts every generation on its tier, `/api` included. A burst of agent
loops on the default model waits for default slots and never takes the small
model's turns, so utility calls keep stepping; a waiting request costs the
thread nothing.

**Prompt cache.** `/v1` and tool requests reuse the KV cache of an earlier
prompt with the same token prefix (mlx-lm's `LRUPromptCache`, one per loaded
model). Each turn stores two entries: the conversation before the generation
prompt, and the whole prompt plus the reply. The next turn of an agent loop
extends one of them, so only the new messages are prefilled. The first entry
is the one that usually serves: templates re-render the model's reply
differently from the tokens it wrote (Gemma drops the empty thought block,
harmony moves the recipient), and caches with recurrent or sliding-window
layers (Qwen3.5, Gemma 4, gpt-oss) cannot be trimmed back to where the prompts
diverge. `usage.prompt_tokens_details.cached_tokens` shows the reuse, and `GET
/` shows each cache's entries and bytes. Swapping the heavy slot drops the old
model's cache. The cache is memory on top of the weights.

What still blocks the thread:

- **Loading a heavy model**: gpt-oss-120b takes about 13 s from a fast disk.
- **The prefill of an `/api` prompt**, in one step.
- **One prefill chunk** of a `/v1` or tool request: up to `prefill_chunk`
  tokens, after which every other generation takes its step.
- **Copying a cache entry**: once when the checkpoint is stored, once when an
  entry is reused.
- **One embedding micro-batch**: 16 texts, about 0.4 s for 16 texts of 4 KiB
  on the Studio. Tokenizing them is a step of its own.

A client that disconnects mid-stream cancels its generation.

## Revision

`GET /api/version` answers `{"version": "cerid-mlx-<12 hex>"}`. The value is a
hash of `serve.py`, `nomic_bert.py`, the catalog, each model's weight size,
and the installed `mlx`, `mlx-lm` and `openai-harmony` versions. A client that
validated a model on one revision can treat any other revision as
unvalidated: anything that can change how a model answers moves it.

## Behaviour kept from Ollama clients' expectations

- Gemma and Qwen are rendered with `enable_thinking=False`.
- gpt-oss replies are the Harmony final channel, in both streaming and
  non-streaming responses.
- `/api/chat` streams by default. `/api/generate` does not.
- `format: "json"` adds a JSON-only system message when the caller sent none.
- `options.num_predict` defaults to 256 when it is missing, zero or not a
  number. Past 8192, and Ollama's -1 (no limit) and -2 (fill the context),
  it is 8192, the most the server generates.
- `options.stop` on `/api/chat` and `/api/generate` works as `stop` does on
  `/v1/chat/completions`, with `done_reason: "stop"`.
- Names have no slash, so Cerid treats them as local models.

## Operations

```bash
launchctl print gui/$(id -u)/com.cerid.mlx | grep -E 'state|pid ='
launchctl kickstart -k gui/$(id -u)/com.cerid.mlx                 # restart
tail -f ~/Library/Logs/com.cerid.mlx.log
curl -s http://127.0.0.1:11434/ | python3 -m json.tool             # tiers, resident, heavy, load errors, memory
curl -s http://127.0.0.1:11434/api/ps | python3 -m json.tool       # resident models, pressure, available GiB, heavy slot, MLX memory
grep -E 'heavy deferred|unloaded' ~/Library/Logs/com.cerid.mlx.log # refused heavy loads and every unload with its reason
~/.local/share/cerid-mlx/.venv/bin/python ~/.local/share/cerid-mlx/check.py          # endpoint checks
~/.local/share/cerid-mlx/.venv/bin/python ~/.local/share/cerid-mlx/check.py --heavy  # also loads each heavy row
```

If the weights live on an external volume and the agent hangs at start
while the same command works from a terminal, macOS is blocking the agent's
access to the volume. Grant Full Disk Access (System Settings, Privacy &
Security) to the Python that `.venv/bin/python` resolves to (`readlink -f`
shows it), then restart the agent.

To try a change without touching a running server, start a second copy on a
side port and point `check.py` at it:

```bash
CERID_MLX_CONFIG=~/.local/share/cerid-mlx/models.json CERID_MLX_PORT=11436 \
  ~/.local/share/cerid-mlx/.venv/bin/python -u stacks/mlx-inference/serve.py
~/.local/share/cerid-mlx/.venv/bin/python stacks/mlx-inference/check.py 11436
```

## A stalled GPU thread

One thread runs every generation and embed; `/api/tags`, `/api/ps` and `/health` answer from the HTTP threads. On
2026-10-06 that thread hung for minutes, in state U at 0.1% CPU, while those routes kept answering and nothing said so.
The thread now stamps every pass of its loop, and `GET /` and `/health` carry `gpu_loop`: `since_pass_s`, `waiting`
(requests queued or in flight), `doing`, and `stalled_s`, set once a pass is older than `CERID_MLX_STALL_S` (default
`120`, well above the 13 s a heavy load takes) with work waiting. `status` is then `stalled`, not `ok`, and the HTTP
status stays 200: Anneal's MLX watchdog reads this body. `GET /healthz` is the estate check. It is `ok` and 200 while
`stalled_s` is absent, and `down` with the gpu check detail `stalled` and HTTP 503 when `stalled_s` is set. A watcher reads
it every 5 s and logs `gpu loop stalled …` once a stall has held for two reads, and `gpu loop resumed` when it clears.
anneal's model-server watchdog restarts a server whose embed and chat stop answering; this line is what the log says
while it happens.

`GET /metrics` is OpenMetrics. It counts HTTP requests, prompt tokens, completion tokens and the wall time spent
serving them, and a gauge that is 1 while `stalled_s` is set. `mlx_model_requests_total` counts every request
that named a model by `client`, `path` and `model`; `client` is the `X-Client-ID` or `unattributed` when the
caller sent none, so a caller that does not say who it is shows as a count. Past 256 series a new client is
counted as `other`. A scrape's own request is counted after the body is
built, so the body does not include that scrape. The exposition carries no prompt or response text. `host_name` is
the first line of `~/.config/estate/host`; when that file cannot be read the label is left off and one notice
(`event` `telemetry.host`) says so. The machine hostname is never used.

## Tests

```bash
bash scripts/mlx-stack-tests.sh
```

On Apple silicon this builds a venv from `requirements-test.txt` once (cached under `~/.cache/cerid-ai/mlx-stack-venv`,
rebuilt when that file changes) and runs the suite with `MLX_STACK_TESTS_STRICT=1`, as CI does, so a skip for a missing
dependency is a failure. `make ci-local` runs it. Elsewhere it uses the repo venv and the cases that need MLX or
openai-harmony skip; CI runs them.

| File | Covers | Needs |
|---|---|---|
| `test_corpus.py` | captured replies from each catalog model, replayed through the parsers | mlx-lm, openai-harmony |
| `test_parsing.py` | parse edge cases: unclosed calls, bad arguments, #1125 | mlx-lm, openai-harmony |
| `test_requests.py` | request checks, template kwargs, forced openers, harmony rendering | openai-harmony for some |
| `test_handler.py` | HTTP shapes and errors on a fake engine; catalog loading; `/api` without tools unchanged | mlx-lm for some |
| `test_engine.py` | the engine on MLX with tiny random models: cache reuse, chunked prefill, caps, swap, stop at `<\|call\|>` and at stop strings, heavy deferral and idle/pressure/swap unload, prompt caps, the wired-limit pin, embeds in micro-batches between generation steps | MLX |
| `test_memory.py` | the memory budget and its startup calls on a fake `mlx.core`; the heavy fit rule on fake readings; the pin on a fake mlx-lm; the macOS memory and swap reading | |
| `test_embed.py` | micro-batched embeddings byte-identical to one evaluation, on a tiny random nomic-bert and (where the GGUF is present) the real one against `reference/` | MLX |
| `test_install.py` | install.py, and every shipped catalog loading through the server's own parser | |

A test whose dependency is missing skips with the reason: Intel macOS has
neither MLX nor an openai-harmony wheel, so there the rest run. CI installs
`requirements-test.txt` (MLX runs on Linux CPUs) and sets
`MLX_STACK_TESTS_STRICT=1`, which turns every such skip into a failure.

`tests/corpus/<model>.json` holds what each model wrote for the same requests:
a single call, parallel calls, a plain reply with tools offered, the answer
after a tool result, typed arguments and a named choice. Every model with a
`tool_format` in a catalog must have one. Capture it again after changing a
model's weights or quant, or upgrading mlx-lm, and review the diff:

```bash
~/.local/share/cerid-mlx/.venv/bin/python stacks/mlx-inference/tests/capture_corpus.py \
  qwen3.5-4b-instruct qwen3.5-9b-instruct --catalog ~/.local/share/cerid-mlx/models.json \
  --server "<rev>, mlx <v>, mlx-lm <v>"
```

It posts to `/api/generate` with `raw`, which returns `visible()` of the reply.
Qwen replies come back unchanged and Gemma's lose outer whitespace. gpt-oss
replies lose their control tokens, so each gpt-oss case takes two requests and
the reply is rebuilt; the script checks the rebuilt reply has exactly the
token count the server generated. Naming a heavy model loads it.
