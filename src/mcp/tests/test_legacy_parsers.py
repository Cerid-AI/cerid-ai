# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Legacy document parsers return the text that was put in the file."""

from __future__ import annotations

import base64
import gzip
import plistlib
import struct
import zipfile
from email.message import EmailMessage

import pytest

from app.parsers.legacy import (
    _decode_sst,
    parse_abw,
    parse_ai,
    parse_cwk,
    parse_doc,
    parse_eps,
    parse_graffle,
    parse_ichat,
    parse_mht,
    parse_pages,
    parse_ppt,
    parse_pub,
    parse_vsd,
    parse_webarchive,
    parse_wpd,
    parse_wps,
    parse_xfdl,
    parse_xls,
)
from app.parsers.registry import PARSER_REGISTRY

SENTENCE = "The probe sentence is visible."
_SECTOR = 512
_FATSECT = 0xFFFFFFFD
_ENDOFCHAIN = 0xFFFFFFFE
_FREE = 0xFFFFFFFF
_NOSTREAM = 0xFFFFFFFF


def _cfb(streams: dict[str, bytes]) -> bytes:
    """One-FAT compound file. Streams are padded past the mini-stream cutoff."""
    stored: dict[str, bytes] = {}
    for name, data in streams.items():
        size = max(len(data), 4096)
        size = (size + _SECTOR - 1) // _SECTOR * _SECTOR
        stored[name] = data + b"\x00" * (size - len(data))

    layout: list[tuple[str, int, int]] = []
    sector = 2
    for name, blob in stored.items():
        layout.append((name, sector, len(blob)))
        sector += len(blob) // _SECTOR
    if sector > 128:
        raise RuntimeError("test compound file needs more than one FAT sector")

    fat = [_FREE] * 128
    fat[0] = _FATSECT
    fat[1] = _ENDOFCHAIN
    for _name, start, size in layout:
        count = size // _SECTOR
        for offset in range(count):
            fat[start + offset] = _ENDOFCHAIN if offset == count - 1 else start + offset + 1

    sids = {name: index + 1 for index, (name, _start, _size) in enumerate(layout)}
    links = {name: [_NOSTREAM, _NOSTREAM] for name, _start, _size in layout}

    def build(items: list[tuple[str, int, int]]) -> int:
        if not items:
            return _NOSTREAM
        mid = len(items) // 2
        name = items[mid][0]
        links[name][0] = build(items[:mid])
        links[name][1] = build(items[mid + 1:])
        return sids[name]

    root_child = build(sorted(layout, key=lambda item: item[0].upper()))

    def entry(name, etype, start, size, left=_NOSTREAM, right=_NOSTREAM, child=_NOSTREAM):
        buf = bytearray(128)
        named = (name + "\x00").encode("utf-16-le")
        buf[:len(named)] = named
        struct.pack_into("<H", buf, 64, len(named))
        buf[66] = etype
        buf[67] = 1
        struct.pack_into("<III", buf, 68, left, right, child)
        struct.pack_into("<I", buf, 116, start)
        struct.pack_into("<Q", buf, 120, size)
        return bytes(buf)

    directory = bytearray(512)
    directory[0:128] = entry("Root Entry", 5, _ENDOFCHAIN, 0, child=root_child)
    for index, (name, start, size) in enumerate(layout):
        left, right = links[name]
        slot = 128 * (index + 1)
        directory[slot:slot + 128] = entry(name, 2, start, size, left=left, right=right)

    header = bytearray(512)
    header[0:8] = bytes.fromhex("D0CF11E0A1B11AE1")
    struct.pack_into("<HHHH", header, 0x18, 0x003E, 0x0003, 0xFFFE, 9)
    struct.pack_into("<H", header, 0x20, 6)
    struct.pack_into("<I", header, 0x2C, 1)
    struct.pack_into("<I", header, 0x30, 1)
    struct.pack_into("<I", header, 0x38, 4096)
    struct.pack_into("<I", header, 0x3C, _ENDOFCHAIN)
    struct.pack_into("<I", header, 0x44, _ENDOFCHAIN)
    struct.pack_into("<I", header, 0x4C, 0)
    return bytes(header) + struct.pack("<128I", *fat) + bytes(directory) + b"".join(
        stored[name] for name, _start, _size in layout
    )


