#!/usr/bin/env python3
"""Generate the built-in sample catalog into a directory.

Usage:
    python3 scripts/build_samples.py [OUTPUT_DIR]

Default output is ``data/samples`` next to the repository root.  The same
catalog is generated automatically by the server on first start, so this
script is mainly useful for inspection / packaging.
"""

from __future__ import annotations

import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from app.samplegen import CATALOG, ensure_samples  # noqa: E402


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--force"]
    force = "--force" in sys.argv
    out = args[0] if args else os.path.join(REPO_ROOT, "data", "samples")
    public = ensure_samples(out, force=force)
    print(f"built {len(public)} samples in {out}")
    for s in public:
        print(f"  [{s['group']:9s}] {s['id']:<24s} {s['size']:>9d} B  {s['name']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
