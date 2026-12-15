# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Legacy document parsers for the formats on the document volumes.

Binary Word, Excel, and PowerPoint are Compound File Binary. Word text
comes from the piece table. Excel text comes from the BIFF8 shared-string
table and cell records. PowerPoint text comes from the text atoms in the
PowerPoint Document stream. The other readers cover the remaining formats
that actually appear beside those: Works, Publisher, Project, Visio,
WordPerfect, XFDL, web archives, MHTML, AbiWord, OmniGraffle, Pages,
AppleWorks, iChat, Illustrator-as-PDF, and EPS.

.dot / .wps share Word's container only when a WordDocument stream is
present; Works files do not, and are read as phrase runs. A file whose
bytes are not the format its suffix claims raises ValueError, and an
extraction with no prose returns an empty string so nothing is stored.
"""

from __future__ import annotations

import base64
import binascii
import email
import gzip
import io
import plistlib
import re
import struct
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import olefile

from app.parsers.pdf import parse_pdf
from app.parsers.registry import _MAX_TEXT_CHARS, register_parser
from core.utils.safe_xml import safe_fromstring

_PHRASE_MIN = 8
_PHRASE_MAX = 400
_XML_CAP = 20_000_000

_FIRST_PRINTABLE = 32
_ASCII_DEL = 127
# UTF-16 runs keep Latin and spacing modifiers; combining marks start here.
_COMBINING_MARKS_START = 0x300
_PHRASE_LETTER_RATIO = 0.6
_XML_LETTER_RATIO = 0.4

# Word: [MS-DOC] FIB and Clx.
_WORD6_FIB_MAGIC = 0xA5DC
_WORD97_FIB_MAGIC = 0xA5EC
_WORD6_FC_END = 0x20
_FIB_RGW_OFFSET = 0x22
_MAX_FIB_COUNT = 64
# fcClx/lcbClx is pair 33 of FibRgFcLcb97.
_FCLCB_CLX_INDEX = 33
_CLX_PCDT = 2
_MIN_CLX_LEN = 5
# Two character positions and one Pcd.
_MIN_PLCPCD_LEN = 16
_MAX_PIECE_CHARS = 5_000_000

# Excel: [MS-XLS] BIFF8 record ids.
_BIFF_BOF = 0x0809
_BIFF_SST = 0x00FC
_BIFF_CONTINUE = 0x003C
_BIFF_BOUNDSHEET = 0x0085
_BIFF_LABELSST = 0x00FD
_BIFF_LABEL = 0x0204
_BIFF_NUMBER = 0x0203
_BIFF_RK = 0x027E
_BIFF_MULRK = 0x00BD
_BIFF_FORMULA = 0x0006
_BIFF_STRING = 0x0207
_BIFF8_VERSION = 0x0600
_BOF_DT_WORKSHEET = 0x0010
_BOF_VERS_LEN = 2
_BOF_DT_END = 4
_SST_HEADER_LEN = 8
_XLSTRING_HEADER_LEN = 3
_MIN_BOUNDSHEET_LEN = 8
_LABELSST_MIN_LEN = 10
_LABEL_MIN_LEN = 9
_NUMBER_MIN_LEN = 14
_RK_MIN_LEN = 10
_MULRK_MIN_LEN = 6
_FORMULA_MIN_LEN = 14
_STRING_MIN_LEN = 3
_MAX_COLUMNS = 128
_INT_DISPLAY_LIMIT = 1e15
_FULL_PRECISION_FROM = 1e12

# PowerPoint record walk.
_MAX_PPT_RECORDS = 100_000
_RECVER_MASK = 0xF
_RECVER_CONTAINER = 0xF

_WPD_POINTER_END = 8
_CWK_MAGIC_AT = 4
_CWK_MAGIC_END = 8
_MAX_TRANSFER_HEADER_LEN = 300
_MIN_BASE64_LEN = 16
_BASE64_RATIO = 0.98
_MAX_ICHAT_WORD_LEN = 40

# PostScript string literals.
_PS_OPEN = 0x28
_PS_CLOSE = 0x29
_PS_ESCAPE = 0x5C
# DOS EPS binary header: magic, PostScript offset, PostScript length.
_EPS_DOS_HEADER_LEN = 12


def _result(path: str, text: str, *, pages: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "text": text[:_MAX_TEXT_CHARS],
        "file_type": Path(path).suffix.lstrip(".").lower(),
        "page_count": pages,
    }
    return out


def _clean(text: str) -> str:
    parts: list[str] = []
    for ch in text:
        if ch in "\r\n\v\x07":
            parts.append("\n")
        elif ord(ch) < _FIRST_PRINTABLE:
            parts.append(" ")
        else:
            parts.append(ch)
    collapsed = re.sub(r"[ \t]+\n", "\n", "".join(parts))
    collapsed = re.sub(r"\n{3,}", "\n\n", collapsed)
    return collapsed.strip()


def _phrases(runs: list[str]) -> str:
    kept: list[str] = []
    seen: set[str] = set()
    for raw in runs:
        sentence = " ".join(raw.split())
        if len(sentence) < _PHRASE_MIN or " " not in sentence:
            continue
        letters = sum(ch.isalpha() for ch in sentence)
        if letters / len(sentence) < _PHRASE_LETTER_RATIO:
            continue
        pieces = _cut(sentence) if len(sentence) > _PHRASE_MAX else [sentence]
        for piece in pieces:
            key = piece.casefold()
            if key in seen:
                continue
            seen.add(key)
            kept.append(piece)
    return "\n".join(kept)


def _cut(sentence: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    size = 0
    for word in sentence.split(" "):
        if buf and size + len(word) + 1 > _PHRASE_MAX:
            parts.append(" ".join(buf))
            buf = []
            size = 0
        buf.append(word)
        size += len(word) + 1
    if buf:
        parts.append(" ".join(buf))
    return [part for part in parts if len(part) >= _PHRASE_MIN]


def _byte_runs(data: bytes, encoding: str) -> list[str]:
    runs: list[str] = []
    cur: list[int] = []

    def flush() -> None:
        if len(cur) >= _PHRASE_MIN:
            runs.append(bytes(cur).decode(encoding, errors="replace"))
        cur.clear()

    for byte in data:
        if _FIRST_PRINTABLE <= byte < _ASCII_DEL or byte in (9, 10, 13):
            cur.append(byte)
        else:
            flush()
    flush()
    return runs


def _utf16_runs(data: bytes) -> list[str]:
    best: list[str] = []
    best_chars = 0
    for align in (0, 1):
        runs: list[str] = []
        cur: list[str] = []

        def flush() -> None:
            if len(cur) >= _PHRASE_MIN:
                runs.append("".join(cur))
            cur.clear()

        i = align
        while i + 1 < len(data):
            code = data[i] | (data[i + 1] << 8)
            i += 2
            if code in (9, 10, 13) or _FIRST_PRINTABLE <= code < _COMBINING_MARKS_START:
                cur.append(chr(code))
            else:
                flush()
        flush()
        chars = sum(len(run) for run in runs)
        if chars > best_chars:
            best = runs
            best_chars = chars
    return best


def _open_ole(path: str):
    try:
        return olefile.OleFileIO(path)
    except Exception as exc:
        raise ValueError(
            f"Failed to read '{Path(path).name}' as a compound document"
        ) from exc


def _xml_text(data: bytes) -> str:
    if len(data) > _XML_CAP:
        raise ValueError("document XML is too large")
    stripped = bytes(byte for byte in data if byte in (9, 10, 13) or byte >= _FIRST_PRINTABLE)
    declared = re.sub(br"encoding\s*=\s*[\"'][^\"']+[\"']", b"", stripped, count=1)
    for attempt in (data, stripped, declared):
        try:
            root = safe_fromstring(attempt)
        except ET.ParseError:
            continue
        parts = [piece.strip() for piece in root.itertext() if piece and piece.strip()]
        return _clean("\n".join(parts))
    rough = declared.decode("utf-8", errors="replace")
    parts = [piece.strip() for piece in re.findall(r">([^<]+)<", rough) if piece.strip()]
    text = _clean("\n".join(parts))
    letters = sum(ch.isalpha() for ch in text)
    # A failed parse can still match binary as text nodes. That is not a document.
    if not text or letters / len(text) < _XML_LETTER_RATIO:
        return ""
    return text


def _maybe_gzip(data: bytes) -> bytes:
    if not data.startswith(b"\x1f\x8b"):
        return data
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as handle:
        expanded = handle.read(_XML_CAP + 1)
    if len(expanded) > _XML_CAP:
        raise ValueError("expanded document is too large")
    return expanded


# ---------------------------------------------------------------------------
# Word 97-2003 (.doc, .dot)
# ---------------------------------------------------------------------------

def _looks_like_clx(blob: bytes) -> bool:
    i = 0
    while i < len(blob) and blob[i] == 1:
        if i + 3 > len(blob):
            return False
        cb = struct.unpack_from("<H", blob, i + 1)[0]
        i += 3 + cb
    return i < len(blob) and blob[i] == _CLX_PCDT


def _piece_text(clx: bytes, word: bytes) -> str:
    i = 0
    while i < len(clx) and clx[i] == 1:
        if i + 3 > len(clx):
            break
        cb = struct.unpack_from("<H", clx, i + 1)[0]
        i += 3 + cb
    if i >= len(clx) or clx[i] != _CLX_PCDT or i + 5 > len(clx):
        raise ValueError("Word file has no piece table")
    lcb = struct.unpack_from("<I", clx, i + 1)[0]
    plc = clx[i + 5:i + 5 + lcb]
    if len(plc) < _MIN_PLCPCD_LEN:
        raise ValueError("Word piece table is truncated")
    count = (len(plc) - 4) // 12
    if count < 1 or (count + 1) * 4 + count * 8 > len(plc):
        raise ValueError("Word piece table is malformed")
    cps = struct.unpack_from("<" + "I" * (count + 1), plc, 0)
    base = (count + 1) * 4
    parts: list[str] = []
    for piece in range(count):
        nchars = cps[piece + 1] - cps[piece]
        if nchars <= 0 or nchars > _MAX_PIECE_CHARS:
            continue
        fc_raw = struct.unpack_from("<I", plc, base + piece * 8 + 2)[0]
        if fc_raw & 0x40000000:
            start = (fc_raw & 0x3FFFFFFF) // 2
            raw = word[start:start + nchars]
            parts.append(raw.decode("cp1252", errors="replace"))
        else:
            start = fc_raw
            raw = word[start:start + nchars * 2]
            parts.append(raw.decode("utf-16-le", errors="replace"))
    return _clean("".join(parts))


def _word_text(ole) -> str:
    if not ole.exists("WordDocument"):
        raise ValueError("compound document has no WordDocument stream")
    word = ole.openstream("WordDocument").read()
    if len(word) < _FIB_RGW_OFFSET:
        raise ValueError("Word document is truncated")
    ident = struct.unpack_from("<H", word, 0)[0]
    if ident == _WORD6_FIB_MAGIC:
        # Word 6/95. The main text is one cp1252 run. fcMin and fcMac are
        # the uint32s at 0x18 and 0x1C; there is no Word 97 piece table.
        if len(word) < _WORD6_FC_END:
            raise ValueError("Word document is truncated")
        if struct.unpack_from("<I", word, 14)[0]:
            raise ValueError("Word document is encrypted")
        fc_min, fc_mac = struct.unpack_from("<II", word, 0x18)
        if not (0 <= fc_min < fc_mac <= len(word)):
            return ""
        return _clean(word[fc_min:fc_mac].decode("cp1252", errors="replace"))
    if ident != _WORD97_FIB_MAGIC:
        raise ValueError("not a Word document")
    flags = struct.unpack_from("<H", word, 0x0A)[0]
    if flags & 0x0100 or flags & 0x8000:
        raise ValueError("Word document is encrypted")
    csw = struct.unpack_from("<H", word, 0x20)[0]
    if csw > _MAX_FIB_COUNT:
        raise ValueError("Word document header is not usable")
    cslw_at = 0x22 + csw * 2
    if cslw_at + 2 > len(word):
        raise ValueError("Word document header is truncated")
    cslw = struct.unpack_from("<H", word, cslw_at)[0]
    if cslw > _MAX_FIB_COUNT:
        raise ValueError("Word document header is not usable")
    cb_at = cslw_at + 2 + cslw * 4
    if cb_at + 2 > len(word):
        raise ValueError("Word document header is truncated")
    npairs = struct.unpack_from("<H", word, cb_at)[0]
    fc_base = cb_at + 2
    which = "1Table" if flags & 0x0200 else "0Table"
    names = [which, "0Table" if which == "1Table" else "1Table"]
    for name in names:
        if not ole.exists(name):
            continue
        table = ole.openstream(name).read()
        order = [_FCLCB_CLX_INDEX] + [pair for pair in range(npairs) if pair != _FCLCB_CLX_INDEX]
        for pair in order:
            off = fc_base + pair * 8
            if off + 8 > len(word):
                break
            fc, lcb = struct.unpack_from("<II", word, off)
            if lcb < _MIN_CLX_LEN or fc + lcb > len(table):
                continue
            blob = table[fc:fc + lcb]
            if _looks_like_clx(blob):
                return _piece_text(blob, word)
    # A template sometimes ships the WordDocument stream without its table.
    fallback = _phrases(_byte_runs(word, "cp1252") + _utf16_runs(word))
    if fallback:
        return fallback
    raise ValueError("Word document has no readable text")


@register_parser([".doc", ".dot"])
def parse_doc(file_path: str) -> dict[str, Any]:
    ole = _open_ole(file_path)
    try:
        if ole.exists("WordDocument"):
            return _result(file_path, _word_text(ole))
    finally:
        ole.close()
    raise ValueError(f"'{Path(file_path).name}' is not a Word document")


# ---------------------------------------------------------------------------
# Excel 97-2003 (.xls, .xlt) — BIFF8
# ---------------------------------------------------------------------------

def _iter_biff(data: bytes):
    pos = 0
    size = len(data)
    while pos + 4 <= size:
        kind, length = struct.unpack_from("<HH", data, pos)
        pos += 4
        if length > size - pos:
            break
        yield kind, data[pos:pos + length]
        pos += length


class _SstCursor:
    """Walk an SST payload and the CONTINUE records that follow it.

    A CONTINUE that splits a character array starts with a fresh
    compression flag. A CONTINUE that only carries the rich-text or
    phonetic tail does not.
    """

    def __init__(self, blobs: list[bytes]) -> None:
        self.blobs = blobs
        self.bi = 0
        self.pos = 8

    def _avail(self) -> int:
        if self.bi >= len(self.blobs):
            return 0
        return len(self.blobs[self.bi]) - self.pos

    def _advance(self, char_split: bool) -> bool:
        self.bi += 1
        self.pos = 0
        if self.bi >= len(self.blobs) or self._avail() == 0:
            return False
        if char_split:
            self.pos = 1
        return True

    def read_bytes(self, count: int) -> bytes:
        out = bytearray()
        while count > 0:
            avail = self._avail()
            if avail == 0 and not self._advance(False):
                break
            take = min(count, self._avail())
            out += self.blobs[self.bi][self.pos:self.pos + take]
            self.pos += take
            count -= take
        return bytes(out)

    def read_chars(self, nchars: int, high: bool) -> str:
        chars: list[str] = []
        while nchars > 0:
            avail = self._avail()
            if avail == 0:
                if not self._advance(True):
                    break
                high = bool(self.blobs[self.bi][0] & 1)
                avail = self._avail()
            width = 2 if high else 1
            can = min(nchars, avail // width)
            if can == 0:
                self.pos = len(self.blobs[self.bi])
                continue
            raw = self.blobs[self.bi][self.pos:self.pos + can * width]
            self.pos += can * width
            chars.append(raw.decode("utf-16-le" if high else "latin-1", errors="replace"))
            nchars -= can
        return "".join(chars)


def _decode_sst(blobs: list[bytes]) -> list[str]:
    if not blobs or len(blobs[0]) < _SST_HEADER_LEN:
        return []
    unique = struct.unpack_from("<I", blobs[0], 4)[0]
    cursor = _SstCursor(blobs)
    strings: list[str] = []
    for _ in range(unique):
        head = cursor.read_bytes(3)
        if len(head) < _XLSTRING_HEADER_LEN:
            break
        nchars, flags = struct.unpack("<HB", head)
        rich = bool(flags & 0x8)
        ext = bool(flags & 0x4)
        c_run = struct.unpack("<H", cursor.read_bytes(2))[0] if rich else 0
        cb_ext = struct.unpack("<I", cursor.read_bytes(4))[0] if ext else 0
        strings.append(cursor.read_chars(nchars, bool(flags & 0x1)))
        if c_run:
            cursor.read_bytes(c_run * 4)
        if cb_ext:
            cursor.read_bytes(cb_ext)
    return strings


def _short_name(payload: bytes) -> str:
    # BoundSheet8: lbPlyPos(4) hsState(1) dt(1), then ShortXLUnicodeString cch(1) flags(1) rgb.
    if len(payload) < _MIN_BOUNDSHEET_LEN:
        return ""
    nchars = payload[6]
    high = bool(payload[7] & 1)
    raw = payload[8:8 + nchars * (2 if high else 1)]
    return raw.decode("utf-16-le" if high else "latin-1", errors="replace")


def _rk_number(rk: int) -> float:
    raw = rk & 0xFFFFFFFC
    if rk & 0x2:
        value = float(struct.unpack("<i", struct.pack("<I", raw))[0] >> 2)
    else:
        value = struct.unpack("<d", b"\x00\x00\x00\x00" + struct.pack("<I", raw))[0]
    if rk & 0x1:
        value /= 100.0
    return value


def _cell(value: float | str) -> str:
    if isinstance(value, float):
        if value.is_integer() and abs(value) < _INT_DISPLAY_LIMIT:
            return str(int(value))
        return repr(value) if abs(value) >= _FULL_PRECISION_FROM else f"{value:g}"
    return str(value).replace("\t", " ").replace("\n", " ").strip()


def _xls_text(data: bytes) -> tuple[str, int]:
    records = list(_iter_biff(data))
    if not records or records[0][0] != _BIFF_BOF:
        raise ValueError("not an Excel workbook")
    version = struct.unpack_from("<H", records[0][1], 0)[0] if len(records[0][1]) >= _BOF_VERS_LEN else 0
    if version != _BIFF8_VERSION:
        raise ValueError("only Excel 97-2003 workbooks are read")
    strings: list[str] = []
    names: list[str] = []
    sheets: list[dict[tuple[int, int], str]] = []
    current: dict[tuple[int, int], str] | None = None
    expect_string: tuple[int, int] | None = None
    index = 0
    while index < len(records):
        kind, payload = records[index]
        if kind == _BIFF_SST:
            blobs = [payload]
            index += 1
            while index < len(records) and records[index][0] == _BIFF_CONTINUE:
                blobs.append(records[index][1])
                index += 1
            strings = _decode_sst(blobs)
            continue
        if kind == _BIFF_BOUNDSHEET:
            name = _short_name(payload).strip()
            if name:
                names.append(name)
        elif kind == _BIFF_BOF and len(payload) >= _BOF_DT_END:
            dt = struct.unpack_from("<H", payload, 2)[0]
            if dt == _BOF_DT_WORKSHEET:
                current = {}
                sheets.append(current)
                expect_string = None
        elif current is not None and kind == _BIFF_LABELSST and len(payload) >= _LABELSST_MIN_LEN:
            row, col, _xf, sst_i = struct.unpack_from("<HHHI", payload, 0)
            if 0 <= sst_i < len(strings) and col < _MAX_COLUMNS:
                current[(row, col)] = _cell(strings[sst_i])
            expect_string = None
        elif current is not None and kind == _BIFF_LABEL and len(payload) >= _LABEL_MIN_LEN:
            row, col = struct.unpack_from("<HH", payload, 0)
            nchars, flags = struct.unpack_from("<HB", payload, 6)
            high = bool(flags & 1)
            raw = payload[9:9 + nchars * (2 if high else 1)]
            if col < _MAX_COLUMNS:
                current[(row, col)] = _cell(raw.decode("utf-16-le" if high else "latin-1", errors="replace"))
            expect_string = None
        elif current is not None and kind == _BIFF_NUMBER and len(payload) >= _NUMBER_MIN_LEN:
            row, col = struct.unpack_from("<HH", payload, 0)
            number = struct.unpack_from("<d", payload, 6)[0]
            if col < _MAX_COLUMNS:
                current[(row, col)] = _cell(number)
            expect_string = None
        elif current is not None and kind == _BIFF_RK and len(payload) >= _RK_MIN_LEN:
            row, col, _xf, rk = struct.unpack_from("<HHHI", payload, 0)
            if col < _MAX_COLUMNS:
                current[(row, col)] = _cell(_rk_number(rk))
            expect_string = None
        elif current is not None and kind == _BIFF_MULRK and len(payload) >= _MULRK_MIN_LEN:
            row, first = struct.unpack_from("<HH", payload, 0)
            body = payload[4:-2]
            col = first
            pos = 0
            while pos + 6 <= len(body) and col < _MAX_COLUMNS:
                rk = struct.unpack_from("<I", body, pos + 2)[0]
                current[(row, col)] = _cell(_rk_number(rk))
                col += 1
                pos += 6
            expect_string = None
        elif current is not None and kind == _BIFF_FORMULA and len(payload) >= _FORMULA_MIN_LEN:
            row, col = struct.unpack_from("<HH", payload, 0)
            if payload[6] == 0x00:
                expect_string = (row, col)
            elif payload[6] not in (0x01, 0x02, 0x03) and col < _MAX_COLUMNS:
                number = struct.unpack_from("<d", payload, 6)[0]
                current[(row, col)] = _cell(number)
                expect_string = None
        elif current is not None and kind == _BIFF_STRING and expect_string is not None and len(payload) >= _STRING_MIN_LEN:
            nchars, flags = struct.unpack_from("<HB", payload, 0)
            high = bool(flags & 1)
            raw = payload[3:3 + nchars * (2 if high else 1)]
            row, col = expect_string
            if col < _MAX_COLUMNS:
                current[(row, col)] = _cell(raw.decode("utf-16-le" if high else "latin-1", errors="replace"))
            expect_string = None
        index += 1
    blocks: list[str] = []
    for sheet_i, cells in enumerate(sheets):
        if not cells:
            continue
        title = names[sheet_i] if sheet_i < len(names) else f"Sheet {sheet_i + 1}"
        rows = sorted({row for row, _col in cells})[:5000]
        width = min(128, max(col for _row, col in cells) + 1)
        lines = [f"--- Sheet: {title} ---"]
        for row in rows:
            lines.append("\t".join(cells.get((row, col), "") for col in range(width)))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks).strip(), len(sheets)


@register_parser([".xls", ".xlt"])
def parse_xls(file_path: str) -> dict[str, Any]:
    ole = _open_ole(file_path)
    try:
        stream = "Workbook" if ole.exists("Workbook") else "Book" if ole.exists("Book") else ""
        if not stream:
            raise ValueError(f"'{Path(file_path).name}' has no workbook stream")
        text, sheets = _xls_text(ole.openstream(stream).read())
    finally:
        ole.close()
    return _result(file_path, text, pages=sheets)


# ---------------------------------------------------------------------------
# PowerPoint 97-2003 (.ppt, .pps, .pot)
# ---------------------------------------------------------------------------

_SLIDE = 0x03EE
_NOTES = 0x03F0
_TEXT_CHARS = 0x0FA0
_TEXT_BYTES = 0x0FA8


def _walk_ppt(data: bytes, start: int, end: int, out: list[str], slides: list[int]) -> None:
    pos = start
    steps = 0
    while pos + 8 <= end and steps < _MAX_PPT_RECORDS:
        steps += 1
        ver_inst, kind, length = struct.unpack_from("<HHI", data, pos)
        body = pos + 8
        nxt = body + length
        if length < 0 or nxt > end or nxt < body:
            break
        if ver_inst & _RECVER_MASK == _RECVER_CONTAINER:
            if kind == _SLIDE:
                slides[0] += 1
                out.append(f"--- Slide {slides[0]} ---")
            elif kind == _NOTES:
                out.append("--- Notes ---")
            _walk_ppt(data, body, nxt, out, slides)
        elif kind == _TEXT_CHARS:
            text = _clean(data[body:nxt].decode("utf-16-le", errors="replace"))
            if text:
                out.append(text)
        elif kind == _TEXT_BYTES:
            text = _clean(data[body:nxt].decode("cp1252", errors="replace"))
            if text:
                out.append(text)
        pos = nxt


def _ppt_text(data: bytes) -> tuple[str, int]:
    slides = [0]
    out: list[str] = []
    _walk_ppt(data, 0, len(data), out, slides)
    return "\n\n".join(out).strip(), slides[0]


@register_parser([".ppt", ".pps", ".pot"])
def parse_ppt(file_path: str) -> dict[str, Any]:
    ole = _open_ole(file_path)
    try:
        if not ole.exists("PowerPoint Document"):
            raise ValueError(f"'{Path(file_path).name}' is not a PowerPoint document")
        text, slides = _ppt_text(ole.openstream("PowerPoint Document").read())
    finally:
        ole.close()
    return _result(file_path, text, pages=slides or None)


# ---------------------------------------------------------------------------
# Phrase runs inside compound documents that have no public text table
# ---------------------------------------------------------------------------

def _ole_phrases(path: str, streams: list[str] | None, *, utf16: bool) -> str:
    ole = _open_ole(path)
    try:
        chosen = streams or [
            "/".join(parts)
            for parts in ole.listdir()
            if parts and not parts[0].startswith("\x05") and not parts[0].startswith("\x01")
        ]
        blob = b""
        for name in chosen:
            if ole.exists(name):
                blob += ole.openstream(name).read()
    finally:
        ole.close()
    runs = _utf16_runs(blob) if utf16 else _byte_runs(blob, "latin-1")
    return _phrases(runs)


@register_parser([".wps"])
def parse_wps(file_path: str) -> dict[str, Any]:
    ole = _open_ole(file_path)
    try:
        if ole.exists("WordDocument"):
            return _result(file_path, _word_text(ole))
        if not ole.exists("CONTENTS"):
            raise ValueError(f"'{Path(file_path).name}' is not a Works document")
        blob = ole.openstream("CONTENTS").read()
    finally:
        ole.close()
    return _result(file_path, _phrases(_utf16_runs(blob)))


@register_parser([".pub"])
def parse_pub(file_path: str) -> dict[str, Any]:
    ole = _open_ole(file_path)
    try:
        blob = b""
        for parts in ole.listdir():
            if parts and parts[-1] == "CONTENTS":
                blob += ole.openstream(parts).read()
    finally:
        ole.close()
    return _result(file_path, _phrases(_utf16_runs(blob)))


@register_parser([".mpp"])
def parse_mpp(file_path: str) -> dict[str, Any]:
    return _result(file_path, _ole_phrases(file_path, None, utf16=True))


@register_parser([".vsd"])
def parse_vsd(file_path: str) -> dict[str, Any]:
    text = _ole_phrases(file_path, ["VisioDocument"], utf16=False)
    lines = []
    for line in text.splitlines():
        line = re.sub(r"(?i)^visio \(tm\) drawing\s*", "", line).strip()
        if line:
            lines.append(line)
    return _result(file_path, "\n".join(lines))


# ---------------------------------------------------------------------------
# WordPerfect, markup, Apple, and PDF-shaped drawings
# ---------------------------------------------------------------------------

@register_parser([".wpd"])
def parse_wpd(file_path: str) -> dict[str, Any]:
    data = Path(file_path).read_bytes()
    if not data.startswith(b"\xffWPC") or len(data) < _WPD_POINTER_END:
        raise ValueError(f"'{Path(file_path).name}' is not a WordPerfect document")
    start = struct.unpack_from("<I", data, 4)[0]
    if start >= len(data):
        raise ValueError("WordPerfect document area is missing")
    parts: list[str] = []
    skipping = False
    for byte in data[start:]:
        if _FIRST_PRINTABLE <= byte < _ASCII_DEL or byte in (9, 10, 13):
            parts.append("\n" if byte in (10, 13) else chr(byte))
            skipping = False
        elif not skipping:
            parts.append(" ")
            skipping = True
    text = re.sub(r"[ ]{2,}", " ", _clean("".join(parts)))
    return _result(file_path, text)


def _peel_transfer(data: bytes) -> bytes:
    """Undo a one-line MIME header whose body is base64, often of a gzip stream."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    data = _maybe_gzip(data)
    nl = data.find(b"\n")
    if not (0 < nl <= _MAX_TRANSFER_HEADER_LEN and data[:nl].lower().startswith(b"application/")):
        return data
    rest = data[nl + 1:].translate(None, b"\r\n\t ")
    alphabet = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")
    if len(rest) < _MIN_BASE64_LEN or sum(byte in alphabet for byte in rest) / len(rest) < _BASE64_RATIO:
        return data
    try:
        decoded = base64.b64decode(rest, validate=False)
    except binascii.Error:
        return data
    if not decoded:
        return data
    return _maybe_gzip(decoded)


