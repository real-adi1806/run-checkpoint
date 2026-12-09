"""Is this file whole? Format-aware completeness checks, standard library only.

Each checker walks the file's own structure and reports whether it reached the
format's end marker (PNG IEND, JPEG EOI, GIF trailer, MP4 box sizes, ...). A file
cut short by a kill or a power cut fails here even though it exists and has bytes.

Formats with no end marker (plain text, CSV, unknown binaries) can only be checked
for being non-empty; for those the hash recorded at completion is the real guard.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import struct
import zipfile
import zlib
from typing import NamedTuple, Optional

_CHUNK = 1 << 16


class Verdict(NamedTuple):
    ok: bool
    kind: str
    reason: str


def _ok(kind: str, reason: str = "complete") -> Verdict:
    return Verdict(True, kind, reason)


def _bad(kind: str, reason: str) -> Verdict:
    return Verdict(False, kind, reason)


_BY_EXTENSION = {
    ".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif", ".webp": "webp", ".wav": "wav",
    ".avi": "avi", ".mp4": "mp4", ".m4v": "mp4", ".m4a": "mp4", ".mov": "mp4", ".3gp": "mp4",
    ".heic": "heif", ".heif": "heif", ".avif": "heif", ".pdf": "pdf", ".zip": "zip", ".docx": "zip",
    ".xlsx": "zip", ".pptx": "zip", ".npz": "zip", ".epub": "zip", ".whl": "zip", ".jar": "zip",
    ".gz": "gzip", ".tgz": "gzip", ".json": "json", ".jsonl": "jsonl", ".ndjson": "jsonl",
    ".mkv": "mkv", ".mka": "mkv", ".mk3d": "mkv", ".webm": "webm", ".caf": "caf",
}

_EBML_MAGIC = b"\x1a\x45\xdf\xa3"
_CAF_MAGIC = b"caff\x00\x01\x00\x00"  # 'caff', version 1, flags 0


def sniff(path: str, head: bytes) -> str:
    """Guess the format from magic bytes, then from the extension for text formats."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and len(head) >= 12:
        return {b"WEBP": "webp", b"WAVE": "wav", b"AVI ": "avi"}.get(head[8:12], "riff")
    if len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip"):
        return "mp4"
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip"
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    if head.startswith(_EBML_MAGIC):
        return "mkv"
    if head.startswith(_CAF_MAGIC):
        return "caf"
    if head.startswith(b"fLaC"):
        return "flac"  # known, so a FLAC named .caf or .wav is not taken for a cut file; no end marker
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jsonl", ".ndjson"):
        return "jsonl"
    if ext == ".json":
        return "json"
    return "unknown"


