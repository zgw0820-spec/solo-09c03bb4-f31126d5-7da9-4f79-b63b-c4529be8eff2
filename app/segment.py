"""Multi-segment archive framing and streaming newc parsing.

An input archive is a concatenation of one or more segments.  Each segment
is either:

* a raw ``070701`` newc CPIO stream, or
* a gzip-compressed ``070701`` stream (magic ``1f 8b``), decompressed to a
  temporary spool with a hard 64 MiB output cap.

Segments are separated by 4-byte-aligned zero padding (also allowed at the
head/tail).  Every validation failure raises :class:`ArchiveError` carrying
the 1-based segment number and a byte offset so the UI can pinpoint it.
"""

from __future__ import annotations

import os
import tempfile
import zlib
from dataclasses import dataclass, field

from .blobs import BlobRef, BlobStore
from .cpio import (
    HEADER_SIZE,
    MAGIC,
    TRAILER_NAME,
    CpioFormatError,
    align4,
    decode_name,
    normalize_path,
    parse_header,
    type_of_mode,
)
from .errors import ArchiveError
from .reader import Reader

GZIP_MAGIC = b"\x1f\x8b"
GZIP_LIMIT = 64 * 1024 * 1024  # 64 MiB decompressed per gzip segment
CHUNK = 1 << 16


@dataclass
class Occurrence:
    seg: int
    seg_index_in_seg: int
    offset: int          # header offset inside the segment logical stream
    name_offset: int
    data_offset: int
    path: str            # normalized path
    raw_name: str        # decoded name before normalization
    mode: int
    uid: int
    gid: int
    mtime: int
    ino: int
    nlink: int
    devmajor: int
    devminor: int
    rdevmajor: int
    rdevminor: int
    filesize: int
    kind: str
    blob: BlobRef | None = None


@dataclass
class SegmentMeta:
    index: int
    compression: str          # "none" | "gzip"
    source_offset: int        # offset of segment start in the uploaded file
    source_length: int | None # compressed/raw bytes occupied in the upload
    stream_length: int        # logical CPIO bytes consumed
    entry_count: int
    entries: list[dict] = field(default_factory=list)


@dataclass
class ParseResult:
    occurrences: list[Occurrence]
    segments: list[SegmentMeta]


def skip_zero_padding(reader: Reader) -> int | None:
    """Skip zero fill; return the offset of the first non-zero byte.

    Returns ``None`` at clean EOF.
    """
    while True:
        chunk = reader.read_some(CHUNK)
        if not chunk:
            return None
        first_nonzero = 0
        while first_nonzero < len(chunk) and chunk[first_nonzero] == 0:
            first_nonzero += 1
        if first_nonzero == len(chunk):
            continue
        reader.unread(chunk[first_nonzero:])
        return reader.pos


def _fail(
    code: str,
    reason: str,
    *,
    segment: int,
    offset: int,
    source_offset: int | None = None,
    field_name: str | None = None,
    expected: str | None = None,
    got: str | None = None,
) -> ArchiveError:
    return ArchiveError(
        reason,
        code=code,
        segment=segment,
        offset=offset,
        source_offset=source_offset,
        field=field_name,
        expected=expected,
        got=got,
    )