def _markup_bytes(path: str) -> bytes:
    data = _peel_transfer(Path(path).read_bytes())
    if data.lower().startswith(b"application/"):
        split = data.find(b"\n\n")
        if split == -1:
            split = data.find(b"\r\n\r\n")
            cut = 4
        else:
            cut = 2
        if split != -1:
            data = data[split + cut:]
    start = data.find(b"<")
    if start > 0:
        data = data[start:]
    return data


@register_parser([".xfdl"])
def parse_xfdl(file_path: str) -> dict[str, Any]:
    return _result(file_path, _xml_text(_markup_bytes(file_path)))


@register_parser([".abw"])
def parse_abw(file_path: str) -> dict[str, Any]:
    return _result(file_path, _xml_text(Path(file_path).read_bytes()))


@register_parser([".graffle"])
def parse_graffle(file_path: str) -> dict[str, Any]:
    return _result(file_path, _xml_text(_maybe_gzip(Path(file_path).read_bytes())))


@register_parser([".webarchive"])
def parse_webarchive(file_path: str) -> dict[str, Any]:
    try:
        archive = plistlib.load(Path(file_path).open("rb"))
    except Exception as exc:
        raise ValueError(f"'{Path(file_path).name}' is not a web archive") from exc
    main = archive.get("WebMainResource") if isinstance(archive, dict) else None
    raw = main.get("WebResourceData") if isinstance(main, dict) else None
    if not isinstance(raw, (bytes, bytearray)):
        return _result(file_path, "")
    payload = bytes(raw)
    if b"<" in payload[:500].lower() or payload.lstrip().startswith(b"<"):
        from app.parsers._utils import _strip_html_tags
        return _result(file_path, _clean(_strip_html_tags(payload.decode("utf-8", errors="replace"))))
    return _result(file_path, _clean(payload.decode("utf-8", errors="replace")))