def check_file(path: str, allow_empty: bool = False) -> Verdict:
    """Return Verdict(ok, kind, reason) for one file."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return _bad("missing", "file does not exist")
    if size == 0:
        return Verdict(allow_empty, "empty", "file is empty")
    if os.path.isdir(path):
        return _bad("folder", "is a folder, not a file")
    with open(path, "rb") as f:
        head = f.read(16)
    kind = sniff(path, head)
    expected = _BY_EXTENSION.get(os.path.splitext(path)[1].lower())
    if kind in ("unknown", "riff") and expected and expected not in ("json", "jsonl"):
        return _bad(expected, f"does not start like a {expected} file (cut short, or not that format)")
    checker = _CHECKERS.get(kind)
    if checker is None:
        return _ok(kind, "no end marker for this format; hash only")
    try:
        with open(path, "rb") as f:
            return checker(f, size)
    except EOFError:
        return _bad(kind, "file ends inside a block (cut short)")
    except (struct.error, ValueError, OSError, zlib.error) as exc:
        return _bad(kind, f"could not parse: {exc}")


def _read_exact(f, n: int) -> bytes:
    data = f.read(n)
    if len(data) != n:
        raise EOFError("file ends inside a structure")
    return data


def _png(f, size: int) -> Verdict:
    f.seek(8)
    while True:
        header = f.read(8)
        if len(header) < 8:
            return _bad("png", "PNG ends before the IEND chunk (cut short)")
        length, ctype = struct.unpack(">I4s", header)
        crc = zlib.crc32(ctype)
        left = length
        while left:
            piece = f.read(min(left, _CHUNK))
            if not piece:
                return _bad("png", f"PNG ends inside a {ctype.decode('latin-1')} chunk (cut short)")
            crc = zlib.crc32(piece, crc)
            left -= len(piece)
        stored = f.read(4)
        if len(stored) < 4:
            return _bad("png", "PNG ends before a chunk checksum (cut short)")
        if struct.unpack(">I", stored)[0] != crc & 0xFFFFFFFF:
            return _bad("png", f"PNG {ctype.decode('latin-1')} chunk checksum is wrong")
        if ctype == b"IEND":
            return _ok("png")


def _jpeg(f, size: int) -> Verdict:
    data = f.read()
    pos = 2
    n = len(data)
    while pos < n:
        if data[pos] != 0xFF:
            return _bad("jpeg", "JPEG marker structure is broken")
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            return _ok("jpeg")
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos:pos + 2])[0]
        pos += seg_len
        if marker == 0xDA:  # start of scan: skip entropy-coded data to the next real marker
            while True:
                pos = data.find(b"\xff", pos)
                if pos < 0 or pos + 1 >= n:
                    return _bad("jpeg", "JPEG ends inside image data, no end marker (cut short)")
                nxt = data[pos + 1]
                if nxt == 0x00 or 0xD0 <= nxt <= 0xD7 or nxt == 0xFF:
                    pos += 1 if nxt == 0xFF else 2
                    continue
                break
    return _bad("jpeg", "JPEG has no end-of-image marker (cut short)")


def _gif(f, size: int) -> Verdict:
    _read_exact(f, 6)
    lsd = _read_exact(f, 7)
    if lsd[4] & 0x80:
        _read_exact(f, 3 * (2 << (lsd[4] & 0x07)))

    def skip_sub_blocks() -> None:
        while True:
            n = _read_exact(f, 1)[0]
            if n == 0:
                return
            _read_exact(f, n)

    while True:
        b = f.read(1)
        if not b:
            return _bad("gif", "GIF ends before the trailer byte (cut short)")
        if b == b"\x3b":
            return _ok("gif")
        if b == b"\x21":
            _read_exact(f, 1)
            skip_sub_blocks()
        elif b == b"\x2c":
            desc = _read_exact(f, 9)
            if desc[8] & 0x80:
                _read_exact(f, 3 * (2 << (desc[8] & 0x07)))
            _read_exact(f, 1)
            skip_sub_blocks()
        else:
            return _bad("gif", "GIF block structure is broken")


def _riff(f, size: int) -> Verdict:
    head = _read_exact(f, 12)
    kind = {b"WEBP": "webp", b"WAVE": "wav", b"AVI ": "avi"}.get(head[8:12], "riff")
    declared = struct.unpack("<I", head[4:8])[0]
    if declared in (0, 0xFFFFFFFF):
        return _bad(kind, "RIFF size field was never filled in (writer did not finish)")
    if declared + 8 > size:
        return _bad(kind, f"RIFF header says {declared + 8} bytes, file has {size} (cut short)")
    return _ok(kind)


_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1", b"avif", b"avis"}


def _mp4(f, size: int) -> Verdict:
    f.seek(4)
    first = f.read(8)
    kind = "heif" if first[:4] == b"ftyp" and first[4:8] in _HEIF_BRANDS else "mp4"
    needed = b"meta" if kind == "heif" else b"moov"
    pos = 0
    seen = set()
    while pos < size:
        f.seek(pos)
        header = f.read(8)
        if len(header) < 8:
            return _bad(kind, "file ends inside a box header (cut short)")
        box_size, box_type = struct.unpack(">I4s", header)
        if box_size == 1:
            box_size = struct.unpack(">Q", _read_exact(f, 8))[0]
        elif box_size == 0:
            box_size = size - pos
        if box_size < 8:
            return _bad(kind, "box size is invalid")
        seen.add(box_type)
        if pos + box_size > size:
            return _bad(kind, f"{box_type.decode('latin-1')} box runs past the end of the file (cut short)")
        pos += box_size
    if needed not in seen:
        return _bad(kind, f"no {needed.decode()} box (writer did not finish; file will not open)")
    if kind == "mp4":
        end = _max_chunk_offset(f, size)
        if end is not None and end >= size:
            return _bad(kind, f"sample table points to byte {end}, file has {size} (media data cut off)")
    elif b"mdat" not in seen and not _has_box(f, size, b"idat"):
        return _bad(kind, "no mdat box: image data missing (cut short)")
    return _ok(kind)


_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"meta", b"udta"}


def _boxes(f, start: int, end: int):
    """Yield (type, payload_start, box_end) for boxes between start and end, descending into containers."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        box_size, box_type = struct.unpack(">I4s", f.read(8))
        header = 8
        if box_size == 1:
            box_size = struct.unpack(">Q", f.read(8))[0]
            header = 16
        elif box_size == 0:
            box_size = end - pos
        if box_size < header or pos + box_size > end:
            return
        yield box_type, pos + header, pos + box_size
        if box_type in _CONTAINERS:
            inner = pos + header + (4 if box_type == b"meta" else 0)
            yield from _boxes(f, inner, pos + box_size)
        pos += box_size


