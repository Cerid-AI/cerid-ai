# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""HTTP handling against a fake engine: shapes, errors, and the untouched Ollama path."""

from __future__ import annotations

import http.client
import json
import re
import socket
import threading
import time

import pytest
import serve

TOOLS = [
    {
        "type": "function",
        "function": {"name": "get_weather", "parameters": {"type": "object", "properties": {"location": {"type": "string"}}}},
    }
]
QWEN_CALL = "<tool_call>\n<function=get_weather>\n<parameter=location>\nParis\n</parameter>\n</function>\n</tool_call>"


def write_catalog(tmp_path, tiers=None, **extra_rows):
    rows = {
        "small-q": {"tier": "small", "family": "qwen3_5", "tool_format": "qwen3_coder"},
        "default-g": {"tier": "default", "family": "gemma4", "tool_format": "gemma4"},
        "heavy-o": {"tier": "heavy", "family": "gpt-oss", "tool_format": "harmony"},
        "plain": {"tier": "heavy", "family": "llama"},
        "embed-n": {"tier": "embed", "family": "nomic-bert"},
        **extra_rows,
    }
    models = {}
    for name, spec in rows.items():
        d = tmp_path / name
        if spec["tier"] == "embed":
            d.write_bytes(b"")
        else:
            d.mkdir(exist_ok=True)
        models[name] = {"path": str(d), **spec}
    raw = {"models": models, "aliases": {"old-small": "small"}}
    if tiers is not None:
        raw["tiers"] = tiers
    path = tmp_path / "models.json"
    path.write_text(json.dumps(raw))
    return path


def stats(text="", tokens=(), finish="stop", prompt=100, cached=40, completion=7):
    return {
        "prompt_tokens": prompt,
        "cached_tokens": cached,
        "completion_tokens": completion,
        "prompt_eval_duration": 5,
        "eval_duration": 6,
        "finish": finish,
        "text": text,
        "tokens": list(tokens),
    }


MLX_MEMORY = {"active": 18 * serve.GIB, "cache": serve.GIB, "peak": 40 * serve.GIB, "limit": 150 * serve.GIB, "wired": 110 * serve.GIB}


class FakeEngine:
    def __init__(self) -> None:
        self._state = threading.Lock()
        self.load_errors = {}
        self.heavy = None
        self.jobs = []
        self.items = []
        self.hold = False  # take the job and never answer it
        self.stalled_s = None

    def gpu_loop(self):
        return {"stalled_s": self.stalled_s, "since_pass_s": 0.0, "waiting": 0, "doing": "waiting for requests"}

    def resident(self):
        return ["small-q", "default-g"]

    def cache_stats(self):
        return {"default-g": {"entries": 2, "bytes": 1024}}

    def mlx_memory(self):
        return dict(MLX_MEMORY)

    def submit(self, job):
        self.jobs.append(job)
        if self.hold:
            return
        for item in self.items:
            job.out.put(item)
        job.out.put(None)


@pytest.fixture
def server(tmp_path, monkeypatch):
    catalog = serve.Catalog(write_catalog(tmp_path))
    engine = FakeEngine()
    monkeypatch.setattr(serve.Handler, "engine", engine, raising=False)
    monkeypatch.setattr(serve.Handler, "catalog", catalog, raising=False)
    httpd = serve.Server(("127.0.0.1", 0), serve.Handler)
    engine.port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def post(path, body):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type"), resp.read()

    def get(path):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())

    yield engine, post, get
    httpd.shutdown()


def v1(model, **body):
    return {"model": model, "messages": [{"role": "user", "content": "Weather in Paris?"}], **body}


# -- /v1/chat/completions --------------------------------------------------------


def test_v1_tool_call(server, parsers):
    engine, post, _ = server
    engine.items = [("", True, stats(QWEN_CALL))]
    code, ctype, raw = post("/v1/chat/completions", v1("small-q", tools=TOOLS, max_tokens=64))
    assert code == 200 and ctype == "application/json"
    body = json.loads(raw)
    job = engine.jobs[0]
    assert isinstance(job, serve.ChatJob) and job.tools == TOOLS and job.choice == "auto" and job.max_tokens == 64
    assert body["object"] == "chat.completion" and body["model"] == "small-q" and body["id"].startswith("chatcmpl-")
    choice = body["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["type"] == "function" and call["function"] == {"name": "get_weather", "arguments": '{"location": "Paris"}'}
    assert choice["message"]["content"] is None
    assert body["usage"] == {
        "prompt_tokens": 100,
        "completion_tokens": 7,
        "total_tokens": 107,
        "prompt_tokens_details": {"cached_tokens": 40},
    }


def test_v1_unparseable_call_comes_back_as_content(server, parsers):
    engine, post, _ = server
    broken = QWEN_CALL.replace("<function=get_weather>", "<function get_weather")
    engine.items = [("", True, stats(broken))]
    body = json.loads(post("/v1/chat/completions", v1("small-q", tools=TOOLS))[2])
    assert body["choices"][0]["finish_reason"] == "invalid_tool_call"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": broken}


def test_v1_plain_chat(server):
    engine, post, _ = server
    engine.items = [("", True, stats("Hello there."))]
    body = json.loads(post("/v1/chat/completions", v1("default-g"))[2])
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "Hello there."}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert engine.jobs[0].tools is None


def test_v1_no_model_is_the_default(server):
    engine, post, _ = server
    engine.items = [("", True, stats("x"))]
    post("/v1/chat/completions", {"messages": [{"role": "user", "content": "x"}]})
    assert engine.jobs[0].name == "default-g"


def test_v1_tool_choice_none_offers_no_tools(server):
    engine, post, _ = server
    engine.items = [("", True, stats(QWEN_CALL))]
    body = json.loads(post("/v1/chat/completions", v1("small-q", tools=TOOLS, tool_choice="none"))[2])
    assert engine.jobs[0].tools is None
    assert body["choices"][0]["finish_reason"] == "stop" and "tool_calls" not in body["choices"][0]["message"]


@pytest.mark.parametrize(
    ("body", "code", "needle"),
    [
        (v1("small-q", tools=TOOLS, stream=True), 400, "stream is not supported with tools"),
        (v1("plain", tools=TOOLS), 400, "has no tool format"),
        (v1("nope"), 404, "not found"),
        (v1("small-q", tools=TOOLS, tool_choice="sometimes"), 400, "tool_choice"),
        (v1("small-q", max_tokens=0), 400, "max_tokens"),
        ({"model": "small-q", "messages": []}, 400, "messages"),
    ],
)
def test_v1_request_errors(server, body, code, needle):
    engine, post, _ = server
    got, _, raw = post("/v1/chat/completions", body)
    error = json.loads(raw)["error"]
    assert got == code and needle in error["message"] and "type" in error
    assert engine.jobs == []