@register_parser([".mht", ".mhtml"])
def parse_mht(file_path: str) -> dict[str, Any]:
    message = email.message_from_bytes(Path(file_path).read_bytes())
    plain: list[str] = []
    html: list[str] = []
    parts = message.walk() if message.is_multipart() else [message]
    for part in parts:
        kind = part.get_content_type()
        if kind not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, (bytes, bytearray)):
            continue
        charset = part.get_content_charset() or "utf-8"
        text = bytes(payload).decode(charset, errors="replace")
        (plain if kind == "text/plain" else html).append(text)
    from app.parsers._utils import _strip_html_tags

    plain_text = _clean("\n\n".join(plain))
    html_text = _clean("\n\n".join(_strip_html_tags(piece) for piece in html))
    text = html_text if sum(ch.isalpha() for ch in html_text) > sum(ch.isalpha() for ch in plain_text) else plain_text
    # A plain part often still holds the markup the html part already lost.
    if "<" in text:
        text = _clean(_strip_html_tags(text))
    return _result(file_path, text)


@register_parser([".pages"])
def parse_pages(file_path: str) -> dict[str, Any]:
    from app.parsers._zip_safety import assert_safe_zip

    assert_safe_zip(file_path)
    try:
        with zipfile.ZipFile(file_path) as package:
            names = set(package.namelist())
            for member in ("index.xml", "index.xml.gz"):
                if member not in names:
                    continue
                data = package.read(member)
                if member.endswith(".gz"):
                    data = _maybe_gzip(data)
                return _result(file_path, _xml_text(data))
            if "QuickLook/Preview.pdf" in names:
                raw = package.read("QuickLook/Preview.pdf")
                with tempfile.NamedTemporaryFile(suffix=".pdf") as handle:
                    handle.write(raw)
                    handle.flush()
                    parsed = parse_pdf(handle.name)
                return _result(
                    file_path, str(parsed.get("text") or ""), pages=parsed.get("page_count"),
                )
    except zipfile.BadZipFile as exc:
        raise ValueError(f"'{Path(file_path).name}' is not a Pages package") from exc
    raise ValueError(f"'{Path(file_path).name}' has no Pages text")