def parse_cpio_stream(
    reader: Reader,
    *,
    segment: int,
    base_offset: int,
    source_base: int | None,
    blobs: BlobStore,
    occurrences: list[Occurrence],
    summaries: list[dict],
) -> int:
    """Parse one raw newc segment from ``reader``.

    ``base_offset`` is the reader-position corresponding to segment-relative
    offset 0 (``start`` for the outer file, ``0`` for a decompressed spool).
    ``source_base`` maps segment-relative offsets back to upload-file offsets
    for error reporting (``None`` for gzip spools -> report segment start).
    Returns the consumed logical stream length.
    """
    while True:
        hdr_rel = reader.pos - base_offset
        hdr = reader.read(HEADER_SIZE)
        if len(hdr) == 0:
            raise _fail(
                "missing_trailer",
                f"segment {segment}: archive ended at offset 0x{hdr_rel:x} "
                "without a TRAILER!!! entry",
                segment=segment,
                offset=hdr_rel,
                source_offset=(source_base + hdr_rel) if source_base is not None else None,
            )
        if len(hdr) < HEADER_SIZE:
            raise _fail(
                "truncated",
                f"segment {segment}: truncated CPIO header at offset 0x{hdr_rel:x} "
                f"({len(hdr)}/{HEADER_SIZE} bytes)",
                segment=segment,
                offset=hdr_rel,
                source_offset=(source_base + hdr_rel) if source_base is not None else None,
            )
        try:
            fields = parse_header(hdr)
        except CpioFormatError as exc:
            if exc.code == "bad_magic":
                code = "bad_magic"
                reason = f"segment {segment} offset 0x{hdr_rel:x}: {exc.reason}"
            else:
                code = "non_hex_header"
                reason = (
                    f"segment {segment} offset 0x{hdr_rel:x}: {exc.reason}"
                )
            raise _fail(
                code,
                reason,
                segment=segment,
                offset=hdr_rel,
                source_offset=(source_base + hdr_rel) if source_base is not None else None,
                field_name=exc.field,
            ) from exc

        namesize = fields["namesize"]
        name_rel = reader.pos - base_offset
        if namesize <= 0:
            raise _fail(
                "name_missing_nul",
                f"segment {segment} offset 0x{hdr_rel:x}: namesize={namesize} "
                "is invalid (name field must include the trailing NUL)",
                segment=segment,
                offset=hdr_rel,
                source_offset=(source_base + hdr_rel) if source_base is not None else None,
                field_name="namesize",
            )
        name_bytes = reader.read(namesize)
        if len(name_bytes) < namesize:
            raise _fail(
                "truncated",
                f"segment {segment}: truncated name at offset 0x{name_rel:x} "
                f"(wanted {namesize}, got {len(name_bytes)})",
                segment=segment,
                offset=name_rel,
                source_offset=(source_base + name_rel) if source_base is not None else None,
            )
        if not name_bytes or name_bytes[-1] != 0:
            shown = name_bytes[:32]
            raise _fail(
                "name_missing_nul",
                f"segment {segment} offset 0x{hdr_rel:x}: entry name has no "
                f"trailing NUL terminator (namesize={namesize}, "
                f"last bytes={shown.hex(' ')})",
                segment=segment,
                offset=hdr_rel,
                source_offset=(source_base + hdr_rel) if source_base is not None else None,
                field_name="namesize",
            )

        raw_name = name_bytes[:-1]
        if raw_name == TRAILER_NAME:
            name_section = HEADER_SIZE + namesize
            reader.discard(align4(name_section) - name_section)
            return reader.pos - base_offset

        try:
            path = normalize_path(decode_name(name_bytes))
        except ValueError as exc:
            raise _fail(
                "path_escape",
                f"segment {segment} offset 0x{hdr_rel:x}: illegal path "
                f"{raw_name.decode('utf-8', 'replace')!r}: {exc}",
                segment=segment,
                offset=hdr_rel,
                source_offset=(source_base + hdr_rel) if source_base is not None else None,
            ) from exc
        if not path:
            raise _fail(
                "bad_name",
                f"segment {segment} offset 0x{hdr_rel:x}: entry name normalizes "
                "to an empty path",
                segment=segment,
                offset=hdr_rel,
                source_offset=(source_base + hdr_rel) if source_base is not None else None,
            )

        mode = fields["mode"]
        kind = type_of_mode(mode)
        if kind is None:
            raise _fail(
                "unsupported_type",
                f"segment {segment} offset 0x{hdr_rel:x}: unsupported entry type "
                f"mode=0o{mode & 0o177777:o} for path {path!r}; only directories, "
                "regular files and symbolic links are accepted",
                segment=segment,
                offset=hdr_rel,
                source_offset=(source_base + hdr_rel) if source_base is not None else None,
                field_name="mode",
            )

        size = fields["filesize"]
        name_section = HEADER_SIZE + namesize
        data_rel = align4(name_section)
        reader.discard(data_rel - name_section)

        if kind == "dir" and size != 0:
            raise _fail(
                "dir_with_body",
                f"segment {segment} offset 0x{hdr_rel:x}: directory {path!r} "
                f"has filesize={size} but directories must carry no body",
                segment=segment,
                offset=hdr_rel,
                source_offset=(source_base + hdr_rel) if source_base is not None else None,
                field_name="filesize",
            )

        blob: BlobRef | None = None
        if kind in ("regular", "symlink"):
            if size > 0:
                try:
                    blob = blobs.store_stream(reader, size)
                except EOFError as exc:
                    raise _fail(
                        "truncated",
                        f"segment {segment} offset 0x{data_rel:x}: truncated body "
                        f"for {path!r}: {exc}",
                        segment=segment,
                        offset=data_rel,
                        source_offset=(source_base + data_rel) if source_base is not None else None,
                    ) from exc
            else:
                blob = blobs.store_bytes(b"")

        reader.discard(align4(size) - size)

        occ = Occurrence(
            seg=segment,
            seg_index_in_seg=len(summaries),
            offset=hdr_rel,
            name_offset=name_rel,
            data_offset=data_rel,
            path=path,
            raw_name=raw_name.decode("utf-8", errors="replace"),
            mode=mode,
            uid=fields["uid"],
            gid=fields["gid"],
            mtime=fields["mtime"],
            ino=fields["ino"],
            nlink=fields["nlink"],
            devmajor=fields["devmajor"],
            devminor=fields["devminor"],
            rdevmajor=fields["rdevmajor"],
            rdevminor=fields["rdevminor"],
            filesize=size,
            kind=kind,
            blob=blob,
        )
        occurrences.append(occ)
        summaries.append(
            {
                "index": occ.seg_index_in_seg,
                "offset": hdr_rel,
                "offset_hex": f"0x{hdr_rel:x}",
                "path": path,
                "raw_name": occ.raw_name,
                "type": kind,
                "mode": f"0o{mode & 0o7777:o}",
                "mode_full": f"0o{mode & 0o177777:o}",
                "uid": occ.uid,
                "gid": occ.gid,
                "mtime": occ.mtime,
                "ino": occ.ino,
                "nlink": occ.nlink,
                "dev": f"{occ.devmajor}:{occ.devminor}",
                "rdev": f"{occ.rdevmajor}:{occ.rdevminor}",
                "size": size,
                "sha256": blob.sha256 if blob else None,
                "body_size": blob.size if blob else 0,
            }
        )