def test_v1_error_raised_while_rendering_is_a_400(server):
    engine, post, _ = server
    engine.items = [serve.BadRequest("the model's chat template rejected the messages")]
    code, _, raw = post("/v1/chat/completions", v1("small-q"))
    assert code == 400 and "chat template" in json.loads(raw)["error"]["message"]


def test_v1_stream_render_error_is_still_a_400(server):
    engine, post, _ = server
    engine.items = [serve.BadRequest("No user query found in messages.")]
    code, ctype, raw = post("/v1/chat/completions", v1("small-q", stream=True))
    assert code == 400 and ctype == "application/json" and "No user query" in json.loads(raw)["error"]["message"]


def test_v1_engine_failure_is_a_500(server):
    engine, post, _ = server
    engine.items = [RuntimeError("metal went away")]
    code, _, raw = post("/v1/chat/completions", v1("small-q"))
    assert code == 500 and "metal went away" in json.loads(raw)["error"]["message"]


def events(raw: bytes) -> list:
    out = []
    for block in raw.decode().split("\n\n"):
        if block.startswith("data: "):
            data = block[len("data: ") :]
            out.append(data if data == "[DONE]" else json.loads(data))
    return out


def test_v1_stream_without_tools(server):
    engine, post, _ = server
    engine.items = [("Hel", False, 1), ("lo", False, 2), ("", True, stats("Hello"))]
    code, ctype, raw = post("/v1/chat/completions", v1("default-g", stream=True, stream_options={"include_usage": True}))
    assert code == 200 and ctype == "text/event-stream"
    got = events(raw)
    assert got[-1] == "[DONE]"
    chunks = got[:-1]
    assert all(c["object"] == "chat.completion.chunk" and c["id"] == chunks[0]["id"] for c in chunks)
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"]) == "Hello"
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"]["prompt_tokens"] == 100


def test_v1_stream_holds_control_text(server):
    engine, post, _ = server
    engine.items = [("Hi", False, 1), ("<|channel>thought", False, 2), ("<channel|> there", False, 3), ("", True, stats("Hi<|channel>thought<channel|> there"))]
    got = events(post("/v1/chat/completions", v1("default-g", stream=True))[2])
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in got[:-1] if c["choices"])
    assert "<|" not in text and "<channel|>" not in text


STRAY_CLOSER = [("5: Wrong", False, 1), (" sign.", False, 2), ("<channel|>", False, 3), ("\n", False, 4), ("", True, stats("5: Wrong sign.<channel|>\n"))]


def test_v1_stream_keeps_the_answer_before_a_stray_closer(server):
    engine, post, _ = server
    engine.items = STRAY_CLOSER
    got = events(post("/v1/chat/completions", v1("default-g", stream=True))[2])
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in got[:-1] if c["choices"]) == "5: Wrong sign."


def test_api_chat_stream_keeps_the_answer_before_a_stray_closer(server):
    engine, post, _ = server
    engine.items = [*STRAY_CLOSER[:-1], ("", True, {**stats("5: Wrong sign.<channel|>\n"), "done_reason": "stop"})]
    _, _, raw = post("/api/chat", {"model": "default-g", "messages": [{"role": "user", "content": "hi"}]})
    lines = [json.loads(line) for line in raw.decode().splitlines() if line]
    assert "".join(x["message"]["content"] for x in lines) == "5: Wrong sign."


def test_v1_stream_harmony_sends_only_the_final_channel(server, harmony):
    engine, post, _ = server
    _, enc = serve._harmony()
    tokens = enc.encode("<|channel|>analysis<|message|>Think.<|end|><|start|>assistant<|channel|>final<|message|>Hello world<|return|>", allowed_special="all")
    engine.items = [*[("?", False, t) for t in tokens], ("", True, stats("", tokens))]
    got = events(post("/v1/chat/completions", v1("heavy-o", stream=True))[2])
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in got[:-1] if c["choices"])
    assert text == "Hello world"


def test_v1_harmony_reply_has_reasoning_content(server, harmony):
    engine, post, _ = server
    _, enc = serve._harmony()
    tokens = enc.encode(
        "<|channel|>analysis<|message|>Use the tool.<|end|><|start|>assistant<|channel|>commentary to=functions.get_weather <|constrain|>json<|message|>"
        '{"location":"Paris"}<|call|>',
        allowed_special="all",
    )
    engine.items = [("", True, stats("", tokens))]
    body = json.loads(post("/v1/chat/completions", v1("heavy-o", tools=TOOLS))[2])
    message = body["choices"][0]["message"]
    assert message["reasoning_content"] == "Use the tool."
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"location": "Paris"}


# -- /api/chat --------------------------------------------------------------------

LEGACY_ITEMS = [
    ("Hel", False, None),
    ("lo", False, None),
    ("", True, {"prompt_eval_count": 3, "prompt_eval_duration": 1, "eval_count": 2, "eval_duration": 2, "done_reason": "stop", "text": "Hello"}),
]


def test_api_chat_without_tools_is_the_unchanged_path(server):
    engine, post, _ = server
    engine.items = LEGACY_ITEMS
    code, _, raw = post("/api/chat", {"model": "old-small", "stream": False, "messages": [{"role": "user", "content": "hi"}]})
    body = json.loads(raw)
    job = engine.jobs[0]
    assert type(job) is serve.GenJob
    assert (job.name, job.messages, job.prompt, job.raw, job.max_tokens, job.temperature, job.top_p) == (
        "small-q",
        [{"role": "user", "content": "hi"}],
        "",
        False,
        256,
        0.0,
        None,
    )
    assert code == 200
    assert list(body) == [
        "model",
        "created_at",
        "message",
        "done",
        "prompt_eval_count",
        "prompt_eval_duration",
        "eval_count",
        "eval_duration",
        "done_reason",
        "total_duration",
    ]
    assert body["model"] == "old-small" and body["message"] == {"role": "assistant", "content": "Hello"} and body["done"] is True


def test_api_chat_stream_without_tools_is_the_unchanged_path(server):
    engine, post, _ = server
    engine.items = LEGACY_ITEMS
    code, ctype, raw = post("/api/chat", {"model": "small-q", "messages": [{"role": "user", "content": "hi"}]})
    lines = [json.loads(line) for line in raw.decode().splitlines() if line]
    assert code == 200 and ctype == "application/x-ndjson"
    assert [x["message"]["content"] for x in lines] == ["Hel", "lo", ""]
    assert [x["done"] for x in lines] == [False, False, True]
    assert list(lines[0]) == ["model", "created_at", "message", "done"]
    assert "text" not in lines[-1] and lines[-1]["eval_count"] == 2


