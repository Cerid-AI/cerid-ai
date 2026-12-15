# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Magic-byte validation for uploaded files.

Content-sniffing complements the extension check — a .pdf file that
actually contains ZIP bytes should be rejected before it reaches any
parser. Uses the pure-Python ``filetype`` library (no libmagic dep).
"""
from __future__ import annotations

import logging

from fastapi import HTTPException

logger = logging.getLogger("ai-companion.magic_bytes")

# Extensions where magic-byte checking is meaningless (plain-text formats).
# These MUST match entries in config.SUPPORTED_EXTENSIONS; we pass them
# through without content sniffing.
_TEXT_ONLY_SUFFIXES: frozenset[str] = frozenset({
    ".md", ".txt", ".csv", ".tsv", ".json", ".jsonl",
    ".html", ".htm", ".xml", ".rst", ".log", ".ini", ".yaml", ".yml",
    # Mail is text. It has no binary signature, and refusing it dropped
    # every .eml the document probe offered.
    ".eml",
})

# filetype does not recognise these signatures. The parser checks the bytes.
_UNSNIFFED_SUFFIXES: frozenset[str] = frozenset({
    ".wpd", ".xfdl", ".webarchive", ".mht", ".mhtml", ".cwk", ".eps",
    ".ichat", ".abw", ".graffle",
    ".gz", ".gzip", ".tgz", ".bz2", ".tbz", ".tbz2", ".tar",
    ".hqx", ".bin", ".sit", ".sea", ".sitx", ".rsrc",
})

# Map from our canonical upload suffix to the set of filetype.guess()
# `.extension` values that are *acceptable* for that suffix. docx/xlsx/
# pptx all detect as "zip" in content, which is expected — the formats
# are ZIP containers. The parser layer does the container-content check.
_SUFFIX_TO_ACCEPTABLE_TYPES: dict[str, frozenset[str]] = {
    ".pdf": frozenset({"pdf"}),
    ".docx": frozenset({"zip", "docx"}),  # docx = newer filetype detections
    ".xlsx": frozenset({"zip", "xlsx"}),
    ".pptx": frozenset({"zip", "pptx"}),
    ".doc": frozenset({"doc", "cfb"}),  # CFB = Compound File Binary (old Office)
    ".dot": frozenset({"doc", "cfb"}),
    ".wps": frozenset({"doc", "cfb"}),
    ".xls": frozenset({"xls", "cfb"}),
    ".xlt": frozenset({"xls", "cfb"}),
    ".ppt": frozenset({"ppt", "cfb"}),
    ".pps": frozenset({"ppt", "cfb"}),
    ".pot": frozenset({"ppt", "cfb"}),
    ".vsd": frozenset({"cfb", "doc", "vsd"}),
    ".pub": frozenset({"cfb", "doc", "pub"}),
    ".mpp": frozenset({"cfb", "doc", "mpp"}),
    ".docm": frozenset({"zip", "docx"}),
    ".xlsm": frozenset({"zip", "xlsx"}),
    ".pptm": frozenset({"zip", "pptx"}),
    ".ppsx": frozenset({"zip", "pptx"}),
    ".pages": frozenset({"zip"}),
    ".ai": frozenset({"pdf"}),
    # .msg is a CFB envelope — Outlook ships them with a CFB magic.
    ".msg": frozenset({"msg", "cfb"}),
    ".epub": frozenset({"epub", "zip"}),
    ".mobi": frozenset({"mobi"}),
    ".png": frozenset({"png"}),
    ".jpg": frozenset({"jpg", "jpeg"}),
    ".jpeg": frozenset({"jpg", "jpeg"}),
    ".gif": frozenset({"gif"}),
    ".webp": frozenset({"webp"}),
    ".mp3": frozenset({"mp3"}),
    ".m4a": frozenset({"m4a", "mp4"}),
    ".wav": frozenset({"wav"}),
    ".zip": frozenset({"zip"}),
}

# filetype 1.2 has no compound-file matcher. The header is the signature.
_OLE_HEADER = bytes.fromhex("D0CF11E0A1B11AE1")


def _sniffed_extension(content: bytes) -> str | None:
    """The type ``filetype`` names, or ``cfb`` when the OLE header is present."""
    import filetype

    kind = filetype.guess(content)
    if kind is not None:
        return kind.extension
    if content.startswith(_OLE_HEADER):
        return "cfb"
    return None


def validate_magic_bytes(suffix: str, content: bytes, *, filename: str) -> None:
    """Raise HTTPException(422) if the content bytes don't match the suffix.

    Text-only suffixes (``.md``, ``.txt``, etc.) bypass this check — they have
    no magic signature. Binary formats MUST be recognisable and match the
    acceptable-type set for their suffix.

    Parameters
    ----------
    suffix:
        Lowercase extension including the dot (e.g. ``".pdf"``).
    content:
        Full file content (already read into memory for the size check).
    filename:
        Original filename, used only for the error message.
    """
    if suffix in _TEXT_ONLY_SUFFIXES or suffix in _UNSNIFFED_SUFFIXES:
        return  # no signature filetype can check — the parser validates the bytes

    detected = _sniffed_extension(content)
    if detected is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Could not identify content type of '{filename}'. "
                f"Declared extension was '{suffix}' but the file has no "
                "recognisable binary signature. Upload refused for safety."
            ),
        )

    acceptable = _SUFFIX_TO_ACCEPTABLE_TYPES.get(suffix)
    if acceptable is None:
        # Suffix is in config.SUPPORTED_EXTENSIONS but we haven't mapped
        # it here — fail open with a log rather than rejecting.
        # This is the "new supported extension added but magic map wasn't
        # updated" case; biased toward not breaking uploads.
        logger.warning(
            "magic_bytes.unmapped_suffix",
            extra={"suffix": suffix, "upload_filename": filename, "detected": detected},
        )
        return

    if detected not in acceptable:
        raise HTTPException(
            status_code=422,
            detail=(
                f"File '{filename}' has extension '{suffix}' but content "
                f"appears to be '{detected}'. Refusing to ingest — "
                "this pattern is commonly used to smuggle zip bombs or "
                "malicious binaries through extension-only validation."
            ),
        )


def magic_bytes_match(suffix: str, content: bytes) -> tuple[bool, str]:
    """Non-HTTP variant: return ``(ok, detected)`` instead of raising.

    Used by service-layer paths (e.g. email-attachment recursion in
    ``app/services/ingestion.py``) where a mismatch should be logged and
    the attachment skipped — not propagated as an HTTP 422 to a caller
    that already committed the parent artifact.

    Contract mirrors :func:`validate_magic_bytes` exactly:

    * Text-only suffixes always return ``(True, "")`` — no signature.
    * Unrecognised content returns ``(False, "")``. A compound-file header
      the library does not name is ``cfb``.
    * Suffixes not present in the mapping return ``(True, detected)`` —
      same "fail open with a log upstream" stance the HTTP path takes.
    * Otherwise: ``(detected in acceptable_set, detected)``.

    The detected extension is returned even on success so callers can
    log "we accepted X as Y" for forensic traceability.
    """
    if suffix in _TEXT_ONLY_SUFFIXES:
        return True, ""

    detected = _sniffed_extension(content)
    if detected is None:
        return False, ""

    acceptable = _SUFFIX_TO_ACCEPTABLE_TYPES.get(suffix)
    if acceptable is None:
        # Suffix has no magic-mapping — same fail-open stance as the
        # HTTP variant. Caller logs and proceeds.
        return True, detected

    return (detected in acceptable), detected