def parse_gzip_segment(
    outer: Reader,
    *,
    segment: int,
    start: int,
    blobs: BlobStore,
    occurrences: list[Occurrence],
) -> SegmentMeta:
    """Decompress one gzip segment (capped) and parse the resulting CPIO."""
    fd, spool_path = tempfile.mkstemp(
        prefix="seg-", suffix=".cpio", dir=blobs.tmp_dir
    )
    os.close(fd)
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    fed = 0
    out_total = 0
    eof = False
    unused = b""
    try:
        with open(spool_path, "wb") as spool:
            while True:
                chunk = outer.read_some(CHUNK)
                if not chunk:
                    break
                fed += len(chunk)
                try:
                    out = decompressor.decompress(chunk)
                except zlib.error as exc:
                    raise _fail(
                        "gzip_corrupt",
                        f"segment {segment}: gzip data is corrupt at compressed "
                        f"offset ~0x{fed:x}: {exc}",
                        segment=segment,
                        offset=fed,
                        source_offset=start,
                    ) from exc
                if out:
                    out_total += len(out)
                    if out_total > GZIP_LIMIT:
                        raise _fail(
                            "gzip_too_large",
                            f"segment {segment}: gzip decompressed output exceeds "
                            f"64 MiB limit (at least {out_total} bytes)",
                            segment=segment,
                            offset=out_total,
                            source_offset=start,
                            expected=str(GZIP_LIMIT),
                            got=str(out_total),
                        )
                    spool.write(out)
                if decompressor.eof:
                    try:
                        tail = decompressor.flush()
                    except zlib.error as exc:
                        raise _fail(
                            "gzip_corrupt",
                            f"segment {segment}: gzip trailer/CRC check failed: {exc}",
                            segment=segment,
                            offset=fed,
                            source_offset=start,
                        ) from exc
                    if tail:
                        out_total += len(tail)
                        if out_total > GZIP_LIMIT:
                            raise _fail(
                                "gzip_too_large",
                                f"segment {segment}: gzip decompressed output exceeds "
                                f"64 MiB limit ({out_total} bytes)",
                                segment=segment,
                                offset=out_total,
                                source_offset=start,
                            )
                        spool.write(tail)
                    unused = decompressor.unused_data or b""
                    eof = True
                    break
        if not eof:
            raise _fail(
                "gzip_truncated",
                f"segment {segment}: gzip stream is truncated (input ended before "
                "the gzip end marker / CRC trailer)",
                segment=segment,
                offset=fed,
                source_offset=start,
            )
        if unused:
            # Hand trailing bytes (zero padding or the next segment magic)
            # back to the outer framer.
            outer.unread(unused)
        compressed_length = fed - len(unused)

        summaries: list[dict] = []
        with Reader(spool_path) as spool_reader:
            stream_length = parse_cpio_stream(
                spool_reader,
                segment=segment,
                base_offset=0,
                source_base=None,
                blobs=blobs,
                occurrences=occurrences,
                summaries=summaries,
            )
        return SegmentMeta(
            index=segment,
            compression="gzip",
            source_offset=start,
            source_length=compressed_length,
            stream_length=stream_length,
            entry_count=len(summaries),
            entries=summaries,
        )
    finally:
        try:
            os.unlink(spool_path)
        except OSError:
            pass


