# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Cerid Python SDK client."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from cerid import AsyncCeridClient, CeridClient, CeridSDKError
from cerid.__version__ import SDK_PROTOCOL_VERSION
from cerid.errors import (
    AuthenticationError,
    DomainRestrictedError,
    NotFoundError,
    RateLimitError,
    ServiceUnavailableError,
    ValidationError,
    _raise_for_status,
)
from cerid.models import HealthResponse, QueryResponse
from cerid.resources.kb import KBResource
from cerid.resources.memory import MemoryResource
from cerid.resources.system import SystemResource
from cerid.resources.verify import VerifyResource


# ---------------------------------------------------------------------------
# Client construction
# ---------------------------------------------------------------------------


class TestCeridClientConstruction:
    def test_base_url_trailing_slash_stripped(self) -> None:
        client = CeridClient(base_url="http://localhost:8888/", client_id="test")
        assert client.base_url == "http://localhost:8888"
        client.close()

    def test_headers_include_client_id(self) -> None:
        client = CeridClient(base_url="http://localhost:8888", client_id="my-app")
        headers = client._build_headers()
        assert headers["X-Client-ID"] == "my-app"
        assert "X-API-Key" not in headers
        client.close()

    def test_each_call_mints_a_request_id_and_keeps_the_run_local(self) -> None:
        client = CeridClient(
            base_url="http://localhost:8888",
            client_id="my-app",
            run_id="run-1",
        )
        first = client._build_headers()
        second = client._build_headers()
        assert first["X-Request-ID"] != second["X-Request-ID"]
        assert first["X-Anneal-Run"] == "run-1"
        remote = CeridClient(
            base_url="https://example.com",
            client_id="my-app",
            run_id="run-1",
        )
        assert "X-Anneal-Run" not in remote._build_headers()
        request = httpx.Request("GET", "http://127.0.0.1:8888/sdk/v1/health")
        client._stamp_request(request)
        assert request.headers["X-Request-ID"]
        assert request.headers["X-Anneal-Run"] == "run-1"
        outsider = httpx.Request("GET", "https://example.com/sdk/v1/health")
        outsider.headers["X-Anneal-Run"] = "run-1"
        client._stamp_request(outsider)
        assert outsider.headers["X-Request-ID"]
        assert "X-Anneal-Run" not in outsider.headers
        client.close()
        remote.close()

    def test_headers_include_api_key_when_set(self) -> None:
        client = CeridClient(
            base_url="http://localhost:8888",
            client_id="my-app",
            api_key="secret-key",  # pragma: allowlist secret
        )
        headers = client._build_headers()
        assert headers["X-API-Key"] == "secret-key"
        client.close()

    def test_url_builder(self) -> None:
        client = CeridClient(base_url="http://localhost:8888", client_id="test")
        assert client._url("/health") == "http://localhost:8888/sdk/v1/health"
        assert client._url("/query") == "http://localhost:8888/sdk/v1/query"
        client.close()


# ---------------------------------------------------------------------------
# Resource access
# ---------------------------------------------------------------------------


class TestResourceAccess:
    def test_resource_properties_return_correct_types(self) -> None:
        client = CeridClient(base_url="http://localhost:8888", client_id="test")
        assert isinstance(client.kb, KBResource)
        assert isinstance(client.verify, VerifyResource)
        assert isinstance(client.memory, MemoryResource)
        assert isinstance(client.system, SystemResource)
        client.close()

    def test_resource_properties_are_cached(self) -> None:
        client = CeridClient(base_url="http://localhost:8888", client_id="test")
        assert client.kb is client.kb
        assert client.verify is client.verify
        assert client.memory is client.memory
        assert client.system is client.system
        client.close()

    def test_async_client_resource_types(self) -> None:
        client = AsyncCeridClient(base_url="http://localhost:8888", client_id="test")
        # Just verify attributes exist and are the right async types
        from cerid.resources.kb import AsyncKBResource
        from cerid.resources.memory import AsyncMemoryResource
        from cerid.resources.system import AsyncSystemResource
        from cerid.resources.verify import AsyncVerifyResource

        assert isinstance(client.kb, AsyncKBResource)
        assert isinstance(client.verify, AsyncVerifyResource)
        assert isinstance(client.memory, AsyncMemoryResource)
        assert isinstance(client.system, AsyncSystemResource)