def test_api_chat_empty_tools_is_the_unchanged_path(server):
    engine, post, _ = server
    engine.items = LEGACY_ITEMS
    post("/api/chat", {"model": "small-q", "stream": False, "tools": [], "messages": [{"role": "user", "content": "hi"}]})
    assert type(engine.jobs[0]) is serve.GenJob


def test_api_chat_tools_need_stream_false(server):
    engine, post, _ = server
    code, _, raw = post("/api/chat", {"model": "small-q", "tools": TOOLS, "messages": [{"role": "user", "content": "hi"}]})
    assert code == 400 and "stream" in json.loads(raw)["error"] and engine.jobs == []


def test_api_chat_tools_ollama_shape(server, parsers):
    engine, post, _ = server
    engine.items = [("", True, stats(QWEN_CALL))]
    code, _, raw = post(
        "/api/chat",
        {"model": "small-q", "stream": False, "tools": TOOLS, "messages": [{"role": "user", "content": "hi"}], "options": {"num_predict": 99}},
    )
    body = json.loads(raw)
    assert code == 200
    assert body["message"] == {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "get_weather", "arguments": {"location": "Paris"}}}]}
    assert body["done"] is True and body["done_reason"] == "tool_calls"
    assert body["prompt_eval_count"] == 100 and body["eval_count"] == 7
    assert engine.jobs[0].max_tokens == 99


def test_api_generate_is_the_unchanged_path(server):
    engine, post, _ = server
    engine.items = LEGACY_ITEMS
    body = json.loads(post("/api/generate", {"model": "small-q", "prompt": "hi", "raw": True})[2])
    job = engine.jobs[0]
    assert type(job) is serve.GenJob and job.raw is True and job.prompt == "hi"
    assert body["response"] == "Hello"


# -- stop strings -----------------------------------------------------------------

MARK = "<<anneal:"
# What the engine yields when the reply runs into a stop: the tokens before the
# one that completed it (a split "<<anneal"), then stats with the answer cut short.
STOPPED = [
    ("Done.", False, None),
    ("\n\n<", False, None),
    ("<anneal", False, None),
    ("", True, {"prompt_eval_count": 3, "prompt_eval_duration": 1, "eval_count": 4, "eval_duration": 2,
                "done_reason": "stop", "text": "Done.\n\n<<anneal:", "content": "Done.\n\n"}),
]


def ndjson(raw: bytes) -> list:
    return [json.loads(line) for line in raw.decode().splitlines() if line]


def test_api_chat_stop_cuts_the_answer(server):
    engine, post, _ = server
    engine.items = STOPPED
    code, _, raw = post("/api/chat", {"model": "default-g", "stream": False, "messages": USER, "options": {"stop": [MARK]}})
    body = json.loads(raw)
    assert code == 200 and engine.jobs[0].stops == (MARK,)
    assert body["message"]["content"] == "Done.\n\n" and body["done_reason"] == "stop"
    assert "content" not in body and "text" not in body


def test_api_chat_stream_holds_back_a_stop_split_over_tokens(server):
    engine, post, _ = server
    engine.items = STOPPED
    lines = ndjson(post("/api/chat", {"model": "default-g", "messages": USER, "options": {"stop": MARK}})[2])
    sent = [x["message"]["content"] for x in lines]
    assert "".join(sent) == "Done.\n\n" and not any("<" in s for s in sent)
    assert lines[-1]["done"] is True and lines[-1]["done_reason"] == "stop" and "content" not in lines[-1]


def test_api_generate_stop_cuts_the_response(server):
    engine, post, _ = server
    engine.items = STOPPED
    body = json.loads(post("/api/generate", {"model": "default-g", "prompt": "hi", "stream": False, "options": {"stop": [MARK]}})[2])
    assert body["response"] == "Done.\n\n" and body["done_reason"] == "stop"


def test_api_chat_stream_sends_a_held_prefix_that_was_not_a_stop(server):
    engine, post, _ = server
    engine.items = [
        ("a <", False, None),
        ("<an", False, None),
        ("swer", False, None),
        ("", True, {**LEGACY_ITEMS[-1][2], "text": "a <<answer"}),
    ]
    sent = [x["message"]["content"] for x in ndjson(post("/api/chat", {"model": "default-g", "messages": USER, "options": {"stop": [MARK]}})[2])]
    assert sent == ["a ", "<<answer", ""]


def test_api_chat_stream_sends_a_held_prefix_when_the_reply_ends_inside_it(server):
    engine, post, _ = server
    engine.items = [("x <", False, None), ("", True, {**LEGACY_ITEMS[-1][2], "text": "x <"})]
    lines = ndjson(post("/api/chat", {"model": "default-g", "messages": USER, "options": {"stop": [MARK]}})[2])
    assert [x["message"]["content"] for x in lines] == ["x ", "<"] and lines[-1]["done_reason"] == "stop"


def test_api_chat_stream_keeps_held_back_whitespace(server):
    # "\n\n" is held as the start of the stop, and the reply ends there. The
    # final text has a closer that visible() strips around, whitespace and all;
    # the held text goes out as written, as it would with no stop set.
    engine, post, _ = server
    engine.items = [("Done.", False, None), ("\n\n", False, None),
                    ("", True, {**LEGACY_ITEMS[-1][2], "text": "Done.\n\n<channel|>"})]
    lines = ndjson(post("/api/chat", {"model": "default-g", "messages": USER, "options": {"stop": ["\n\nEND"]}})[2])
    assert "".join(x["message"]["content"] for x in lines) == "Done.\n\n"


def test_v1_stop_cuts_the_answer(server):
    engine, post, _ = server
    engine.items = [("", True, {**stats("Done.\n\n<<anneal:"), "content": "Done.\n\n"})]
    body = json.loads(post("/v1/chat/completions", v1("default-g", stop=[MARK]))[2])
    assert engine.jobs[0].stops == (MARK,)
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "Done.\n\n"}
    assert body["choices"][0]["finish_reason"] == "stop"