def parse_archive(path: str, blobs: BlobStore) -> ParseResult:
    """Frame and fully parse an uploaded/sample archive.

    Raises :class:`ArchiveError` on the first violation; callers discard the
    result and must not publish a version.
    """
    occurrences: list[Occurrence] = []
    segments: list[SegmentMeta] = []
    with Reader(path) as reader:
        segment_no = 0
        while True:
            start = skip_zero_padding(reader)
            if start is None:
                break
            segment_no += 1
            prefix = reader.read(2)
            reader.unread(prefix)
            if prefix == GZIP_MAGIC:
                segments.append(
                    parse_gzip_segment(
                        reader,
                        segment=segment_no,
                        start=start,
                        blobs=blobs,
                        occurrences=occurrences,
                    )
                )
                continue
            magic = reader.read(len(MAGIC))
            reader.unread(magic)
            if magic != MAGIC:
                raise _fail(
                    "bad_magic",
                    f"segment {segment_no} at file offset 0x{start:x}: bad magic "
                    f"{magic[:8].hex(' ')!r}; expected {MAGIC.decode()} "
                    "(uncompressed) or gzip magic 1f 8b",
                    segment=segment_no,
                    offset=0,
                    source_offset=start,
                )
            summaries: list[dict] = []
            stream_length = parse_cpio_stream(
                reader,
                segment=segment_no,
                base_offset=start,
                source_base=start,
                blobs=blobs,
                occurrences=occurrences,
                summaries=summaries,
            )
            segments.append(
                SegmentMeta(
                    index=segment_no,
                    compression="none",
                    source_offset=start,
                    source_length=stream_length,
                    stream_length=stream_length,
                    entry_count=len(summaries),
                    entries=summaries,
                )
            )
    return ParseResult(occurrences=occurrences, segments=segments)
