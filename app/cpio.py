"""newc (``070701``) CPIO format helpers and a streaming writer.

Only the subset required by this workbench is implemented:

* 110-byte ASCII-hex headers (magic ``070701`` + 13 x 8-hex fields),
* NUL-terminated names whose header+name section is padded to 4 bytes,
* file bodies followed by 4-byte alignment padding,
* the ``TRAILER!!!`` terminator entry.

The writer emits one compacted, uncompressed single segment.  It never
holds a whole file body in memory: bodies are copied from blob files in
fixed-size chunks.
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from typing import BinaryIO, Iterable

MAGIC = b"070701"
TRAILER_NAME = b"TRAILER!!!"
HEADER_SIZE = 110
FIELD_COUNT = 13
FIELD_WIDTH = 8

# Header field order after the 6-byte magic.
FIELD_NAMES = (
    "ino",
    "mode",
    "uid",
    "gid",
    "nlink",
    "mtime",
    "filesize",
    "devmajor",
    "devminor",
    "rdevmajor",
    "rdevminor",
    "namesize",
    "check",
)

TYPE_DIR = "dir"
TYPE_REG = "regular"
TYPE_SYMLINK = "symlink"
ACCEPTED_TYPES = (TYPE_DIR, TYPE_REG, TYPE_SYMLINK)

TYPE_BY_MODE = {
    stat.S_IFDIR: TYPE_DIR,
    stat.S_IFREG: TYPE_REG,
    stat.S_IFLNK: TYPE_SYMLINK,
}


class CpioFormatError(Exception):
    """Low-level format failure; the segment layer annotates location."""

    def __init__(self, code: str, reason: str, *, field: str | None = None):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.field = field


def align4(value: int) -> int:
    return (value + 3) & ~3


def type_of_mode(mode: int) -> str | None:
    return TYPE_BY_MODE.get(mode & 0o170000)


def normalize_path(raw: str) -> str:
    """Normalize a CPIO entry name.

    Leading ``/`` and repeated leading ``./`` prefixes are removed.  The
    result is a root-relative, ``/``-separated path with empty components
    collapsed.  Any ``..`` component is rejected by the caller as a
    path-escape violation.
    """
    p = raw
    # Strip any number of leading '/' (absolute root prefix).
    while p.startswith("/"):
        p = p[1:]
    # Strip leading './' repeatedly (covers '././foo' and './foo').
    while p.startswith("./"):
        p = p[2:]
    if p in ("", "."):
        return ""
    parts: list[str] = []
    for part in p.split("/"):
        if part == "" or part == ".":
            continue
        if part == "..":
            raise ValueError("path contains a '..' component that escapes the archive root")
        parts.append(part)
    return "/".join(parts)


def decode_name(name_bytes: bytes) -> str:
    """Decode a NUL-terminated CPIO name field."""
    if name_bytes.endswith(b"\x00"):
        name_bytes = name_bytes[:-1]
    return name_bytes.decode("utf-8", errors="replace")


def encode_name(path: str) -> bytes:
    return path.encode("utf-8", errors="surrogatepass") + b"\x00"


def build_header(
    *,
    ino: int,
    mode: int,
    uid: int,
    gid: int,
    nlink: int,
    mtime: int,
    filesize: int,
    devmajor: int = 0,
    devminor: int = 0,
    rdevmajor: int = 0,
    rdevminor: int = 0,
    namesize: int,
    check: int = 0,
) -> bytes:
    values = (
        ino, mode, uid, gid, nlink, mtime, filesize,
        devmajor, devminor, rdevmajor, rdevminor, namesize, check,
    )
    out = bytearray(MAGIC)
    for value in values:
        if value < 0 or value > 0xFFFFFFFF:
            raise ValueError(f"newc field out of 32-bit range: {value}")
        out += f"{value:08x}".encode("ascii")
    if len(out) != HEADER_SIZE:
        raise AssertionError(f"header length {len(out)} != {HEADER_SIZE}")
    return bytes(out)


def parse_header(header: bytes) -> dict[str, int]:
    """Parse and validate a 110-byte newc header.

    Raises :class:`CpioFormatError` for a bad magic or non-hex fields.
    """
    if len(header) != HEADER_SIZE:
        raise CpioFormatError(
            "truncated_header",
            f"header is {len(header)} bytes, expected {HEADER_SIZE}",
        )
    if header[:6] != MAGIC:
        hexed = header[:16].hex(" ")
        raise CpioFormatError(
            "bad_magic",
            f"bad CPIO magic: expected {MAGIC.decode()}, got bytes {hexed}…",
        )
    fields: dict[str, int] = {}
    for i, name in enumerate(FIELD_NAMES):
        raw = header[6 + i * FIELD_WIDTH: 6 + (i + 1) * FIELD_WIDTH]
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError as exc:
            raise CpioFormatError(
                "non_hex_header",
                f"header field {name} is not ASCII hex: {raw.hex(' ')}",
                field=name,
            ) from exc
        if any(c not in "0123456789abcdefABCDEF" for c in text):
            raise CpioFormatError(
                "non_hex_header",
                f"header field {name}={text!r} is not an 8-digit hexadecimal value",
                field=name,
            )
        fields[name] = int(text, 16)
    return fields


@dataclass
class OutputEntry:
    """One entry to serialize into the compacted image."""

    path: str
    mode: int
    uid: int = 0
    gid: int = 0
    mtime: int = 0
    ino: int = 1
    nlink: int = 1
    devmajor: int = 0
    devminor: int = 0
    rdevmajor: int = 0
    rdevminor: int = 0
    # Body source: either an openable blob path or inline bytes.
    blob_path: str | None = None
    body: bytes | None = None
    body_size: int = 0

    def data_length(self) -> int:
        if self.body is not None:
            return len(self.body)
        return self.body_size


def entry_wire_size(entry: OutputEntry) -> int:
    """Total on-wire size (header + aligned name + aligned body)."""
    name = encode_name(entry.path)
    name_section = align4(HEADER_SIZE + len(name))
    return name_section + align4(entry.data_length())


def write_entry(out: BinaryIO, entry: OutputEntry, *, body_reader=None) -> int:
    """Write one newc entry to ``out``; return bytes written.

    ``body_reader(size) -> file-like|bytes`` may supply the body without
    loading it all; if ``entry.blob_path`` is set the blob file is streamed
    in chunks.
    """
    name = encode_name(entry.path)
    header = build_header(
        ino=entry.ino,
        mode=entry.mode,
        uid=entry.uid,
        gid=entry.gid,
        nlink=entry.nlink,
        mtime=entry.mtime,
        filesize=entry.data_length(),
        devmajor=entry.devmajor,
        devminor=entry.devminor,
        rdevmajor=entry.rdevmajor,
        rdevminor=entry.rdevminor,
        namesize=len(name),
    )
    written = 0
    out.write(header)
    written += len(header)
    out.write(name)
    written += len(name)
    name_pad = align4(HEADER_SIZE + len(name)) - (HEADER_SIZE + len(name))
    if name_pad:
        out.write(b"\x00" * name_pad)
        written += name_pad

    size = entry.data_length()
    if size:
        if entry.body is not None:
            out.write(entry.body)
        elif entry.blob_path is not None:
            with open(entry.blob_path, "rb") as bf:
                remaining = size
                while remaining > 0:
                    chunk = bf.read(min(1 << 20, remaining))
                    if not chunk:
                        raise IOError(
                            f"blob {entry.blob_path} shorter than declared {size} "
                            f"for {entry.path!r}"
                        )
                    out.write(chunk)
                    remaining -= len(chunk)
        elif body_reader is not None:
            src = body_reader(size)
            if isinstance(src, (bytes, bytearray)):
                out.write(bytes(src))
            else:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
        written += size
        body_pad = align4(size) - size
        if body_pad:
            out.write(b"\x00" * body_pad)
            written += body_pad
    return written


def write_trailer(out: BinaryIO) -> int:
    name = TRAILER_NAME + b"\x00"
    header = build_header(
        ino=0, mode=0, uid=0, gid=0, nlink=1, mtime=0,
        filesize=0, namesize=len(name), check=0,
    )
    out.write(header)
    out.write(name)
    pad = align4(HEADER_SIZE + len(name)) - (HEADER_SIZE + len(name))
    if pad:
        out.write(b"\x00" * pad)
    return HEADER_SIZE + len(name) + pad


def compact_size(entries: Iterable[OutputEntry]) -> int:
    total = sum(entry_wire_size(e) for e in entries)
    total += entry_wire_size(OutputEntry(path="TRAILER!!!", mode=0))
    return total


def sha256_file(path: str, *, chunk_size: int = 1 << 20) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size
