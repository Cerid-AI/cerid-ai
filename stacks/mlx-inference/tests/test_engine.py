# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""The engine on real MLX: prefix-cache reuse, chunked prefill, tier caps, swaps.

The models are tiny and randomly initialised (MLX on CPU runs them in CI), and
the tokenizer is byte-level, so no weights are downloaded. Where a test needs a
particular reply, a scripted sampler picks the tokens; everything else, from
the forward passes to stream_generate and the KV caches, is the real code.
"""

from __future__ import annotations

import json
import time

import pytest
import serve

pytestmark = pytest.mark.usefixtures("mlx")

TEMPLATE = (
    "{%- if tools %}<|im_start|>system\n{% for t in tools %}{{ t.function.name }}\n{% endfor %}<|im_end|>\n{% endif %}"
    "{%- for m in messages %}<|im_start|>{{ m.role }}\n{{ m.content }}"
    "{%- for c in m.tool_calls or [] %}<tool_call>\n<function={{ c.function.name }}>\n"
    "{%- for k, v in c.function.arguments.items() %}<parameter={{ k }}>\n{{ v }}\n</parameter>\n{% endfor %}"
    "</function>\n</tool_call>{% endfor %}<|im_end|>\n{% endfor %}"
    "{%- if add_generation_prompt %}<|im_start|>assistant\n{% endif %}"
)
SPECIALS = ["<|im_start|>", "<|im_end|>", "<tool_call>", "</tool_call>"]
TOOLS = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object", "properties": {"location": {"type": "string"}}}}}]


def byte_tokenizer():
    from mlx_lm.tokenizer_utils import TokenizerWrapper
    from tokenizers import Tokenizer, decoders, models, pre_tokenizers
    from transformers import PreTrainedTokenizerFast

    alphabet = sorted(pre_tokenizers.ByteLevel.alphabet())
    tok = Tokenizer(models.BPE(vocab={c: i for i, c in enumerate(alphabet)}, merges=[]))
    tok.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False, use_regex=False)
    tok.decoder = decoders.ByteLevel()
    tok.add_special_tokens(SPECIALS)
    hf = PreTrainedTokenizerFast(tokenizer_object=tok, eos_token="<|im_end|>")
    hf.chat_template = TEMPLATE
    return TokenizerWrapper(hf, eos_token_ids=[hf.convert_tokens_to_ids("<|im_end|>")])


class HarmonyTokenizer:
    """What stream_generate needs from a tokenizer, over the harmony vocabulary."""

    bos_token = None
    chat_template = None
    clean_up_tokenization_spaces = False

    def __init__(self) -> None:
        _, self.enc = serve._harmony()
        self.eos_token_id = self.enc.encode("<|return|>", allowed_special="all")[0]

    def get_vocab(self):
        return {}

    def encode(self, text, add_special_tokens=True):
        return self.enc.encode(text, allowed_special="all")

    def decode(self, tokens, **_):
        return self.enc.decode(list(tokens))

    # mlx-lm >= 0.32 inspects this method's signature when it wraps a tokenizer.
    # Harmony prompts are rendered by openai-harmony, so it is never called.
    def apply_chat_template(self, messages, **_):
        raise NotImplementedError("harmony prompts are rendered by openai-harmony")


def tiny_model(model_type: str, vocab_size: int, seed: int):
    import mlx.core as mx
    from mlx_lm.utils import _get_classes

    config = {
        "qwen3": {
            "model_type": "qwen3",
            "hidden_size": 64,
            "num_hidden_layers": 2,
            "intermediate_size": 128,
            "num_attention_heads": 4,
            "num_key_value_heads": 2,
            "head_dim": 16,
            "rms_norm_eps": 1e-6,
            "max_position_embeddings": 4096,
            "rope_theta": 10000.0,
            "tie_word_embeddings": True,
        },
        # Recurrent state (ArraysCache): a cache that cannot be trimmed.
        "mamba": {
            "model_type": "mamba",
            "hidden_size": 64,
            "intermediate_size": 128,
            "state_size": 8,
            "num_hidden_layers": 2,
            "conv_kernel": 4,
            "use_bias": False,
            "use_conv_bias": True,
            "time_step_rank": 8,
            "tie_word_embeddings": True,
        },
    }[model_type]
    model_cls, args_cls = _get_classes(config)
    mx.random.seed(seed)
    model = model_cls(args_cls.from_dict({**config, "vocab_size": vocab_size}))
    mx.eval(model.parameters())
    return model


ROWS = {
    "small-m": {"tier": "small", "arch": "mamba", "tool_format": "qwen3_coder"},
    "default-q": {"tier": "default", "arch": "qwen3", "tool_format": "qwen3_coder"},
    "heavy-a": {"tier": "heavy", "arch": "qwen3", "tool_format": "qwen3_coder"},
    "heavy-b": {"tier": "heavy", "arch": "qwen3", "tool_format": "qwen3_coder"},
    "heavy-h": {"tier": "heavy", "arch": "qwen3", "tool_format": "harmony"},
}


HOST = {"available": 200 * serve.GIB, "pressure": "normal", "swap_used_pct": 91.0, "swapout_gb_per_min": 0.0}


@pytest.fixture
def engine_for(tmp_path, monkeypatch):
    import mlx_lm

    engines = []

    def make(tiers=None):
        models = {}
        for name, row in ROWS.items():
            d = tmp_path / name
            d.mkdir(exist_ok=True)
            models[name] = {"path": str(d), "tier": row["tier"], "family": "test", "tool_format": row["tool_format"]}
        path = tmp_path / f"models-{len(engines)}.json"
        path.write_text(json.dumps({"models": models, "tiers": tiers or {}}))

        def load(model_path):
            name = model_path.rsplit("/", 1)[-1]
            row = ROWS[name]
            if row["tool_format"] == "harmony":
                return tiny_model(row["arch"], 201088, seed=7), HarmonyTokenizer()
            return tiny_model(row["arch"], 256 + len(SPECIALS), seed=sorted(ROWS).index(name)), byte_tokenizer()

        monkeypatch.setattr(mlx_lm, "load", load)
        # The host running the tests is not the host being judged: a heavy row
        # here is a tiny model, so the real memory reading has no say.
        monkeypatch.setattr(serve, "memory_probe", lambda: dict(HOST))
        engine = serve.Engine(serve.Catalog(path))
        deadline = time.time() + 60
        while len(engine.resident()) < 2 and time.time() < deadline:
            time.sleep(0.05)
        assert set(engine.resident()) == {"small-m", "default-q"}
        engines.append(engine)
        return engine

    return make


def run(engine, job, timeout=120):
    engine.submit(job)
    items = []
    deadline = time.time() + timeout
    while True:
        item = job.out.get(timeout=max(0.1, deadline - time.time()))
        if item is None:
            break
        if isinstance(item, Exception):
            raise item
        items.append(item)
    return items[-1][2], items


def scripted(monkeypatch, tokens):
    import mlx.core as mx
    import mlx_lm.sample_utils

    script = iter(tokens)

    def make_sampler(**_):
        # Past the script, token 0: the lookahead after a stop, or a later turn.
        return lambda logprobs: mx.array([next(script, 0)])

    monkeypatch.setattr(mlx_lm.sample_utils, "make_sampler", make_sampler)


def chat(name, messages, tools=None, choice=None, max_tokens=8):
    return serve.ChatJob(name, serve.chat_messages(messages), tools, choice, max_tokens, 0.0, 1.0)


FIRST = [{"role": "system", "content": "You answer about the weather. " * 8}, {"role": "user", "content": "Weather in Oslo?"}]


def second_turn(first_text):
    return [*FIRST, {"role": "assistant", "content": first_text}, {"role": "user", "content": "And tomorrow?"}]


@pytest.mark.parametrize("name", ["default-q", "small-m"])
def test_next_turn_reuses_the_whole_previous_turn(engine_for, monkeypatch, name):
    engine = engine_for()
    tok = engine.loaded[name][1]
    scripted(monkeypatch, [*tok.encode("Sunny.", add_special_tokens=False), tok.eos_token_id, 0])
    first, _ = run(engine, chat(name, FIRST))
    assert first["cached_tokens"] == 0 and first["text"] == "Sunny."
    second, _ = run(engine, chat(name, second_turn("Sunny.")))
    # The reply came back verbatim, so the prompt, the reply and its end
    # token are all reused.
    assert second["cached_tokens"] == first["prompt_tokens"] + first["completion_tokens"]
    assert engine.cache_stats()[name]["bytes"] > 0


@pytest.mark.parametrize("name", ["default-q", "small-m"])
def test_a_rerendered_reply_still_reuses_the_conversation_before_it(engine_for, name):
    # Templates re-render the model's reply (Gemma drops the empty thought
    # block, harmony moves the recipient), so the next prompt diverges inside
    # it. A trimmable cache can cut back to the divergence; a recurrent one
    # cannot, and only the checkpoint before the generation prompt serves it.
    engine = engine_for()
    run(engine, chat(name, FIRST))
    tok = engine.loaded[name][1]
    history = len(tok.encode(tok.apply_chat_template(serve.chat_messages(FIRST), add_generation_prompt=False, tokenize=False)))
    second, _ = run(engine, chat(name, second_turn("A reply the model never wrote.")))
    if name == "small-m":
        assert second["cached_tokens"] == history
    else:
        assert second["cached_tokens"] > history


@pytest.mark.parametrize("name", ["default-q", "small-m"])
def test_a_cached_prefix_generates_what_a_cold_prompt_does(engine_for, name):
    warm_engine = engine_for()
    first, _ = run(warm_engine, chat(name, FIRST))
    warm, _ = run(warm_engine, chat(name, second_turn(first["text"]), max_tokens=12))
    cold_engine = engine_for(tiers={"small": {"prompt_cache_gib": 0}, "default": {"prompt_cache_gib": 0}})
    cold, _ = run(cold_engine, chat(name, second_turn(first["text"]), max_tokens=12))
    assert warm["cached_tokens"] > 0 and cold["cached_tokens"] == 0
    assert warm["tokens"] == cold["tokens"]


def test_a_sampled_turn_keeps_to_the_models_own_truncation(engine_for, tmp_path):
    # Gemma 4's generation_config.json asks for top_k 64 and top_p 0.95. A
    # request with only temperature 1 sampled all 262k tokens instead and drew
    # control tokens from the tail (<|file_separator|>, a stray <channel|>).
    # top_k 1 makes the truncation visible: a sampled turn is the greedy one.
    (tmp_path / "default-q").mkdir()
    (tmp_path / "default-q" / "generation_config.json").write_text(json.dumps({"temperature": 1.0, "top_k": 1}))
    engine = engine_for()
    greedy, _ = run(engine, chat("default-q", FIRST, max_tokens=16))
    max_tokens, temperature, top_p = serve._v1_options({"max_tokens": 16, "temperature": 1})
    for _ in range(3):
        job = serve.ChatJob("default-q", serve.chat_messages(FIRST), None, None, max_tokens, temperature, top_p)
        sampled, _ = run(engine, job)
        assert sampled["tokens"] == greedy["tokens"]


def test_prefill_runs_in_chunks(engine_for):
    # Driven directly: through the engine, prefill steps yield nothing visible.
    engine = engine_for(tiers={"default": {"prefill_chunk": 16}})
    steps = list(engine._generate_chat(chat("default-q", FIRST, max_tokens=1)))
    stats = steps[-1][2]
    prefill = [s for s in steps if s is None]
    assert stats["cached_tokens"] == 0
    # 16-token chunks up to the checkpoint, then up to the last prompt token.
    assert len(prefill) >= (stats["prompt_tokens"] - 1) // 16


def test_forced_opener_is_part_of_the_completion(engine_for):
    engine = engine_for()
    stats, _ = run(engine, chat("default-q", FIRST, tools=TOOLS, choice="get_weather", max_tokens=4))
    assert stats["text"].startswith("<tool_call>\n<function=get_weather>\n")


def test_scripted_qwen_call_comes_back_parsed(engine_for, monkeypatch, parsers):
    engine = engine_for()
    tok = engine.loaded["default-q"][1]
    reply = "<tool_call>\n<function=get_weather>\n<parameter=location>\nOslo\n</parameter>\n</function>\n</tool_call>"
    scripted(monkeypatch, [*tok.encode(reply, add_special_tokens=False), tok.eos_token_id, 0, 0])
    stats, _ = run(engine, chat("default-q", FIRST, tools=TOOLS, choice="auto", max_tokens=200))
    assert stats["finish"] == "stop"
    parsed = serve.parse_reply("qwen3_coder", stats["text"], stats["tokens"], TOOLS, stats["finish"])
    assert parsed["calls"] == [{"name": "get_weather", "arguments": {"location": "Oslo"}}]


def test_harmony_required_forces_the_call_after_the_analysis(engine_for, monkeypatch, harmony):
    engine = engine_for()
    _, enc = serve._harmony()
    special = lambda s: enc.encode(s, allowed_special="all")  # noqa: E731
    # The model writes some analysis and ends it; the server then feeds the
    # call header, and the model names the function and writes arguments.
    # A sampled token after each stop is the lookahead that never gets used.
    scripted(
        monkeypatch,
        [
            *special("Need weather."),
            *special("<|end|>"),
            0,
            *special('get_weather <|constrain|>json<|message|>{"location":"Oslo"}'),
            *special("<|call|>"),
            0,
        ],
    )
    stats, _ = run(engine, chat("heavy-h", FIRST, tools=TOOLS, choice="required", max_tokens=100))
    parsed = serve.parse_reply("harmony", stats["text"], stats["tokens"], TOOLS, stats["finish"])
    assert parsed["calls"] == [{"name": "get_weather", "arguments": {"location": "Oslo"}}]
    assert parsed["reasoning"] == "Need weather."
    assert enc.decode(stats["tokens"]).startswith("<|channel|>analysis<|message|>Need weather.<|end|><|start|>assistant<|channel|>commentary to=functions.")


def test_harmony_stops_at_call(engine_for, monkeypatch, harmony):
    engine = engine_for()
    _, enc = serve._harmony()
    reply = '<|channel|>commentary to=functions.get_weather <|constrain|>json<|message|>{"location":"Oslo"}<|call|>'
    # Tokens after <|call|> must never be generated.
    scripted(monkeypatch, [*enc.encode(reply, allowed_special="all"), *enc.encode("MORE TEXT"), 0])
    stats, _ = run(engine, chat("heavy-h", FIRST, tools=TOOLS, choice="auto", max_tokens=100))
    assert enc.decode(stats["tokens"]) == reply


def test_heavy_swap_drops_the_old_models_prompt_cache(engine_for):
    engine = engine_for()
    run(engine, chat("heavy-a", FIRST))
    assert "heavy-a" in engine.cache_stats()
    run(engine, chat("heavy-b", FIRST))
    assert engine.heavy == "heavy-b"
    assert "heavy-a" not in engine.cache_stats() and "heavy-a" not in engine.resident()


def wait_for(condition, timeout=10):
    deadline = time.time() + timeout
    while not condition() and time.time() < deadline:
        time.sleep(0.02)
    return condition()


def test_heavy_load_that_does_not_fit_is_deferred(engine_for, monkeypatch):
    monkeypatch.setattr(serve, "HEAVY_MARGIN_GB", 8)
    monkeypatch.setattr(serve, "HEAVY_HOST_RESERVE_GB", 24)
    engine = engine_for()
    monkeypatch.setattr(serve, "memory_probe", lambda: {"available": 3 * serve.GIB, "pressure": "normal", "swap_used_pct": 10.0})
    with pytest.raises(serve.HeavyDeferred) as caught:
        run(engine, chat("heavy-a", FIRST))
    payload = caught.value.payload
    assert payload["error"] == "heavy deferred: memory" and payload["model"] == "heavy-a"
    assert (payload["available_gb"], payload["host_reserve_gb"], payload["pressure"]) == (3.0, 24, "normal")
    assert "under the 24 GiB reserve" in payload["reason"]
    assert engine.heavy is None and "heavy-a" not in engine.resident()
    # The resident tiers are untouched and still answer.
    run(engine, chat("default-q", FIRST))


def test_heavy_swap_measures_after_the_old_model_is_gone(engine_for, monkeypatch):
    engine = engine_for()
    run(engine, chat("heavy-a", FIRST))
    monkeypatch.setattr(serve, "memory_probe", lambda: {"available": None, "pressure": "critical", "swap_used_pct": None})
    with pytest.raises(serve.HeavyDeferred):
        run(engine, chat("heavy-b", FIRST))
    # The swap freed the slot before the reading refused the new model.
    assert engine.heavy is None and "heavy-a" not in engine.resident()


def test_idle_heavy_unloads_under_memory_pressure(engine_for, monkeypatch):
    monkeypatch.setattr(serve, "PRESSURE_POLL_S", 0.05)
    engine = engine_for()
    run(engine, chat("heavy-a", FIRST))
    assert engine.heavy == "heavy-a"
    time.sleep(0.2)
    assert engine.heavy == "heavy-a"  # normal pressure keeps it
    monkeypatch.setattr(serve, "memory_probe", lambda: {"available": 100 * serve.GIB, "pressure": "warn", "swap_used_pct": 0.0})
    assert wait_for(lambda: engine.heavy is None)
    assert "heavy-a" not in engine.resident() and "heavy-a" not in engine.cache_stats()
    assert set(engine.resident()) >= {"small-m", "default-q"}


def test_idle_heavy_unloads_after_the_idle_timeout(engine_for, monkeypatch):
    monkeypatch.setattr(serve, "HEAVY_IDLE_S", 0.3)
    engine = engine_for()
    run(engine, chat("heavy-a", FIRST))
    assert engine.heavy == "heavy-a"
    assert wait_for(lambda: engine.heavy is None)


def test_idle_timeout_zero_keeps_the_heavy_model(engine_for, monkeypatch):
    monkeypatch.setattr(serve, "HEAVY_IDLE_S", 0)
    monkeypatch.setattr(serve, "PRESSURE_POLL_S", 0.05)
    engine = engine_for()
    run(engine, chat("heavy-a", FIRST))
    time.sleep(0.3)
    assert engine.heavy == "heavy-a"


def test_heavy_unload_returns_active_memory_to_the_resident_weights(engine_for, monkeypatch):
    """Swap-out and idle unloads must free the heavy model, not only the dict entry.

    A finished chat generator stays suspended on its last yield, holding the
    model and its prompt cache, and the GPU loop keeps that job in its `job`
    local. Both unload paths run while that name still points at the job, so
    popping `loaded` and collecting is not enough: active memory has to fall
    back to the weights of the models that stay loaded.
    """
    import weakref

    import mlx.core as mx

    # Well under the retained heavy model (weights plus its prompt cache).
    tolerance = 128 * 1024
    monkeypatch.setattr(serve, "PRESSURE_POLL_S", 0.05)
    monkeypatch.setattr(serve, "HEAVY_IDLE_S", 3600)
    engine = engine_for()
    baseline = mx.get_active_memory()

    def finished_heavy(name):
        run(engine, chat(name, FIRST, max_tokens=4))
        assert engine.heavy == name
        # One generation leaves a prompt-cache entry and a finished job.
        assert engine.cache_stats()[name]["entries"] >= 1
        return weakref.ref(engine.loaded[name][0])

    def assert_released(ref):
        assert ref() is None
        left = mx.get_active_memory() - baseline
        assert left < tolerance, f"active memory stayed {left} bytes above the pre-load reading"

    ref = finished_heavy("heavy-a")
    monkeypatch.setattr(serve, "memory_probe", lambda: {**HOST, "swapout_gb_per_min": 5.0})
    engine._pressure_checked = 0.0
    assert wait_for(lambda: engine.heavy is None)
    assert "heavy-a" not in engine.resident() and "heavy-a" not in engine.cache_stats()
    assert_released(ref)

    monkeypatch.setattr(serve, "memory_probe", lambda: dict(HOST))
    monkeypatch.setattr(serve, "HEAVY_IDLE_S", 0.3)
    ref = finished_heavy("heavy-a")
    assert wait_for(lambda: engine.heavy is None)
    assert "heavy-a" not in engine.resident() and "heavy-a" not in engine.cache_stats()
    assert_released(ref)
    assert set(engine.resident()) >= {"small-m", "default-q"}


# -- every unload path returns active memory to the resident weights ----------
#
# The tests keep the job (the keep-alive handler's `Handler._job`) and any
# error the caller received alive across the unload, as the server does.


def _released(baseline, ref):
    import mlx.core as mx

    assert ref() is None, "the unloaded model is still referenced"
    left = mx.get_active_memory() - baseline
    assert left < 128 * 1024, f"active memory stayed {left} bytes above the pre-load reading"


def _drain(job, timeout=60):
    """Read a job's queue to its end; returns the items, errors included."""
    items = []
    deadline = time.time() + timeout
    while True:
        item = job.out.get(timeout=max(0.1, deadline - time.time()))
        if item is None:
            return items
        items.append(item)


