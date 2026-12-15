# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Estate telemetry on the model server, driven through httpx's async ASGI transport.

The handler is the production BaseHTTPRequestHandler. The transport is a real
httpx.AsyncClient, not a hand-rolled sync caller. This venv ships that client
as httpx2; alias_httpx makes ``import httpx`` the same classes.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import uuid
from datetime import datetime
from pathlib import Path

import httpx2

httpx2.alias_httpx()
import httpx  # noqa: E402
import serve  # noqa: E402
from telemetry_kit.estate_telemetry import check_healthz, check_record  # noqa: E402
from test_handler import MLX_MEMORY, FakeEngine, stats, write_catalog  # noqa: E402


def _records(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


def _check_exposition():
    """The metrics checker. The mlx kit does not vendor it, and it needs no client library."""
    path = Path(__file__).resolve().parents[3] / "src/mcp/core/telemetry_kit/estate_telemetry_metrics.py"
    spec = importlib.util.spec_from_file_location("mlx_test_exposition", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.check_exposition


check_exposition = _check_exposition()


def _sample(text: str, name: str) -> float:
    for line in text.splitlines():
        if line.startswith(name + "{"):
            return float(line.rsplit(" ", 1)[-1])
    raise AssertionError(f"{name} is not in the exposition")


class _BridgeServer:
    def __init__(self) -> None:
        self.accepted: dict[int, float] = {}


async def _asgi(scope, receive, send) -> None:
    """One HTTP request through the real handler, spoken as ASGI."""
    if scope.get("type") != "http":
        return
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            continue
        body.extend(message.get("body") or b"")
        if not message.get("more_body", False):
            break
    path = scope.get("path") or "/"
    query = scope.get("query_string") or b""
    if query:
        path = path + "?" + query.decode("latin-1")
    header_lines = []
    for key, value in scope.get("headers") or []:
        header_lines.append(key.decode("latin-1") + ": " + value.decode("latin-1"))
    if not any(line.lower().startswith("host:") for line in header_lines):
        header_lines.append("Host: mlx")
    if not any(line.lower().startswith("content-length:") for line in header_lines):
        header_lines.append("Content-Length: " + str(len(body)))
    if not any(line.lower().startswith("connection:") for line in header_lines):
        header_lines.append("Connection: close")
    # HTTP/1.0 so the handler answers once and closes. HTTP/1.1 keep-alive
    # leaves it blocked on the next request line, and the body stays unread.
    raw = (
        f"{scope.get('method') or 'GET'} {path} HTTP/1.0\r\n".encode("latin-1")
        + ("\r\n".join(header_lines) + "\r\n\r\n").encode("latin-1")
        + bytes(body)
    )
    client, server_sock = socket.socketpair()
    client.settimeout(5)
    client.sendall(raw)
    client_addr = tuple(scope.get("client") or ("127.0.0.1", 123))
    box: dict = {}

    def run() -> None:
        try:
            serve.Handler(server_sock, client_addr, _BridgeServer())
        except Exception as exc:  # the ASGI response reports it
            box["error"] = exc
        finally:
            server_sock.close()

    loop = asyncio.get_running_loop()
    worker = loop.run_in_executor(None, run)

    def read_response() -> bytes:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
        head, sep, rest = data.partition(b"\r\n\r\n")
        if not sep:
            return data
        length = None
        chunked = False
        for line in head.split(b"\r\n")[1:]:
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1].strip())
            if line.lower().replace(b" ", b"") == b"transfer-encoding:chunked":
                chunked = True
        if chunked:
            # A streamed answer ends at the zero chunk; the handler keeps the socket open.
            while not rest.endswith(b"0\r\n\r\n"):
                chunk = client.recv(65536)
                if not chunk:
                    break
                rest += chunk
            decoded = b""
            while rest:
                size_line, _, rest = rest.partition(b"\r\n")
                size = int(size_line or b"0", 16)
                if size == 0:
                    break
                decoded += rest[:size]
                rest = rest[size + 2 :]
            head = b"\r\n".join(
                line for line in head.split(b"\r\n") if not line.lower().startswith(b"transfer-encoding:")
            ) + b"\r\nContent-Length: " + str(len(decoded)).encode()
            return head + sep + decoded
        if length is None:
            while True:
                chunk = client.recv(65536)
                if not chunk:
                    break
                rest += chunk
            return head + sep + rest
        while len(rest) < length:
            chunk = client.recv(65536)
            if not chunk:
                break
            rest += chunk
        return head + sep + rest[:length]

    data = await loop.run_in_executor(None, read_response)
    client.close()
    await worker
    if "error" in box:
        raise box["error"]
    head, _, payload = data.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    status = int(status_line.split(" ", 2)[1])
    response_headers = []
    for line in header_lines:
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        response_headers.append((name.strip().encode("latin-1"), value.strip().encode("latin-1")))
    await send({"type": "http.response.start", "status": status, "headers": response_headers})
    await send({"type": "http.response.body", "body": payload})


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=_asgi), base_url="http://mlx")


