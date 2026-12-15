# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Parse one uploaded document and store the text under a permanode id.

The bytes are spooled only long enough to parse. The stored artifact is the
extracted text plus the permanode id. No path is kept, and an empty
extraction stores nothing.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from fastapi import HTTPException

import config
from app.services.ingestion import ingest_content

_MAX_BYTES = config.SCAN_MAX_FILE_SIZE_MB * 1024 * 1024


_VERDICTS = {"extract-candidate", "link-media", "catalog-only", "resource-fork-only"}


def ingest_document_bytes(
    filename: str,
    data: bytes,
    *,
    domain: str,
    permanode_id: str,
    sensitivity: str,
    decision: str,
    reason: str,
    verdict: str,
    title: str = "",
    client_source: str = "",
) -> dict:
    """Extract ``data`` and hand the text to :func:`ingest_content`.

    ``verdict`` is required. ``link-media`` stores a permanode link in
    domain media and does not parse the package. ``catalog-only`` and
    ``resource-fork-only`` store nothing.
    """
    if verdict not in _VERDICTS:
        raise ValueError("verdict is required")
    if verdict in {"catalog-only", "resource-fork-only"}:
        return {"status": "skipped", "reason": "verdict", "chunks": 0, "domain": domain}
    if verdict == "link-media":
        if domain != "media":
            raise ValueError("link-media is stored in media")
        link = f"permanode {permanode_id}"
        if title.strip():
            link = f"{link}\n{title.strip()}"
        metadata: dict[str, str] = {}
        if client_source:
            metadata["client_source"] = client_source
        return ingest_content(
            link,
            domain="media",
            metadata=metadata,
            permanode_id=permanode_id,
            sensitivity=sensitivity,
            decision=decision,
            reason=reason,
            verdict="link-media",
            enrich=False,
            skip_quality=True,
        )
    name = _basename(filename)
    suffix = Path(name).suffix.lower()
    import app.parsers  # noqa: F401 — registers parsers
    from app.parsers.registry import PARSER_REGISTRY

    if suffix not in PARSER_REGISTRY:
        raise ValueError(f"unsupported file type: {suffix or '(none)'}")
    if len(data) == 0 or len(data) > _MAX_BYTES:
        raise ValueError("file is empty or over the size cap")
    from app.parsers.magic_bytes import validate_magic_bytes

    try:
        validate_magic_bytes(suffix, data, filename=name)
    except HTTPException as exc:
        raise ValueError(str(exc.detail)) from exc

    spool = Path(tempfile.mkdtemp(prefix="cerid-doc-"))
    dest = spool / name
    try:
        dest.write_bytes(data)
        text = _text_of(dest)
    finally:
        shutil.rmtree(spool, ignore_errors=True)

    if not text.strip():
        return {"status": "skipped", "reason": "empty", "chunks": 0, "domain": domain}

    metadata = {"filename": name, "file_type": suffix.lstrip(".")}
    if client_source:
        metadata["client_source"] = client_source
    return ingest_content(
        text,
        domain=domain,
        metadata=metadata,
        permanode_id=permanode_id,
        sensitivity=sensitivity,
        decision=decision,
        reason=reason,
        verdict="extract-candidate",
        enrich=False,
        skip_quality=True,
    )


def _basename(filename: str) -> str:
    if not filename or filename != Path(filename).name or "\\" in filename:
        raise ValueError("filename must be a basename")
    return filename


def _text_of(path: Path) -> str:
    from app.parsers.registry import parse_file
    from core.ingest.dispatch import layout_aware_parse

    layout = layout_aware_parse(path)
    if layout is not None and layout[0].strip():
        return layout[0]
    try:
        parsed = parse_file(str(path))
    except HTTPException as exc:
        raise ValueError(str(exc.detail)) from exc
    return str(parsed.get("text") or "")