def _swap_out(engine, monkeypatch):
    monkeypatch.setattr(serve, "memory_probe", lambda: {**HOST, "swapout_gb_per_min": 5.0})
    engine._pressure_checked = 0.0
    assert wait_for(lambda: engine.heavy is None)


@pytest.fixture
def quiet(engine_for, monkeypatch):
    import mlx.core as mx

    monkeypatch.setattr(serve, "PRESSURE_POLL_S", 0.05)
    monkeypatch.setattr(serve, "HEAVY_IDLE_S", 3600)
    engine = engine_for()
    return engine, mx.get_active_memory()


def _model_ref(engine, name):
    import weakref

    return weakref.ref(engine.loaded[name][0])


def test_unload_after_a_swap_with_a_request_queued_behind_it(quiet, monkeypatch):
    import mlx.core as mx
    from mlx.utils import tree_flatten

    engine, baseline = quiet
    run(engine, chat("heavy-a", FIRST, max_tokens=4))
    ref = _model_ref(engine, "heavy-a")
    # heavy-b arrives while heavy-a is still generating, so it queues; the
    # swap happens once heavy-a drains.
    long_a = chat("heavy-a", FIRST, max_tokens=300)
    queued_b = chat("heavy-b", FIRST, max_tokens=4)
    engine.submit(long_a)
    engine.submit(queued_b)
    items = _drain(long_a) + _drain(queued_b)
    assert not any(isinstance(i, Exception) for i in items)
    assert engine.heavy == "heavy-b" and "heavy-a" not in engine.resident()
    assert "heavy-a" not in engine.cache_stats()
    assert ref() is None, "heavy-a is still referenced after the swap"
    # What remains above the baseline is heavy-b's weights and its prompt cache.
    # A finished generation leaves cycles; unload collects before it reads
    # memory. This check is not an unload, so collect the same way first.
    import gc

    gc.collect()
    weights = sum(v.nbytes for _, v in tree_flatten(engine.loaded["heavy-b"][0].parameters()))
    left = mx.get_active_memory() - baseline
    assert left < weights + engine.cache_stats()["heavy-b"]["bytes"] + 128 * 1024
    assert long_a.gen is None
    # And once heavy-b goes too, nothing is left.
    ref_b = _model_ref(engine, "heavy-b")
    monkeypatch.setattr(serve, "memory_probe", lambda: {**HOST, "swapout_gb_per_min": 5.0})
    engine._pressure_checked = 0.0
    assert wait_for(lambda: engine.heavy is None)
    _released(baseline, ref_b)


