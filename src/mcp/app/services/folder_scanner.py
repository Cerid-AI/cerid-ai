# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""
Autonomous Folder Scanner — ingests new files from configured directories.

Walks directory trees, deduplicates via content hash (Redis), and ingests
new files through the standard ingestion pipeline.  Designed for both
scheduled background runs and on-demand API-triggered scans.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

import config
from app.deps import get_chroma, get_neo4j, get_redis
from app.parsers import parse_file as _parse_file
from app.services.ingestion import ingest_content, ingest_file
from config.taxonomy import SUPPORTED_EXTENSIONS
from core.ingest.vault_config import (
    PathClassification,
    VaultProfile,
    build_profile,
)
from core.utils.time import utcnow_iso
from utils.folder_privacy import WATCHED_FOLDER_KEY, owning_folder_id

# Extensions treated as binary attachments inside an attachments folder.
# Files in attachments_folders with these suffixes still flow through
# ingest_file (which dispatches to the right parser); files with any
# other suffix in an attachments folder are skipped — markdown inside
# an attachments folder is almost always export-artifact noise.
_VAULT_ATTACHMENT_EXTENSIONS: frozenset[str] = frozenset({
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
    ".docx", ".xlsx",
})

logger = logging.getLogger("ai-companion.scanner")


@dataclass
class ScanResult:
    path: str
    status: str  # "ingested" | "duplicate" | "low_quality" | "error" | "skipped" | "unsupported" | "preview"
    quality_score: float = 0.0
    domain: str = ""
    artifact_id: str = ""
    error_msg: str = ""
    file_size_bytes: int = 0


DEFAULT_EXCLUDE_DIRS = {
    ".git", "__pycache__", "node_modules", "venv", ".venv", ".env", ".tox",
    "dist", "build", ".cache", ".pytest_cache", ".mypy_cache", "egg-info",
}

# Redis key prefixes
_KEY_PREFIX = "cerid:scan"
_KEY_FILES = f"{_KEY_PREFIX}:files"
_KEY_TOTAL_INGESTED = f"{_KEY_PREFIX}:total_ingested"
_KEY_TOTAL_SKIPPED = f"{_KEY_PREFIX}:total_skipped"
_KEY_TOTAL_ERRORED = f"{_KEY_PREFIX}:total_errored"
_KEY_LAST_SCAN_AT = f"{_KEY_PREFIX}:last_scan_at"

_FILE_HASH_TTL = 2_592_000  # 30 days in seconds