def test_v1_stream_holds_back_a_stop_split_over_tokens(server):
    engine, post, _ = server
    engine.items = [("Done.", False, 1), ("\n\n<", False, 2), ("<anneal", False, 3), ("", True, {**stats("Done.\n\n<<anneal:"), "content": "Done.\n\n"})]
    got = events(post("/v1/chat/completions", v1("default-g", stream=True, stop=MARK))[2])
    deltas = [c["choices"][0]["delta"].get("content", "") for c in got[:-1] if c["choices"]]
    assert "".join(deltas) == "Done.\n\n" and not any("<" in d for d in deltas)
    assert got[-2]["choices"][0]["finish_reason"] == "stop"


def test_v1_stream_sends_a_held_prefix_that_was_not_a_stop(server):
    engine, post, _ = server
    engine.items = [("x <", False, 1), ("<b", False, 2), ("", True, stats("x <<b"))]
    got = events(post("/v1/chat/completions", v1("default-g", stream=True, stop=[MARK]))[2])
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in got[:-1] if c["choices"]) == "x <<b"


def test_v1_stream_sends_a_held_prefix_when_the_reply_ends_inside_it(server):
    engine, post, _ = server
    engine.items = [("x <", False, 1), ("", True, stats("x <"))]
    got = events(post("/v1/chat/completions", v1("default-g", stream=True, stop=[MARK]))[2])
    assert [c["choices"][0]["delta"].get("content") for c in got[1:-1] if c["choices"]] == ["x ", "<", None]


def test_v1_stream_harmony_stop_applies_to_the_final_channel(server, harmony):
    engine, post, _ = server
    _, enc = serve._harmony()
    # The analysis quotes the mark and does not stop the reply; the final
    # channel runs into it, and the token that completed it is never yielded.
    tokens = enc.encode(
        "<|channel|>analysis<|message|>It ends at <<anneal: here.<|end|><|start|>assistant<|channel|>final<|message|>Hello <<anneal",
        allowed_special="all",
    )
    engine.items = [*[("?", False, t) for t in tokens], ("", True, {**stats("", tokens), "content": "Hello "})]
    got = events(post("/v1/chat/completions", v1("heavy-o", stream=True, stop=[MARK]))[2])
    deltas = [c["choices"][0]["delta"].get("content", "") for c in got[:-1] if c["choices"]]
    assert "".join(deltas) == "Hello " and not any("<" in d for d in deltas)


def test_no_stop_leaves_the_job_without_one(server):
    engine, post, _ = server
    engine.items = LEGACY_ITEMS
    post("/api/chat", {"model": "default-g", "stream": False, "messages": USER})
    engine.items = [("", True, stats("x"))]
    post("/v1/chat/completions", v1("default-g"))
    assert [job.stops for job in engine.jobs] == [(), ()]


BAD_STOPS = [5, [1], [""], [MARK, None], {"a": 1}, ["s"] * (serve.MAX_STOPS + 1)]


@pytest.mark.parametrize("stop", BAD_STOPS)
def test_api_bad_stop_is_a_400(server, stop):
    engine, post, _ = server
    code, _, raw = post("/api/chat", {"model": "default-g", "messages": USER, "options": {"stop": stop}})
    assert code == 400 and "stop" in json.loads(raw)["error"] and engine.jobs == []


@pytest.mark.parametrize("stop", BAD_STOPS)
def test_v1_bad_stop_is_a_400(server, stop):
    engine, post, _ = server
    code, _, raw = post("/v1/chat/completions", v1("default-g", stop=stop))
    assert code == 400 and "stop" in json.loads(raw)["error"]["message"] and engine.jobs == []


def test_stop_with_tools_is_a_400(server):
    engine, post, _ = server
    code, _, raw = post("/v1/chat/completions", v1("small-q", tools=TOOLS, stop=[MARK]))
    assert code == 400 and "stop is not supported with tools" in json.loads(raw)["error"]["message"]
    code, _, raw = post("/api/chat", {"model": "small-q", "stream": False, "tools": TOOLS, "messages": USER, "options": {"stop": [MARK]}})
    assert code == 400 and "stop is not supported with tools" in json.loads(raw)["error"]
    assert engine.jobs == []


def test_health_reports_tools_limits_and_cache(server):
    _, _, get = server
    code, body = get("/health")
    assert code == 200
    assert body["tools"] == {"small-q": "qwen3_coder", "default-g": "gemma4", "heavy-o": "harmony"}
    assert body["limits"]["default"]["max_active"] == 2
    assert body["limits"]["heavy"]["max_prompt_tokens"] == 131072
    assert body["prompt_cache"] == {"default-g": {"entries": 2, "bytes": 1024}}


def test_health_says_stalled_when_the_gpu_thread_stops_stepping(server):
    _, _, get = server
    engine = serve.Handler.engine
    code, body = get("/health")
    assert (code, body["status"], body["gpu_loop"]["stalled_s"]) == (200, "ok", None)
    engine.stalled_s = 300.0
    code, body = get("/health")
    assert (code, body["status"], body["gpu_loop"]["stalled_s"]) == (200, "stalled", 300.0)


# -- the heavy slot and host memory ------------------------------------------------

DEFERRED = {
    "reason": "the host is swapping out 3.5 GiB a minute, over 1; memory pressure is warn",
    "need_gb": 67.0,
    "mlx_used_gb": 18.0,
    "mlx_limit_gb": 150.0,
    "available_gb": 41.2,
    "host_reserve_gb": 24,
    "swapout_gb_per_min": 3.5,
    "pressure": "warn",
}
USER = [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/chat", {"model": "heavy-o", "stream": False, "messages": USER}),
        ("/api/chat", {"model": "heavy-o", "messages": USER}),  # streams by default
        ("/api/generate", {"model": "heavy-o", "prompt": "hi"}),
        ("/api/chat", {"model": "heavy-o", "stream": False, "tools": TOOLS, "messages": USER}),
    ],
)
def test_deferred_heavy_load_is_a_503_on_the_ollama_routes(server, path, body):
    engine, post, _ = server
    engine.items = [serve.HeavyDeferred("heavy-o", DEFERRED)]
    code, ctype, raw = post(path, body)
    assert code == 503 and ctype == "application/json"
    assert json.loads(raw) == {"error": "heavy deferred: memory", "model": "heavy-o", **DEFERRED}


@pytest.mark.parametrize("extra", [{}, {"stream": True}, {"tools": TOOLS}])
def test_deferred_heavy_load_is_a_503_on_v1(server, extra):
    engine, post, _ = server
    engine.items = [serve.HeavyDeferred("heavy-o", DEFERRED)]
    code, ctype, raw = post("/v1/chat/completions", v1("heavy-o", **extra))
    body = json.loads(raw)
    assert code == 503 and ctype == "application/json"
    assert body["error"]["message"] == "heavy deferred: memory" and body["error"]["code"] == "heavy_deferred"
    assert {k: body[k] for k in DEFERRED} == DEFERRED


