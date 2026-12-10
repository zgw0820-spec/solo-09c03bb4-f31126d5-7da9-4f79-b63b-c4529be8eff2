"""Compare two resolved version manifests for re-import consistency."""

from __future__ import annotations

from typing import Any


def path_fingerprint(entry: dict[str, Any]) -> tuple:
    return (
        entry["type"],
        entry["mode"],
        entry.get("uid", 0),
        entry.get("gid", 0),
        entry.get("mtime", 0),
        entry.get("sha256"),
        entry.get("body_size", 0),
    )


def link_signatures(manifest: dict[str, Any]) -> set[tuple]:
    """Signature of every currently-active multi-link group."""
    sigs: set[tuple] = set()
    for group in manifest.get("links", []):
        survivors = sorted(
            m["path"] for m in group.get("members", []) if m.get("survives")
        )
        if len(survivors) >= 2:
            sigs.add((tuple(survivors), group.get("body_sha256"), group.get("body_size")))
    # Entries tagged with a group id whose group record may be absent in a
    # freshly re-imported manifest are covered by the same data above.
    return sigs


def compare_manifests(original: dict[str, Any], reimported: dict[str, Any]) -> dict[str, Any]:
    a = {e["path"]: e for e in original["paths"]}
    b = {e["path"]: e for e in reimported["paths"]}
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    changed: list[dict[str, Any]] = []
    fields = ("type", "mode", "uid", "gid", "mtime", "sha256", "body_size")
    for path in sorted(set(a) & set(b)):
        fa = path_fingerprint(a[path])
        fb = path_fingerprint(b[path])
        if fa != fb:
            diffs = {}
            for name, va, vb in zip(fields, fa, fb):
                if va != vb:
                    diffs[name] = {"original": va, "reimported": vb}
            changed.append({"path": path, "differences": diffs})
    links_a = link_signatures(original)
    links_b = link_signatures(reimported)
    links_missing = sorted(
        {"members": list(m), "body_sha256": sha, "body_size": size}
        for m, sha, size in links_a - links_b
    )
    links_added = sorted(
        {"members": list(m), "body_sha256": sha, "body_size": size}
        for m, sha, size in links_b - links_a
    )
    equal = not (only_a or only_b or changed or links_missing or links_added)
    return {
        "equal": equal,
        "only_in_original": only_a,
        "only_in_reimported": only_b,
        "changed": changed,
        "link_groups_missing_after_reimport": links_missing,
        "link_groups_added_after_reimport": links_added,
        "original_path_count": len(a),
        "reimported_path_count": len(b),
    }