# ---------------------------------------------------------------------------
# Context manager
# ---------------------------------------------------------------------------


class TestContextManager:
    def test_sync_context_manager(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            assert isinstance(client, CeridClient)

    @pytest.mark.asyncio
    async def test_async_context_manager(self) -> None:
        async with AsyncCeridClient(base_url="http://localhost:8888", client_id="test") as client:
            assert isinstance(client, AsyncCeridClient)


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


def _mock_response(status_code: int, json_body: dict | None = None, headers: dict | None = None) -> httpx.Response:
    """Create a mock httpx.Response."""
    resp = httpx.Response(
        status_code=status_code,
        json=json_body or {},
        headers=headers or {},
        request=httpx.Request("GET", "http://test"),
    )
    return resp


class TestErrorMapping:
    def test_success_does_not_raise(self) -> None:
        resp = _mock_response(200, {"status": "ok"})
        _raise_for_status(resp)  # Should not raise

    def test_401_raises_authentication_error(self) -> None:
        resp = _mock_response(401, {"detail": "Invalid API key"})
        with pytest.raises(AuthenticationError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.status_code == 401
        assert "Invalid API key" in str(exc_info.value)

    def test_403_raises_authentication_error(self) -> None:
        resp = _mock_response(403, {"detail": "Forbidden"})
        with pytest.raises(AuthenticationError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.status_code == 403

    def test_403_domain_restricted_raises_domain_restricted_error(self) -> None:
        resp = _mock_response(
            403,
            {"detail": {"retrieval_reason": "consumer_domain_restricted", "retrieval_skipped": True}},
        )
        with pytest.raises(DomainRestrictedError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.status_code == 403

    def test_error_code_is_surfaced(self) -> None:
        """The server names the refusal in ``error_code`` (origin guard, SLO
        budget); a client that reads only ``detail`` cannot branch on it."""
        resp = _mock_response(
            403, {"detail": "Cross-site request refused", "error_code": "CROSS_SITE_REQUEST_REFUSED"},
        )
        with pytest.raises(AuthenticationError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.error_code == "CROSS_SITE_REQUEST_REFUSED"
        assert "CROSS_SITE_REQUEST_REFUSED" in str(exc_info.value)

    def test_error_code_is_none_when_absent(self) -> None:
        resp = _mock_response(404, {"detail": "Not found"})
        with pytest.raises(NotFoundError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.error_code is None

    def test_404_raises_not_found_error(self) -> None:
        resp = _mock_response(404, {"detail": "Not found"})
        with pytest.raises(NotFoundError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.status_code == 404

    def test_422_raises_validation_error(self) -> None:
        resp = _mock_response(422, {"detail": "field required"})
        with pytest.raises(ValidationError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.status_code == 422

    def test_429_raises_rate_limit_error(self) -> None:
        resp = _mock_response(429, {"detail": "Rate limited"}, headers={"retry-after": "30"})
        with pytest.raises(RateLimitError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.status_code == 429
        assert exc_info.value.retry_after == 30.0

    def test_429_without_retry_after(self) -> None:
        resp = _mock_response(429, {"detail": "Rate limited"})
        with pytest.raises(RateLimitError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.retry_after is None

    def test_503_raises_service_unavailable(self) -> None:
        resp = _mock_response(503, {"detail": "Backend down"})
        with pytest.raises(ServiceUnavailableError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.status_code == 503

    def test_500_raises_base_sdk_error(self) -> None:
        resp = _mock_response(500, {"detail": "Internal error"})
        with pytest.raises(CeridSDKError) as exc_info:
            _raise_for_status(resp)
        assert exc_info.value.status_code == 500


# ---------------------------------------------------------------------------
# Resource method calls (with mocked HTTP)
# ---------------------------------------------------------------------------


class TestKBResource:
    def test_query_sends_correct_request(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            mock_resp = _mock_response(200, {
                "context": "some context",
                "sources": [],
                "confidence": 0.85,
                "domains_searched": ["general"],
                "total_results": 1,
                "token_budget_used": 100,
                "graph_results": 0,
                "results": [],
            })
            client._http.post = MagicMock(return_value=mock_resp)

            result = client.kb.query("test query", top_k=3)

            assert isinstance(result, QueryResponse)
            assert result.confidence == 0.85
            assert result.context == "some context"
            client._http.post.assert_called_once()
            call_args = client._http.post.call_args
            assert "/sdk/v1/query" in call_args[0][0]

    def test_as_of_reaches_query_search_and_recall_only_when_given(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            client._http.post = MagicMock(side_effect=[
                _mock_response(200, {"context": "", "sources": [], "confidence": 0.0, "domains_searched": [],
                                     "total_results": 0, "token_budget_used": 0, "graph_results": 0,
                                     "results": []}),
                _mock_response(200, {"results": [], "total_results": 0, "confidence": 0.0}),
                _mock_response(200, {"memories": [], "total": 0}),
                _mock_response(200, {"results": [], "total_results": 0, "confidence": 0.0}),
            ])
            client.kb.query("which floor", as_of="2025-12-31")
            client.kb.search("which floor", as_of="2025-12-31T10:00:00Z")
            client.memory.recall("which floor", as_of="2025-12-31")
            client.kb.search("which floor")
            bodies = [c.kwargs["json"] for c in client._http.post.call_args_list]
            assert [b.get("as_of") for b in bodies] == ["2025-12-31", "2025-12-31T10:00:00Z", "2025-12-31", None]
            assert "as_of" not in bodies[3]

    def test_collections_sends_get(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            mock_resp = _mock_response(200, {"collections": ["general", "code"], "total": 2})
            client._http.get = MagicMock(return_value=mock_resp)

            result = client.kb.collections()
            assert result.total == 2
            assert "general" in result.collections

    def test_ingest_includes_metadata(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            mock_resp = _mock_response(
                200, {"status": "success", "artifact_id": "a1", "chunks": 1, "domain": "my_client"}
            )
            client._http.post = MagicMock(return_value=mock_resp)

            client.kb.ingest(
                "content", domain="my_client",
                metadata={"title": "T", "provenance": "gtm_pack"},
            )
            body = client._http.post.call_args.kwargs["json"]
            assert body["metadata"] == {"title": "T", "provenance": "gtm_pack"}
            assert body["domain"] == "my_client"

    def test_ingest_omits_metadata_when_none(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            mock_resp = _mock_response(
                200, {"status": "success", "artifact_id": "a2", "chunks": 1, "domain": "general"}
            )
            client._http.post = MagicMock(return_value=mock_resp)

            client.kb.ingest("content")
            body = client._http.post.call_args.kwargs["json"]
            assert "metadata" not in body  # _build_json drops None

    def test_ingest_sends_idempotency_key(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            mock_resp = _mock_response(
                200, {"status": "success", "artifact_id": "a3", "chunks": 1, "domain": "general"}
            )
            client._http.post = MagicMock(return_value=mock_resp)
            client.kb.ingest("content", idempotency_key="k-1")
            headers = client._http.post.call_args.kwargs["headers"]
            assert headers["Idempotency-Key"] == "k-1"

    def test_ingest_bytes_sends_multipart_not_json_content_type(self) -> None:
        captured: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["content_type"] = request.headers.get("content-type", "")
            captured["idem"] = request.headers.get("idempotency-key", "")
            return httpx.Response(
                200,
                json={"status": "ok", "artifact_id": "up-1", "chunks": 1, "domain": "general"},
            )

        transport = httpx.MockTransport(handler)
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            client._http = httpx.Client(
                headers=client._build_headers(),
                timeout=client.timeout,
                transport=transport,
            )
            result = client.kb.ingest_bytes(
                "note.md",
                b"hello",
                domain="general",
                tags="pack",
                idempotency_key="k-upload",
            )
        assert result.artifact_id == "up-1"
        assert captured["url"].startswith("http://localhost:8888/sdk/v1/ingest/upload")
        assert "domain=general" in captured["url"]
        assert captured["content_type"].startswith("multipart/form-data")
        assert captured["idem"] == "k-upload"

    def test_ingest_document_posts_the_verdict_and_not_a_path(self) -> None:
        captured: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["content_type"] = request.headers.get("content-type", "")
            captured["body"] = request.content.decode("latin1")
            return httpx.Response(
                200,
                json={"status": "success", "artifact_id": "doc-1", "chunks": 1, "domain": "general"},
            )

        transport = httpx.MockTransport(handler)
        with CeridClient(base_url="http://localhost:8888", client_id="cerid-anneal") as client:
            client._http = httpx.Client(
                headers=client._build_headers(),
                timeout=client.timeout,
                transport=transport,
            )
            result = client.kb.ingest_document(
                "document.txt",
                b"hello",
                domain="general",
                permanode_id="a" * 32,
                sensitivity="ordinary",
                decision="admit",
                reason="extract-candidate",
                verdict="extract-candidate",
                idempotency_key="k-doc",
            )
        assert result.artifact_id == "doc-1"
        assert captured["url"] == "http://localhost:8888/sdk/v1/ingest/document"
        assert captured["content_type"].startswith("multipart/form-data")
        assert "verdict" in captured["body"]
        assert "extract-candidate" in captured["body"]
        assert "/Volumes/" not in captured["body"]

    def test_json_post_still_sends_application_json(self) -> None:
        captured: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["content_type"] = request.headers.get("content-type", "")
            return httpx.Response(
                200, json={"context": "ok", "sources": [], "confidence": 0.0}
            )

        transport = httpx.MockTransport(handler)
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            client._http = httpx.Client(
                headers=client._build_headers(),
                timeout=client.timeout,
                transport=transport,
            )
            client.kb.query("q")
        assert captured["content_type"].startswith("application/json")

    def test_query_per_call_timeout(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            mock_resp = _mock_response(200, {"context": "", "sources": [], "confidence": 0.0})
            client._http.post = MagicMock(return_value=mock_resp)
            client.kb.query("q", timeout=60.0)
            assert client._http.post.call_args.kwargs["timeout"] == 60.0

    def test_recall_parses_envelope(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            mock_resp = _mock_response(200, {"memories": [{"content": "n"}], "total": 1})
            client._http.post = MagicMock(return_value=mock_resp)
            result = client.memory.recall("bills")
            assert result.total == 1
            assert result.memories[0]["content"] == "n"


class TestSystemResource:
    def test_health_parses_response(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            mock_resp = _mock_response(200, {
                "status": "healthy",
                "version": SDK_PROTOCOL_VERSION,
                "services": {"chromadb": "connected"},
                "features": {"enable_self_rag": True},
            })
            client._http.get = MagicMock(return_value=mock_resp)

            result = client.system.health()
            assert isinstance(result, HealthResponse)
            assert result.status == "healthy"
            assert result.version == SDK_PROTOCOL_VERSION

    def test_health_error_propagates(self) -> None:
        with CeridClient(base_url="http://localhost:8888", client_id="test") as client:
            mock_resp = _mock_response(503, {"detail": "Backend down"})
            client._http.get = MagicMock(return_value=mock_resp)

            with pytest.raises(ServiceUnavailableError):
                client.system.health()


# ---------------------------------------------------------------------------
# Model validation
# ---------------------------------------------------------------------------


class TestModels:
    def test_query_response_extra_fields_allowed(self) -> None:
        """Server can add new fields without breaking the client."""
        resp = QueryResponse.model_validate({
            "context": "hello",
            "confidence": 0.5,
            "new_field_from_server": True,
        })
        assert resp.context == "hello"
        # Extra field passes through
        assert resp.new_field_from_server is True  # type: ignore[attr-defined]

    def test_health_response_defaults(self) -> None:
        resp = HealthResponse.model_validate({})
        assert resp.status == ""
        assert resp.version == ""
        assert resp.services == {}
        assert resp.features == {}
