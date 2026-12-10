"""Bounded-memory sequential file reader with push-back support.

All archive parsing goes through :class:`Reader` so that neither declared
``filesize`` values nor large archives ever cause whole-file reads into
memory.  A small internal buffer is the only state.
"""

from __future__ import annotations

import os
from typing import BinaryIO


class Reader:
    """Sequential byte reader over a path or an existing binary file.

    ``pos`` is the logical offset of the next byte that will be handed out
    (i.e. offset inside the untrusted archive file).  ``unread`` pushes
    bytes back so a gzip member's trailing ``unused_data`` can be re-scanned
    for zero padding / the next segment magic.
    """

    def __init__(self, source: str | int | BinaryIO, *, buffer_size: int = 1 << 16):
        self._owns_fd = False
        if isinstance(source, str):
            self._fd = os.open(source, os.O_RDONLY)
            self._file = None
            self._owns_fd = True
        elif isinstance(source, int):
            self._fd = source
            self._file = None
        else:
            self._file = source
            self._fd = -1
        self._buffer_size = buffer_size
        self._buf = b""
        self.pos = 0

    def _raw_read(self, size: int) -> bytes:
        if self._file is not None:
            return self._file.read(size) or b""
        return os.read(self._fd, size)

    def read(self, n: int) -> bytes:
        """Return exactly ``n`` bytes unless EOF is reached (then short)."""
        if n < 0:
            raise ValueError("negative read")
        while len(self._buf) < n:
            chunk = self._raw_read(self._buffer_size)
            if not chunk:
                break
            self._buf += chunk
        out = self._buf[:n]
        self._buf = self._buf[n:]
        self.pos += len(out)
        return out

    def read_some(self, n: int) -> bytes:
        """Return up to ``n`` buffered/raw bytes (at least one at EOF)."""
        if not self._buf:
            self._buf = self._raw_read(self._buffer_size)
        if not self._buf:
            return b""
        out = self._buf[:n]
        self._buf = self._buf[n:]
        self.pos += len(out)
        return out

    def read_exact(self, n: int, *, what: str = "bytes") -> bytes:
        data = self.read(n)
        if len(data) != n:
            raise EOFError(f"short read for {what}: wanted {n}, got {len(data)} at offset {self.pos - len(data)}")
        return data

    def discard(self, n: int) -> int:
        """Skip up to ``n`` bytes; padding reads are allowed to be short."""
        remaining = n
        while remaining > 0:
            chunk = self.read(min(remaining, self._buffer_size))
            if not chunk:
                break
            remaining -= len(chunk)
        return n - remaining

    def unread(self, data: bytes) -> None:
        if data:
            self._buf = data + self._buf
            self.pos -= len(data)

    def close(self) -> None:
        if self._owns_fd and self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1

    def __enter__(self) -> "Reader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def copy_limited(
    reader: Reader,
    size: int,
    sink,
    *,
    chunk_size: int = 1 << 20,
    on_progress=None,
) -> int:
    """Copy exactly ``size`` bytes from ``reader`` to a writeable sink.

    Raises ``EOFError`` if the source ends before ``size`` bytes.  Memory
    use is one chunk regardless of the declared size.
    """
    written = 0
    while written < size:
        chunk = reader.read(min(chunk_size, size - written))
        if not chunk:
            raise EOFError(
                f"truncated body: declared {size} bytes, only {written} available "
                f"(body starts near offset {reader.pos - written})"
            )
        sink.write(chunk)
        written += len(chunk)
        if on_progress is not None:
            on_progress(written)
    return written
