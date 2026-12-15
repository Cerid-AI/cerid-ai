# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Archives yield the documents inside them, and skip what is not a document."""

from __future__ import annotations

import binascii
import gzip
import io
import struct
import tarfile
import zipfile

from app.parsers.archives import (
    _HQX,
    parse_bin,
    parse_bzip,
    parse_gzip,
    parse_hqx,
    parse_rsrc,
    parse_sit,
    parse_sitx,
    parse_tar,
    parse_zip,
)
from app.parsers.registry import PARSER_REGISTRY

SENTENCE = "The probe sentence is visible."
HIDDEN = "This application text must stay out."


def _write(tmp_path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _zip(members: dict[str, bytes]) -> bytes:
    handle = io.BytesIO()
    with zipfile.ZipFile(handle, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return handle.getvalue()


def _tar(members: dict[str, bytes]) -> bytes:
    handle = io.BytesIO()
    with tarfile.open(fileobj=handle, mode="w") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return handle.getvalue()


def _macbinary(ftype: bytes, data: bytes, resource: bytes = b"") -> bytes:
    header = bytearray(128)
    name = b"Note"
    header[1] = len(name)
    header[2:2 + len(name)] = name
    header[65:69] = ftype
    header[69:73] = b"ttxt"
    struct.pack_into(">I", header, 83, len(data))
    struct.pack_into(">I", header, 87, len(resource))
    header[122] = 0x81
    header[123] = 0x81
    out = bytes(header) + data
    if len(data) % 128:
        out += b"\x00" * (128 - len(data) % 128)
    return out + resource


def _hqx(data: bytes, ftype: bytes = b"TEXT") -> bytes:
    name = b"Note"
    info = bytes([len(name)]) + name + b"\x00" + ftype + b"ttxt"
    info += struct.pack(">HII", 0, len(data), 0)
    info += struct.pack(">H", binascii.crc_hqx(info, 0) & 0xFFFF)
    payload = info + data + struct.pack(">H", binascii.crc_hqx(data, 0) & 0xFFFF)
    payload += struct.pack(">H", binascii.crc_hqx(b"", 0) & 0xFFFF)
    acc = 0
    bits = 0
    chars = []
    for byte in payload:
        acc = (acc << 8) | byte
        bits += 8
        while bits >= 6:
            bits -= 6
            chars.append(_HQX[(acc >> bits) & 0x3F])
    if bits:
        chars.append(_HQX[(acc << (6 - bits)) & 0x3F])
    body = "".join(chars)
    lines = [body[index:index + 64] for index in range(0, len(body), 64)]
    text = "(This file must be converted with BinHex 4.0)\n:" + "\n".join(lines) + ":\n"
    return text.encode("ascii")


def _sit(entries: list[tuple[int, bytes, bytes]]) -> bytes:
    body = bytearray()
    for method, ftype, payload in entries:
        header = bytearray(112)
        header[1] = method
        name = b"Note"
        header[2] = len(name)
        header[3:3 + len(name)] = name
        header[0x42:0x46] = ftype
        header[0x46:0x4A] = b"ttxt"
        struct.pack_into(">I", header, 0x58, len(payload))
        struct.pack_into(">I", header, 0x60, len(payload))
        body += header + payload
    archive = bytearray(22)
    archive[:4] = b"SIT!"
    struct.pack_into(">H", archive, 4, len(entries))
    struct.pack_into(">I", archive, 6, 22 + len(body))
    archive[10:14] = b"rLau"
    archive[14] = 1
    return bytes(archive) + bytes(body)


def _resource(text: bytes, extra_kinds: tuple[bytes, ...] = ()) -> bytes:
    payload = struct.pack(">I", len(text)) + text
    data_off = 0x100
    map_off = data_off + len(payload)
    type_list_off = 28
    ntypes = 1 + len(extra_kinds)
    ref_off = 2 + 8 * ntypes
    name_list_off = type_list_off + ref_off + 12
    resource_map = bytearray(name_list_off)
    struct.pack_into(">H", resource_map, type_list_off, ntypes - 1)
    resource_map[type_list_off + 2:type_list_off + 6] = b"TEXT"
    struct.pack_into(">HH", resource_map, type_list_off + 6, 0, ref_off)
    for index, kind in enumerate(extra_kinds):
        at = type_list_off + 10 + index * 8
        resource_map[at:at + 4] = kind
        struct.pack_into(">HH", resource_map, at + 4, 0, ref_off)
    ref_at = type_list_off + ref_off
    struct.pack_into(">HHB", resource_map, ref_at, 128, 0xFFFF, 0)
    header = struct.pack(">IIII", data_off, map_off, len(payload), len(resource_map))
    resource_map[:16] = header
    struct.pack_into(">HH", resource_map, 24, type_list_off, name_list_off)
    blob = bytearray(map_off + len(resource_map))
    blob[:16] = header
    blob[data_off:data_off + len(payload)] = payload
    blob[map_off:] = resource_map
    return bytes(blob)


def test_hqx_alphabet_is_the_binhex_set():
    assert len(_HQX) == 64
    assert len(set(_HQX)) == 64


def test_zip_reads_the_text_member_and_skips_the_rest(tmp_path):
    data = _zip({
        "notes/note.txt": SENTENCE.encode(),
        "../slipped.txt": HIDDEN.encode(),
        "__MACOSX/._note.txt": HIDDEN.encode(),
        "photo.png": SENTENCE.encode(),
    })
    text = parse_zip(_write(tmp_path, "bundle.zip", data))["text"]
    assert SENTENCE in text
    assert HIDDEN not in text
    assert "note.txt" in text
    assert "slipped" not in text


def test_gzip_and_tar_and_bzip_read_text(tmp_path):
    gz = _write(tmp_path, "note.gz", gzip.compress(SENTENCE.encode()))
    assert SENTENCE in parse_gzip(gz)["text"]
    tar = _write(tmp_path, "notes.tar", _tar({"note.txt": SENTENCE.encode()}))
    assert SENTENCE in parse_tar(tar)["text"]
    bz = _write(tmp_path, "note.bz2", __import__("bz2").compress(SENTENCE.encode()))
    assert SENTENCE in parse_bzip(bz)["text"]


def test_macbinary_text_and_clarisworks(tmp_path):
    text_path = _write(tmp_path, "note.bin", _macbinary(b"TEXT", SENTENCE.encode("mac_roman")))
    assert SENTENCE in parse_bin(text_path)["text"]
    cwk = b"\x00\x00\x00\x00BOBO" + SENTENCE.encode("mac_roman")
    works = _write(tmp_path, "works.bin", _macbinary(b"CWWP", cwk))
    assert SENTENCE in parse_bin(works)["text"]


def test_plain_bin_that_is_text(tmp_path):
    path = _write(tmp_path, "readme.bin", f"#\n# {SENTENCE}\n".encode())
    assert SENTENCE in parse_bin(path)["text"]


def test_hqx_reads_the_data_fork(tmp_path):
    path = _write(tmp_path, "note.hqx", _hqx(SENTENCE.encode("mac_roman")))
    assert SENTENCE in parse_hqx(path)["text"]


def test_sit_keeps_stored_text_and_drops_an_application(tmp_path):
    data = _sit([
        (0, b"TEXT", SENTENCE.encode("mac_roman")),
        (0, b"APPL", HIDDEN.encode("mac_roman")),
    ])
    text = parse_sit(_write(tmp_path, "notes.sit", data))["text"]
    assert SENTENCE in text
    assert HIDDEN not in text


def test_sit_does_not_return_a_compressed_fork(tmp_path):
    data = _sit([(13, b"TEXT", SENTENCE.encode("mac_roman"))])
    assert parse_sit(_write(tmp_path, "notes.sit", data))["text"] == ""


def test_sitx_is_recognized_and_not_expanded(tmp_path):
    path = _write(tmp_path, "notes.sitx", b"StuffIt!\n" + SENTENCE.encode())
    assert parse_sitx(path)["text"] == ""


def test_resource_fork_text(tmp_path):
    path = _write(tmp_path, "note.rsrc", _resource(SENTENCE.encode("mac_roman")))
    assert SENTENCE in parse_rsrc(path)["text"]


def test_an_application_resource_fork_stores_nothing(tmp_path):
    path = _write(tmp_path, "app.rsrc", _resource(SENTENCE.encode("mac_roman"), (b"MENU",)))
    assert parse_rsrc(path)["text"] == ""
    wrapped = _write(tmp_path, "app.bin", _macbinary(b"APPL", b"", _resource(HIDDEN.encode("mac_roman"))))
    assert parse_bin(wrapped)["text"] == ""


def test_archive_suffixes_are_registered():
    for suffix in (".zip", ".tar", ".gz", ".hqx", ".bin", ".sit", ".sea", ".sitx", ".rsrc"):
        assert suffix in PARSER_REGISTRY