def test_other_engine_failures_are_still_500(server):
    engine, post, _ = server
    engine.items = [RuntimeError("metal went away")]
    code, _, raw = post("/api/chat", {"model": "heavy-o", "stream": False, "messages": USER})
    assert code == 500 and "metal went away" in json.loads(raw)["error"]


@pytest.mark.parametrize("route", ["/api/ps", "/health"])
def test_status_reports_memory_and_the_heavy_slot(server, monkeypatch, route):
    engine, _, get = server
    monkeypatch.setattr(serve, "memory_probe", lambda: {"available": 44_276_141_260, "pressure": "warn", "swap_used_pct": 61.5, "swapout_gb_per_min": 0.25})
    engine.heavy = "heavy-o"
    code, body = get(route)
    assert code == 200
    assert body["memory"] == {
        "pressure": "warn",
        "available_gb": 41.2,
        "heavy_loaded": True,
        "heavy": "heavy-o",
        "heavy_idle_unload_s": serve.HEAVY_IDLE_S,
        "heavy_margin_gb": serve.HEAVY_MARGIN_GB,
        "heavy_host_reserve_gb": serve.HEAVY_HOST_RESERVE_GB,
        "swapout_max_gb_per_min": serve.SWAPOUT_MAX_GB_PER_MIN,
        "mlx": {**MLX_MEMORY, "swapUsedPct": 61.5, "swapOutGbPerMin": 0.25},
    }
    assert set(body["memory"]["mlx"]) == {"active", "cache", "peak", "limit", "wired", "swapUsedPct", "swapOutGbPerMin"}


def test_status_without_a_memory_reading(server, monkeypatch):
    _, _, get = server
    monkeypatch.setattr(serve, "memory_probe", lambda: {"available": None, "pressure": None, "swap_used_pct": None, "swapout_gb_per_min": None})
    _, body = get("/api/ps")
    assert body["memory"]["available_gb"] is None and body["memory"]["heavy_loaded"] is False
    assert body["memory"]["mlx"]["swapUsedPct"] is None
    assert [m["name"] for m in body["models"]] == ["small-q", "default-g"]


# -- catalog ---------------------------------------------------------------------


def test_a_reply_is_capped_at_the_tier_max_tokens(server):
    engine, post, _ = server
    engine.items = [("", True, stats("ok"))]
    code, _, _ = post("/api/generate", {"model": "default-g", "prompt": "hi", "stream": False, "options": {"num_predict": -1}})
    assert code == 200 and engine.jobs[-1].max_tokens == serve.TIER_LIMITS["default"]["max_tokens"]
    code, _, raw = post("/v1/chat/completions", v1("heavy-o", max_tokens=serve.TIER_LIMITS["heavy"]["max_tokens"] + 1))
    assert code == 400 and str(serve.TIER_LIMITS["heavy"]["max_tokens"]).encode() in raw
    code, _, _ = post("/api/chat", {"model": "small-q", "stream": False, "messages": USER, "options": {"num_predict": 50}})
    assert code == 200 and engine.jobs[-1].max_tokens == 50


def test_catalog_tier_max_tokens_overrides(tmp_path):
    limits = serve.Catalog(write_catalog(tmp_path, tiers={"heavy": {"max_tokens": 32768}})).limits
    assert limits["heavy"]["max_tokens"] == 32768
    assert limits["small"]["max_tokens"] == serve.TIER_LIMITS["small"]["max_tokens"]
    with pytest.raises(SystemExit):
        serve.Catalog(write_catalog(tmp_path, tiers={"default": {"max_tokens": 0}}))


def test_catalog_defaults_when_no_tiers_block(tmp_path):
    assert serve.Catalog(write_catalog(tmp_path)).limits == serve.TIER_LIMITS


def test_catalog_tiers_override(tmp_path):
    limits = serve.Catalog(write_catalog(tmp_path, tiers={"default": {"max_active": 1}, "small": {"prompt_cache_gib": 0}})).limits
    assert limits["default"] == {**serve.TIER_LIMITS["default"], "max_active": 1}
    assert limits["small"]["prompt_cache_gib"] == 0 and limits["small"]["max_active"] == 4
    lifted = serve.Catalog(write_catalog(tmp_path, tiers={"small": {"max_active": None, "max_prompt_tokens": None}})).limits
    assert lifted["small"]["max_active"] is None and lifted["small"]["max_prompt_tokens"] is None


@pytest.mark.parametrize(
    "tiers",
    [
        {"embed": {"max_active": 1}},
        {"default": {"max_live": 1}},
        {"default": {"max_active": 0}},
        {"default": {"max_active": 1.5}},
        {"default": {"prefill_chunk": True}},
        {"default": {"max_prompt_tokens": 0}},
        {"heavy": {"max_prompt_tokens": 1024.5}},
        {"heavy": {"prompt_cache_gib": -1}},
        {"heavy": []},
    ],
)
def test_catalog_rejects_bad_tiers(tmp_path, tiers):
    with pytest.raises(SystemExit):
        serve.Catalog(write_catalog(tmp_path, tiers=tiers))


def test_catalog_rejects_unknown_tool_format(tmp_path):
    with pytest.raises(SystemExit, match="tool_format"):
        serve.Catalog(write_catalog(tmp_path, other={"tier": "heavy", "tool_format": "hermes"}))


def test_catalog_records_thinking_only_when_the_row_says_true(tmp_path):
    row = {"tier": "heavy", "family": "qwen3_5", "tool_format": "qwen3_coder", "thinking": True}
    catalog = serve.Catalog(write_catalog(tmp_path, qwen=row))
    assert catalog.models["qwen"]["thinking"] is True
    assert catalog.models["default-g"]["thinking"] is False
    off = serve.Catalog(write_catalog(tmp_path, qwen={**row, "thinking": False}))
    assert off.models["qwen"]["thinking"] is False


@pytest.mark.parametrize("row", [
    {"tier": "heavy", "thinking": "yes"},
    {"tier": "heavy", "thinking": 1},
    {"tier": "embed", "thinking": True},
])
def test_catalog_rejects_a_bad_thinking_flag(tmp_path, row):
    with pytest.raises(SystemExit, match="thinking must be true or false"):
        serve.Catalog(write_catalog(tmp_path, thinky=row))


