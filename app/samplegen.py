"""Built-in local sample catalog.

All samples are generated deterministically from code (no network, no
external files): legal multi-segment archives (raw / gzip / mixed, with
hardlink groups and path-prefix normalization) and a full battery of
malformed archives that each trigger one specific rejection class.

The same builder is used by ``scripts/build_samples.py`` and by the server
on startup, so the UI always has the catalog available.
"""

from __future__ import annotations

import io
import os
import stat
import zlib
from dataclasses import dataclass, field
from typing import Callable

from .cpio import (
    HEADER_SIZE,
    MAGIC,
    OutputEntry,
    build_header,
    write_entry,
    write_trailer,
)

GZIP_LIMIT_PLUS_ONE = 64 * 1024 * 1024 + 1


@dataclass
class SampleSpec:
    id: str
    name: str
    group: str            # "legal" | "malformed"
    description: str
    build: Callable[[str], None]
    expect_code: str | None = None
    patch_candidate: bool = False
    tags: list[str] = field(default_factory=list)

    def public(self, path: str) -> dict:
        size = os.path.getsize(path) if os.path.exists(path) else 0
        return {
            "id": self.id,
            "name": self.name,
            "group": self.group,
            "description": self.description,
            "expect_code": self.expect_code,
            "patch_candidate": self.patch_candidate,
            "tags": self.tags,
            "filename": f"{self.id}.cpio",
            "size": size,
        }


# ---------------------------------------------------------------------------
# low-level crafting helpers
# ---------------------------------------------------------------------------

def _seg_bytes(entries: list[OutputEntry], *, trailer: bool = True) -> bytes:
    buf = io.BytesIO()
    for entry in entries:
        write_entry(buf, entry)
    if trailer:
        write_trailer(buf)
    return buf.getvalue()


def _reg(path: str, body: bytes | None = None, *, ino: int = 1, nlink: int = 1,
         mode: int = 0o100644, uid: int = 0, gid: int = 0, mtime: int = 1700000000) -> OutputEntry:
    return OutputEntry(
        path=path, mode=mode, uid=uid, gid=gid, mtime=mtime,
        ino=ino, nlink=nlink, body=body, body_size=len(body or b""),
    )


def _dir(path: str, *, ino: int = 10, nlink: int = 2, mtime: int = 1700000000,
         mode: int = 0o040755) -> OutputEntry:
    return OutputEntry(path=path, mode=mode, uid=0, gid=0, mtime=mtime,
                       ino=ino, nlink=nlink)


def _link(path: str, target: str, *, ino: int = 20, mtime: int = 1700000000) -> OutputEntry:
    return OutputEntry(path=path, mode=0o120777, uid=0, gid=0, mtime=mtime,
                       ino=ino, nlink=1, body=target.encode(), body_size=len(target))


def _gzip_bytes(data: bytes) -> bytes:
    co = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    return co.compress(data) + co.flush()


def _write_gzip_zeros(path: str, total: int) -> None:
    co = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    remaining = total
    with open(path, "wb") as f:
        while remaining > 0:
            chunk = b"\x00" * min(1 << 20, remaining)
            f.write(co.compress(chunk))
            remaining -= len(chunk)
        f.write(co.flush())


def _write_concat(path: str, chunks: list[bytes]) -> None:
    with open(path, "wb") as f:
        for chunk in chunks:
            f.write(chunk)


def _patch_header_field(header: bytes, field_index: int, value: bytes) -> bytes:
    start = 6 + field_index * 8
    end = start + 8
    return header[:start] + value + header[end:]


# ---------------------------------------------------------------------------
# legal samples
# ---------------------------------------------------------------------------