def ask(method: str, path: str, *, headers=None, json_body=None) -> httpx.Response:
    async def once() -> httpx.Response:
        async with _client() as client:
            return await client.request(method, path, headers=headers, json=json_body)

    return asyncio.run(once())


def test_request_record_takes_run_id_only_from_the_header(tmp_path, monkeypatch, capsys):
    """run_id is X-Anneal-Run or omitted. The body and the environment do not count."""
    catalog = serve.Catalog(write_catalog(tmp_path))
    engine = FakeEngine()
    engine.items = [("", True, stats("Hello there.", prompt=100, completion=7))]
    monkeypatch.setattr(serve.Handler, "engine", engine, raising=False)
    monkeypatch.setattr(serve.Handler, "catalog", catalog, raising=False)
    monkeypatch.setenv("ANNEAL_RUN_ID", "env-run")
    response = ask(
        "POST",
        "/v1/chat/completions",
        headers={"X-Anneal-Run": "run-1", "X-Request-ID": "req-1"},
        json_body={
            "model": "default-g",
            "messages": [{"role": "user", "content": "Weather?"}],
            "run_id": "from-body",
            "X-Anneal-Run": "also-body",
        },
    )
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "req-1"
    records = [row for row in _records(capsys.readouterr().out) if row.get("event") == "http.request"]
    assert len(records) == 1
    record = records[0]
    assert record["run_id"] == "run-1"
    assert record["request_id"] == "req-1"
    assert record["prompt_tokens"] == 100
    assert record["completion_tokens"] == 7
    dumped = json.dumps(record)
    assert "from-body" not in dumped
    assert "also-body" not in dumped
    assert "env-run" not in dumped
    assert check_record(record) == []


def test_absent_run_header_is_omitted_and_request_id_is_minted(tmp_path, monkeypatch, capsys):
    catalog = serve.Catalog(write_catalog(tmp_path))
    engine = FakeEngine()
    engine.items = [("", True, stats("Hi", prompt=11, completion=2))]
    monkeypatch.setattr(serve.Handler, "engine", engine, raising=False)
    monkeypatch.setattr(serve.Handler, "catalog", catalog, raising=False)
    monkeypatch.setenv("ANNEAL_RUN_ID", "env-run")
    response = ask(
        "POST",
        "/api/generate",
        headers={"X-Anneal-Run": "bad id", "X-Request-ID": "also bad"},
        json_body={"model": "default-g", "prompt": "hi", "stream": False, "run_id": "from-body"},
    )
    assert response.status_code == 200
    minted = response.headers["x-request-id"]
    assert minted != "also bad"
    uuid.UUID(minted)
    records = [row for row in _records(capsys.readouterr().out) if row.get("path") == "/api/generate"]
    assert len(records) == 1
    record = records[0]
    assert "run_id" not in record
    assert record["request_id"] == minted
    assert record["prompt_tokens"] == 11
    assert record["completion_tokens"] == 2
    dumped = json.dumps(record)
    assert "from-body" not in dumped
    assert "env-run" not in dumped
    assert "bad id" not in dumped
    assert check_record(record) == []


# The bytes Anneal's MLX watchdog reads. Frozen before /healthz existed.
_HEALTH_PROBE = {
    "available": 44_276_141_260,
    "pressure": "warn",
    "swap_used_pct": 61.5,
    "swapout_gb_per_min": 0.25,
}


def _bind(tmp_path, monkeypatch, *, stalled_s=None):
    catalog = serve.Catalog(write_catalog(tmp_path))
    engine = FakeEngine()
    engine.stalled_s = stalled_s
    monkeypatch.setattr(serve.Handler, "engine", engine, raising=False)
    monkeypatch.setattr(serve.Handler, "catalog", catalog, raising=False)
    monkeypatch.setattr(serve, "memory_probe", lambda: dict(_HEALTH_PROBE))
    return catalog, engine