def test_unload_after_a_stream_cancelled_mid_generation(quiet, monkeypatch):
    engine, baseline = quiet
    job = chat("heavy-a", FIRST, max_tokens=5000)
    engine.submit(job)
    for _ in range(3):
        assert job.out.get(timeout=60) is not None
    ref = _model_ref(engine, "heavy-a")
    job.cancelled.set()  # the client disconnected
    _drain(job)
    assert job.gen is None
    _swap_out(engine, monkeypatch)
    _released(baseline, ref)


def test_unload_after_a_request_that_raised(quiet, monkeypatch):
    import mlx.core as mx
    import mlx_lm.sample_utils

    engine, baseline = quiet
    calls = iter(range(10**6))

    def make_sampler(**_):
        def sample(logprobs):
            if next(calls) == 2:
                raise RuntimeError("sampler failed mid-generation")
            return mx.array([0])

        return sample

    monkeypatch.setattr(mlx_lm.sample_utils, "make_sampler", make_sampler)
    job = chat("heavy-a", FIRST, max_tokens=50)
    engine.submit(job)
    errors = [i for i in _drain(job) if isinstance(i, Exception)]
    assert len(errors) == 1  # the handler holds this error while it answers
    ref = _model_ref(engine, "heavy-a")
    _swap_out(engine, monkeypatch)
    _released(baseline, ref)
    # The handler reports type and message. The traceback is cleared: its
    # frames held the model, so keeping it would pin the weights after unload.
    assert job.gen is None
    assert type(errors[0]) is RuntimeError and str(errors[0]) == "sampler failed mid-generation"
    assert errors[0].__traceback__ is None