def build_legal_multiseg(path: str) -> None:
    """Three mixed segments; seg1 hardlink group's last path is overridden
    by a different segment, while the sibling keeps the pinned group body."""
    seg1 = _seg_bytes([
        _dir("etc", ino=10),
        _reg("etc/hostname", b"node-workbench\n", ino=11),
        _dir("data", ino=12),
        # Hardlink group K=(seg1, dev0:0, ino100): first link empty,
        # last link carries the body the rule pins to the whole group.
        _reg("data/link-a", None, ino=100, nlink=2),
        _reg("data/link-last", b"SHARED-GROUP-BODY-v1\n", ino=100, nlink=2),
    ])
    seg2 = _gzip_bytes(_seg_bytes([
        _dir("etc", ino=20, mtime=1700000100),
        _reg("etc/resolv.conf", b"nameserver 10.0.0.1\n", ino=21),
        # Same path as the group's last member, but a NEW segment and a
        # different inode -> path override replaces it; group sibling survives.
        _reg("data/link-last", b"OVERRIDDEN-LAST-PATH\n", ino=200),
        _link("bin/sh", "/bin/bash", ino=22),
    ]))
    seg3 = _seg_bytes([
        _reg("etc/motd", b"Welcome to the CPIO workbench\n", ino=30),
        _link("etc/hosts-link", "hosts", ino=31),
        _reg("var/log/boot.log", b"boot ok\n", ino=32),
    ])
    _write_concat(path, [
        b"\x00" * 4,          # head zero padding
        seg1,
        b"\x00" * 8,          # inter-segment zero fill / 4-byte alignment
        seg2,                 # gzip segment
        b"\x00" * 4,
        seg3,
        b"\x00" * 16,         # tail zero padding
    ])


def build_legal_hardlink(path: str) -> None:
    """One segment with an intact three-link group; round-trips as links."""
    seg = _seg_bytes([
        _dir("etc", ino=10),
        _reg("etc/hosts", b"127.0.0.1 localhost\n", ino=11),
        _dir("assets", ino=12),
        _reg("assets/a.txt", None, ino=500, nlink=3),
        _reg("assets/b.txt", None, ino=500, nlink=3),
        _reg("assets/c.txt", b"LINKED-CONTENT-42\n", ino=500, nlink=3),
        _link("assets/alias", "c.txt", ino=501),
        _reg("readme.txt", b"hardlink demo\n", ino=502),
    ])
    with open(path, "wb") as f:
        f.write(seg)


def build_legal_gzip(path: str) -> None:
    """Single gzip segment exercising prefix stripping and all 3 types."""
    seg = _seg_bytes([
        _dir("etc", ino=10),
        # Leading '/' is stripped -> root/secret.txt
        _reg("/root/secret.txt", b"top-secret\n", ino=11),
        # Leading './' is stripped -> relative.txt
        _reg("./relative.txt", b"relative\n", ino=12),
        # Repeated './' and internal '.' components
        _reg("././deep/./x.txt", b"deep-x\n", ino=13),
        _link("etc/os-release", "../usr/lib/os-release", ino=14),
        _dir("usr/lib", ino=15),
        _reg("usr/lib/os-release", b"NAME=Demo\n", ino=16),
    ])
    with open(path, "wb") as f:
        f.write(_gzip_bytes(seg))


def build_patch_update(path: str) -> None:
    """General patch: override hosts + symlink, add a new config file."""
    seg = _seg_bytes([
        _dir("etc", ino=900, mtime=1700000200),
        _reg("etc/hosts", b"127.0.0.1 localhost\n10.0.0.99 edge\n",
             ino=901, mtime=1700000200),
        _reg("etc/workbench.conf", b"feature=links\nfeature=stream\n",
             ino=902, mtime=1700000200),
        _link("bin/sh", "/bin/dash", ino=903, mtime=1700000200),
    ])
    with open(path, "wb") as f:
        f.write(seg)


def build_patch_override_link(path: str) -> None:
    """Patch that replaces the LAST path of the legal-hardlink group.

    After applying to the ``legal-hardlink`` version, assets/a.txt and
    assets/b.txt keep LINKED-CONTENT-42 while assets/c.txt gets new body.
    """
    seg = _seg_bytes([
        _reg("assets/c.txt", b"PATCHED-C-LAST-BODY\n", ino=777, nlink=1,
             mtime=1700000300),
    ])
    with open(path, "wb") as f:
        f.write(seg)


# ---------------------------------------------------------------------------
# malformed samples
# ---------------------------------------------------------------------------

def build_mal_bad_magic_head(path: str) -> None:
    with open(path, "wb") as f:
        f.write(b"NOT-A-CPIO-ARCHIVE" + b"\x00" * 16)


def build_mal_bad_magic_seg2(path: str) -> None:
    good = _seg_bytes([_dir("ok", ino=1)])
    with open(path, "wb") as f:
        f.write(b"\x00" * 4)
        f.write(good)
        f.write(b"\x00" * 8)
        f.write(b"XXXX-BAD-MAGIC-SEG2")