def _relative_catalog(tmp_path, small_path):
    (tmp_path / "models" / "s").mkdir(parents=True)
    (tmp_path / "models" / "d").mkdir()
    (tmp_path / "models" / "e.gguf").write_bytes(b"x")
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"models": {
        "s": {"tier": "small", "path": small_path},
        "d": {"tier": "default", "path": "models/d"},
        "e": {"tier": "embed", "path": "models/e.gguf"},
    }}))
    return path


def test_catalog_paths_resolve_against_the_catalog_file(tmp_path, monkeypatch):
    monkeypatch.chdir("/")
    catalog = serve.Catalog(_relative_catalog(tmp_path, "models/s"))
    assert catalog.models["s"]["path"] == tmp_path / "models" / "s"
    assert catalog.models["e"]["path"] == tmp_path / "models" / "e.gguf"


def test_catalog_paths_expand_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    catalog = serve.Catalog(_relative_catalog(tmp_path, "~/models/s"))
    assert catalog.models["s"]["path"] == tmp_path / "models" / "s"


def test_a_missing_relative_path_names_where_it_looked(tmp_path):
    looked = str(tmp_path / "models" / "absent")
    with pytest.raises(SystemExit, match=re.escape(looked)):
        serve.Catalog(_relative_catalog(tmp_path, "models/absent"))


# -- /api/version ----------------------------------------------------------------


def test_version_reports_the_catalog_revision(server, tmp_path):
    _, _, get = server
    code, body = get("/api/version")
    assert code == 200
    assert body == {"version": serve.Catalog(tmp_path / "models.json").revision}
    assert serve.REVISION.fullmatch(body["version"])


def test_revision_is_stable_for_the_same_build(tmp_path):
    path = write_catalog(tmp_path)
    assert serve.Catalog(path).revision == serve.Catalog(path).revision


def test_revision_moves_with_the_catalog(tmp_path):
    before = serve.Catalog(write_catalog(tmp_path)).revision
    after = serve.Catalog(write_catalog(tmp_path, tiers={"default": {"max_active": 1}})).revision
    assert before != after


def test_revision_moves_with_a_models_weights(tmp_path):
    path = write_catalog(tmp_path)
    before = serve.Catalog(path).revision
    (tmp_path / "default-g" / "model.safetensors").write_bytes(b"\0" * 64)
    assert serve.Catalog(path).revision != before


def test_catalog_reads_the_models_sampling_truncation(tmp_path):
    (tmp_path / "default-g").mkdir()
    (tmp_path / "default-g" / "generation_config.json").write_text(
        json.dumps({"eos_token_id": [1, 106, 50], "temperature": 1.0, "top_k": 64, "top_p": 0.95})
    )
    models = serve.Catalog(write_catalog(tmp_path)).models
    assert models["default-g"]["sampling"] == {"top_k": 64, "top_p": 0.95}
    assert models["small-q"]["sampling"] == {}


@pytest.mark.parametrize("config", ['{"top_k": -1}', '{"top_k": 1.5}', '{"top_p": 0}', '{"top_p": 1.5}', '{"top_p": true}', "{not json"])
def test_catalog_rejects_a_bad_generation_config(tmp_path, config):
    (tmp_path / "default-g").mkdir()
    (tmp_path / "default-g" / "generation_config.json").write_text(config)
    with pytest.raises(SystemExit, match="generation_config.json"):
        serve.Catalog(write_catalog(tmp_path))


def test_revision_moves_with_a_models_sampling(tmp_path):
    path = write_catalog(tmp_path)
    config = tmp_path / "default-g" / "generation_config.json"
    config.write_text('{"top_p": 0.95}')
    before = serve.Catalog(path).revision
    config.write_text('{"top_p": 0.90}')
    assert serve.Catalog(path).revision != before


def test_revision_moves_with_a_package_version(tmp_path, monkeypatch):
    path = write_catalog(tmp_path)
    before = serve.Catalog(path).revision
    real = serve._package_version
    monkeypatch.setattr(serve, "_package_version", lambda name: "9.9.9" if name == "mlx-lm" else real(name))
    assert serve.Catalog(path).revision != before


def test_revision_moves_with_the_server_source(tmp_path, monkeypatch):
    path = write_catalog(tmp_path)
    before = serve.Catalog(path).revision
    source = tmp_path / "serve.py"
    source.write_text("# a different build\n")
    monkeypatch.setattr(serve, "REVISION_SOURCES", (source,))
    assert serve.Catalog(path).revision != before


def test_revision_survives_an_absent_package_and_source(tmp_path, monkeypatch):
    path = write_catalog(tmp_path)
    monkeypatch.setattr(serve, "REVISION_SOURCES", (tmp_path / "missing.py",))
    monkeypatch.setattr(serve, "_package_version", lambda name: None)
    assert serve.REVISION.fullmatch(serve.Catalog(path).revision)


# -- listener --------------------------------------------------------------------