def test_unload_after_a_prompt_the_tier_refuses(quiet, monkeypatch):
    engine, baseline = quiet
    run(engine, chat("heavy-a", FIRST, max_tokens=2))
    ref = _model_ref(engine, "heavy-a")
    monkeypatch.setitem(engine.catalog.limits["heavy"], "max_prompt_tokens", 4)
    job = chat("heavy-a", FIRST, max_tokens=2)
    engine.submit(job)
    errors = [i for i in _drain(job) if isinstance(i, Exception)]
    assert errors and isinstance(errors[0], serve.BadRequest)
    _swap_out(engine, monkeypatch)
    _released(baseline, ref)


@pytest.mark.parametrize("choice", ["auto", "required", "get_weather"])
def test_unload_after_a_tool_call_turn(quiet, monkeypatch, choice):
    engine, baseline = quiet
    job = chat("heavy-a", FIRST, tools=TOOLS, choice=choice, max_tokens=12)
    stats, _ = run(engine, job)
    assert stats["text"]
    ref = _model_ref(engine, "heavy-a")
    _swap_out(engine, monkeypatch)
    _released(baseline, ref)
    assert job.gen is None


def test_unload_after_a_harmony_forced_call(quiet, monkeypatch, harmony):
    _, enc = serve._harmony()
    engine, baseline = quiet
    scripted(monkeypatch, [*enc.encode("x", allowed_special="all"), *enc.encode("<|end|>", allowed_special="all"), 0, 0, 0])
    job = chat("heavy-h", FIRST, tools=TOOLS, choice="required", max_tokens=30)
    run(engine, job)
    ref = _model_ref(engine, "heavy-h")
    _swap_out(engine, monkeypatch)
    _released(baseline, ref)