def build_mal_nonhex_header(path: str) -> None:
    good_header = build_header(
        ino=1, mode=0o100644, uid=0, gid=0, nlink=1, mtime=1,
        filesize=0, namesize=5,
    )
    bad = _patch_header_field(good_header, 0, b"ZZZZZZZZ")  # ino field
    with open(path, "wb") as f:
        f.write(bad)
        f.write(b"file\x00")


def build_mal_name_no_nul(path: str) -> None:
    # namesize=6 but the name field is the 6 bytes "nonul!" with no NUL.
    header = build_header(
        ino=1, mode=0o100644, uid=0, gid=0, nlink=1, mtime=1,
        filesize=0, namesize=6,
    )
    with open(path, "wb") as f:
        f.write(header)
        f.write(b"nonul!")


def build_mal_dotdot(path: str) -> None:
    name = b"../escape\x00"  # 10 bytes
    header = build_header(
        ino=1, mode=0o100644, uid=0, gid=0, nlink=1, mtime=1,
        filesize=0, namesize=len(name),
    )
    with open(path, "wb") as f:
        f.write(header)
        f.write(name)


def build_mal_dir_body(path: str) -> None:
    name = b"dirwithbody\x00"  # 12 bytes
    header = build_header(
        ino=1, mode=0o040755, uid=0, gid=0, nlink=2, mtime=1,
        filesize=5, namesize=len(name),
    )
    name_section = HEADER_SIZE + len(name)
    pad = (4 - name_section % 4) % 4
    with open(path, "wb") as f:
        f.write(header)
        f.write(name)
        f.write(b"\x00" * pad)
        f.write(b"hello")  # illegal directory body


def build_mal_trunc_header(path: str) -> None:
    header = build_header(
        ino=1, mode=0o100644, uid=0, gid=0, nlink=1, mtime=1,
        filesize=10, namesize=8,
    )
    with open(path, "wb") as f:
        f.write(header[:40])  # cut inside the 110-byte header


def build_mal_trunc_data(path: str) -> None:
    name = b"big.bin\x00"  # 8
    header = build_header(
        ino=1, mode=0o100644, uid=0, gid=0, nlink=1, mtime=1,
        filesize=100, namesize=len(name),
    )
    name_section = HEADER_SIZE + len(name)
    pad = (4 - name_section % 4) % 4
    with open(path, "wb") as f:
        f.write(header)
        f.write(name)
        f.write(b"\x00" * pad)
        f.write(b"0123456789")  # only 10 of 100 declared body bytes


def build_mal_no_trailer(path: str) -> None:
    # One complete, aligned directory entry and then EOF: no TRAILER!!!.
    seg = _seg_bytes([_dir("etc", ino=1) ], trailer=False)
    with open(path, "wb") as f:
        f.write(seg)


def build_mal_gzip_corrupt(path: str) -> None:
    good_gz = _gzip_bytes(_seg_bytes([_reg("a.txt", b"x\n", ino=1)]))
    data = bytearray(good_gz)
    # Flip the first byte of the gzip CRC32 trailer (last 8 bytes): the
    # inflater finishes the deflate stream but fails the CRC check.
    data[-8] ^= 0xFF
    with open(path, "wb") as f:
        f.write(bytes(data))


def build_mal_gzip_truncated(path: str) -> None:
    good_gz = _gzip_bytes(_seg_bytes([_reg("a.txt", b"x\n", ino=1)]))
    with open(path, "wb") as f:
        f.write(good_gz[:-12])  # cut off deflate tail + gzip trailer


def build_mal_gzip_toobig(path: str) -> None:
    _write_gzip_zeros(path, GZIP_LIMIT_PLUS_ONE)


def build_mal_unsupported_type(path: str) -> None:
    name = b"fifo\x00"  # 5
    mode = stat.S_IFIFO | 0o0644
    header = build_header(
        ino=1, mode=mode, uid=0, gid=0, nlink=1, mtime=1,
        filesize=0, namesize=len(name),
    )
    with open(path, "wb") as f:
        f.write(header)
        f.write(name)


def build_mal_gzip_bad_magic(path: str) -> None:
    with open(path, "wb") as f:
        f.write(b"\x1f\x9b\x08\x00" + b"not-really-gzip" + b"\x00" * 8)