def _pinned_health(*, stalled_s=None) -> dict:
    return {
        "status": "stalled" if stalled_s is not None else "ok",
        "gpu_loop": {
            "stalled_s": stalled_s,
            "since_pass_s": 0.0,
            "waiting": 0,
            "doing": "waiting for requests",
        },
        "default": "default-g",
        "tiers": {
            "small-q": "small",
            "default-g": "default",
            "heavy-o": "heavy",
            "plain": "heavy",
            "embed-n": "embed",
        },
        "aliases": {"old-small": "small-q"},
        "resident": ["small-q", "default-g"],
        "heavy": None,
        "load_errors": {},
        "tools": {"small-q": "qwen3_coder", "default-g": "gemma4", "heavy-o": "harmony"},
        "limits": {tier: dict(values) for tier, values in serve.TIER_LIMITS.items()},
        "prompt_cache": {"default-g": {"entries": 2, "bytes": 1024}},
        "memory": {
            "pressure": "warn",
            "available_gb": serve._gib(_HEALTH_PROBE["available"]),
            "heavy_loaded": False,
            "heavy": None,
            "heavy_idle_unload_s": serve.HEAVY_IDLE_S,
            "heavy_margin_gb": serve.HEAVY_MARGIN_GB,
            "heavy_host_reserve_gb": serve.HEAVY_HOST_RESERVE_GB,
            "swapout_max_gb_per_min": serve.SWAPOUT_MAX_GB_PER_MIN,
            "mlx": {**MLX_MEMORY, "swapUsedPct": 61.5, "swapOutGbPerMin": 0.25},
        },
    }


def test_health_body_and_status_stay_byte_for_byte(tmp_path, monkeypatch):
    """Anneal's MLX watchdog reads /health. The body and the 200 stay as they are."""
    _bind(tmp_path, monkeypatch)
    expected = json.dumps(_pinned_health()).encode()
    for path in ("/health", "/"):
        response = ask("GET", path)
        assert response.status_code == 200
        assert response.content == expected


def test_stalled_health_body_stays_byte_for_byte(tmp_path, monkeypatch):
    """A stall changes the words inside /health and still answers 200."""
    _bind(tmp_path, monkeypatch, stalled_s=300.0)
    response = ask("GET", "/health")
    assert response.status_code == 200
    assert response.content == json.dumps(_pinned_health(stalled_s=300.0)).encode()


def test_healthz_is_ok_when_the_gpu_loop_is_not_stalled(tmp_path, monkeypatch, capsys):
    catalog, _engine = _bind(tmp_path, monkeypatch)
    response = ask("GET", "/healthz")
    assert response.status_code == 200
    body = response.json()
    assert check_healthz(response.status_code, body) == []
    assert body["service"] == "cerid-mlx"
    assert body["version"] == catalog.revision
    assert body["status"] == "ok"
    assert [item["name"] for item in body["checks"]] == ["gpu"]
    assert body["checks"][0]["status"] == "ok"
    assert "detail" not in body["checks"][0]
    # The kit stamps the check and the body with two clock reads.
    observed = datetime.fromisoformat(body["checks"][0]["at"].replace("Z", "+00:00"))
    checked = datetime.fromisoformat(body["checked_at"].replace("Z", "+00:00"))
    assert abs((observed - checked).total_seconds()) < 1
    records = [row for row in _records(capsys.readouterr().out) if row.get("event") == "http.request"]
    assert records == []
    health = ask("GET", "/health")
    assert health.status_code == 200
    assert health.content == json.dumps(_pinned_health()).encode()


def test_healthz_is_503_when_the_gpu_loop_is_stalled(tmp_path, monkeypatch):
    catalog, _engine = _bind(tmp_path, monkeypatch, stalled_s=300.0)
    response = ask("GET", "/healthz")
    assert response.status_code == 503
    body = response.json()
    assert check_healthz(response.status_code, body) == []
    assert body["service"] == "cerid-mlx"
    assert body["version"] == catalog.revision
    assert body["status"] == "down"
    assert body["checks"][0]["name"] == "gpu"
    assert body["checks"][0]["status"] == "down"
    assert body["checks"][0]["detail"] == "stalled"
    health = ask("GET", "/health")
    assert health.status_code == 200
    assert health.content == json.dumps(_pinned_health(stalled_s=300.0)).encode()


