"""Version resolution, chain overlay, tree view and compact-image planning.

Semantics implemented here (see task specification):

* Paths have leading ``/`` and repeated leading ``./`` stripped; later
  occurrences of the same normalized path override earlier ones.
* Only directories, regular files and symlinks survive parsing (the parser
  rejects everything else).
* For regular files sharing ``(segment, device-major, device-minor, inode)``
  within one imported archive, the group shares the *last occurrence's*
  body.  That body is pinned to every surviving group path at resolution
  time.  If the last member's path is later overridden by another segment
  or by a patch version, the other group paths keep the pinned body.
* A patch version overlays its resolved path map onto its parent's map.
  Version directories and manifests are immutable once published; downloads
  only read them, so a slow client never blocks a new merge.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
import uuid
from typing import Any, BinaryIO

from .cpio import (
    OutputEntry,
    compact_size,
    write_entry,
    write_trailer,
)
from .segment import ParseResult


def new_version_id() -> str:
    return "v_" + uuid.uuid4().hex[:16]


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z") or time.strftime("%Y-%m-%dT%H:%M:%S")


def occ_to_entry(occ) -> dict[str, Any]:
    return {
        "path": occ.path,
        "type": occ.kind,
        "mode": occ.mode,
        "mode_text": f"0o{occ.mode & 0o7777:o}",
        "uid": occ.uid,
        "gid": occ.gid,
        "mtime": occ.mtime,
        "ino": occ.ino,
        "nlink": occ.nlink,
        "devmajor": occ.devmajor,
        "devminor": occ.devminor,
        "rdevmajor": occ.rdevmajor,
        "rdevminor": occ.rdevminor,
        "size": occ.filesize,
        "sha256": occ.blob.sha256 if occ.blob else None,
        "body_size": occ.blob.size if occ.blob else 0,
        "link_group": None,
        "hardlink_key": None,
        "source": {"segment": occ.seg, "offset": occ.offset},
    }


def resolve_import(result: ParseResult, version_id: str) -> dict[str, Any]:
    """Resolve one parsed archive into a path map + hardlink groups."""
    occs = result.occurrences

    # 1) Group multi-link regular files by (segment, device, inode).
    group_index: dict[tuple[int, int, int, int], list[int]] = {}
    for i, occ in enumerate(occs):
        if occ.kind == "regular":
            key = (occ.seg, occ.devmajor, occ.devminor, occ.ino)
            group_index.setdefault(key, []).append(i)

    occ_group: dict[int, str] = {}
    groups: list[dict[str, Any]] = []
    group_by_id: dict[str, dict[str, Any]] = {}
    for key, idxs in group_index.items():
        if len(idxs) < 2:
            continue  # single occurrence is not a multi-link group
        segment, devmaj, devmin, ino = key
        gid = f"{version_id}:g{len(groups) + 1}"
        last_occ = occs[idxs[-1]]
        group = {
            "id": gid,
            "version_id": version_id,
            "segment": segment,
            "device_major": devmaj,
            "device_minor": devmin,
            "device": f"{devmaj}:{devmin}",
            "inode": ino,
            "nlink_header": last_occ.nlink,
            "body_sha256": last_occ.blob.sha256 if last_occ.blob else None,
            "body_size": last_occ.blob.size if last_occ.blob else 0,
            "last_path": last_occ.path,
            "members": [
                {
                    "path": occs[i].path,
                    "segment": occs[i].seg,
                    "seg_entry_index": occs[i].seg_index_in_seg,
                    "offset": occs[i].offset,
                    "offset_hex": f"0x{occs[i].offset:x}",
                    "occurrence_index": i,
                    "role": "last" if i == idxs[-1] else "link",
                    "own_sha256": occs[i].blob.sha256 if occs[i].blob else None,
                    "own_size": occs[i].blob.size if occs[i].blob else 0,
                    "survives": False,
                    "overridden_by": None,
                }
                for i in idxs
            ],
        }
        groups.append(group)
        group_by_id[gid] = group
        for i in idxs:
            occ_group[i] = gid

    # 2) Last-wins path map, with the group's last-body pinned onto every
    #    member entry.  Path overrides happen naturally by assignment order.
    paths: dict[str, dict[str, Any]] = {}
    for i, occ in enumerate(occs):
        entry = occ_to_entry(occ)
        gid = occ_group.get(i)
        if gid is not None:
            group = group_by_id[gid]
            entry["link_group"] = gid
            entry["hardlink_key"] = {
                "segment": occ.seg,
                "device_major": occ.devmajor,
                "device_minor": occ.devminor,
                "inode": occ.ino,
            }
            # The shared body is ALWAYS the last group occurrence's body,
            # even when this member's own entry carried different/empty data.
            entry["sha256"] = group["body_sha256"]
            entry["body_size"] = group["body_size"]
            entry["size"] = group["body_size"]
        paths[occ.path] = entry

    # 3) Mark which original group paths still carry the group identity in
    #    the resolved map (i.e. were not replaced by a later same-path entry).
    for group in groups:
        for member in group["members"]:
            current = paths.get(member["path"])
            if current is not None and current.get("link_group") == group["id"]:
                member["survives"] = True
            else:
                member["survives"] = False
                if current is not None:
                    member["overridden_by"] = {
                        "path": current["path"],
                        "type": current["type"],
                        "source_segment": current.get("source", {}).get("segment"),
                        "source_offset": current.get("source", {}).get("offset"),
                        "link_group": current.get("link_group"),
                    }

    return {
        "paths": list(paths.values()),
        "groups": groups,
        "segments": [_segment_to_dict(s) for s in result.segments],
        "occurrence_count": len(occs),
    }


def _segment_to_dict(seg) -> dict[str, Any]:
    return {
        "index": seg.index,
        "compression": seg.compression,
        "source_offset": seg.source_offset,
        "source_offset_hex": f"0x{seg.source_offset:x}",
        "source_length": seg.source_length,
        "source_length_hex": (
            f"0x{seg.source_length:x}" if seg.source_length is not None else None
        ),
        "stream_length": seg.stream_length,
        "stream_length_hex": f"0x{seg.stream_length:x}",
        "entry_count": seg.entry_count,
        "entries": seg.entries,
    }


def compose_manifest(
    *,
    version_id: str,
    name: str,
    parent: dict[str, Any] | None,
    source: dict[str, Any],
    resolved: dict[str, Any],
    created_at: str,
) -> dict[str, Any]:
    """Build the immutable manifest for a new version.

    ``resolved`` is the result of :func:`resolve_import` for THIS version's
    archive.  When ``parent`` is given the new archive is a patch over it.
    """
    if parent is None:
        paths = {e["path"]: dict(e) for e in resolved["paths"]}
        links = [dict(g) for g in resolved["groups"]]
        chain: list[dict[str, Any]] = []
        parent_id = None
    else:
        paths = {e["path"]: dict(e) for e in parent["paths"]}
        links = [json.loads(json.dumps(g)) for g in parent.get("links", [])]
        chain = list(parent.get("chain", []))
        chain.append(
            {
                "id": parent["id"],
                "name": parent["name"],
                "created_at": parent["created_at"],
                "source": parent.get("source", {}),
            }
        )
        parent_id = parent["id"]
        # Patch overlay: later archive occurrences win by normalized path.
        for entry in resolved["paths"]:
            paths[entry["path"]] = dict(entry)
        links.extend(json.loads(json.dumps(g)) for g in resolved["groups"])

    # Recompute survival of every carried group against the merged map.
    for group in links:
        for member in group["members"]:
            current = paths.get(member["path"])
            alive = current is not None and current.get("link_group") == group["id"]
            member["survives"] = bool(alive)
            if not alive and member.get("overridden_by") is None and current is not None:
                member["overridden_by"] = {
                    "path": current["path"],
                    "type": current["type"],
                    "source_segment": current.get("source", {}).get("segment"),
                    "source_offset": current.get("source", {}).get("offset"),
                    "via_version": version_id,
                }
            if alive:
                member["overridden_by"] = None

    path_list = [paths[p] for p in sorted(paths)]
    stats = compute_stats(path_list, links)
    manifest = {
        "id": version_id,
        "name": name,
        "parent_id": parent_id,
        "chain": chain,
        "created_at": created_at,
        "source": source,
        "stats": stats,
        "segments": resolved["segments"],
        "occurrence_count": resolved["occurrence_count"],
        "paths": path_list,
        "links": links,
    }
    manifest["tree"] = build_tree(path_list)
    return manifest


def compute_stats(paths: list[dict[str, Any]], links: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"dir": 0, "regular": 0, "symlink": 0}
    logical_bytes = 0
    unique_shas: set[str] = set()
    for e in paths:
        counts[e["type"]] = counts.get(e["type"], 0) + 1
        logical_bytes += e.get("body_size", 0)
        if e.get("sha256"):
            unique_shas.add(e["sha256"])
    active_groups = 0
    surviving_link_paths = 0
    for g in links:
        survivors = [m for m in g["members"] if m["survives"]]
        if len(survivors) >= 2:
            active_groups += 1
            surviving_link_paths += len(survivors)
    return {
        "path_count": len(paths),
        "dir_count": counts["dir"],
        "regular_count": counts["regular"],
        "symlink_count": counts["symlink"],
        "segment_count": 0,  # filled by store from this version's segments
        "link_group_count": len(links),
        "active_link_group_count": active_groups,
        "surviving_link_path_count": surviving_link_paths,
        "logical_body_bytes": logical_bytes,
        "unique_blob_count": len(unique_shas),
    }


def build_tree(paths: list[dict[str, Any]]) -> dict[str, Any]:
    """Derive a nested directory tree; explicit dir entries carry metadata."""
    root: dict[str, Any] = {
        "name": "",
        "path": "",
        "type": "root",
        "children": {},
        "entry": None,
    }
    index: dict[str, dict[str, Any]] = {"": root}

    def ensure_dir(path: str) -> dict[str, Any]:
        if path in index:
            return index[path]
        parent_path = path.rsplit("/", 1)[0] if "/" in path else ""
        parent = ensure_dir(parent_path) if parent_path else root
        node = {
            "name": path.rsplit("/", 1)[-1],
            "path": path,
            "type": "dir",
            "virtual": True,
            "children": {},
            "entry": None,
        }
        parent["children"][node["name"]] = node
        index[path] = node
        return node

    for entry in paths:
        p = entry["path"]
        if entry["type"] == "dir":
            node = ensure_dir(p)
            node["virtual"] = False
            node["entry"] = entry
        else:
            parent_path = p.rsplit("/", 1)[0] if "/" in p else ""
            parent = ensure_dir(parent_path) if parent_path else root
            name = p.rsplit("/", 1)[-1]
            node = {
                "name": name,
                "path": p,
                "type": entry["type"],
                "virtual": False,
                "children": {},
                "entry": entry,
            }
            parent["children"][name] = node

    def freeze(node: dict[str, Any]) -> dict[str, Any]:
        children = list(node["children"].values())
        children.sort(key=lambda n: (n["type"] != "dir", n["name"]))
        return {
            "name": node["name"],
            "path": node["path"],
            "type": node["type"],
            "virtual": node.get("virtual", False),
            "entry": node.get("entry"),
            "children": [freeze(c) for c in children],
        }

    return freeze(root)


# ---------------------------------------------------------------------------
# Compacted single-segment uncompressed output planning + streaming write
# ---------------------------------------------------------------------------

def plan_output_entries(manifest: dict[str, Any], blob_root: str) -> list[OutputEntry]:
    """Plan the compacted image with fresh inodes and preserved link groups.

    Every emitted identity gets a fresh inode (merged chain sources may reuse
    inode numbers).  Surviving members of one hardlink group share an inode
    and ``nlink``; the body is placed on the last member in path order so
    that re-import applies the same last-body rule and yields identical
    contents/link relations.
    """
    paths = manifest["paths"]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for e in paths:
        gid = e.get("link_group")
        if gid:
            grouped.setdefault(gid, []).append(e)

    # Only groups with >=2 surviving final entries are encoded as links.
    link_groups: dict[str, list[dict[str, Any]]] = {
        gid: sorted(members, key=lambda e: e["path"])
        for gid, members in grouped.items()
        if len(members) >= 2
    }

    ino_counter = 0

    def next_ino() -> int:
        nonlocal ino_counter
        ino_counter += 1
        return ino_counter

    group_ino = {gid: next_ino() for gid in link_groups}
    entries: list[OutputEntry] = []
    for e in sorted(paths, key=lambda x: x["path"]):
        gid = e.get("link_group")
        members = link_groups.get(gid) if gid else None
        mode = e["mode"]
        common = dict(
            mode=mode,
            uid=e.get("uid", 0),
            gid=e.get("gid", 0),
            mtime=e.get("mtime", 0),
            devmajor=0,
            devminor=0,
            rdevmajor=e.get("rdevmajor", 0) if (mode & 0o170000) == stat.S_IFCHR or (mode & 0o170000) == stat.S_IFBLK else 0,
            rdevminor=e.get("rdevminor", 0) if (mode & 0o170000) in (stat.S_IFCHR, stat.S_IFBLK) else 0,
        )
        if members is not None:
            assert gid is not None
            is_last = e["path"] == members[-1]["path"]
            entries.append(
                OutputEntry(
                    path=e["path"],
                    ino=group_ino[gid],
                    nlink=len(members),
                    **common,
                    blob_path=(os.path.join(blob_root, e["sha256"]) if is_last and e.get("sha256") else None),
                    body_size=e.get("body_size", 0) if is_last else 0,
                )
            )
        else:
            entries.append(
                OutputEntry(
                    path=e["path"],
                    ino=next_ino(),
                    nlink=e.get("nlink", 1) if e["type"] == "dir" else 1,
                    **common,
                    blob_path=os.path.join(blob_root, e["sha256"]) if e.get("sha256") else None,
                    body_size=e.get("body_size", 0),
                )
            )
    return entries


def compacted_size(manifest: dict[str, Any], blob_root: str) -> int:
    return compact_size(plan_output_entries(manifest, blob_root))


def write_compacted(
    manifest: dict[str, Any], blob_root: str, out: BinaryIO
) -> int:
    """Stream the compacted single-segment uncompressed 070701 image."""
    entries = plan_output_entries(manifest, blob_root)
    total = 0
    for entry in entries:
        total += write_entry(out, entry)
    total += write_trailer(out)
    return total


def manifest_to_json_bytes(manifest: dict[str, Any]) -> bytes:
    return (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")


def atomic_write_json(path: str, obj: Any) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