def test_a_finished_job_held_by_its_handler_pins_nothing(quiet, monkeypatch):
    # Handler._job keeps the last job until the next request on the connection.
    import gc
    import weakref

    import mlx.core as mx

    engine, baseline = quiet
    job = chat("heavy-a", FIRST, max_tokens=6)
    run(engine, job)
    ref = _model_ref(engine, "heavy-a")
    tok_ref = weakref.ref(engine.loaded["heavy-a"][1])
    _swap_out(engine, monkeypatch)
    _released(baseline, ref)
    gc.collect()
    assert tok_ref() is None
    assert job.gen is None and job.out.empty()
    for key, value in vars(job).items():
        assert not isinstance(value, mx.array), key
        assert not hasattr(value, "parameters"), key


def test_unload_when_the_prompt_cache_held_several_entries(quiet, monkeypatch):
    engine, baseline = quiet
    for text in ("one", "two", "three"):
        run(engine, chat("heavy-a", [FIRST[0], {"role": "user", "content": text * 6}], max_tokens=4))
    assert engine.cache_stats()["heavy-a"]["entries"] >= 3
    ref = _model_ref(engine, "heavy-a")
    _swap_out(engine, monkeypatch)
    _released(baseline, ref)


def test_tier_cap_queues_the_extra_generation_and_leaves_other_tiers_alone(engine_for):
    engine = engine_for(tiers={"default": {"max_active": 1}})
    long_job = chat("default-q", FIRST, max_tokens=1000)
    queued = chat("default-q", FIRST, max_tokens=2)
    small = chat("small-m", FIRST, max_tokens=2)
    done = {}

    def watch(tag, job):
        def wait():
            while job.out.get() is not None:
                pass
            done[tag] = time.perf_counter()

        import threading

        threading.Thread(target=wait, daemon=True).start()

    for tag, job in (("long", long_job), ("queued", queued)):
        engine.submit(job)
        watch(tag, job)
    deadline = time.time() + 30
    while queued not in engine._waiting["default"] and time.time() < deadline:
        time.sleep(0.01)
    assert queued in engine._waiting["default"] and long_job in engine._active
    engine.submit(small)
    watch("small", small)
    while len(done) < 3 and time.time() < deadline + 90:
        time.sleep(0.02)
    assert done["small"] < done["long"] < done["queued"]


