"""Minimal streaming ``multipart/form-data`` parser.

Only the shapes the workbench needs are supported: one file part (streamed
to a spool file) plus a few small text fields.  The request body is read
under its ``Content-Length`` budget and file bytes are copied in chunks,
so a large upload never enters memory.
"""

from __future__ import annotations

import os
import re
import uuid
from typing import BinaryIO


class LimitedPushbackReader:
    def __init__(self, rfile: BinaryIO, content_length: int):
        self.rf = rfile
        self.remaining = content_length
        self.buf = b""

    def read(self, n: int) -> bytes:
        if self.remaining <= 0:
            return b""
        n = min(n, self.remaining)
        if self.buf:
            data = self.buf[:n]
            self.buf = self.buf[len(data):]
            if len(data) < n:
                more = self.rf.read(n - len(data)) or b""
                data += more
        else:
            data = self.rf.read(n) or b""
        self.remaining -= len(data)
        return data

    def readline(self, limit: int = 65536) -> bytes:
        line = b""
        while len(line) < limit:
            ch = self.read(1)
            if not ch:
                break
            line += ch
            if ch == b"\n":
                break
        return line

    def unread(self, data: bytes) -> None:
        if data:
            self.buf = data + self.buf
            self.remaining += len(data)


def _parse_disposition(line: bytes | str) -> dict[str, str]:
    text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else line
    params: dict[str, str] = {}
    for match in re.finditer(r'(\w+)\s*=\s*"([^"]*)"', text):
        params[match.group(1).lower()] = match.group(2)
    return params


def _copy_until_boundary(
    reader: LimitedPushbackReader,
    sink,
    delimiter: bytes,
    *,
    chunk_size: int = 1 << 16,
) -> bytes:
    """Copy body bytes to ``sink`` until ``CRLF + boundary``.

    The delimiter itself is not written.  Bytes following the delimiter are
    returned; the caller pushes them back / consumes the boundary line.
    """
    carry = b""
    while True:
        chunk = reader.read(chunk_size)
        if not chunk:
            sink.write(carry)
            return b""
        data = carry + chunk
        idx = data.find(delimiter)
        if idx >= 0:
            sink.write(data[:idx])
            return data[idx + len(delimiter):]
        keep = min(len(data), len(delimiter) - 1)
        sink.write(data[: len(data) - keep])
        carry = data[len(data) - keep:]


def _read_text_field(reader: LimitedPushbackReader, delimiter: bytes) -> str:
    pieces: list[bytes] = []

    class _Collector:
        def write(self, data: bytes) -> int:
            pieces.append(data)
            return len(data)

    tail = _copy_until_boundary(reader, _Collector(), delimiter)
    if tail:
        reader.unread(tail)
    reader.readline()  # remainder of the boundary line
    return b"".join(pieces).decode("utf-8", errors="replace")


def parse_multipart_upload(
    rfile: BinaryIO,
    content_length: int,
    boundary: str,
    spool_dir: str,
) -> tuple[str, str | None, dict[str, str], int]:
    """Parse a multipart upload containing a file part.

    Returns ``(spool_path, filename, text_fields, file_size)``.
    """
    os.makedirs(spool_dir, exist_ok=True)
    reader = LimitedPushbackReader(rfile, content_length)
    delim = b"--" + boundary.encode("ascii")
    part_delim = b"\r\n" + delim

    first = reader.readline()
    if not first.startswith(delim):
        raise ValueError("invalid multipart body: missing boundary start")

    spool_path = os.path.join(spool_dir, f"upload-{uuid.uuid4().hex}.bin")
    filename: str | None = None
    fields: dict[str, str] = {}
    file_size = 0
    found_file = False

    try:
        while True:
            header_block: list[bytes] = []
            while True:
                line = reader.readline()
                if not line or line in (b"\r\n", b"\n"):
                    break
                header_block.append(line.rstrip(b"\r\n"))
            if not header_block:
                break
            headers: dict[str, str] = {}
            for hl in header_block:
                if b":" in hl:
                    k, v = hl.split(b":", 1)
                    headers[k.decode("ascii", errors="replace").strip().lower()] = (
                        v.decode("utf-8", errors="replace").strip()
                    )
            params = _parse_disposition(headers.get("content-disposition", ""))
            name = params.get("name", "")
            part_filename = params.get("filename")

            if part_filename is not None:
                filename = os.path.basename(part_filename) or "upload.cpio"
                found_file = True
                with open(spool_path, "wb") as out:
                    tail = _copy_until_boundary(reader, out, part_delim)
                    file_size = out.tell()
                if tail:
                    reader.unread(tail)
                reader.readline()  # rest of boundary line (e.g. "--\r\n")
            else:
                fields[name] = _read_text_field(reader, part_delim)

            # A closing boundary "--" ends the multipart message.
            # The line consumed after the part starts with either CRLF
            # (next part) or "--" (close); peek via the reader's buffer is
            # not available, so rely on the next header read returning the
            # closing line which is not a header -> loop ends.
            if reader.remaining <= 0 and not reader.buf:
                break
    except Exception:
        if not found_file and os.path.exists(spool_path):
            try:
                os.unlink(spool_path)
            except OSError:
                pass
        raise

    if not found_file:
        if os.path.exists(spool_path):
            os.unlink(spool_path)
        raise ValueError("multipart upload contains no file part")
    return spool_path, filename, fields, file_size
