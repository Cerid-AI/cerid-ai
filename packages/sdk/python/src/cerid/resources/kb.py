# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Knowledge-base resource methods: query, search, ingest, collections, taxonomy."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional

from cerid.errors import _raise_for_status
from cerid.models import (
    CollectionsResponse,
    DeleteArtifactResponse,
    ForgetExecuteResponse,
    ForgetPreviewResponse,
    IngestExternalResponse,
    IngestResponse,
    QueryResponse,
    SearchResponse,
    TaxonomyResponse,
)

if TYPE_CHECKING:
    import httpx

    from cerid._base import _BaseClient


def _upload_params(domain: str, tags: str) -> Optional[Dict[str, str]]:
    params: Dict[str, str] = {}
    if domain:
        params["domain"] = domain
    if tags:
        params["tags"] = tags
    return params or None


class KBResource:
    """Synchronous knowledge-base operations."""

    def __init__(self, client: _BaseClient, http: httpx.Client) -> None:
        self._client = client
        self._http = http

    def query(
        self,
        query: str,
        *,
        domains: Optional[List[str]] = None,
        top_k: int = 5,
        rag_mode: Optional[str] = None,
        strict_domains: Optional[bool] = None,
        context_sources: Optional[Dict[str, bool]] = None,
        model: Optional[str] = None,
        as_of: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> QueryResponse:
        """Multi-domain KB search with hybrid BM25+vector retrieval.

        ``context_sources`` gates whole retrieval surfaces, e.g.
        ``{"kb": True, "memory": True, "external": False}`` to keep open-web
        results out. It is the only request field that does: ``strict_domains``
        narrows the KB's own domain bleed and never touches the web.

        ``as_of`` (an ISO date or datetime) answers from what was in force
        then; by default only the current version of anything with history is
        returned, and a result with earlier versions carries ``history``.
        """
        body = self._client._build_json(
            query=query,
            domains=domains,
            top_k=top_k,
            rag_mode=rag_mode,
            strict_domains=strict_domains,
            context_sources=context_sources,
            model=model,
            as_of=as_of,
        )
        resp = self._http.post(
            self._client._url("/query"),
            json=body,
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return QueryResponse.model_validate(resp.json())

    def search(
        self,
        query: str,
        *,
        domain: str = "general",
        top_k: int = 5,
        exclude_packs: bool = False,
        as_of: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> SearchResponse:
        """Raw vector search without agent orchestration.

        Set ``exclude_packs`` to drop bundled knowledge-pack chunks and search
        only the operator's own content (personal-first retrieval).
        """
        body = self._client._build_json(
            query=query, domain=domain, top_k=top_k, exclude_packs=exclude_packs, as_of=as_of
        )
        resp = self._http.post(
            self._client._url("/search"),
            json=body,
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return SearchResponse.model_validate(resp.json())

    def ingest(
        self,
        content: str,
        *,
        domain: str = "general",
        tags: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> IngestResponse:
        """Ingest raw text content into the knowledge base.

        ``metadata`` carries arbitrary provenance/attribution fields
        (e.g. ``{"title": ..., "provenance": ..., "source_file": ...}``)
        that are stored with the artifact and queryable. ``tags`` is the
        legacy convenience field and is preserved alongside ``metadata``.
        """
        body = self._client._build_json(
            content=content, domain=domain, tags=tags, metadata=metadata
        )
        resp = self._http.post(
            self._client._url("/ingest"),
            json=body,
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return IngestResponse.model_validate(resp.json())

    def ingest_file(
        self,
        file_path: str,
        *,
        domain: str = "",
        tags: str = "",
        categorize_mode: str = "",
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> IngestResponse:
        """Ingest a file from the archive or an absolute path."""
        body = self._client._build_json(
            file_path=file_path,
            domain=domain,
            tags=tags,
            categorize_mode=categorize_mode,
        )
        resp = self._http.post(
            self._client._url("/ingest/file"),
            json=body,
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return IngestResponse.model_validate(resp.json())

    def ingest_bytes(
        self,
        filename: str,
        content: bytes,
        *,
        domain: str = "",
        tags: str = "",
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> IngestResponse:
        """Multipart file ingest via ``POST /sdk/v1/ingest/upload``."""
        resp = self._http.post(
            self._client._url("/ingest/upload"),
            files={"file": (filename, content)},
            params=_upload_params(domain, tags),
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return IngestResponse.model_validate(resp.json())

    def ingest_document(
        self,
        filename: str,
        content: bytes,
        *,
        domain: str,
        permanode_id: str,
        sensitivity: str,
        decision: str,
        reason: str,
        verdict: str,
        title: str = "",
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> IngestResponse:
        """Multipart document ingest via ``POST /sdk/v1/ingest/document``.

        The bytes are the upload. The stored artifact is whatever the server
        keeps for ``verdict``. No path is sent.
        """
        resp = self._http.post(
            self._client._url("/ingest/document"),
            files={"file": (filename, content)},
            data={
                "domain": domain,
                "permanode_id": permanode_id,
                "sensitivity": sensitivity,
                "decision": decision,
                "reason": reason,
                "verdict": verdict,
                "title": title,
            },
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return IngestResponse.model_validate(resp.json())

    def delete_artifact(
        self,
        artifact_id: str,
        *,
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> DeleteArtifactResponse:
        """Delete one artifact if the consumer is allowed its domain."""
        resp = self._http.delete(
            self._client._url(f"/artifacts/{artifact_id}"),
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return DeleteArtifactResponse.model_validate(resp.json())

    def forget_preview(
        self,
        subjects: List[Dict[str, str]],
        *,
        mode: str = "trash",
        timeout: Optional[float] = None,
    ) -> ForgetPreviewResponse:
        """Preview forgetting documents (``{"kind": "artifact", "id": ...}``) or
        passages (``"chunk"``) in the consumer's domains. Nothing changes; show
        the groups to a person and call :meth:`forget_execute` with the
        returned ``confirm_token`` only after they confirm. ``mode`` is
        ``"trash"`` (restorable) or ``"permanent"``."""
        body = self._client._build_json(subjects=subjects, mode=mode)
        resp = self._http.post(
            self._client._url("/forget/preview"),
            json=body,
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return ForgetPreviewResponse.model_validate(resp.json())

    def forget_execute(
        self,
        confirm_token: str,
        *,
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> ForgetExecuteResponse:
        """Forget what a preview's ``confirm_token`` covers, in the previewed
        mode. The token works once; a retry with the same idempotency key
        returns the first result."""
        body = self._client._build_json(confirm_token=confirm_token)
        resp = self._http.post(
            self._client._url("/forget/execute"),
            json=body,
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return ForgetExecuteResponse.model_validate(resp.json())

    def ingest_external(
        self,
        *,
        source_type: str,
        payload: Dict[str, Any],
        field_mappings: Dict[str, Any],
    ) -> IngestExternalResponse:
        """Adapter-shaped ingest for external services (Readwise, Pocket, Telegram-bot, …).

        Pass an arbitrary JSON ``payload`` plus a ``field_mappings`` config that
        declares how to extract canonical fields (content, source URI,
        timestamp, tags, title, external ID). A single payload can map to N
        ingest items via array fan-out. See ``docs/INTEGRATION_GUIDE.md`` for
        per-service mapping examples.
        """
        body = {
            "source_type": source_type,
            "payload": payload,
            "field_mappings": field_mappings,
        }
        resp = self._http.post(self._client._url("/ingest/external"), json=body)
        _raise_for_status(resp)
        return IngestExternalResponse.model_validate(resp.json())

    def collections(self) -> CollectionsResponse:
        """List all knowledge base collections."""
        resp = self._http.get(self._client._url("/collections"))
        _raise_for_status(resp)
        return CollectionsResponse.model_validate(resp.json())

    def taxonomy(self) -> TaxonomyResponse:
        """Get the domain taxonomy tree."""
        resp = self._http.get(self._client._url("/taxonomy"))
        _raise_for_status(resp)
        return TaxonomyResponse.model_validate(resp.json())


class AsyncKBResource:
    """Asynchronous knowledge-base operations."""

    def __init__(self, client: _BaseClient, http: httpx.AsyncClient) -> None:
        self._client = client
        self._http = http

    async def query(
        self,
        query: str,
        *,
        domains: Optional[List[str]] = None,
        top_k: int = 5,
        rag_mode: Optional[str] = None,
        strict_domains: Optional[bool] = None,
        context_sources: Optional[Dict[str, bool]] = None,
        model: Optional[str] = None,
        as_of: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> QueryResponse:
        """Multi-domain KB search with hybrid BM25+vector retrieval.

        ``context_sources`` gates whole retrieval surfaces, e.g.
        ``{"kb": True, "memory": True, "external": False}`` to keep open-web
        results out. It is the only request field that does: ``strict_domains``
        narrows the KB's own domain bleed and never touches the web.

        ``as_of`` (an ISO date or datetime) answers from what was in force
        then; by default only the current version of anything with history is
        returned, and a result with earlier versions carries ``history``.
        """
        body = self._client._build_json(
            query=query,
            domains=domains,
            top_k=top_k,
            rag_mode=rag_mode,
            strict_domains=strict_domains,
            context_sources=context_sources,
            model=model,
            as_of=as_of,
        )
        resp = await self._http.post(
            self._client._url("/query"),
            json=body,
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return QueryResponse.model_validate(resp.json())

    async def search(
        self,
        query: str,
        *,
        domain: str = "general",
        top_k: int = 5,
        exclude_packs: bool = False,
        as_of: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> SearchResponse:
        """Raw vector search without agent orchestration.

        Set ``exclude_packs`` to drop bundled knowledge-pack chunks and search
        only the operator's own content (personal-first retrieval).
        """
        body = self._client._build_json(
            query=query, domain=domain, top_k=top_k, exclude_packs=exclude_packs, as_of=as_of
        )
        resp = await self._http.post(
            self._client._url("/search"),
            json=body,
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return SearchResponse.model_validate(resp.json())

    async def ingest(
        self,
        content: str,
        *,
        domain: str = "general",
        tags: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> IngestResponse:
        """Ingest raw text content into the knowledge base.

        ``metadata`` carries arbitrary provenance/attribution fields stored
        with the artifact and queryable; ``tags`` is preserved alongside it.
        """
        body = self._client._build_json(
            content=content, domain=domain, tags=tags, metadata=metadata
        )
        resp = await self._http.post(
            self._client._url("/ingest"),
            json=body,
            headers=self._client._write_headers(),
            timeout=self._client._http_timeout(None),
        )
        _raise_for_status(resp)
        return IngestResponse.model_validate(resp.json())

    async def ingest_file(
        self,
        file_path: str,
        *,
        domain: str = "",
        tags: str = "",
        categorize_mode: str = "",
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> IngestResponse:
        """Ingest a file from the archive or an absolute path."""
        body = self._client._build_json(
            file_path=file_path,
            domain=domain,
            tags=tags,
            categorize_mode=categorize_mode,
        )
        resp = await self._http.post(
            self._client._url("/ingest/file"),
            json=body,
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return IngestResponse.model_validate(resp.json())

    async def ingest_bytes(
        self,
        filename: str,
        content: bytes,
        *,
        domain: str = "",
        tags: str = "",
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> IngestResponse:
        """Multipart file ingest via ``POST /sdk/v1/ingest/upload``."""
        resp = await self._http.post(
            self._client._url("/ingest/upload"),
            files={"file": (filename, content)},
            params=_upload_params(domain, tags),
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return IngestResponse.model_validate(resp.json())

    async def ingest_document(
        self,
        filename: str,
        content: bytes,
        *,
        domain: str,
        permanode_id: str,
        sensitivity: str,
        decision: str,
        reason: str,
        verdict: str,
        title: str = "",
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> IngestResponse:
        """Multipart document ingest via ``POST /sdk/v1/ingest/document``."""
        resp = await self._http.post(
            self._client._url("/ingest/document"),
            files={"file": (filename, content)},
            data={
                "domain": domain,
                "permanode_id": permanode_id,
                "sensitivity": sensitivity,
                "decision": decision,
                "reason": reason,
                "verdict": verdict,
                "title": title,
            },
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return IngestResponse.model_validate(resp.json())

    async def delete_artifact(
        self,
        artifact_id: str,
        *,
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> DeleteArtifactResponse:
        """Delete one artifact if the consumer is allowed its domain."""
        resp = await self._http.delete(
            self._client._url(f"/artifacts/{artifact_id}"),
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return DeleteArtifactResponse.model_validate(resp.json())

    async def forget_preview(
        self,
        subjects: List[Dict[str, str]],
        *,
        mode: str = "trash",
        timeout: Optional[float] = None,
    ) -> ForgetPreviewResponse:
        """Preview forgetting documents (``{"kind": "artifact", "id": ...}``) or
        passages (``"chunk"``) in the consumer's domains. Nothing changes; show
        the groups to a person and call :meth:`forget_execute` with the
        returned ``confirm_token`` only after they confirm. ``mode`` is
        ``"trash"`` (restorable) or ``"permanent"``."""
        body = self._client._build_json(subjects=subjects, mode=mode)
        resp = await self._http.post(
            self._client._url("/forget/preview"),
            json=body,
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return ForgetPreviewResponse.model_validate(resp.json())

    async def forget_execute(
        self,
        confirm_token: str,
        *,
        timeout: Optional[float] = None,
        idempotency_key: Optional[str] = None,
    ) -> ForgetExecuteResponse:
        """Forget what a preview's ``confirm_token`` covers, in the previewed
        mode. The token works once; a retry with the same idempotency key
        returns the first result."""
        body = self._client._build_json(confirm_token=confirm_token)
        resp = await self._http.post(
            self._client._url("/forget/execute"),
            json=body,
            headers=self._client._write_headers(idempotency_key),
            timeout=self._client._http_timeout(timeout),
        )
        _raise_for_status(resp)
        return ForgetExecuteResponse.model_validate(resp.json())

    async def ingest_external(
        self,
        *,
        source_type: str,
        payload: Dict[str, Any],
        field_mappings: Dict[str, Any],
    ) -> IngestExternalResponse:
        """Async variant of :meth:`KBResource.ingest_external`."""
        body = {
            "source_type": source_type,
            "payload": payload,
            "field_mappings": field_mappings,
        }
        resp = await self._http.post(self._client._url("/ingest/external"), json=body)
        _raise_for_status(resp)
        return IngestExternalResponse.model_validate(resp.json())

    async def collections(self) -> CollectionsResponse:
        """List all knowledge base collections."""
        resp = await self._http.get(self._client._url("/collections"))
        _raise_for_status(resp)
        return CollectionsResponse.model_validate(resp.json())

    async def taxonomy(self) -> TaxonomyResponse:
        """Get the domain taxonomy tree."""
        resp = await self._http.get(self._client._url("/taxonomy"))
        _raise_for_status(resp)
        return TaxonomyResponse.model_validate(resp.json())