def _word_streams(text: str, *, unicode: bool = False, encrypted: bool = False) -> dict[str, bytes]:
    csw, cslw, npairs = 14, 22, 34
    fc_base = 0x22 + csw * 2 + 2 + cslw * 4 + 2
    text_at = fc_base + npairs * 8
    encoded = text.encode("utf-16-le" if unicode else "cp1252")
    word = bytearray(text_at + len(encoded))
    struct.pack_into("<H", word, 0, 0xA5EC)
    struct.pack_into("<H", word, 2, 193)
    struct.pack_into("<H", word, 0x0A, 0x0100 if encrypted else 0)
    struct.pack_into("<H", word, 0x20, csw)
    cslw_at = 0x22 + csw * 2
    struct.pack_into("<H", word, cslw_at, cslw)
    cb_at = cslw_at + 2 + cslw * 4
    struct.pack_into("<H", word, cb_at, npairs)
    plc = struct.pack("<II", 0, len(text))
    if unicode:
        fc_raw = text_at
    else:
        fc_raw = (text_at * 2) | 0x40000000
    plc += struct.pack("<HIH", 0, fc_raw, 0)
    clx = struct.pack("<BI", 2, len(plc)) + plc
    struct.pack_into("<II", word, fc_base + 33 * 8, 0, len(clx))
    word[text_at:text_at + len(encoded)] = encoded
    return {"WordDocument": bytes(word), "0Table": clx}


def _write(tmp_path, name: str, data: bytes):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_doc_piece_table_returns_the_sentence(tmp_path):
    path = _write(tmp_path, "note.doc", _cfb(_word_streams(SENTENCE)))
    assert SENTENCE in parse_doc(path)["text"]
    assert parse_doc(path)["file_type"] == "doc"


def _word6_streams(text: str, *, encrypted: bool = False, span: tuple[int, int] | None = None) -> dict[str, bytes]:
    encoded = text.encode("cp1252")
    fc_min = 0x300
    fc_mac = fc_min + len(encoded)
    if span is not None:
        fc_min, fc_mac = span
    word = bytearray(0x300 + len(encoded) + 64)
    struct.pack_into("<H", word, 0, 0xA5DC)
    struct.pack_into("<H", word, 2, 101)
    if encrypted:
        struct.pack_into("<I", word, 14, 1)
    struct.pack_into("<II", word, 0x18, fc_min, fc_mac)
    word[0x300:0x300 + len(encoded)] = encoded
    junk = b"This extra phrase must not be stored."
    end = 0x300 + len(encoded)
    word[end:end + len(junk)] = junk
    return {"WordDocument": bytes(word)}


def test_word6_reads_only_the_text_range(tmp_path):
    path = _write(tmp_path, "memo.dot", _cfb(_word6_streams(SENTENCE)))
    text = parse_doc(path)["text"]
    assert SENTENCE in text
    assert "must not be stored" not in text


def test_word6_encrypted_is_refused(tmp_path):
    path = _write(tmp_path, "memo.dot", _cfb(_word6_streams(SENTENCE, encrypted=True)))
    with pytest.raises(ValueError, match="encrypted"):
        parse_doc(path)


def test_word6_without_a_text_range_stores_nothing(tmp_path):
    path = _write(tmp_path, "memo.dot", _cfb(_word6_streams(SENTENCE, span=(10, 4))))
    assert parse_doc(path)["text"] == ""


def test_doc_unicode_piece_keeps_a_character_outside_cp1252(tmp_path):
    text = SENTENCE + " 字"
    path = _write(tmp_path, "note.doc", _cfb(_word_streams(text, unicode=True)))
    assert "字" in parse_doc(path)["text"]


def test_encrypted_doc_is_refused(tmp_path):
    path = _write(tmp_path, "note.doc", _cfb(_word_streams(SENTENCE, encrypted=True)))
    with pytest.raises(ValueError, match="encrypted"):
        parse_doc(path)