def _file_content_hash(path: str) -> str:
    """Compute SHA-256 hash of file content using 64KB chunked reads."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65_536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _estimate_file_count(
    root: Path,
    extensions: set[str],
    exclude_dirs: set[str],
) -> int:
    """Quick recursive count of matching files without reading content."""
    count = 0
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if name.lower() not in exclude_dirs:
                            stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        suffix = Path(name).suffix.lower()
                        if suffix in extensions:
                            count += 1
        except PermissionError:
            continue
    return count


def _detect_domain_from_path(file_path: str, root_path: str) -> tuple[str, str]:
    """Infer domain and sub-category from directory structure.

    root/coding/python/file.py → ("coding", "python")
    root/coding/file.py        → ("coding", "")
    root/file.py               → ("", "")
    """
    root = root_path.rstrip("/")
    rel = os.path.relpath(file_path, root)
    parts = rel.split(os.sep)
    if len(parts) >= 2:
        folder = parts[0].lower()
        if folder in config.DOMAINS:
            if len(parts) >= 3:
                sub_cat = parts[1].lower()
                domain_info = config.TAXONOMY.get(folder, {})
                valid_subs = [s.lower() for s in domain_info.get("sub_categories", [])]
                if sub_cat in valid_subs:
                    return folder, sub_cat
            return folder, ""
    return "", ""


def _vault_classify(
    file_path: str,
    root_path: str,
    profile: VaultProfile,
) -> PathClassification:
    """Classify ``file_path`` (absolute) against ``profile``'s vault root.

    Translates the absolute path to a path relative to ``root_path`` and
    delegates to ``profile.classify_path``.  ``..`` (paths outside the
    root) fall through to ``REGULAR`` rather than raising.
    """
    try:
        rel = os.path.relpath(file_path, root_path.rstrip("/"))
    except ValueError:
        # On Windows, relpath raises when paths are on different drives.
        return PathClassification.REGULAR
    if rel.startswith(".."):
        return PathClassification.REGULAR
    return profile.classify_path(rel)


def _vault_sub_category(
    classification: PathClassification,
    fallback: str,
) -> str:
    """Map a ``PathClassification`` to the ``sub_category`` field.

    MOC / DAILY get their canonical tag; ATTACHMENT and REGULAR fall
    through to whatever taxonomy-based ``sub_category`` the scanner
    already computed.
    """
    if classification is PathClassification.MOC:
        return "moc"
    if classification is PathClassification.DAILY:
        return "daily"
    return fallback


def _record_file_scanned(
    redis: Any,
    content_hash: str,
    path: str,
    status: str,
) -> None:
    """Record a scanned file in Redis and update counters."""
    redis.set(
        f"{_KEY_FILES}:{content_hash}",
        json.dumps({"path": path, "status": status, "scanned_at": utcnow_iso()}),
        ex=_FILE_HASH_TTL,
    )
    if status == "ingested":
        redis.incr(_KEY_TOTAL_INGESTED)
    elif status in ("duplicate", "low_quality", "skipped", "unsupported"):
        redis.incr(_KEY_TOTAL_SKIPPED)
    elif status == "error":
        redis.incr(_KEY_TOTAL_ERRORED)
    redis.set(_KEY_LAST_SCAN_AT, utcnow_iso())


def _is_error_record(raw: Any) -> bool:
    """True when a scanned-file record is for an ingest that failed.

    A failed file was never ingested, so its record must not count as a
    dedup hit. An unreadable record still counts as one.
    """
    try:
        return json.loads(raw).get("status") == "error"
    except (ValueError, TypeError, AttributeError):
        return False


def _watched_folder_records(redis: Any) -> list[dict[str, Any]]:
    from app.routers.watched_folders import _list_folder_ids, _load_folder

    return [
        rec for fid in _list_folder_ids(redis)
        if (rec := _load_folder(redis, fid))
    ]


def _stamp_artifact(artifact_id: str, domain: str, folder_id: str) -> int:
    """Record ``folder_id`` on the artifact's chunks that name no folder yet.

    Email attachments are separate artifacts that point at their parent, and
    are stamped with it. A chunk that already names a folder keeps it: the
    same content in two folders belongs to the one that ingested it first.
    """
    collection = get_chroma().get_collection(name=config.collection_name(domain))
    got = collection.get(
        where={"$or": [
            {"artifact_id": artifact_id},
            {"parent_artifact_id": artifact_id},
        ]},
        include=["metadatas"],
    )
    ids = [
        cid for cid, meta in zip(got["ids"], got["metadatas"] or [])
        if not (meta or {}).get(WATCHED_FOLDER_KEY)
    ]
    if ids:
        collection.update(
            ids=ids, metadatas=[{WATCHED_FOLDER_KEY: folder_id} for _ in ids],
        )
    return len(ids)


def _ingested_text(file_path: str) -> str:
    """The text ``ingest_file`` hashes for this file."""
    if config.ENABLE_LAYOUT_AWARE_PARSING:
        from core.ingest.dispatch import layout_aware_parse

        layout_result = layout_aware_parse(file_path)
        if layout_result is not None:
            return layout_result[0]
    return _parse_file(file_path).get("text", "")


def _content_hashes(file_path: str) -> list[str]:
    """The hash ``ingest_file`` computes for this file today, then the one an
    earlier release computed for a PDF, DOCX, XLSX or ``.eml`` (its decoded
    bytes), so an artifact ingested under either definition links."""
    hashes = [hashlib.sha256(_ingested_text(file_path).encode("utf-8")).hexdigest()]
    if config.ENABLE_LAYOUT_AWARE_PARSING:
        from core.ingest.dispatch import legacy_hash_text

        legacy_text = legacy_hash_text(file_path)
        if legacy_text is not None:
            hashes.append(hashlib.sha256(legacy_text.encode("utf-8")).hexdigest())
    return hashes


def _link_file(file_path: str, folder_id: str) -> bool:
    """Stamp the artifact ingested from ``file_path``. False when none matches."""
    with get_neo4j().session() as session:
        record = session.run(
            "MATCH (a:Artifact)-[:BELONGS_TO]->(d:Domain) "
            "WHERE a.content_hash IN $hashes "
            "RETURN a.id AS id, d.name AS domain",
            hashes=_content_hashes(file_path),
        ).single(strict=False)
    if not record:
        return False
    _stamp_artifact(record["id"], record["domain"], folder_id)
    return True


async def link_folder_artifacts(
    root_path: str,
    *,
    exclude_patterns: set[str] | None = None,
) -> dict[str, int]:
    """Link content already ingested from ``root_path`` back to its folder.

    Chunks written before the scanner stamped a folder id carry no link to
    their folder, and nothing else stored records one. The file is parsed
    again and matched to its artifact by content hash; nothing is re-embedded.
    A file that was edited or deleted since it was ingested cannot be matched.

    Returns counts: ``files`` seen, ``linked``, ``unmatched`` and ``errored``.
    """
    exclude_dirs = DEFAULT_EXCLUDE_DIRS | (exclude_patterns or set())
    watched = _watched_folder_records(get_redis())

    files: list[tuple[str, str]] = []
    stack: list[str] = [root_path]
    while stack:
        for entry in os.scandir(stack.pop()):
            if entry.name.startswith("."):
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name.lower() not in exclude_dirs:
                    stack.append(entry.path)
            elif entry.is_file(follow_symlinks=False):
                folder_id = owning_folder_id(entry.path, watched)
                if folder_id:
                    files.append((entry.path, folder_id))

    counts = {"files": len(files), "linked": 0, "unmatched": 0, "errored": 0}
    if not files:
        return counts

    # A file whose name no artifact carries was never ingested; skip the parse.
    def _known_names() -> set[str]:
        with get_neo4j().session() as session:
            rows = session.run(
                "MATCH (a:Artifact) WHERE a.filename IN $names "
                "RETURN DISTINCT a.filename AS filename",
                names=sorted({Path(p).name for p, _ in files}),
            )
            return {row["filename"] for row in rows}

    known = await asyncio.to_thread(_known_names)
    for file_path, folder_id in files:
        if Path(file_path).name not in known:
            continue
        try:
            linked = await asyncio.to_thread(_link_file, file_path, folder_id)
        except Exception as e:
            from core.utils.swallowed import log_swallowed_error
            log_swallowed_error("app.services.folder_scanner.link_folder_artifacts", e)
            counts["errored"] += 1
            continue
        counts["linked" if linked else "unmatched"] += 1
    return counts


async def scan_folder(
    root_path: str,
    *,
    min_quality: float = 0.4,
    extensions: set[str] | None = None,
    exclude_patterns: set[str] | None = None,
    max_file_size_mb: int = 50,
    dry_run: bool = False,
    vault_profile: VaultProfile | None = None,
) -> AsyncIterator[ScanResult]:
    """Async generator that walks a directory tree and ingests new files.

    Yields a ScanResult for each file encountered (ingested, skipped, error, etc.).
    Uses Redis content-hash tracking to avoid re-processing already-ingested files.

    When ``vault_profile`` is supplied, each file is classified against
    the profile before ingestion:

    * Files under ``templates_folders`` / ``skip_folders`` yield a
      ``skipped`` ScanResult and are NOT ingested.
    * Files under ``mocs_folders`` are tagged with ``sub_category="moc"``.
    * Files under ``daily_folders`` are tagged with ``sub_category="daily"``.
    * Files under ``attachments_folders`` are routed through ``ingest_file``
      using the same parser pipeline (PDFs, images) instead of being
      treated as markdown — non-attachment extensions in attachment
      folders are skipped.
    """
    root = Path(root_path)
    if not root.is_dir():
        logger.error(f"Scan root is not a directory: {root_path}")
        return

    valid_extensions = extensions or SUPPORTED_EXTENSIONS
    exclude_dirs = DEFAULT_EXCLUDE_DIRS | (exclude_patterns or set())
    max_size = max_file_size_mb * 1024 * 1024
    redis = get_redis()
    watched = _watched_folder_records(redis)
    sem = asyncio.Semaphore(3)

    # Stack-based recursive walk using os.scandir
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except PermissionError:
            logger.warning(f"Permission denied: {current}")
            continue

        for entry in entries:
            name = entry.name

            # Skip hidden files/dirs
            if name.startswith("."):
                continue

            if entry.is_dir(follow_symlinks=False):
                if name.lower() not in exclude_dirs:
                    stack.append(Path(entry.path))
                continue

            if not entry.is_file(follow_symlinks=False):
                continue

            file_path = entry.path
            suffix = Path(name).suffix.lower()

            # Vault classification — runs BEFORE the extension gate so a
            # path under ``templates/`` skips even if it's a supported
            # extension, and an attachment folder allows binary suffixes
            # that aren't in SUPPORTED_EXTENSIONS (handled below).
            classification = PathClassification.REGULAR
            if vault_profile is not None:
                classification = _vault_classify(file_path, root_path, vault_profile)
                if classification is PathClassification.SKIP:
                    yield ScanResult(
                        path=file_path,
                        status="skipped",
                        error_msg="vault:template_or_skip",
                    )
                    continue

            # Check extension — attachment folders have their own
            # allow-list (binary corpus) so we don't reject PDFs that
            # may not appear in the general SUPPORTED_EXTENSIONS set.
            if classification is PathClassification.ATTACHMENT:
                if suffix not in _VAULT_ATTACHMENT_EXTENSIONS:
                    yield ScanResult(path=file_path, status="unsupported")
                    continue
            elif suffix not in valid_extensions:
                yield ScanResult(path=file_path, status="unsupported")
                continue

            # Check file size
            try:
                stat = entry.stat(follow_symlinks=False)
                file_size = stat.st_size
            except OSError:
                yield ScanResult(path=file_path, status="error", error_msg="stat failed")
                continue

            if file_size > max_size:
                yield ScanResult(
                    path=file_path,
                    status="skipped",
                    file_size_bytes=file_size,
                    error_msg=f"exceeds {max_file_size_mb}MB limit",
                )
                continue

            # Content hash dedup check
            try:
                content_hash = await asyncio.to_thread(_file_content_hash, file_path)
            except OSError as e:
                yield ScanResult(path=file_path, status="error", error_msg=str(e))
                continue

            existing = redis.get(f"{_KEY_FILES}:{content_hash}")
            if existing and not _is_error_record(existing):
                yield ScanResult(path=file_path, status="duplicate", file_size_bytes=file_size)
                continue

            # Dry run — preview only
            if dry_run:
                domain, sub_cat = _detect_domain_from_path(file_path, root_path)
                if vault_profile is not None:
                    sub_cat = _vault_sub_category(classification, sub_cat)
                    if not domain:
                        domain = vault_profile.default_domain
                yield ScanResult(
                    path=file_path,
                    status="preview",
                    domain=domain,
                    file_size_bytes=file_size,
                )
                continue

            # Ingest with concurrency limit
            domain, sub_cat = _detect_domain_from_path(file_path, root_path)
            if vault_profile is not None:
                sub_cat = _vault_sub_category(classification, sub_cat)
                if not domain:
                    domain = vault_profile.default_domain

            folder_id = owning_folder_id(file_path, watched)
            folder_meta = {WATCHED_FOLDER_KEY: folder_id} if folder_id else {}

            async with sem:
                try:
                    # Try ingest_file first; fall back to parse+ingest_content
                    # if Path.resolve() fails on Docker read-only overlay mounts.
                    try:
                        result = await ingest_file(
                            file_path=file_path,
                            domain=domain,
                            sub_category=sub_cat,
                            client_source="folder_scanner",
                            extra_metadata=folder_meta or None,
                            on_forgotten="skip",
                        )
                    except (OSError, ValueError) as _ingest_exc:
                        # The archive boundary is a refusal. Falling through
                        # would store the text with no permanode decision.
                        if isinstance(_ingest_exc, ValueError) and "outside the allowed archive" in str(_ingest_exc):
                            _record_file_scanned(redis, content_hash, file_path, "skipped")
                            yield ScanResult(
                                path=file_path,
                                status="skipped",
                                domain=domain,
                                file_size_bytes=file_size,
                                error_msg="outside the allowed archive",
                            )
                            continue
                        # AF-022: ingest_file failed (e.g. Path.resolve on a
                        # read-only overlay mount). Rebuild the layout-aware
                        # pre_chunked path and attachment recursion here too
                        # (matching ingestion.py:1867-2001) instead of
                        # degrading to flat text.
                        from core.utils.swallowed import log_swallowed_error
                        log_swallowed_error(
                            "app.services.folder_scanner.ingest_file_fallback",
                            _ingest_exc,
                        )
                        # Fallback: parse file content, then ingest as text
                        pre_chunked: list[dict[str, Any]] | None = None
                        if config.ENABLE_LAYOUT_AWARE_PARSING:
                            from core.ingest.dispatch import layout_aware_parse
                            try:
                                layout_result = await asyncio.to_thread(
                                    layout_aware_parse, file_path
                                )
                            except Exception as _layout_exc:  # noqa: BLE001 — fallback best-effort
                                log_swallowed_error(
                                    "app.services.folder_scanner.layout_aware_fallback",
                                    _layout_exc,
                                )
                                layout_result = None
                            if layout_result is not None:
                                _raw_text, pre_chunked = layout_result

                        parsed = await asyncio.to_thread(_parse_file, file_path)
                        text = parsed.get("text", "")
                        if not text.strip():
                            _record_file_scanned(redis, content_hash, file_path, "low_quality")
                            yield ScanResult(path=file_path, status="low_quality", domain=domain, file_size_bytes=file_size)
                            continue
                        filename = Path(file_path).name
                        fallback_meta = {
                            "filename": filename,
                            "sub_category": sub_cat,
                            "client_source": "folder_scanner",
                            **folder_meta,
                        }
                        result = await asyncio.to_thread(
                            ingest_content,
                            text,
                            domain or "general",
                            fallback_meta,
                            pre_chunked=pre_chunked,
                            on_forgotten="skip",
                        )
                        # AF-022: recurse into email attachments too, mirroring
                        # ingest_file's HAS_ATTACHMENT wiring (ingestion.py
                        # :1972-2001) instead of silently dropping them here.
                        attachments = parsed.get("_attachments") or []
                        parent_artifact_id = result.get("artifact_id")
                        if attachments and parent_artifact_id and result.get("status") in (
                            "success", "updated", "duplicate"
                        ):
                            from app.services.ingestion import _ingest_email_attachments
                            attachment_summaries = await _ingest_email_attachments(
                                attachments=attachments,
                                parent_artifact_id=str(parent_artifact_id),
                                parent_domain=domain or "general",
                                parent_meta=fallback_meta,
                            )
                            if attachment_summaries:
                                result["attachments_ingested"] = attachment_summaries
                    artifact_id = result.get("artifact_id", "")
                    quality = result.get("quality_score", 0.0)

                    # AF-015: ingest_content/ingest_file signal a duplicate via
                    # status="duplicate", never a "duplicate" key — reading the
                    # latter always evaluated falsy, so real duplicates fell
                    # through to the quality check (and, before quality_score
                    # was threaded into the return dicts, every fresh success
                    # was misclassified low_quality too).
                    if result.get("status") == "duplicate":
                        if folder_id and artifact_id:
                            await asyncio.to_thread(
                                _stamp_artifact,
                                artifact_id,
                                result.get("domain") or domain or "general",
                                folder_id,
                            )
                        _record_file_scanned(redis, content_hash, file_path, "duplicate")
                        yield ScanResult(
                            path=file_path,
                            status="duplicate",
                            file_size_bytes=file_size,
                            domain=domain,
                        )
                    elif quality < min_quality:
                        _record_file_scanned(redis, content_hash, file_path, "low_quality")
                        yield ScanResult(
                            path=file_path,
                            status="low_quality",
                            quality_score=quality,
                            domain=domain,
                            file_size_bytes=file_size,
                        )
                    else:
                        _record_file_scanned(redis, content_hash, file_path, "ingested")
                        yield ScanResult(
                            path=file_path,
                            status="ingested",
                            quality_score=quality,
                            domain=domain,
                            artifact_id=artifact_id,
                            file_size_bytes=file_size,
                        )
                except Exception as e:
                    from core.utils.swallowed import log_swallowed_error
                    log_swallowed_error('app.services.folder_scanner', e)
                    _record_file_scanned(redis, content_hash, file_path, "error")
                    logger.error(f"Scan ingest failed for {file_path}: {e}")
                    yield ScanResult(
                        path=file_path,
                        status="error",
                        error_msg=str(e),
                        file_size_bytes=file_size,
                    )


async def preview_folder(
    root_path: str,
    *,
    extensions: set[str] | None = None,
    exclude_patterns: set[str] | None = None,
    max_file_size_mb: int = 50,
) -> dict:
    """Quick scan returning file counts and size breakdown without ingestion."""
    root = Path(root_path)
    if not root.is_dir():
        return {"error": f"Not a directory: {root_path}"}

    valid_extensions = extensions or SUPPORTED_EXTENSIONS
    exclude_dirs = DEFAULT_EXCLUDE_DIRS | (exclude_patterns or set())
    max_size = max_file_size_mb * 1024 * 1024

    total_files = 0
    total_size = 0
    by_extension: dict[str, int] = {}
    by_domain: dict[str, int] = {}

    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if name.lower() not in exclude_dirs:
                            stack.append(Path(entry.path))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue

                    suffix = Path(name).suffix.lower()
                    if suffix not in valid_extensions:
                        continue

                    try:
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue

                    if stat.st_size > max_size:
                        continue

                    total_files += 1
                    total_size += stat.st_size
                    by_extension[suffix] = by_extension.get(suffix, 0) + 1

                    domain, _ = _detect_domain_from_path(entry.path, root_path)
                    domain = domain or "unclassified"
                    by_domain[domain] = by_domain.get(domain, 0) + 1
        except PermissionError:
            continue

    # Rough chunk estimate: ~4 chars per token, chars/chunk derived from the
    # configured CHUNK_MAX_TOKENS (AF-073) so retuning chunk size updates
    # this preview instead of leaving it pinned at the old ~2000 char default.
    chars_per_chunk = config.CHUNK_MAX_TOKENS * 4
    estimated_chunks = int((total_size / chars_per_chunk) * 1.2) if total_size else 0  # 20% overlap

    return {
        "total_files": total_files,
        "total_size_mb": round(total_size / (1024 * 1024), 2),
        "by_extension": dict(sorted(by_extension.items(), key=lambda x: -x[1])),
        "by_domain": dict(sorted(by_domain.items(), key=lambda x: -x[1])),
        "estimated_chunks": estimated_chunks,
    }


def get_scan_state(redis: Any) -> dict:
    """Return persistent scan state from Redis."""
    return {
        "total_ingested": int(redis.get(_KEY_TOTAL_INGESTED) or 0),
        "total_skipped": int(redis.get(_KEY_TOTAL_SKIPPED) or 0),
        "total_errored": int(redis.get(_KEY_TOTAL_ERRORED) or 0),
        "last_scan_at": (redis.get(_KEY_LAST_SCAN_AT) or b"").decode()
        if isinstance(redis.get(_KEY_LAST_SCAN_AT), bytes)
        else redis.get(_KEY_LAST_SCAN_AT) or None,
    }


def clear_scan_state(redis: Any) -> int:
    """Delete all cerid:scan:* keys using SCAN (not KEYS). Returns count deleted."""
    deleted = 0
    cursor = 0
    while True:
        cursor, keys = redis.scan(cursor=cursor, match=f"{_KEY_PREFIX}:*", count=200)
        if keys:
            deleted += redis.delete(*keys)
        if cursor == 0:
            break
    return deleted


def scan_vault(
    vault_root: str,
    ui_config: dict[str, Any] | None = None,
    *,
    min_quality: float = 0.4,
    extensions: set[str] | None = None,
    exclude_patterns: set[str] | None = None,
    max_file_size_mb: int = 50,
    dry_run: bool = False,
) -> AsyncIterator[ScanResult]:
    """Vault-aware folder scan.

    Builds a ``VaultProfile`` from ``.cerid-vault.yaml`` (if present in
    ``vault_root``) merged with ``ui_config`` (fallback), then delegates
    to ``scan_folder`` with that profile threaded through.  YAML wins
    on key conflicts; defaults fill anything still unspecified.

    Returns the same ``AsyncIterator[ScanResult]`` as ``scan_folder`` —
    callers consume it identically.
    """
    profile = build_profile(vault_root, ui_config)
    return scan_folder(
        vault_root,
        min_quality=min_quality,
        extensions=extensions,
        exclude_patterns=exclude_patterns,
        max_file_size_mb=max_file_size_mb,
        dry_run=dry_run,
        vault_profile=profile,
    )
