"""Verify tracing contextvars accessors work from core."""
from core.utils.tracing import get_client_id, get_request_id, request_id_var, tracing_headers


def test_get_request_id_returns_default():
    rid = get_request_id()
    assert isinstance(rid, str)


def test_get_client_id_returns_default():
    cid = get_client_id()
    assert isinstance(cid, str)


def test_tracing_headers_returns_dict():
    headers = tracing_headers()
    assert isinstance(headers, dict)
    assert "X-Request-ID" in headers


def test_set_and_get_request_id():
    token = request_id_var.set("test-123")
    try:
        assert get_request_id() == "test-123"
        headers = tracing_headers()
        assert headers["X-Request-ID"] == "test-123"
    finally:
        request_id_var.reset(token)


def test_background_request_id_binds_one_id_for_both_header_sources():
    from core.telemetry_kit.estate_telemetry import current
    from core.utils.tracing import background_request_id

    assert get_request_id() == "" and current().request_id is None
    with background_request_id() as rid:
        assert rid and get_request_id() == rid
        assert current().request_id == rid
        assert tracing_headers("http://host.docker.internal:11434")["X-Request-ID"] == rid
    assert get_request_id() == "" and current().request_id is None


def test_background_request_id_keeps_the_request_it_runs_in():
    from core.telemetry_kit.estate_telemetry import Correlation, bind, current
    from core.utils.tracing import background_request_id

    token = request_id_var.set("req-1")
    try:
        with bind(Correlation("run-1", "req-1")), background_request_id() as rid:
            assert rid == "req-1"
            assert current() == Correlation("run-1", "req-1")
    finally:
        request_id_var.reset(token)


def test_background_request_id_is_fresh_per_use():
    from core.utils.tracing import background_request_id

    with background_request_id() as first:
        pass
    with background_request_id() as second:
        pass
    assert first != second


def test_contextual_chunk_calls_keep_the_request_id():
    """Contextual chunking runs its LLM call on a worker thread; the model server
    must still receive the ingest's request id."""
    from core.utils.contextual import _run_coro_isolated

    async def _sent() -> str:
        return tracing_headers("http://host.docker.internal:11434")["X-Request-ID"]

    token = request_id_var.set("ingest-1")
    try:
        assert _run_coro_isolated(_sent()) == "ingest-1"
    finally:
        request_id_var.reset(token)


def test_a_local_call_names_cerid_as_the_client():
    """The model server counts calls by X-Client-ID: Cerid's own calls say cerid-ai, whoever asked."""
    from core.utils.tracing import SELF_CLIENT_ID, client_id_var

    token = client_id_var.set("cerid-anneal")
    try:
        assert tracing_headers("http://host.docker.internal:11434")["X-Client-ID"] == SELF_CLIENT_ID == "cerid-ai"
        assert tracing_headers("http://127.0.0.1:11434")["X-Client-ID"] == "cerid-ai"
        # A third party keeps the inbound caller's id, as before.
        assert tracing_headers("https://openrouter.ai/api/v1")["X-Client-ID"] == "cerid-anneal"
        assert tracing_headers()["X-Client-ID"] == "cerid-anneal"
    finally:
        client_id_var.reset(token)


def test_hooked_local_call_carries_cerid_client_id():
    """Every model-server client registers attach_local_tracing_async; the hook stamps the id on the wire."""
    import httpx

    from core.utils.tracing import attach_local_tracing

    request = httpx.Request("POST", "http://host.docker.internal:11434/api/chat")
    attach_local_tracing(request)
    assert request.headers["X-Client-ID"] == "cerid-ai"