def test_metrics_counts_the_request_and_hides_the_prompt(tmp_path, monkeypatch, capsys):
    """Counts, token totals, wall time and stall state. The prompt never appears."""
    sentinel = uuid.uuid4().hex
    catalog, engine = _bind(tmp_path, monkeypatch)
    engine.items = [("", True, stats(sentinel, prompt=100, completion=7))]
    monkeypatch.setattr(serve, "estate_host_name", lambda: "studio")
    serve.reset_metrics()
    response = ask(
        "POST",
        "/api/generate",
        json_body={"model": "default-g", "prompt": sentinel, "stream": False},
    )
    assert response.status_code == 200
    metrics = ask("GET", "/metrics")
    assert metrics.status_code == 200
    assert metrics.headers["content-type"] == "application/openmetrics-text; version=1.0.0; charset=utf-8"
    text = metrics.text
    assert text.endswith("# EOF\n")
    assert sentinel not in text
    assert socket.gethostname() not in text
    assert check_exposition(text, "mlx") == []
    assert 'service_name="cerid-mlx"' in text
    assert f'service_version="{catalog.revision}"' in text
    assert 'host_name="studio"' in text
    assert 'owner="mlx"' in text
    assert _sample(text, "mlx_http_requests_total") == 1
    assert _sample(text, "mlx_prompt_tokens_total") == 100
    assert _sample(text, "mlx_completion_tokens_total") == 7
    assert _sample(text, "mlx_request_duration_seconds_total") >= 0
    assert _sample(text, "mlx_gpu_stalled_ratio") == 0
    captured = capsys.readouterr().out
    assert sentinel not in captured
    for record in _records(captured):
        assert sentinel not in json.dumps(record)
    engine.stalled_s = 300.0
    again = ask("GET", "/metrics")
    assert sentinel not in again.text
    assert _sample(again.text, "mlx_gpu_stalled_ratio") == 1
    # The first scrape is counted after its body is built, and this scrape is not in its own body.
    assert _sample(again.text, "mlx_http_requests_total") == 2
    assert _sample(again.text, "mlx_prompt_tokens_total") == 100
    assert _sample(again.text, "mlx_completion_tokens_total") == 7


def test_streamed_ollama_request_record_and_metrics_carry_token_counts(tmp_path, monkeypatch, capsys):
    """Ollama streams by default. A streamed answer still has token counts."""
    _catalog, engine = _bind(tmp_path, monkeypatch)
    engine.items = [("Hi", False, None), ("", True, stats("Hi", prompt=100, completion=7))]
    serve.reset_metrics()
    response = ask("POST", "/api/generate", json_body={"model": "default-g", "prompt": "hi", "stream": True})
    assert response.status_code == 200
    records = [row for row in _records(capsys.readouterr().out) if row.get("path") == "/api/generate"]
    assert len(records) == 1
    assert records[0]["prompt_tokens"] == 100
    assert records[0]["completion_tokens"] == 7
    text = ask("GET", "/metrics").text
    assert _sample(text, "mlx_prompt_tokens_total") == 100
    assert _sample(text, "mlx_completion_tokens_total") == 7