def test_xls_reads_shared_strings_and_rk_numbers(tmp_path):
    def rec(kind, payload):
        return struct.pack("<HH", kind, len(payload)) + payload

    sst_body = struct.pack("<IIHB", 1, 1, len("Name"), 0) + b"Name"
    sheet = b"".join([
        rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0005, 0, 0, 0, 0)),
        rec(0x00FC, sst_body),
        rec(0x0085, struct.pack("<IBBBB", 0, 0, 0, len("Data"), 0) + b"Data"),
        rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0, 0, 0, 0)),
        rec(0x00FD, struct.pack("<HHHI", 0, 0, 0, 0)),
        rec(0x027E, struct.pack("<HHHI", 1, 0, 0, (42 << 2) | 0x2)),
    ])
    path = _write(tmp_path, "book.xls", _cfb({"Workbook": sheet}))
    text = parse_xls(path)["text"]
    assert "Name" in text
    assert "42" in text
    assert "Data" in text


def test_xls_label_cell_text_starts_after_its_flag_byte(tmp_path):
    def rec(kind, payload):
        return struct.pack("<HH", kind, len(payload)) + payload

    book = b"".join([
        rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0005, 0, 0, 0, 0)),
        rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0, 0, 0, 0)),
        rec(0x0204, struct.pack("<HHHHB", 0, 0, 0, len("Plain"), 0) + b"Plain"),
        rec(0x0204, struct.pack("<HHHH", 1, 0, 0, 0)),
    ])
    text = parse_xls(_write(tmp_path, "label.xls", _cfb({"Workbook": book})))["text"]
    assert "Plain" in text
    assert "\x00" not in text


def test_sst_continue_keeps_a_split_string():
    first = struct.pack("<IIHB", 1, 1, 10, 0) + b"Hello"
    rest = b"\x00World"
    assert _decode_sst([first, rest]) == ["HelloWorld"]


def test_ppt_slide_atom_returns_the_sentence(tmp_path):
    text = SENTENCE.encode("utf-16-le")
    atom = struct.pack("<HHI", 0, 0x0FA0, len(text)) + text
    slide = struct.pack("<HHI", 0x000F, 0x03EE, len(atom)) + atom
    path = _write(tmp_path, "deck.ppt", _cfb({"PowerPoint Document": slide}))
    parsed = parse_ppt(path)
    assert SENTENCE in parsed["text"]
    assert "Slide 1" in parsed["text"]
    assert parsed["page_count"] == 1


def test_works_utf16_phrase_is_kept(tmp_path):
    blob = SENTENCE.encode("utf-16-le")
    path = _write(tmp_path, "note.wps", _cfb({"CONTENTS": blob}))
    assert SENTENCE in parse_wps(path)["text"]


def test_publisher_utf16_phrase_is_kept(tmp_path):
    blob = ("Title page\n" + SENTENCE).encode("utf-16-le")
    path = _write(tmp_path, "layout.pub", _cfb({"CONTENTS": blob}))
    assert SENTENCE in parse_pub(path)["text"]


def test_visio_keeps_a_spaced_label(tmp_path):
    blob = b"Visio (TM) Drawing\r\n" + SENTENCE.encode("latin-1") + b"\x00"
    path = _write(tmp_path, "drawing.vsd", _cfb({"VisioDocument": blob}))
    text = parse_vsd(path)["text"]
    assert SENTENCE in text
    assert "Visio (TM)" not in text


def test_wordperfect_keeps_words_around_a_function_byte(tmp_path):
    body = b"The probe \xc0 sentence is visible."
    data = b"\xffWPC" + struct.pack("<I", 16) + b"\x00" * 8 + body
    path = _write(tmp_path, "letter.wpd", data)
    assert SENTENCE in parse_wpd(path)["text"]


def test_xfdl_reads_the_xml_after_the_mime_header(tmp_path):
    xml = f"<XFDL><value>{SENTENCE}</value></XFDL>".encode()
    path = _write(tmp_path, "form.xfdl", b"application/vnd.xfdl\r\n\r\n" + xml)
    assert SENTENCE in parse_xfdl(path)["text"]


def test_xfdl_reads_a_base64_gzip_body(tmp_path):
    xml = f"<XFDL><value>{SENTENCE}</value></XFDL>".encode()
    body = base64.b64encode(gzip.compress(xml))
    path = _write(tmp_path, "form.xfdl", b"application/vnd.xfdl\n" + body)
    assert SENTENCE in parse_xfdl(path)["text"]