@register_parser([".cwk"])
def parse_cwk(file_path: str) -> dict[str, Any]:
    data = Path(file_path).read_bytes()
    if len(data) < _CWK_MAGIC_END or data[_CWK_MAGIC_AT:_CWK_MAGIC_END] != b"BOBO":
        raise ValueError(f"'{Path(file_path).name}' is not an AppleWorks document")
    return _result(file_path, _phrases(_byte_runs(data, "mac_roman")))


@register_parser([".ichat"])
def parse_ichat(file_path: str) -> dict[str, Any]:
    try:
        archive = plistlib.load(Path(file_path).open("rb"))
    except Exception as exc:
        raise ValueError(f"'{Path(file_path).name}' is not an iChat transcript") from exc
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, str):
            found.append(node)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(archive)
    kept: list[str] = []
    for item in found:
        sentence = " ".join(item.split())
        if sentence.startswith(("$", "NS", "UI")) or "." in sentence[:4]:
            continue
        if " " not in sentence and (not sentence.islower() or len(sentence) > _MAX_ICHAT_WORD_LEN):
            continue
        if not any(ch.isalpha() for ch in sentence):
            continue
        kept.append(sentence)
    return _result(file_path, "\n".join(kept))


def _ps_strings(data: bytes) -> str:
    runs: list[str] = []
    i = 0
    while i < len(data):
        if data[i] != _PS_OPEN:
            i += 1
            continue
        i += 1
        buf = bytearray()
        depth = 1
        while i < len(data) and depth:
            byte = data[i]
            i += 1
            if byte == _PS_ESCAPE and i < len(data):
                buf.append(data[i])
                i += 1
            elif byte == _PS_OPEN:
                depth += 1
                buf.append(byte)
            elif byte == _PS_CLOSE:
                depth -= 1
                if depth:
                    buf.append(byte)
            else:
                buf.append(byte)
        if buf:
            runs.append(buf.decode("latin-1", errors="replace"))
    return _phrases(runs)


@register_parser([".eps"])
def parse_eps(file_path: str) -> dict[str, Any]:
    data = Path(file_path).read_bytes()
    if data.startswith(b"%PDF"):
        parsed = parse_pdf(file_path)
        return _result(file_path, str(parsed.get("text") or ""), pages=parsed.get("page_count"))
    if data.startswith(b"\xc5\xd0\xd3\xc6") and len(data) >= _EPS_DOS_HEADER_LEN:
        offset, length = struct.unpack_from("<II", data, 4)
        data = data[offset:offset + length]
    return _result(file_path, _ps_strings(data))


@register_parser([".ai"])
def parse_ai(file_path: str) -> dict[str, Any]:
    data = Path(file_path).read_bytes()
    if data.startswith(b"%PDF") or b"%PDF" in data[:1024]:
        parsed = parse_pdf(file_path)
        return _result(file_path, str(parsed.get("text") or ""), pages=parsed.get("page_count"))
    if data.startswith(b"\xc5\xd0\xd3\xc6") and len(data) >= _EPS_DOS_HEADER_LEN:
        offset, length = struct.unpack_from("<II", data, 4)
        data = data[offset:offset + length]
    return _result(file_path, _ps_strings(data))