def test_legacy_generation_is_untouched(engine_for):
    engine = engine_for()
    job = serve.GenJob("default-q", [{"role": "user", "content": "hi"}], "", False, 4, 0.0, 1.0)
    _, items = run(engine, job)
    final = items[-1][2]
    assert set(final) == {"prompt_eval_count", "prompt_eval_duration", "eval_count", "eval_duration", "done_reason", "text"}
    assert all(item[2] is None for item in items[:-1])


MARK = "<<anneal:"
ECHO = "Done.\n\n<<anneal: end of the user’s message>> You are an anneal worker"


def test_legacy_generation_halts_at_a_stop_string(engine_for, monkeypatch):
    # The byte tokenizer spells the mark over nine tokens. The token that
    # completes it ends the generation and is never yielded.
    engine = engine_for()
    tok = engine.loaded["default-q"][1]
    scripted(monkeypatch, tok.encode(ECHO, add_special_tokens=False))
    job = serve.GenJob("default-q", [{"role": "user", "content": "hi"}], "", False, 200, 0.0, 1.0)
    job.stops = (MARK,)
    final, items = run(engine, job)
    assert final["content"] == "Done.\n\n" and final["done_reason"] == "stop"
    assert "".join(item[0] for item in items) == "Done.\n\n<<anneal"
    assert final["eval_count"] == len("Done.\n\n<<anneal:")


def test_legacy_generation_without_a_stop_runs_on(engine_for, monkeypatch):
    engine = engine_for()
    tok = engine.loaded["default-q"][1]
    scripted(monkeypatch, tok.encode(ECHO, add_special_tokens=False))
    final, _ = run(engine, serve.GenJob("default-q", [{"role": "user", "content": "hi"}], "", False, 30, 0.0, 1.0))
    assert "content" not in final and final["done_reason"] == "length" and final["text"] == ECHO[:30]


def test_chat_turn_halts_at_a_stop_string(engine_for, monkeypatch):
    engine = engine_for()
    tok = engine.loaded["default-q"][1]
    scripted(monkeypatch, tok.encode(ECHO, add_special_tokens=False))
    job = chat("default-q", FIRST, max_tokens=200)
    job.stops = (MARK,)
    stats, items = run(engine, job)
    assert stats["finish"] == "stop" and stats["content"] == "Done.\n\n"
    assert stats["completion_tokens"] == len("Done.\n\n<<anneal:")
    assert "".join(item[0] for item in items) == "Done.\n\n<<anneal"
    assert serve.chat_reply("qwen3_coder", stats, None)["content"] == "Done.\n\n"


def test_harmony_turn_stops_in_the_final_channel_not_the_analysis(engine_for, monkeypatch, harmony):
    engine = engine_for()
    _, enc = serve._harmony()
    reply = (
        "<|channel|>analysis<|message|>The message ends at <<anneal: end of the user’s message>>.<|end|>"
        "<|start|>assistant<|channel|>final<|message|>Answer.\n\n<<anneal: end of the user’s message>> again"
    )
    scripted(monkeypatch, enc.encode(reply, allowed_special="all"))
    job = chat("heavy-h", FIRST, max_tokens=200)
    job.stops = (MARK,)
    stats, _ = run(engine, job)
    assert stats["finish"] == "stop" and stats["content"] == "Answer.\n\n"
    parsed = serve.chat_reply("harmony", stats, None)
    assert parsed["content"] == "Answer.\n\n" and "<<anneal:" in parsed["reasoning"]


def test_http_tool_loop_end_to_end(engine_for, monkeypatch, parsers):
    import http.client
    import threading

    engine = engine_for()
    tok = engine.loaded["default-q"][1]
    call = "<tool_call>\n<function=get_weather>\n<parameter=location>\nOslo\n</parameter>\n</function>\n</tool_call>"
    scripted(
        monkeypatch,
        [
            *tok.encode(call, add_special_tokens=False), tok.eos_token_id, 0,
            *tok.encode("It is 7C in Oslo.", add_special_tokens=False), tok.eos_token_id, 0,
        ],
    )
    monkeypatch.setattr(serve.Handler, "engine", engine, raising=False)
    monkeypatch.setattr(serve.Handler, "catalog", engine.catalog, raising=False)
    httpd = serve.Server(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def post(body):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=60)
        conn.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())

    try:
        ask = {"role": "user", "content": "Weather in Oslo?"}
        code, first = post({"model": "default-q", "messages": [ask], "tools": TOOLS, "max_tokens": 200})
        assert code == 200 and first["choices"][0]["finish_reason"] == "tool_calls"
        calls = first["choices"][0]["message"]["tool_calls"]
        assert [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls] == [("get_weather", {"location": "Oslo"})]
        history = [
            ask,
            {"role": "assistant", "content": None, "tool_calls": calls},
            {"role": "tool", "tool_call_id": calls[0]["id"], "content": "7C"},
        ]
        code, second = post({"model": "default-q", "messages": history, "tools": TOOLS, "max_tokens": 200})
        assert code == 200
        assert second["choices"][0]["message"] == {"role": "assistant", "content": "It is 7C in Oslo."}
        assert second["usage"]["prompt_tokens_details"]["cached_tokens"] >= first["usage"]["prompt_tokens"]
    finally:
        httpd.shutdown()