def test_xfdl_drops_a_binary_match_that_is_not_prose(tmp_path):
    noise = b"\x00\x01>1234 5678< >90 !! ##<"
    path = _write(tmp_path, "form.xfdl", noise)
    assert parse_xfdl(path)["text"] == ""


def test_webarchive_strips_the_html(tmp_path):
    path = tmp_path / "page.webarchive"
    with path.open("wb") as handle:
        plistlib.dump(
            {"WebMainResource": {"WebResourceData": f"<p>{SENTENCE}</p>".encode()}},
            handle,
            fmt=plistlib.FMT_BINARY,
        )
    text = parse_webarchive(str(path))["text"]
    assert SENTENCE in text
    assert "<p>" not in text


def test_mht_reads_the_html_part(tmp_path):
    message = EmailMessage()
    message["Subject"] = "probe"
    message.set_content(f"<p>{SENTENCE}</p>", subtype="html")
    path = _write(tmp_path, "page.mht", message.as_bytes())
    assert SENTENCE in parse_mht(path)["text"]


def test_mht_strips_tags_that_arrived_as_plain_text(tmp_path):
    message = EmailMessage()
    message.set_content(f"<p>{SENTENCE}</p>")
    path = _write(tmp_path, "page.mht", message.as_bytes())
    text = parse_mht(path)["text"]
    assert SENTENCE in text
    assert "<" not in text


def test_abw_and_graffle_and_pages_read_xml(tmp_path):
    abw = _write(tmp_path, "note.abw", f"<abiword><p>{SENTENCE}</p></abiword>".encode())
    assert SENTENCE in parse_abw(abw)["text"]

    graffle = tmp_path / "diagram.graffle"
    graffle.write_bytes(gzip.compress(f"<g><text>{SENTENCE}</text></g>".encode()))
    assert SENTENCE in parse_graffle(str(graffle))["text"]

    pages = tmp_path / "note.pages"
    with zipfile.ZipFile(pages, "w") as package:
        package.writestr("index.xml", f"<doc><t>{SENTENCE}</t></doc>")
    assert SENTENCE in parse_pages(str(pages))["text"]


def test_appleworks_and_ichat_keep_prose_and_drop_markers(tmp_path):
    cwk = _write(tmp_path, "note.cwk", b"\x06\x07\xe1\x00BOBO" + SENTENCE.encode("mac_roman"))
    assert SENTENCE in parse_cwk(cwk)["text"]

    chat = tmp_path / "log.ichat"
    with chat.open("wb") as handle:
        plistlib.dump(
            {"$objects": ["InstantMessage", SENTENCE, "$null"]},
            handle,
            fmt=plistlib.FMT_BINARY,
        )
    text = parse_ichat(str(chat))["text"]
    assert SENTENCE in text
    assert "InstantMessage" not in text


def test_eps_and_ai_keep_a_postscript_string(tmp_path):
    body = b"%!PS-Adobe-3.0\n(" + SENTENCE.encode() + b")\n"
    eps = _write(tmp_path, "art.eps", body)
    ai = _write(tmp_path, "art.ai", body)
    assert SENTENCE in parse_eps(eps)["text"]
    assert SENTENCE in parse_ai(ai)["text"]
    assert parse_ai(ai)["file_type"] == "ai"


def test_legacy_extensions_are_registered():
    assert PARSER_REGISTRY[".doc"] is parse_doc
    assert PARSER_REGISTRY[".xls"] is parse_xls
    assert PARSER_REGISTRY[".ppt"] is parse_ppt
    assert PARSER_REGISTRY[".docm"] is PARSER_REGISTRY[".docx"]
    assert PARSER_REGISTRY[".xlsm"] is PARSER_REGISTRY[".xlsx"]
    assert PARSER_REGISTRY[".ppsx"] is PARSER_REGISTRY[".pptx"]
    for ext in (".dot", ".xlt", ".pps", ".pot", ".wps", ".pub", ".vsd", ".pages", ".cwk"):
        assert ext in PARSER_REGISTRY



def test_document_xml_refuses_entity_expansion():
    from app.parsers.legacy import _xml_text

    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaaaaaaaa">'
        b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><d>&b;&b;&b; plain words here</d>'
    )
    text = _xml_text(bomb)
    assert "aaaaaaaaaa" not in text
