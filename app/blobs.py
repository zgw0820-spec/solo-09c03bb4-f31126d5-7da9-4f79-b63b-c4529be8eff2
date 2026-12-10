"""Content-addressed on-disk blob store.

File bodies (regular-file data and symlink targets) are spooled to disk
while parsing, hashed once, and referenced by SHA-256.  This keeps parser
memory bounded and lets every version share identical bodies.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass

from .reader import Reader, copy_limited


@dataclass(frozen=True)
class BlobRef:
    sha256: str
    size: int
    path: str

    def to_dict(self) -> dict:
        return {"sha256": self.sha256, "size": self.size}


class BlobStore:
    def __init__(self, root: str):
        self.root = root
        self.blobs_dir = os.path.join(root, "blobs")
        self.tmp_dir = os.path.join(root, "tmp")
        os.makedirs(self.blobs_dir, exist_ok=True)
        os.makedirs(self.tmp_dir, exist_ok=True)

    def blob_path(self, sha: str) -> str:
        return os.path.join(self.blobs_dir, sha)

    def has(self, sha: str) -> bool:
        return os.path.exists(self.blob_path(sha))

    def store_stream(self, reader: Reader, size: int) -> BlobRef:
        """Copy exactly ``size`` bytes from ``reader`` into the store."""
        digest = hashlib.sha256()
        fd, tmp_name = tempfile.mkstemp(
            prefix="blob-", dir=self.tmp_dir, suffix=".part"
        )
        written = 0
        try:
            with os.fdopen(fd, "wb") as sink:
                while written < size:
                    chunk = reader.read(min(1 << 20, size - written))
                    if not chunk:
                        raise EOFError(
                            f"truncated body: declared {size}, read {written} "
                            f"(offset ~{reader.pos - written})"
                        )
                    digest.update(chunk)
                    sink.write(chunk)
                    written += len(chunk)
                sink.flush()
                os.fsync(sink.fileno())
            sha = digest.hexdigest()
            final = self.blob_path(sha)
            if os.path.exists(final):
                os.unlink(tmp_name)
            else:
                os.replace(tmp_name, final)
            return BlobRef(sha256=sha, size=written, path=final)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def store_bytes(self, data: bytes) -> BlobRef:
        sha = hashlib.sha256(data).hexdigest()
        final = self.blob_path(sha)
        if not os.path.exists(final):
            fd, tmp_name = tempfile.mkstemp(
                prefix="blob-", dir=self.tmp_dir, suffix=".part"
            )
            try:
                with os.fdopen(fd, "wb") as sink:
                    sink.write(data)
                    sink.flush()
                    os.fsync(sink.fileno())
                os.replace(tmp_name, final)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        return BlobRef(sha256=sha, size=len(data), path=final)

    def open_blob(self, sha: str) -> BinaryIO:
        return open(self.blob_path(sha), "rb")

    def read_bytes(self, sha: str, *, limit: int | None = None) -> bytes:
        with open(self.blob_path(sha), "rb") as f:
            return f.read() if limit is None else f.read(limit)