# ---------------------------------------------------------------------------
# catalog
# ---------------------------------------------------------------------------

CATALOG: list[SampleSpec] = [
    SampleSpec(
        id="legal-multiseg",
        name="合法 · 三段拼接 + 硬链接末体被后段覆盖",
        group="legal",
        description=(
            "未压缩段 → gzip 段 → 未压缩段，含首尾/段间 4 字节零填充。"
            "第 1 段 (dev0:0, inode100) 的 data/link-a 与 data/link-last 为多链接普通文件，"
            "共用末条正文 SHARED-GROUP-BODY-v1；第 2 段以同路径 data/link-last "
            "新建独立文件将其覆盖，其余链接 data/link-a 仍保留原正文。"
        ),
        build=build_legal_multiseg,
        tags=["multi-segment", "gzip", "hardlink", "override", "padding"],
    ),
    SampleSpec(
        id="legal-hardlink",
        name="合法 · 单段三链接硬链接组",
        group="legal",
        description=(
            "assets/a.txt、assets/b.txt、assets/c.txt 同段同设备同 inode(500)，"
            "末条 c.txt 携带正文 LINKED-CONTENT-42；压实下载后重导入应还原同一链接组与内容。"
        ),
        build=build_legal_hardlink,
        tags=["hardlink", "round-trip"],
    ),
    SampleSpec(
        id="legal-gzip-prefix",
        name="合法 · 单段 gzip + 前导路径归一",
        group="legal",
        description=(
            "整段 gzip 压缩；包含 /root/secret.txt、./relative.txt、././deep/./x.txt "
            "等前导 / 与 ./ 路径，以及指向含 .. 目标的符号链接（链接目标不做越界校验）。"
        ),
        build=build_legal_gzip,
        tags=["gzip", "path-normalize", "symlink"],
    ),
    SampleSpec(
        id="patch-update",
        name="补丁样本 · 覆盖 hosts / 换链接 / 加配置",
        group="legal",
        description=(
            "作为追加补丁使用：覆盖 etc/hosts 与 bin/sh 符号链接，新增 "
            "etc/workbench.conf，并更新 etc 目录元数据。"
        ),
        build=build_patch_update,
        patch_candidate=True,
        tags=["patch", "override"],
    ),
    SampleSpec(
        id="patch-override-link",
        name="补丁样本 · 覆盖硬链接组末条路径",
        group="legal",
        description=(
            "对『合法 · 单段三链接硬链接组』追加此补丁：覆盖 assets/c.txt（组内末条路径）。"
            "补丁后 assets/a.txt、assets/b.txt 仍保留 LINKED-CONTENT-42 原正文。"
        ),
        build=build_patch_override_link,
        patch_candidate=True,
        tags=["patch", "hardlink", "override"],
    ),
    SampleSpec(
        id="mal-bad-magic-head",
        name="畸形 · 段首坏魔数",
        group="malformed",
        description="文件头不是 070701 也不是 gzip 1f8b，应在第 1 段偏移 0 拒收。",
        build=build_mal_bad_magic_head,
        expect_code="bad_magic",
        tags=["bad-magic"],
    ),
    SampleSpec(
        id="mal-bad-magic-seg2",
        name="畸形 · 第 2 段坏魔数",
        group="malformed",
        description="第 1 段合法且带零填充，第 2 段起始为 XXXX-BAD-MAGIC-SEG2，应报段号 2。",
        build=build_mal_bad_magic_seg2,
        expect_code="bad_magic",
        tags=["bad-magic", "multi-segment"],
    ),
    SampleSpec(
        id="mal-nonhex-header",
        name="畸形 · 头部非十六进制",
        group="malformed",
        description="070701 后 inode 字段为 ZZZZZZZZ，应报 non_hex_header 与字段名。",
        build=build_mal_nonhex_header,
        expect_code="non_hex_header",
        tags=["header"],
    ),
    SampleSpec(
        id="mal-name-no-nul",
        name="畸形 · 文件名缺尾零",
        group="malformed",
        description="namesize=6 但名称字段 nonul 没有 NUL 结束符，应报 name_missing_nul。",
        build=build_mal_name_no_nul,
        expect_code="name_missing_nul",
        tags=["name"],
    ),
    SampleSpec(
        id="mal-dotdot",
        name="畸形 · 路径含 .. 越界",
        group="malformed",
        description="入口路径为 ../escape，规范化后含 .. 组件，应报 path_escape。",
        build=build_mal_dotdot,
        expect_code="path_escape",
        tags=["path-escape"],
    ),
    SampleSpec(
        id="mal-dir-body",
        name="畸形 · 目录带正文",
        group="malformed",
        description="目录模式但 filesize=5 且携带 hello 正文，应报 dir_with_body。",
        build=build_mal_dir_body,
        expect_code="dir_with_body",
        tags=["directory"],
    ),
    SampleSpec(
        id="mal-trunc-header",
        name="畸形 · 头部截断",
        group="malformed",
        description="110 字节头部只写入 40 字节，应报 truncated（头部）。",
        build=build_mal_trunc_header,
        expect_code="truncated",
        tags=["truncation"],
    ),
    SampleSpec(
        id="mal-trunc-data",
        name="畸形 · 正文截断",
        group="malformed",
        description="big.bin 声明 100 字节正文但只有 10 字节，应在正文偏移报 truncated。",
        build=build_mal_trunc_data,
        expect_code="truncated",
        tags=["truncation", "body"],
    ),
    SampleSpec(
        id="mal-no-trailer",
        name="畸形 · 缺 TRAILER!!!",
        group="malformed",
        description="只有一个完整 etc 目录项便到 EOF，没有 TRAILER!!! 结束项。",
        build=build_mal_no_trailer,
        expect_code="missing_trailer",
        tags=["trailer"],
    ),
    SampleSpec(
        id="mal-gzip-corrupt",
        name="畸形 · gzip 损坏（CRC 错）",
        group="malformed",
        description="合法 gzip 结构但翻转了 CRC32 尾字节，解压校验失败应报 gzip_corrupt。",
        build=build_mal_gzip_corrupt,
        expect_code="gzip_corrupt",
        tags=["gzip", "corrupt"],
    ),
    SampleSpec(
        id="mal-gzip-truncated",
        name="畸形 · gzip 流截断",
        group="malformed",
        description="gzip 字节流尾部被截去 12 字节，解压未到结束标记应报 gzip_truncated。",
        build=build_mal_gzip_truncated,
        expect_code="gzip_truncated",
        tags=["gzip", "truncation"],
    ),
    SampleSpec(
        id="mal-gzip-toobig",
        name="畸形 · gzip 解压超 64 MiB",
        group="malformed",
        description="gzip 内为 64 MiB + 1 零字节（压缩后极小），流式解压触顶即拒报 gzip_too_large。",
        build=build_mal_gzip_toobig,
        expect_code="gzip_too_large",
        tags=["gzip", "limit"],
    ),
    SampleSpec(
        id="mal-unsupported-type",
        name="畸形 · 不支持的文件类型（FIFO）",
        group="malformed",
        description="条目模式为 S_IFIFO，工作台仅收目录/普通文件/符号链接，应报 unsupported_type。",
        build=build_mal_unsupported_type,
        expect_code="unsupported_type",
        tags=["type"],
    ),
    SampleSpec(
        id="mal-gzip-bad-magic",
        name="畸形 · gzip 魔数错误",
        group="malformed",
        description="段首为 1f 9b 而非 1f 8b，按坏魔数拒收并给出实际字节。",
        build=build_mal_gzip_bad_magic,
        expect_code="bad_magic",
        tags=["gzip", "bad-magic"],
    ),
]

CATALOG_BY_ID: dict[str, SampleSpec] = {s.id: s for s in CATALOG}


def ensure_samples(samples_dir: str, *, force: bool = False) -> list[dict]:
    """Build any missing sample files and return public metadata."""
    os.makedirs(samples_dir, exist_ok=True)
    public: list[dict] = []
    for spec in CATALOG:
        path = os.path.join(samples_dir, f"{spec.id}.bin")
        if force or not os.path.exists(path) or os.path.getsize(path) == 0:
            spec.build(path)
        public.append(spec.public(path))
    return public


def sample_path(samples_dir: str, sample_id: str) -> str:
    if sample_id not in CATALOG_BY_ID:
        raise KeyError(sample_id)
    return os.path.join(samples_dir, f"{sample_id}.bin")