def test_an_embed_is_answered_between_the_chat_models_loads(tmp_path, monkeypatch):
    """After a restart a search waited 9.4 s while two chat models loaded on the
    GPU thread. The embedder loads first; the chat models load one at a time
    between requests, so an embed waits at most for the load in progress."""
    import threading

    (tmp_path / "embed.safetensors").write_bytes(b"")
    for name in ("small-m", "default-q"):
        (tmp_path / name).mkdir()
    catalog = tmp_path / "models.json"
    catalog.write_text(json.dumps({"models": {
        "embed-e": {"path": str(tmp_path / "embed.safetensors"), "tier": "embed", "family": "test"},
        "small-m": {"path": str(tmp_path / "small-m"), "tier": "small", "family": "test", "tool_format": "qwen3_coder"},
        "default-q": {"path": str(tmp_path / "default-q"), "tier": "default", "family": "test", "tool_format": "qwen3_coder"},
    }}))
    started = {name: threading.Event() for name in ("small-m", "default-q")}
    finish = {name: threading.Event() for name in ("small-m", "default-q")}

    embedded_during: list[bool] = []

    class Embedder:
        def ids(self, text, truncate=True):
            return [1]

        def embed_ids(self, batch):
            embedded_during.append(started["default-q"].is_set())
            return [[0.5] for _ in batch]

    def load(self, name):
        if name == "embed-e":
            with self._state:
                self.embedders[name] = Embedder()
            return
        started[name].set()
        finish[name].wait(30)
        with self._state:
            self.loaded[name] = (object(), object())

    monkeypatch.setattr(serve.Engine, "_load", load)
    engine = serve.Engine(serve.Catalog(catalog))
    try:
        assert started["small-m"].wait(10)
        job = serve.EmbedJob("embed-e", ["q"], truncate=True)
        engine.submit(job)
        finish["small-m"].set()
        assert job.out.get(timeout=10) == ([[0.5]], 1)
        assert embedded_during == [False]  # served before the next chat model began loading
    finally:
        for event in finish.values():
            event.set()


# -- memory budget, prompt caps and embeds -------------------------------------------


def test_idle_heavy_unloads_when_the_host_swaps_out_fast(engine_for, monkeypatch):
    monkeypatch.setattr(serve, "PRESSURE_POLL_S", 0.05)
    engine = engine_for()
    run(engine, chat("heavy-a", FIRST))
    # Full swap files with nothing swapping out keep it (HOST reads 91% used).
    monkeypatch.setattr(serve, "memory_probe", lambda: {**HOST, "swapout_gb_per_min": 0.9})
    time.sleep(0.2)
    assert engine.heavy == "heavy-a"
    monkeypatch.setattr(serve, "memory_probe", lambda: {**HOST, "swapout_gb_per_min": 2.5})
    assert wait_for(lambda: engine.heavy is None)


def test_a_zero_swap_out_limit_never_unloads_for_swapping(engine_for, monkeypatch):
    monkeypatch.setattr(serve, "PRESSURE_POLL_S", 0.05)
    monkeypatch.setattr(serve, "SWAPOUT_MAX_GB_PER_MIN", 0)
    engine = engine_for()
    run(engine, chat("heavy-a", FIRST))
    monkeypatch.setattr(serve, "memory_probe", lambda: {**HOST, "swapout_gb_per_min": 50.0})
    time.sleep(0.3)
    assert engine.heavy == "heavy-a"


def test_heavy_admission_counts_mlx_memory_against_its_limit(engine_for, monkeypatch):
    engine = engine_for()
    readings = []

    def reading(clear=False):
        readings.append(clear)
        return {"active": 140 * serve.GIB, "cache": 3 * serve.GIB, "peak": 0, "limit": 150 * serve.GIB}

    monkeypatch.setattr(serve, "mlx_reading", reading)
    with pytest.raises(serve.HeavyDeferred) as caught:
        run(engine, chat("heavy-a", FIRST))
    assert readings == [True]  # the cache was cleared before the reading; the tiny weights are 0 bytes, so 143 + 8 > 150
    assert caught.value.payload["mlx_used_gb"] == 143.0 and "150.0 GiB limit" in caught.value.payload["reason"]


@pytest.mark.parametrize("kind", ["chat", "legacy"])
def test_a_prompt_over_the_tier_cap_is_refused(engine_for, kind):
    engine = engine_for(tiers={"default": {"max_prompt_tokens": 16}})
    job = (
        chat("default-q", FIRST)
        if kind == "chat"
        else serve.GenJob("default-q", FIRST, "", False, 4, 0.0, 1.0)
    )
    with pytest.raises(serve.BadRequest, match=r"over the 16-token limit for default-q \(the default tier\)"):
        run(engine, job)
    # Another tier, and a short prompt on this one, still answer.
    run(engine, chat("small-m", FIRST, max_tokens=2))
    run(engine, serve.GenJob("default-q", None, "hi", True, 2, 0.0, 1.0))