def _has_box(f, size: int, wanted: bytes) -> bool:
    return any(t == wanted for t, _, _ in _boxes(f, 0, size))


def _max_chunk_offset(f, size: int):
    """Largest stco/co64 chunk offset in the file, or None if there is no sample table."""
    best = None
    for box_type, payload, box_end in _boxes(f, 0, size):
        if box_type not in (b"stco", b"co64"):
            continue
        f.seek(payload + 4)
        count = struct.unpack(">I", f.read(4))[0]
        width = 4 if box_type == b"stco" else 8
        raw = f.read(min(count * width, box_end - payload - 8))
        fmt = ">%d%s" % (len(raw) // width, "I" if width == 4 else "Q")
        offsets = struct.unpack(fmt, raw[: len(raw) // width * width])
        if offsets:
            best = max(best or 0, max(offsets))
    return best


def _pdf(f, size: int) -> Verdict:
    f.seek(max(0, size - 2048))
    tail = f.read()
    cut = _bad("pdf", "PDF has no %%EOF marker (cut short)")
    at = tail.rfind(b"%%EOF")
    if at < 0:
        return cut
    if tail[at + 5:].strip(b" \t\r\n\x00"):  # bytes after the last %%EOF: an early %%EOF, then a cut
        return cut
    f.seek(0)
    head = f.read(1024)
    if b"/Linearized" in head:  # a linearized PDF states its own full length
        found = re.search(rb"/L\s+(\d+)", head)
        if found and size < int(found.group(1)):  # longer is fine: an update may be appended
            return _bad("pdf", "PDF is shorter than its own /L length (cut short)")
    return _ok("pdf")


def _zip(f, size: int) -> Verdict:
    try:
        with zipfile.ZipFile(f) as z:
            z.infolist()
    except zipfile.BadZipFile as exc:
        return _bad("zip", f"zip central directory missing or broken ({exc})")
    return _ok("zip")


def _gzip(f, size: int) -> Verdict:
    try:
        with gzip.GzipFile(fileobj=f) as g:
            while g.read(_CHUNK):
                pass
    except EOFError:
        return _bad("gzip", "gzip stream ends early (cut short)")
    except gzip.BadGzipFile as exc:
        return _bad("gzip", f"gzip data is broken ({exc})")
    return _ok("gzip")


def _parse_problem(raw: bytes) -> Optional[str]:
    """None if raw parses as JSON; 'cut' if it fails only at the very end; else 'broken'.

    Any prefix of valid JSON fails exactly at the end of the input, so an error
    earlier than that means the text was never strict JSON (comments, trailing
    commas), not that it was cut short.
    """
    try:
        json.loads(raw)  # bytes: json detects UTF-8/16/32 and a byte-order mark itself
        return None
    except UnicodeDecodeError:
        return "broken"
    except json.JSONDecodeError as exc:
        at_end = exc.pos >= len(exc.doc.rstrip()) or exc.msg.startswith("Unterminated string")
        return "cut" if at_end else "broken"


def _json(f, size: int) -> Verdict:
    problem = _parse_problem(f.read())
    if problem == "cut":
        return _bad("json", "JSON stops mid-value (cut short)")
    if problem == "broken":
        return _ok("json", "whole, but not strict JSON (comments, trailing commas or encoding)")
    return _ok("json")


def _jsonl(f, size: int) -> Verdict:
    lines = [ln for ln in f.read().split(b"\n") if ln.strip()]
    if lines and _parse_problem(lines[-1]) == "cut":
        return _bad("jsonl", f"last line ({len(lines)}) stops mid-value (cut short)")
    broken = sum(_parse_problem(ln) is not None for ln in lines[:-1])
    if broken:
        return _ok("jsonl", f"whole, but {broken} line(s) are not strict JSON")
    return _ok("jsonl")


def _caf(f, size: int) -> Verdict:
    """Core Audio Format: chunks with 64-bit sizes, each of which must fit in the file.

    A data chunk of size -1 runs to the end of the file. Apple ships whole files
    written that way, so a cut inside such a data chunk cannot be seen here.
    """
    pos = 8
    seen = set()
    open_ended = False
    while pos < size:
        f.seek(pos)
        ctype, length = struct.unpack(">4sq", _read_exact(f, 12))
        name = ctype.decode("latin-1")
        seen.add(ctype)
        if length == -1 and ctype == b"data":
            open_ended = True
            break
        if length < 0:
            return _bad("caf", f"{name} chunk size is invalid")
        if pos + 12 + length > size:
            return _bad("caf", f"{name} chunk runs past the end of the file (cut short)")
        pos += 12 + length
        if length % 2 and pos < size:
            f.seek(pos)
            if f.read(1) == b"\x00":  # some writers pad odd chunks to even length, as RIFF does
                pos += 1
    if b"desc" not in seen or b"data" not in seen:
        return _bad("caf", "no desc or data chunk (writer did not finish)")
    if open_ended:
        return _ok("caf", "data chunk has no size, so a cut inside it cannot be seen; hash only")
    return _ok("caf")


# Matroska and WebM: EBML elements, each an ID, a size, then the body.
_EBML_ID, _SEGMENT, _CLUSTER, _DOCTYPE = 0x1A45DFA3, 0x18538067, 0x1F43B675, 0x4282
_MKV_NAMES = {
    _EBML_ID: "EBML header", _SEGMENT: "Segment", _CLUSTER: "Cluster", 0x114D9B74: "SeekHead",
    0x1549A966: "Info", 0x1654AE6B: "Tracks", 0x1C53BB6B: "Cues", 0x1043A770: "Chapters",
    0x1254C367: "Tags", 0x1941A469: "Attachments", 0xEC: "Void", 0xBF: "CRC-32",
}
# Elements that sit directly inside a Segment. Meeting one ends a Cluster of unknown size.
_SEGMENT_CHILDREN = {_CLUSTER, 0x114D9B74, 0x1549A966, 0x1654AE6B, 0x1C53BB6B, 0x1043A770,
                     0x1254C367, 0x1941A469}
_BLOCKS = {0xA3, 0xA0, 0xAF}  # SimpleBlock, BlockGroup, EncryptedBlock


def _ebml_element(f, pos: int):
    """Read the element header at pos: (id, body size or None if unknown, header length)."""
    f.seek(pos)
    first = _read_exact(f, 1)[0]
    id_len = 9 - first.bit_length() if first else 9
    if id_len > 4:
        raise ValueError("not an EBML element ID")
    eid = int.from_bytes(bytes([first]) + _read_exact(f, id_len - 1), "big")
    lead = _read_exact(f, 1)[0]
    size_len = 9 - lead.bit_length() if lead else 9
    if size_len > 8:
        raise ValueError("not an EBML element size")
    value = int.from_bytes(bytes([lead & (0xFF >> size_len)]) + _read_exact(f, size_len - 1), "big")
    unknown = value == (1 << (7 * size_len)) - 1  # every size bit set: the writer did not know the size
    return eid, None if unknown else value, id_len + size_len


def _mkv_name(eid: int) -> str:
    return _MKV_NAMES.get(eid, f"element 0x{eid:X}")


class _Broken(Exception):
    """A structural problem in the file; the message is the reason shown to the user."""


def _matroska(f, size: int) -> Verdict:
    kind = "mkv"
    try:
        _, length, head = _ebml_element(f, 0)
        if _ebml_doctype(f, head, length or 0) == b"webm":
            kind = "webm"
        _mkv_walk(f, size)
    except EOFError:
        return _bad(kind, "file ends inside an element (cut short)")
    except _Broken as exc:
        return _bad(kind, str(exc))
    except ValueError as exc:
        return _bad(kind, f"could not parse: {exc}")
    return _ok(kind)


def _ebml_doctype(f, start: int, length: int) -> bytes:
    pos, end = start, start + length
    while pos < end:
        eid, n, head = _ebml_element(f, pos)
        if n is None:
            raise ValueError("EBML header element of unknown size")
        if eid == _DOCTYPE:
            return _read_exact(f, n).rstrip(b"\x00")
        pos += head + n
    return b""


def _mkv_walk(f, size: int) -> None:
    """Top level: an EBML header, then a Segment (possibly several, chained)."""
    pos, segments = 0, 0
    while pos < size:
        if segments:
            f.seek(pos)
            if f.read(4) != _EBML_MAGIC:
                return  # bytes after a whole Segment that do not start a new one: not ours to judge
        eid, length, head = _ebml_element(f, pos)
        if eid not in (_EBML_ID, _SEGMENT):
            raise _Broken(f"unexpected {_mkv_name(eid)} at the top level")
        if length is None:
            if eid != _SEGMENT:
                raise _Broken("EBML header has unknown size")
            pos = _mkv_segment(f, pos + head, size, live=True)
        else:
            end = pos + head + length
            if end > size:
                raise _Broken(f"{_mkv_name(eid)} says {end} bytes, file has {size} (cut short)")
            if eid == _SEGMENT:
                _mkv_segment(f, pos + head, end, live=False)
            pos = end
        segments += eid == _SEGMENT
    if not segments:
        raise _Broken("no Segment after the EBML header (writer did not finish)")


def _mkv_segment(f, pos: int, end: int, live: bool) -> int:
    """Walk the elements in a Segment and return where it ends.

    live: the Segment has unknown size (a live writer, or one killed before it went
    back to fill the size in), so it runs to the end of the file and every element
    in it must be whole up to the last byte. A cut exactly between two elements
    still looks whole.
    """
    clusters = 0
    while pos < end:
        eid, length, head = _ebml_element(f, pos)
        if live and eid == _EBML_ID:
            break  # a chained Segment starts here
        clusters += eid == _CLUSTER
        if length is None:
            if eid != _CLUSTER:
                raise _Broken(f"{_mkv_name(eid)} has unknown size")
            pos = _mkv_live_cluster(f, pos + head, end)
            continue
        if pos + head + length > end:
            where = "the file (cut short)" if live else "its Segment"
            raise _Broken(f"{_mkv_name(eid)} runs past the end of {where}")
        pos += head + length
    if live and not clusters:
        raise _Broken("no Cluster: the writer stopped before any media data")
    return pos


def _mkv_live_cluster(f, pos: int, end: int) -> int:
    """Walk a Cluster of unknown size and return where it ends: at the next Segment-level element."""
    blocks = 0
    while pos < end:
        eid, length, head = _ebml_element(f, pos)
        if eid in _SEGMENT_CHILDREN or eid == _EBML_ID:
            return pos
        if length is None:
            raise _Broken(f"{_mkv_name(eid)} of unknown size inside a Cluster")
        if pos + head + length > end:
            raise _Broken("a block runs past the end of the file (cut short)")
        blocks += eid in _BLOCKS
        pos += head + length
    if not blocks:
        raise _Broken("the last Cluster has no blocks (cut short)")
    return pos


_CHECKERS = {
    "png": _png, "jpeg": _jpeg, "gif": _gif, "webp": _riff, "wav": _riff, "avi": _riff,
    "riff": _riff, "mp4": _mp4, "pdf": _pdf, "zip": _zip, "gzip": _gzip,
    "json": _json, "jsonl": _jsonl, "mkv": _matroska, "caf": _caf,
}

SUPPORTED = tuple(sorted((set(_CHECKERS) - {"riff"}) | {"heif", "webm"}))
