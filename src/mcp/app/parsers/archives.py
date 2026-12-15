# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Open the archive and classic-Mac wrappers that sit around documents.

Zip, tar, gzip, and bzip2 yield to the parser for each member that is
already a document. BinHex and MacBinary unwrap one data fork and do the
same. A resource fork yields a TEXT resource only when the fork is not an application.

Classic StuffIt keeps an uncompressed text fork. Its compressed forks,
StuffIt 5, and StuffIt X stay unread: that compression is StuffIt's own,
and returning the compressed bytes would store noise. Disk images are not
archives of documents and are not opened here.
"""

from __future__ import annotations

import binascii
import bz2
import contextvars
import gzip
import io
import struct
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Literal

import olefile
from fastapi import HTTPException

from app.parsers._zip_safety import assert_safe_zip
from app.parsers.registry import _MAX_TEXT_CHARS, register_parser

_MEMBER_CAP = 20_000_000
_TOTAL_CAP = 40_000_000
_SIT_FILE_CAP = 64_000_000
_MAX_NESTING = 2

_FIRST_PRINTABLE = 32
_ASCII_DEL = 127
_MIN_TEXT_SAMPLE = 8
_TEXT_RATIO = 0.85

# Signatures found at a fixed offset rather than at byte 0.
_CWK_MAGIC_AT = 4
_CWK_MAGIC_END = 8
_USTAR_MAGIC_AT = 257
_USTAR_MAGIC_END = 262
_SIT1_MAGIC_AT = 10
_SIT1_MAGIC_END = 14

_GZIP_HEADER_LEN = 10

_BITS_PER_BYTE = 8
_RLE90_MARKER = 0x90
_MAX_MAC_NAME_LEN = 63
_MACBINARY_HEADER_LEN = 128
_MACBINARY_BLOCK = 128
# Byte 122 of a MacBinary II header holds the writer's version, 129.
_MACBINARY_II_VERSION = 0x81
# 16-byte header copy, handle, file ref, attributes, type and name list offsets.
_RSRC_MAP_HEADER_LEN = 28
_MAX_RSRC_TYPES = 256

_SIT1_HEADER_LEN = 22
_SIT1_MAX_ENTRIES = 500

_depth: contextvars.ContextVar[int] = contextvars.ContextVar("cerid_archive_depth", default=0)

# BinHex 4.0 alphabet. 7, O, and a few other glyphs are intentionally absent.
_HQX = '!"#$%&\'()*+,-012345689@ABCDEFGHIJKLMNPQRSTUVXYZ[`abcdefhijklmpqr'

_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff", ".bmp", ".ico", ".icns",
    ".mp3", ".mp4", ".mov", ".wav", ".aif", ".aiff",
    ".exe", ".dll", ".so", ".dylib", ".o", ".a", ".com", ".class",
    ".woff", ".ttf", ".otf", ".nib",
    ".dmg", ".iso", ".toast", ".img", ".smi", ".rar", ".7z", ".cpt", ".psd",
    ".pict", ".pct", ".sitx",
})
_SKIP_TYPES = frozenset({
    b"APPL", b"INIT", b"cdev", b"icon", b"rsrc", b"comd", b"dfil", b"PREF",
    b"inii", b"shlb",
})
_TEXT_TYPES = frozenset({b"TEXT", b"ttro"})
# A resource map that holds any of these is an application, not a document.
_UI_RESOURCES = frozenset({
    b"MENU", b"MBAR", b"Mcmd", b"xmnu", b"DITL", b"DLOG", b"ALRT", b"CNTL",
    b"CODE", b"CDEF", b"LDEF", b"BNDL", b"FREF", b"STR#", b"STR ",
    b"ICN#", b"icl4", b"icl8", b"ics#", b"ics4", b"ics8", b"icns",
    b"CURS", b"crsr", b"PICT", b"vers", b"PiPL", b"SIZE", b"WIND",
    b"aete", b"scsz", b"spsh", b"thng", b"dlle",
})


def _result(path: str, text: str) -> dict[str, Any]:
    return {
        "text": text[:_MAX_TEXT_CHARS],
        "file_type": Path(path).suffix.lstrip(".").lower(),
        "page_count": None,
    }


def _enter() -> contextvars.Token[int] | None:
    if _depth.get() >= _MAX_NESTING:
        return None
    return _depth.set(_depth.get() + 1)


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    kept = []
    for ch in text:
        if ch in "\n\t" or ord(ch) >= _FIRST_PRINTABLE:
            kept.append(ch)
        else:
            kept.append(" ")
    collapsed = "\n".join(line.rstrip() for line in "".join(kept).split("\n"))
    while "\n\n\n" in collapsed:
        collapsed = collapsed.replace("\n\n\n", "\n\n")
    return collapsed.strip()


def _decode_text(data: bytes) -> str:
    text = data.decode("utf-8", "replace")
    if text.count("\ufffd") > max(1, len(text) // 50):
        text = data.decode("mac_roman", "replace")
    return _clean(text)


def _mostly_text(data: bytes) -> bool:
    sample = data[:4000]
    if len(sample) < _MIN_TEXT_SAMPLE:
        return False
    good = sum(byte in (9, 10, 13) or _FIRST_PRINTABLE <= byte < _ASCII_DEL for byte in sample)
    return good / len(sample) >= _TEXT_RATIO


def _safe_base(name: str) -> str | None:
    parts = [part for part in name.replace("\\", "/").split("/") if part not in ("", ".")]
    if not parts or any(part == ".." or part == "__MACOSX" or part.startswith("._") for part in parts):
        return None
    base = parts[-1]
    if not base or base == ".DS_Store" or base.startswith("."):
        return None
    return base


def _labeled(name: str, text: str) -> str:
    base = _safe_base(name) or ""
    if not text:
        return ""
    if not base:
        return text
    return f"--- {base} ---\n{text}"


def _ole_suffix(data: bytes) -> str | None:
    if not data.startswith(b"\xd0\xcf\x11\xe0"):
        return None
    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
    except (OSError, ValueError):
        return None
    try:
        if ole.exists("WordDocument"):
            return ".doc"
        if ole.exists("Workbook") or ole.exists("Book"):
            return ".xls"
        if ole.exists("PowerPoint Document"):
            return ".ppt"
    finally:
        ole.close()
    return None


def _magic_suffix(data: bytes) -> str | None:
    if data.startswith(b"%PDF"):
        return ".pdf"
    if data.startswith(b"\xffWPC"):
        return ".wpd"
    if data.startswith(b"{\\rtf"):
        return ".rtf"
    if len(data) >= _CWK_MAGIC_END and data[_CWK_MAGIC_AT:_CWK_MAGIC_END] == b"BOBO":
        return ".cwk"
    if len(data) > _USTAR_MAGIC_END and data[_USTAR_MAGIC_AT:_USTAR_MAGIC_END] == b"ustar":
        return ".tar"
    ole = _ole_suffix(data)
    if ole:
        return ole
    return None


def _spool(data: bytes, suffix: str) -> str:
    from app.parsers.registry import parse_file

    with tempfile.NamedTemporaryFile(suffix=suffix) as handle:
        handle.write(data)
        handle.flush()
        try:
            parsed = parse_file(handle.name)
        except (ValueError, HTTPException, zipfile.BadZipFile, OSError):
            return ""
    return str(parsed.get("text") or "")


_ARCHIVE_SUFFIXES = frozenset({
    ".zip", ".gz", ".gzip", ".tgz", ".bz2", ".tbz", ".tbz2", ".tar",
    ".sit", ".sea", ".hqx", ".bin", ".rsrc", ".sitx",
})


def _dispatch_bytes(data: bytes, suffix: str = "") -> str:
    if not data:
        return ""
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return _zip_bytes(data)
    if data.startswith(b"SIT!") and len(data) >= _SIT1_MAGIC_END and data[_SIT1_MAGIC_AT:_SIT1_MAGIC_END] == b"rLau":
        return _sit1_text(data)
    if data.startswith(b"StuffIt"):
        return ""
    magic = _magic_suffix(data)
    if magic == ".tar":
        return _tar_bytes(data)
    if magic:
        return _spool(data, magic)
    if suffix in {".hqx", ".bin", ".sit", ".sea", ".rsrc"}:
        return _spool(data, suffix)
    if suffix in _BINARY_SUFFIXES or suffix in _ARCHIVE_SUFFIXES:
        return ""
    if suffix:
        from app.parsers.registry import PARSER_REGISTRY

        if suffix in PARSER_REGISTRY:
            return _spool(data, suffix)
    return ""


def _member_text(name: str, data: bytes) -> str:
    base = _safe_base(name)
    if base is None or not data or len(data) > _MEMBER_CAP:
        return ""
    suffix = Path(base).suffix.lower()
    if suffix in _BINARY_SUFFIXES:
        return ""
    text = _dispatch_bytes(data, suffix)
    if not text and (suffix in {".txt", ".text", ".asc", ""} and _mostly_text(data)):
        text = _decode_text(data)
    return _labeled(base, text)


def _join(parts: list[str]) -> str:
    text = "\n\n".join(part for part in parts if part)
    return text[:_MAX_TEXT_CHARS]


# ---------------------------------------------------------------------------
# Zip, tar, gzip, bzip2
# ---------------------------------------------------------------------------

def _zip_members(archive: zipfile.ZipFile) -> str:
    parts: list[str] = []
    read = 0
    for info in archive.infolist():
        if info.is_dir():
            continue
        if info.file_size > _MEMBER_CAP:
            continue
        if read + info.file_size > _TOTAL_CAP:
            break
        read += info.file_size
        try:
            data = archive.read(info)
        except (zipfile.BadZipFile, RuntimeError):
            continue
        text = _member_text(info.filename, data)
        if text:
            parts.append(text)
    return _join(parts)


def _zip_file(path: str) -> str:
    assert_safe_zip(path)
    try:
        with zipfile.ZipFile(path) as archive:
            return _zip_members(archive)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"'{Path(path).name}' is not a zip archive") from exc


def _zip_bytes(data: bytes) -> str:
    if _depth.get() >= _MAX_NESTING:
        return ""
    token = _depth.set(_depth.get() + 1)
    try:
        with tempfile.NamedTemporaryFile(suffix=".zip") as handle:
            handle.write(data)
            handle.flush()
            try:
                return _zip_file(handle.name)
            except (ValueError, HTTPException, zipfile.BadZipFile):
                return ""
    finally:
        _depth.reset(token)


def _tar_members(archive: tarfile.TarFile) -> str:
    parts: list[str] = []
    read = 0
    for info in archive.getmembers():
        if not info.isfile():
            continue
        if info.size <= 0 or info.size > _MEMBER_CAP:
            continue
        if read + info.size > _TOTAL_CAP:
            break
        read += info.size
        handle = archive.extractfile(info)
        if handle is None:
            continue
        data = handle.read(info.size)
        text = _member_text(info.name, data)
        if text:
            parts.append(text)
    return _join(parts)


def _tar_file(path: str, mode: Literal["r:", "r:gz", "r:bz2"]) -> str:
    try:
        with tarfile.open(path, mode) as archive:
            return _tar_members(archive)
    except (tarfile.TarError, OSError) as exc:
        raise ValueError(f"'{Path(path).name}' is not a tar archive") from exc


def _tar_bytes(data: bytes) -> str:
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            return _tar_members(archive)
    except (tarfile.TarError, OSError):
        return ""


def _gzip_name(head: bytes) -> str:
    if len(head) < _GZIP_HEADER_LEN or not head.startswith(b"\x1f\x8b"):
        return ""
    flags = head[3]
    pos = 10
    if flags & 4:
        if pos + 2 > len(head):
            return ""
        pos += 2 + struct.unpack_from("<H", head, pos)[0]
    if flags & 8 and pos < len(head):
        end = head.find(b"\x00", pos)
        if end > pos:
            return head[pos:end].decode("latin-1", "replace")
    return ""


def _read_capped(handle: Any) -> bytes:
    data = handle.read(_MEMBER_CAP + 1)
    if len(data) > _MEMBER_CAP:
        raise ValueError("expanded document is too large")
    return data


@register_parser([".zip"])
def parse_zip(file_path: str) -> dict[str, Any]:
    token = _enter()
    if token is None:
        return _result(file_path, "")
    try:
        return _result(file_path, _zip_file(file_path))
    finally:
        _depth.reset(token)


@register_parser([".tar"])
def parse_tar(file_path: str) -> dict[str, Any]:
    token = _enter()
    if token is None:
        return _result(file_path, "")
    try:
        return _result(file_path, _tar_file(file_path, "r:"))
    finally:
        _depth.reset(token)


@register_parser([".gz", ".gzip", ".tgz"])
def parse_gzip(file_path: str) -> dict[str, Any]:
    token = _enter()
    if token is None:
        return _result(file_path, "")
    try:
        suffix = Path(file_path).suffix.lower()
        with open(file_path, "rb") as handle:
            name = _gzip_name(handle.read(512))
        if suffix == ".tgz" or name.lower().endswith(".tar"):
            return _result(file_path, _tar_file(file_path, "r:gz"))
        try:
            with gzip.open(file_path, "rb") as handle:
                raw = _read_capped(handle)
        except (OSError, gzip.BadGzipFile) as exc:
            raise ValueError(f"'{Path(file_path).name}' is not gzip") from exc
        if len(raw) > _USTAR_MAGIC_END and raw[_USTAR_MAGIC_AT:_USTAR_MAGIC_END] == b"ustar":
            return _result(file_path, _tar_bytes(raw))
        inner = Path(name).suffix.lower()
        text = _dispatch_bytes(raw, inner)
        if not text and _mostly_text(raw):
            text = _decode_text(raw)
        return _result(file_path, _labeled(name, text) if text else "")
    finally:
        _depth.reset(token)


@register_parser([".bz2", ".tbz", ".tbz2"])
def parse_bzip(file_path: str) -> dict[str, Any]:
    token = _enter()
    if token is None:
        return _result(file_path, "")
    try:
        suffix = Path(file_path).suffix.lower()
        if suffix in {".tbz", ".tbz2"}:
            return _result(file_path, _tar_file(file_path, "r:bz2"))
        try:
            with bz2.open(file_path, "rb") as handle:
                raw = _read_capped(handle)
        except OSError as exc:
            raise ValueError(f"'{Path(file_path).name}' is not bzip2") from exc
        if len(raw) > _USTAR_MAGIC_END and raw[_USTAR_MAGIC_AT:_USTAR_MAGIC_END] == b"ustar":
            return _result(file_path, _tar_bytes(raw))
        text = _dispatch_bytes(raw, "")
        if not text and _mostly_text(raw):
            text = _decode_text(raw)
        return _result(file_path, text)
    finally:
        _depth.reset(token)


# ---------------------------------------------------------------------------
# BinHex, MacBinary, resource forks
# ---------------------------------------------------------------------------

def _a2b_hqx(text: str) -> bytes:
    table = {ch: index for index, ch in enumerate(_HQX)}
    acc = 0
    bits = 0
    out = bytearray()
    for ch in text:
        if ch in "\r\n\t ":
            continue
        if ch == ":":
            if out:
                break
            continue
        val = table.get(ch)
        if val is None:
            break
        acc = (acc << 6) | val
        bits += 6
        while bits >= _BITS_PER_BYTE:
            bits -= 8
            out.append((acc >> bits) & 0xFF)
            if len(out) > _TOTAL_CAP:
                raise ValueError("expanded document is too large")
    return bytes(out)


def _rle90(data: bytes) -> bytes:
    out = bytearray()
    index = 0
    while index < len(data):
        byte = data[index]
        index += 1
        if byte != _RLE90_MARKER:
            out.append(byte)
        else:
            if index >= len(data):
                break
            count = data[index]
            index += 1
            if count == 0:
                out.append(0x90)
            elif out and count > 1:
                out.extend([out[-1]] * (count - 1))
        if len(out) > _TOTAL_CAP:
            raise ValueError("expanded document is too large")
    return bytes(out)


def _binhex_forks(data: bytes) -> tuple[bytes, bytes, bytes]:
    text = data.decode("latin-1", "replace")
    colon = text.find(":")
    if colon < 0:
        raise ValueError("not a BinHex file")
    decoded = _rle90(_a2b_hqx(text[colon + 1:]))
    if not decoded:
        raise ValueError("not a BinHex file")
    name_len = decoded[0]
    if not 1 <= name_len <= _MAX_MAC_NAME_LEN:
        raise ValueError("not a BinHex file")
    info_end = 1 + name_len + 1 + 4 + 4 + 2 + 4 + 4
    if info_end + 2 > len(decoded):
        raise ValueError("not a BinHex file")
    info = decoded[:info_end]
    crc = struct.unpack_from(">H", decoded, info_end)[0]
    if binascii.crc_hqx(info, 0) & 0xFFFF != crc:
        raise ValueError("not a BinHex file")
    type_at = 1 + name_len + 1
    ftype = info[type_at:type_at + 4]
    data_len = struct.unpack_from(">I", info, type_at + 10)[0]
    rsrc_len = struct.unpack_from(">I", info, type_at + 14)[0]
    if data_len > _MEMBER_CAP or rsrc_len > _MEMBER_CAP:
        raise ValueError("expanded document is too large")
    pos = info_end + 2
    data_fork = decoded[pos:pos + data_len]
    if len(data_fork) != data_len:
        raise ValueError("not a BinHex file")
    pos += data_len + 2
    resource = decoded[pos:pos + rsrc_len]
    return ftype, data_fork, resource


def _pad128(size: int) -> int:
    if size <= 0:
        return 0
    return (size + 127) & ~127


def _macbinary_forks(data: bytes) -> tuple[bytes, bytes, bytes] | None:
    if len(data) < _MACBINARY_HEADER_LEN or data[0] != 0:
        return None
    name_len = data[1]
    if not 1 <= name_len <= _MAX_MAC_NAME_LEN:
        return None
    ftype = data[65:69]
    if not any(_FIRST_PRINTABLE <= byte < _ASCII_DEL for byte in ftype):
        return None
    data_len = struct.unpack_from(">I", data, 83)[0]
    rsrc_len = struct.unpack_from(">I", data, 87)[0]
    if data_len > _MEMBER_CAP or rsrc_len > _MEMBER_CAP:
        return None
    if data_len == 0 and rsrc_len == 0:
        return None
    expected = 128 + _pad128(data_len) + _pad128(rsrc_len)
    if abs(len(data) - expected) > _MACBINARY_BLOCK and data[122] != _MACBINARY_II_VERSION:
        return None
    if len(data) < 128 + data_len:
        return None
    data_fork = data[128:128 + data_len]
    rsrc_at = 128 + _pad128(data_len)
    resource = data[rsrc_at:rsrc_at + rsrc_len] if rsrc_len else b""
    return ftype, data_fork, resource


def _resource_text(data: bytes) -> str:
    if len(data) < _RSRC_MAP_HEADER_LEN:
        return ""
    data_off, map_off, _data_len, map_len = struct.unpack_from(">IIII", data, 0)
    if map_off <= 0 or map_off + 28 > len(data):
        return ""
    if map_len and map_off + map_len > len(data) + 16:
        return ""
    type_list = struct.unpack_from(">H", data, map_off + 24)[0]
    list_at = map_off + type_list
    if list_at + 2 > len(data):
        return ""
    ntypes = struct.unpack_from(">H", data, list_at)[0] + 1
    if ntypes <= 0 or ntypes > _MAX_RSRC_TYPES:
        return ""
    entries: list[tuple[bytes, int, int]] = []
    for index in range(ntypes):
        entry = list_at + 2 + index * 8
        if entry + 8 > len(data):
            break
        kind = data[entry:entry + 4]
        count = struct.unpack_from(">H", data, entry + 4)[0] + 1
        ref_off = struct.unpack_from(">H", data, entry + 6)[0]
        entries.append((kind, count, ref_off))
    if any(kind in _UI_RESOURCES for kind, _count, _ref in entries):
        return ""
    parts: list[str] = []
    for kind, count, ref_off in entries:
        if kind not in {b"TEXT", b"utxt"}:
            continue
        for ref_index in range(min(count, 64)):
            ref = list_at + ref_off + ref_index * 12
            if ref + 8 > len(data):
                break
            rel = int.from_bytes(data[ref + 5:ref + 8], "big")
            abs_off = data_off + rel
            if abs_off + 4 > len(data):
                continue
            length = struct.unpack_from(">I", data, abs_off)[0]
            if length > _MEMBER_CAP or abs_off + 4 + length > len(data):
                continue
            blob = data[abs_off + 4:abs_off + 4 + length]
            if kind == b"utxt":
                parts.append(_clean(blob.decode("utf-16-be", "replace")))
            else:
                parts.append(_clean(blob.decode("mac_roman", "replace")))
    return _join(parts)


def _interpret(raw: bytes, ftype: bytes) -> str:
    if not raw:
        return ""
    text = _dispatch_bytes(raw)
    if text:
        return text
    if ftype in _SKIP_TYPES:
        return ""
    if ftype in _TEXT_TYPES and _mostly_text(raw):
        return _decode_text(raw)
    return ""


def _from_forks(ftype: bytes, data_fork: bytes, resource: bytes) -> str:
    text = _interpret(data_fork, ftype)
    if text or ftype in _SKIP_TYPES:
        return text
    return _resource_text(resource)


@register_parser([".hqx"])
def parse_hqx(file_path: str) -> dict[str, Any]:
    token = _enter()
    if token is None:
        return _result(file_path, "")
    try:
        ftype, data_fork, resource = _binhex_forks(Path(file_path).read_bytes())
        return _result(file_path, _from_forks(ftype, data_fork, resource))
    finally:
        _depth.reset(token)


@register_parser([".bin"])
def parse_bin(file_path: str) -> dict[str, Any]:
    token = _enter()
    if token is None:
        return _result(file_path, "")
    try:
        data = Path(file_path).read_bytes()
        found = _macbinary_forks(data)
        if found is not None:
            ftype, data_fork, resource = found
            return _result(file_path, _from_forks(ftype, data_fork, resource))
        if _mostly_text(data):
            return _result(file_path, _decode_text(data))
        raise ValueError(f"'{Path(file_path).name}' is not a MacBinary file")
    finally:
        _depth.reset(token)


@register_parser([".rsrc"])
def parse_rsrc(file_path: str) -> dict[str, Any]:
    return _result(file_path, _resource_text(Path(file_path).read_bytes()))


# ---------------------------------------------------------------------------
# StuffIt. Compressed methods are skipped, not copied through.
# ---------------------------------------------------------------------------

def _sit1_text(data: bytes) -> str:
    if len(data) < _SIT1_HEADER_LEN or data[:4] != b"SIT!" or data[_SIT1_MAGIC_AT:_SIT1_MAGIC_END] != b"rLau":
        raise ValueError("not a StuffIt archive")
    parts: list[str] = []
    pos = 22
    seen = 0
    while pos + 112 <= len(data) and seen < _SIT1_MAX_ENTRIES:
        seen += 1
        data_method = data[pos + 1]
        ftype = bytes(data[pos + 0x42:pos + 0x46])
        res_c = struct.unpack_from(">I", data, pos + 0x5C)[0]
        data_c = struct.unpack_from(">I", data, pos + 0x60)[0]
        data_u = struct.unpack_from(">I", data, pos + 0x58)[0]
        if data_method in (32, 33):
            pos += 112
            continue
        if res_c > _MEMBER_CAP or data_c > _MEMBER_CAP or pos + 112 + res_c + data_c > len(data):
            break
        fork = data[pos + 112 + res_c:pos + 112 + res_c + data_c]
        pos += 112 + res_c + data_c
        if data_method & 0x80 or data_method & 0x10:
            continue
        method = data_method & 0x0F
        if method == 0:
            raw = fork[:data_u] if data_u <= len(fork) else fork
        elif method == 1:
            raw = _rle90(fork)
            if data_u:
                raw = raw[:data_u]
        else:
            continue
        text = _interpret(raw, ftype)
        if text:
            parts.append(text)
    return _join(parts)


def _sit_bytes(data: bytes) -> str:
    window = data[:8192]
    start = 0
    if not (data.startswith(b"SIT!") or data.startswith(b"StuffIt")):
        for signature in (b"SIT!", b"StuffIt (c)", b"StuffIt!"):
            at = window.find(signature)
            if at > 0:
                start = at
                break
        else:
            raise ValueError("not a StuffIt archive")
    body = data[start:]
    if body.startswith(b"SIT!") and len(body) >= _SIT1_MAGIC_END and body[_SIT1_MAGIC_AT:_SIT1_MAGIC_END] == b"rLau":
        return _sit1_text(body)
    if body.startswith(b"StuffIt"):
        # StuffIt 5 and StuffIt X. Their compression is not expanded.
        return ""
    raise ValueError("not a StuffIt archive")


@register_parser([".sit", ".sea"])
def parse_sit(file_path: str) -> dict[str, Any]:
    token = _enter()
    if token is None:
        return _result(file_path, "")
    try:
        size = Path(file_path).stat().st_size
        if size > _SIT_FILE_CAP:
            return _result(file_path, "")
        return _result(file_path, _sit_bytes(Path(file_path).read_bytes()))
    finally:
        _depth.reset(token)


@register_parser([".sitx"])
def parse_sitx(file_path: str) -> dict[str, Any]:
    data = Path(file_path).read_bytes()[:16]
    if data.startswith(b"StuffIt"):
        return _result(file_path, "")
    raise ValueError(f"'{Path(file_path).name}' is not a StuffIt X archive")