def test_streamed_v1_request_record_carries_token_counts(tmp_path, monkeypatch, capsys):
    """A /v1 stream's record has counts whether or not the caller asked for the usage chunk."""
    _catalog, engine = _bind(tmp_path, monkeypatch)
    engine.items = [("Hi", False, None), ("", True, stats("Hi", prompt=100, completion=7))]
    serve.reset_metrics()
    response = ask(
        "POST",
        "/v1/chat/completions",
        json_body={"model": "default-g", "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert response.status_code == 200
    records = [row for row in _records(capsys.readouterr().out) if row.get("path") == "/v1/chat/completions"]
    assert len(records) == 1
    assert records[0]["prompt_tokens"] == 100
    assert records[0]["completion_tokens"] == 7


def test_metrics_omits_host_name_when_the_estate_file_is_unread(tmp_path, monkeypatch, capsys):
    """The contract omits host_name when ~/.config/estate/host cannot be read. It does not guess."""
    _bind(tmp_path, monkeypatch)
    monkeypatch.setattr(serve, "estate_host_name", lambda: None)
    serve.reset_metrics()
    metrics = ask("GET", "/metrics")
    assert metrics.status_code == 200
    assert "host_name" not in metrics.text
    assert socket.gethostname() not in metrics.text
    # The vendored checker requires the label. The contract wins: leave it off.
    assert any("host_name" in problem for problem in check_exposition(metrics.text, "mlx"))
    records = [row for row in _records(capsys.readouterr().out) if row.get("event") == "telemetry.host"]
    assert len(records) == 1
    assert records[0]["level"] == "notice"
    assert records[0]["msg"] == "estate host file unread"
    assert "host" not in records[0]
    assert socket.gethostname() not in json.dumps(records[0])
    ask("GET", "/metrics")
    again = [row for row in _records(capsys.readouterr().out) if row.get("event") == "telemetry.host"]
    assert again == []


def _client_samples(text: str) -> dict[tuple[str, str, str], float]:
    out = {}
    for line in text.splitlines():
        if not line.startswith("mlx_model_requests_total{"):
            continue
        labels = dict(part.split("=", 1) for part in line[line.index("{") + 1 : line.rindex("}")].split(","))
        key = tuple(labels[k].strip('"') for k in ("client", "path", "model"))
        out[key] = float(line.rsplit(" ", 1)[-1])
    return out


def test_record_and_metrics_name_the_client_and_count_the_unattributed(tmp_path, monkeypatch, capsys):
    """X-Client-ID becomes "client" on the record and a label on /metrics; a call without one is unattributed."""
    _catalog, engine = _bind(tmp_path, monkeypatch)
    monkeypatch.setattr(serve, "estate_host_name", lambda: "studio")
    serve.reset_metrics()
    engine.items = [("", True, stats("one", prompt=10, completion=2))]
    assert ask("POST", "/api/generate", headers={"X-Client-ID": "cerid-anneal", "X-Anneal-Run": "run-1"},
               json_body={"model": "default-g", "prompt": "a", "stream": False}).status_code == 200
    engine.items = [("", True, stats("two", prompt=10, completion=2))]
    assert ask("POST", "/api/generate", json_body={"model": "default-g", "prompt": "b", "stream": False}).status_code == 200
    engine.items = [("", True, stats("three", prompt=10, completion=2))]
    # An id that is not a token is treated as no id: it never becomes a label.
    assert ask("POST", "/api/generate", headers={"X-Client-ID": 'bad"id\\'},
               json_body={"model": "default-g", "prompt": "c", "stream": False}).status_code == 200
    records = [row for row in _records(capsys.readouterr().out) if row.get("path") == "/api/generate"]
    assert [r.get("client") for r in records] == ["cerid-anneal", None, None]
    assert all(check_record(r) == [] for r in records)
    text = ask("GET", "/metrics").text
    assert check_exposition(text, "mlx") == []
    samples = _client_samples(text)
    assert samples == {
        ("cerid-anneal", "/api/generate", "default-g"): 1,
        (serve.UNATTRIBUTED, "/api/generate", "default-g"): 2,
    }
    # A status poll carries no model and is not a model call.
    assert sum(samples.values()) == 3


def test_client_series_are_capped(monkeypatch):
    """Past the cap a new client is counted as "other", so a caller cannot grow /metrics without bound."""
    serve.reset_metrics()
    monkeypatch.setattr(serve, "MAX_CLIENT_SERIES", 2)
    for name in ("a", "b", "c", "d"):
        serve._note_model_request(name, "/api/chat", "m")
    text = serve.metrics_exposition("rev", None)
    assert _client_samples(text) == {("a", "/api/chat", "m"): 1, ("b", "/api/chat", "m"): 1, ("other", "/api/chat", "m"): 2}
    serve.reset_metrics()
    assert "mlx_model_requests" not in serve.metrics_exposition("rev", None)


def test_client_of_reads_only_a_valid_header():
    assert serve.client_of({"x-client-id": " cerid-ai "}) == "cerid-ai"
    assert serve.client_of({"X-Client-ID": "a" * 65}) is None
    assert serve.client_of({"X-Client-ID": "has space"}) is None
    assert serve.client_of({}) is None


def _copy_fence(text: str) -> str:
    for part in text.split("```bash"):
        body = part.split("```", 1)[0]
        if "install -m 0644" in body and "serve.py" in body:
            return body
    return ""


def test_host_copy_list_includes_telemetry_kit():
    """serve.py imports telemetry_kit, so the copy list has to take the folder with it."""
    root = Path(__file__).resolve().parents[1]
    if (root / "HOST.md").exists():  # this host's runbook; the public tree has none
        fence = _copy_fence((root / "HOST.md").read_text())
        for name in ("telemetry_kit/__init__.py", "telemetry_kit/estate_telemetry.py", "telemetry_kit/VENDOR.json"):
            assert name in fence
    script = (root / "install.sh").read_text()
    for name in ("__init__.py", "estate_telemetry.py", "VENDOR.json"):
        assert name in script
        assert "telemetry_kit" in script
