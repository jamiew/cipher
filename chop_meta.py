"""Append iXML + cue/adtl RIFF chunks to a WAV that soundfile already wrote.

iXML carries a JSON-in-XML provenance blob (source song, stem, sample-accurate
timestamps, audio stats, etc.). cue+adtl chunks carry positional markers
(downbeats inside the sample) that Reaper/Ableton render as timeline cues.

Why a hand-rolled chunk appender: soundfile/libsndfile can't write these chunks,
and they're standard RIFF so it's ~80 lines of struct.pack."""

from __future__ import annotations

import json
import struct
from pathlib import Path


def _pad(b: bytes) -> bytes:
    """RIFF chunks pad to even byte boundary."""
    return b + b"\x00" if len(b) & 1 else b


def _build_ixml(meta: dict) -> bytes:
    """iXML chunk body. Spec says it's XML; we wrap a JSON payload inside <USER>."""
    payload = json.dumps(meta, separators=(",", ":"), ensure_ascii=True)
    payload = payload.replace("]]>", "]]]]><![CDATA[>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<BWFXML>"
        "<IXML_VERSION>1.5</IXML_VERSION>"
        "<USER><JSON><![CDATA[" + payload + "]]></JSON></USER>"
        "</BWFXML>"
    )
    body = xml.encode("utf-8")
    return _chunk(b"iXML", body)


def _chunk(fourcc: bytes, body: bytes) -> bytes:
    assert len(fourcc) == 4
    return fourcc + struct.pack("<I", len(body)) + _pad(body)


def _build_cue_and_adtl(cues: list[tuple[int, str]]) -> bytes:
    """cues: list of (sample_offset, label). Returns concatenated cue + LIST/adtl chunks."""
    if not cues:
        return b""
    cue_body = struct.pack("<I", len(cues))
    for i, (offset, _label) in enumerate(cues, start=1):
        # id, position(0), fccChunk='data', chunkStart=0, blockStart=0, sampleOffset
        cue_body += struct.pack("<II4sIII", i, 0, b"data", 0, 0, int(offset))
    cue_chunk = _chunk(b"cue ", cue_body)

    labl_body = b""
    for i, (_offset, label) in enumerate(cues, start=1):
        text = label.encode("utf-8") + b"\x00"
        labl_chunk_body = struct.pack("<I", i) + text
        labl_body += _chunk(b"labl", labl_chunk_body)
    list_body = b"adtl" + labl_body
    list_chunk = _chunk(b"LIST", list_body)
    return cue_chunk + list_chunk


def append_metadata(path: Path, meta: dict, cues: list[tuple[int, str]] | None = None) -> None:
    """Append iXML (and optionally cue+adtl) chunks to a finished WAV.
    Updates the outer RIFF size. Idempotent only by truncating/re-appending — callers
    should write once at the end."""
    cues = cues or []
    raw = path.read_bytes()
    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise ValueError(f"not a RIFF/WAVE file: {path}")

    extra = _build_ixml(meta) + _build_cue_and_adtl(cues)
    if not extra:
        return

    new_payload = raw[8:] + extra  # payload starts after RIFF<size>
    new_size = len(new_payload)
    out = b"RIFF" + struct.pack("<I", new_size) + new_payload
    path.write_bytes(out)


def read_ixml_json(path: Path) -> dict | None:
    """Inverse — pull our JSON blob back out of an iXML chunk. Useful for tests."""
    raw = path.read_bytes()
    if raw[:4] != b"RIFF":
        return None
    pos = 12
    while pos + 8 <= len(raw):
        fcc = raw[pos:pos + 4]
        size = struct.unpack("<I", raw[pos + 4:pos + 8])[0]
        body = raw[pos + 8:pos + 8 + size]
        pos += 8 + size + (size & 1)
        if fcc == b"iXML":
            text = body.decode("utf-8", errors="replace")
            i = text.find("<![CDATA[")
            j = text.rfind("]]>")
            if i >= 0 and j > i:
                try:
                    return json.loads(text[i + 9:j])
                except Exception:
                    return None
    return None