def test_a_burst_of_new_connections_is_served(server):
    # The client pool opens up to 10 connections at once after it idles, and
    # other host callers share the port. On macOS a full listen queue resets
    # queued connections, which httpx reports as ConnectError.
    httpd = serve.Server(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    port = httpd.server_address[1]
    n = 40
    barrier = threading.Barrier(n)
    outcomes = [None] * n

    def one(i):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(10)
        barrier.wait()
        try:
            s.connect(("127.0.0.1", port))
            s.sendall(b"GET /api/version HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            data = b""
            while chunk := s.recv(65536):
                data += chunk
            outcomes[i] = data.split(b" ", 2)[1].decode() if data else "empty"
        except OSError as exc:
            outcomes[i] = type(exc).__name__
        finally:
            s.close()

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    httpd.shutdown()
    httpd.server_close()
    assert outcomes == ["200"] * n


# -- reasoning effort, JSON mode, access log (audit 2026-10-10, F15 + F18) -----------


@pytest.mark.parametrize("extra,effort", [
    ({}, "medium"),
    ({"reasoning_effort": "high"}, "high"),
    ({"reasoning": {"effort": "low"}}, "low"),      # OpenRouter's shape
    ({"reasoning_effort": "none"}, "low"),          # gpt-oss cannot switch reasoning off
    ({"reasoning_effort": "xhigh"}, "high"),
])
def test_v1_reasoning_effort_reaches_the_job(server, extra, effort):
    engine, post, _ = server
    engine.items = [("", True, stats("ok"))]
    status, _, _ = post("/v1/chat/completions", v1("default-g", **extra))
    assert status == 200 and engine.jobs[-1].effort == effort
    assert engine.jobs[-1].effort_asked is (extra != {})


def test_effort_asked_reaches_every_chat_route(server):
    engine, post, _ = server
    engine.items = [("", True, stats("ok"))]
    post("/api/generate", {"model": "default-g", "prompt": "hi", "stream": False})
    assert engine.jobs[-1].effort_asked is False and engine.jobs[-1].effort == "medium"
    post("/api/generate", {"model": "default-g", "prompt": "hi", "stream": False, "reasoning_effort": "high"})
    assert engine.jobs[-1].effort_asked is True and engine.jobs[-1].effort == "high"
    post("/v1/chat/completions", v1("default-g", reasoning={"effort": "low"}))
    assert engine.jobs[-1].effort_asked is True and engine.jobs[-1].effort == "low"
    post("/api/chat", {"model": "small-q", "stream": False, "messages": USER, "tools": TOOLS, "think": "medium"})
    assert engine.jobs[-1].effort_asked is True and engine.jobs[-1].effort == "medium"


def test_v1_unknown_reasoning_effort_is_a_400(server):
    _, post, _ = server
    status, _, body = post("/v1/chat/completions", v1("default-g", reasoning_effort="extreme"))
    assert status == 400 and b"reasoning effort" in body


def test_v1_json_mode_instructs_the_model(server):
    engine, post, _ = server
    engine.items = [("", True, stats("{}"))]
    post("/v1/chat/completions", v1("default-g", response_format={"type": "json_object"}))
    assert engine.jobs[-1].messages[0] == {"role": "system", "content": "Respond with one JSON object and no other text."}


def test_v1_json_schema_joins_an_existing_system_message(server):
    engine, post, _ = server
    engine.items = [("", True, stats("{}"))]
    body = v1("default-g", response_format={"type": "json_schema", "json_schema": {"schema": {"type": "object"}}})
    body["messages"] = [{"role": "system", "content": "Be brief."}, *body["messages"]]
    post("/v1/chat/completions", body)
    system = engine.jobs[-1].messages[0]["content"]
    assert system.startswith("Be brief.") and '"type": "object"' in system


def test_v1_unsupported_response_format_is_a_400(server):
    _, post, _ = server
    status, _, _ = post("/v1/chat/completions", v1("default-g", response_format={"type": "grammar"}))
    assert status == 400


def _records(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


def test_every_request_leaves_one_json_access_record(server, capsys):
    engine, post, _ = server
    engine.items = [("", True, stats("Hello there."))]
    post("/v1/chat/completions", v1("default-g"))
    records = [row for row in _records(capsys.readouterr().out) if row.get("path") == "/v1/chat/completions"]
    assert len(records) == 1
    record = records[0]
    assert record["level"] == "info" and record["event"] == "http.request"
    assert record["msg"] == "POST /v1/chat/completions 200"
    assert record["method"] == "POST" and record["status"] == 200
    assert record["model"] == "default-g" and record["effort"] == "medium"
    assert record["prompt_tokens"] == 100 and record["completion_tokens"] == 7
    assert isinstance(record["ms"], int) and isinstance(record["wait_ms"], int) and isinstance(record["accept_ms"], int)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", record["time"])
    assert set(record) >= {
        "time", "level", "msg", "event", "method", "path", "status", "ms", "model", "peer",
        "wait_ms", "accept_ms", "effort", "prompt_tokens", "completion_tokens",
    }


def test_an_ollama_answer_logs_its_token_counts(server, capsys):
    engine, post, _ = server
    engine.items = [("", True, stats("Hi", prompt=11, completion=2))]
    post("/api/generate", {"model": "default-g", "prompt": "hi", "stream": False})
    records = [row for row in _records(capsys.readouterr().out) if row.get("path") == "/api/generate"]
    assert len(records) == 1
    assert records[0]["prompt_tokens"] == 11 and records[0]["completion_tokens"] == 2
    assert records[0]["model"] == "default-g"


def test_a_request_with_no_job_has_a_null_model_and_no_effort(server, capsys):
    _, _, get = server
    assert get("/")[0] == 200
    records = [row for row in _records(capsys.readouterr().out) if row.get("path") == "/"]
    assert len(records) == 1
    assert "model" not in records[0] and records[0]["method"] == "GET" and records[0]["status"] == 200
    assert "effort" not in records[0] and "wait_ms" not in records[0] and "prompt_tokens" not in records[0]


def test_own_polls_are_quiet_unless_log_level_is_debug(server, capsys, monkeypatch):
    _, _, get = server
    monkeypatch.delenv("CERID_MLX_LOG_LEVEL", raising=False)
    for path in ("/health", "/api/ps", "/api/activity", "/api/tags", "/api/version"):
        assert get(path)[0] == 200
    assert get("/")[0] == 200
    assert get("/api/activity?since=no")[0] == 400
    records = _records(capsys.readouterr().out)
    paths = [row["path"] for row in records]
    assert "/health" not in paths and "/api/ps" not in paths
    assert "/api/tags" not in paths and "/api/version" not in paths
    assert paths.count("/api/activity") == 1
    assert any(row["path"] == "/api/activity" and row["status"] == 400 and "?" not in row["path"] for row in records)
    assert any(row["path"] == "/" and row["status"] == 200 for row in records)

    monkeypatch.setenv("CERID_MLX_LOG_LEVEL", "debug")
    assert get("/health")[0] == 200
    assert get("/api/ps?unused=1")[0] == 200
    debug = _records(capsys.readouterr().out)
    assert {(row["path"], row["status"]) for row in debug} >= {("/health", 200), ("/api/ps", 200)}
    assert all("?" not in row["path"] for row in debug)


def test_log_message_is_a_warning_record(capsys):
    handler = serve.Handler.__new__(serve.Handler)
    handler.client_address = ("127.0.0.1", 9)
    handler.log_message("Bad request version (%r)", "x")
    record = json.loads(capsys.readouterr().out.strip())
    assert record["level"] == "warning" and record["event"] == "http.server"
    assert record["msg"] == "Bad request version ('x')"
    assert record["peer"] == "127.0.0.1"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", record["time"])


def test_harmony_system_message_carries_the_effort(harmony):
    _, enc = serve._harmony()
    text = enc.decode(enc.render_conversation(serve.harmony_conversation([{"role": "user", "content": "hi"}], None, "high")))
    assert "Reasoning: high" in text


def test_log_lines_from_many_threads_stay_whole(capsys):
    """print() wrote the text and the newline separately, so two handler threads
    logging at once ran their access-log lines together ('accept_ms=1' followed
    straight by the next timestamp)."""
    import threading

    def write(n):
        for i in range(200):
            serve._emit(f"thread={n} line={i} " + "x" * 64)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1600
    assert all(line.startswith("thread=") and line.endswith("x" * 64) and line.count("thread=") == 1 for line in lines)


# -- prompt caps and embedding caps ------------------------------------------------

OVER = serve.BadRequest("the prompt is 70000 tokens, over the 65536-token limit for default-g (the default tier)")


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/chat", {"model": "default-g", "stream": False, "messages": USER}),
        ("/api/chat", {"model": "default-g", "messages": USER}),  # streams by default
        ("/api/generate", {"model": "default-g", "prompt": "hi"}),
        ("/api/generate", {"model": "default-g", "prompt": "hi", "stream": True}),
        ("/api/chat", {"model": "default-g", "stream": False, "tools": TOOLS, "messages": USER}),
    ],
)
def test_a_prompt_over_the_tier_cap_is_a_400_on_the_ollama_routes(server, path, body):
    engine, post, _ = server
    engine.items = [OVER]
    code, ctype, raw = post(path, body)
    assert code == 400 and ctype == "application/json"
    assert json.loads(raw) == {"error": str(OVER)}


@pytest.mark.parametrize("extra", [{}, {"stream": True}])
def test_a_prompt_over_the_tier_cap_is_a_400_on_v1(server, extra):
    engine, post, _ = server
    engine.items = [OVER]
    code, _, raw = post("/v1/chat/completions", v1("default-g", **extra))
    assert code == 400 and json.loads(raw)["error"]["message"] == str(OVER)


@pytest.mark.parametrize("path", ["/api/embed", "/v1/embeddings"])
def test_an_embed_is_answered(server, path):
    engine, post, _ = server
    engine.items = [([[0.25, 0.5]], 3)]
    code, _, raw = post(path, {"model": "embed-n", "input": ["a"]})
    body = json.loads(raw)
    assert code == 200
    assert (body["embeddings"] if path == "/api/embed" else [d["embedding"] for d in body["data"]]) == [[0.25, 0.5]]


@pytest.mark.parametrize("path", ["/api/embed", "/v1/embeddings"])
def test_too_many_texts_is_a_413_before_the_engine(server, path):
    engine, post, _ = server
    code, ctype, raw = post(path, {"model": "embed-n", "input": ["a"] * (serve.EMBED_MAX_TEXTS + 1)})
    body = json.loads(raw)
    assert code == 413 and ctype == "application/json" and engine.jobs == []
    assert (body["max_texts"], body["max_tokens"], body["texts"]) == (4096, 4194304, 4097)
    assert "at most 4096 texts and 4194304 tokens" in body["error"]


@pytest.mark.parametrize("n", [2000, 4096])
def test_callers_bulk_requests_are_accepted(server, n):
    # repo-tools sends up to 2,000 texts at once; index upserts more than 256.
    engine, post, _ = server
    engine.items = [([[0.0]] * n, n)]
    code, _, _ = post("/api/embed", {"model": "embed-n", "input": ["a"] * n})
    assert code == 200


def test_too_many_tokens_is_a_413(server):
    engine, post, _ = server
    engine.items = [serve.EmbedTooLarge(10, 5_000_000)]
    code, _, raw = post("/api/embed", {"model": "embed-n", "input": ["a"] * 10})
    body = json.loads(raw)
    assert code == 413 and body["tokens"] == 5_000_000 and body["max_tokens"] == 4194304


def test_an_embed_whose_client_leaves_is_cancelled(server, monkeypatch):
    monkeypatch.setattr(serve, "EMBED_POLL_S", 0.02)
    engine, _, _ = server
    engine.hold = True
    body = json.dumps({"model": "embed-n", "input": ["a", "b"]}).encode()
    with socket.create_connection(("127.0.0.1", engine.port), timeout=5) as sock:
        sock.sendall(b"POST /api/embed HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                     + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        deadline = time.time() + 5
        while not engine.jobs and time.time() < deadline:
            time.sleep(0.01)
    job = engine.jobs[0]
    deadline = time.time() + 5
    while not job.cancelled.is_set() and time.time() < deadline:
        time.sleep(0.01)
    assert job.cancelled.is_set()


def test_an_embed_whose_client_stays_is_not_cancelled(server, monkeypatch):
    monkeypatch.setattr(serve, "EMBED_POLL_S", 0.02)
    engine, post, _ = server
    engine.hold = True
    done = threading.Event()

    def ask():
        try:
            post("/api/embed", {"model": "embed-n", "input": ["a"]})
        except OSError:
            pass
        done.set()

    threading.Thread(target=ask, daemon=True).start()
    deadline = time.time() + 5
    while not engine.jobs and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)  # ten polls
    assert engine.jobs and not engine.jobs[0].cancelled.is_set()
    engine.jobs[0].out.put(([[1.0]], 1))
    assert done.wait(5)


def test_activity_counts_a_chat_and_skips_health_and_itself(server):
    serve.clear_activity()
    engine, post, get = server
    engine.items = [("", True, stats("Hello there."))]
    code, _, raw = post("/v1/chat/completions", v1("small-q", max_tokens=8))
    assert code == 200
    assert get("/health")[0] == 200
    status, body = get("/api/activity")
    assert status == 200
    events = body["events"]
    assert len(events) == 1
    assert events[0]["kind"] == "chat"
    assert events[0]["peer"] == "host"
    assert events[0]["outcome"] == "ok"
    assert events[0]["model"] == "small-q"
    assert isinstance(events[0]["latencyMs"], int)
    dumped = json.dumps(events)
    assert "Hello" not in dumped and "Paris" not in dumped
    assert len(get("/api/activity")[1]["events"]) == 1
    assert get("/api/activity?since=-1")[0] == 400


def test_activity_keeps_an_embed_from_the_suite_and_drops_a_refused_peer():
    serve.clear_activity()
    at = int(time.time() * 1000)
    serve.note_activity("192.168.5.1", "/v1/embeddings", "nomic-embed-text-v1.5", 200, 12, at_ms=at)
    serve.note_activity("10.0.0.8", "/api/chat", "gemma-4-26b-a4b", 200, 12, at_ms=at)
    serve.note_activity("127.0.0.1", "/api/tags", "tags", 200, 1, at_ms=at)
    serve.note_activity("127.0.0.1", "/api/chat", "what the operator typed", 500, 4, at_ms=at)
    events = serve.activity_since(0)
    assert [(row["peer"], row["kind"], row["model"], row["outcome"]) for row in events] == [
        ("suite", "embed", "nomic-embed-text-v1.5", "ok"),
        ("host", "chat", "-", "error"),
    ]