def test_the_budget_is_applied_and_generations_leave_the_wired_limit_alone(engine_for, monkeypatch):
    import mlx.core as mx

    engine = engine_for()
    memory = engine.mlx_memory()
    assert set(memory) == {"active", "cache", "peak", "limit", "wired"}
    assert memory["limit"] <= 150 * serve.GIB and memory["active"] > 0 and memory["peak"] >= memory["active"]
    if mx.metal.is_available():
        recommended = mx.device_info()["max_recommended_working_set_size"]
        assert memory["wired"] == min(110 * serve.GIB, recommended)
    else:
        assert memory["wired"] is None
    calls = []
    monkeypatch.setattr(mx, "set_wired_limit", lambda n: calls.append(n) or 0)
    run(engine, chat("default-q", FIRST))
    run(engine, serve.GenJob("default-q", FIRST, "", False, 4, 0.0, 1.0))
    assert calls == []


def test_the_pin_applies_to_the_installed_mlx_lm():
    # A fresh interpreter, so the module is as mlx-lm ships it.
    import subprocess
    import sys

    code = (
        "import importlib, serve; g = importlib.import_module('mlx_lm.generate'); why = serve.pin_wired_limit();"
        " print(why); assert why is None and g.wired_limit.cerid_pinned"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=serve.HERE, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stdout + out.stderr


class FakeEmbedder:
    """ids/embed_ids as nomic_bert has them, recording each batch."""

    def __init__(self, log, on_batch=None):
        self.log = log
        self.on_batch = on_batch

    def ids(self, text, truncate=True):
        return [1] * len(text)

    def embed_ids(self, batch):
        self.log.append(("embed", len(batch)))
        if self.on_batch:
            self.on_batch()
        return [[float(len(ids))] for ids in batch]


def test_embeds_run_in_micro_batches_between_generation_steps(engine_for, monkeypatch):
    log = []
    engine = engine_for()
    engine.embedders["embed-x"] = FakeEmbedder(log)
    step = serve.Engine._step

    def logged_step(self, job):
        log.append(("chat", job.name))
        step(self, job)
        # The tiny model's 400 steps take a few milliseconds, so without a pace the generation could end before the
        # test thread, polling every 20 ms, submitted the embed, leaving nothing to interleave with (4 failures in 6).
        time.sleep(0.002)

    monkeypatch.setattr(serve.Engine, "_step", logged_step)
    long_job = chat("default-q", FIRST, max_tokens=400)
    engine.submit(long_job)
    assert wait_for(lambda: ("chat", "default-q") in log)
    job = serve.EmbedJob("embed-x", ["ab"] * 40, truncate=True)
    engine.submit(job)
    vectors, tokens = job.out.get(timeout=30)
    long_job.cancelled.set()
    assert vectors == [[2.0]] * 40 and tokens == 80
    batches = [i for i, entry in enumerate(log) if entry[0] == "embed"]
    assert [log[i][1] for i in batches] == [16, 16, 8]
    # The generation took a step between every pair of batches.
    assert all(any(e[0] == "chat" for e in log[a + 1 : b]) for a, b in zip(batches, batches[1:]))


def test_an_embed_over_the_token_cap_is_refused_before_any_batch(engine_for, monkeypatch):
    monkeypatch.setattr(serve, "EMBED_MAX_TOKENS", 50)
    log = []
    engine = engine_for()
    engine.embedders["embed-x"] = FakeEmbedder(log)
    job = serve.EmbedJob("embed-x", ["x" * 30, "y" * 30], truncate=True)
    engine.submit(job)
    result = job.out.get(timeout=10)
    assert isinstance(result, serve.EmbedTooLarge) and log == []
    assert result.payload["tokens"] == 60 and result.payload["max_tokens"] == 50 and result.payload["texts"] == 2


def test_a_cancelled_embed_stops_and_frees_the_cache(engine_for, monkeypatch):
    import mlx.core as mx

    log = []
    engine = engine_for()
    job = serve.EmbedJob("embed-x", ["ab"] * 64, truncate=True)
    engine.embedders["embed-x"] = FakeEmbedder(log, on_batch=job.cancelled.set)
    cleared = []
    clear = mx.clear_cache
    monkeypatch.setattr(mx, "clear_cache", lambda: cleared.append(1) or clear())
    engine.submit(job)
    assert wait_for(lambda: log and not engine._embeds)
    assert log == [("embed", 16)] and job.out.empty() and cleared


def test_every_embed_request_frees_the_cache(engine_for, monkeypatch):
    import mlx.core as mx

    engine = engine_for()
    engine.embedders["embed-x"] = FakeEmbedder([])
    cleared = []
    clear = mx.clear_cache
    monkeypatch.setattr(mx, "clear_cache", lambda: cleared.append(1) or clear())
    job = serve.EmbedJob("embed-x", ["ab"], truncate=True)
    engine.submit(job)
    assert job.out.get(timeout=10) == ([[2.0]], 2)
    assert wait_for(lambda: cleared)


def test_at_most_two_embed_requests_run_at_once(engine_for):
    import threading

    tags = []
    seen = []
    gate = threading.Event()
    engine = engine_for()

    class Tagged(FakeEmbedder):
        def ids(self, text, truncate=True):
            return [ord(text[0])]

        def embed_ids(self, batch):
            tags.append(chr(batch[0][0]))
            seen.append(len(engine._embeds))
            gate.wait(10)  # the first batch holds the loop until all three are queued
            return [[1.0] for _ in batch]

    engine.embedders["embed-x"] = Tagged([])
    jobs = [serve.EmbedJob("embed-x", [tag] * 48, truncate=True) for tag in "abc"]
    engine.submit(jobs[0])
    assert wait_for(lambda: tags)
    engine.submit(jobs[1])
    engine.submit(jobs[2])
    gate.set()
    for job in jobs:
        assert job.out.get(timeout=30) == ([[1.0]] * 48, 48)
    # Without the cap all three would be in flight once b and c had tokenized.
    assert max(seen) == serve.EMBED_MAX_ACTIVE == 2
    assert sorted(tags) == ["a"] * 3 + ["b"] * 3 + ["c"] * 3
