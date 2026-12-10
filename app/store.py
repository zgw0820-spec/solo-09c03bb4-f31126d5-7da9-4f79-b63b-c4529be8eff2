"""On-disk version store and upload spooling.

Layout under ``WORKBENCH_HOME`` (default ``./data``)::

    store.json                 # small index of published versions
    blobs/<sha256>             # content-addressed bodies
    tmp/                       # temporary decompression / blob files
    uploads/<uuid>.bin         # streamed upload spools (parsed then archived)
    samples/<sample-id>.bin    # built-in sample archives
    versions/<vid>/
        manifest.json          # immutable full resolved manifest
        source.bin             # exact archive bytes this version imported

Published manifests are immutable; the index is rewritten atomically under
a short-lived lock.  Parsing/merge happens outside the index lock so that
slow downloads (which only read version directories) never block merges.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import uuid
from typing import Any

from .blobs import BlobStore
from .errors import ArchiveError
from .model import (
    atomic_write_json,
    compose_manifest,
    new_version_id,
    now_iso,
    resolve_import,
)
from .segment import parse_archive


class VersionStore:
    def __init__(self, home: str):
        self.home = os.path.abspath(home)
        self.versions_dir = os.path.join(self.home, "versions")
        self.uploads_dir = os.path.join(self.home, "uploads")
        self.samples_dir = os.path.join(self.home, "samples")
        self.index_path = os.path.join(self.home, "store.json")
        for d in (
            self.home,
            self.versions_dir,
            self.uploads_dir,
            self.samples_dir,
        ):
            os.makedirs(d, exist_ok=True)
        self.blobs = BlobStore(self.home)
        self._lock = threading.RLock()
        self._index = self._load_index()

    # -- index -------------------------------------------------------------

    def _load_index(self) -> dict[str, Any]:
        if os.path.exists(self.index_path):
            try:
                with open(self.index_path, "rb") as f:
                    data = json.loads(f.read().decode("utf-8"))
                if isinstance(data, dict) and isinstance(data.get("versions"), list):
                    return data
            except (OSError, json.JSONDecodeError):
                # A corrupt index must not take the service down; rename and
                # start fresh rather than risking data loss of version dirs.
                backup = self.index_path + ".corrupt-" + uuid.uuid4().hex[:8]
                try:
                    os.replace(self.index_path, backup)
                except OSError:
                    pass
        return {"versions": []}

    def _save_index_locked(self) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".store-", suffix=".tmp", dir=self.home)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(
                    json.dumps(self._index, ensure_ascii=False, indent=2).encode("utf-8")
                )
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.index_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def list_versions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._index["versions"]]

    def get_index_entry(self, vid: str) -> dict[str, Any] | None:
        with self._lock:
            for v in self._index["versions"]:
                if v["id"] == vid:
                    return dict(v)
        return None

    def version_dir(self, vid: str) -> str:
        return os.path.join(self.versions_dir, vid)

    def manifest_path(self, vid: str) -> str:
        return os.path.join(self.version_dir(vid), "manifest.json")

    def get_manifest(self, vid: str) -> dict[str, Any]:
        path = self.manifest_path(vid)
        with open(path, "rb") as f:
            return json.loads(f.read().decode("utf-8"))

    def manifest_exists(self, vid: str) -> bool:
        return os.path.exists(self.manifest_path(vid))

    # -- upload spool ------------------------------------------------------

    def spool_upload(self, stream, declared_length: int | None = None) -> str:
        """Stream an HTTP request body to ``uploads/<uuid>.bin``."""
        upload_id = uuid.uuid4().hex
        path = os.path.join(self.uploads_dir, f"{upload_id}.bin")
        total = 0
        with open(path, "wb") as out:
            while True:
                chunk = stream.read(1 << 16)
                if not chunk:
                    break
                out.write(chunk)
                total += len(chunk)
                if declared_length is not None and total > declared_length:
                    # Should not happen for a correct Content-Length reader;
                    # guard anyway against runaway bodies.
                    break
        return path

    # -- version creation --------------------------------------------------

    def create_version(
        self,
        *,
        source_path: str,
        source: dict[str, Any],
        name: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        """Parse ``source_path`` and publish a new (possibly patch) version.

        Raises :class:`ArchiveError` on any validation failure; in that case
        no version directory/index entry is created and existing versions
        are untouched.
        """
        parent = None
        if parent_id is not None:
            parent = self.get_manifest(parent_id)

        # Parsing + blob spooling happens fully before any publication.
        result = parse_archive(source_path, self.blobs)

        vid = new_version_id()
        created_at = now_iso()
        if not name:
            label = source.get("label") or source.get("filename") or "archive"
            if parent is not None:
                n = sum(1 for v in self.list_versions() if v.get("parent_id") == parent_id) + 1
                name = f"补丁版 · {label} #{n}"
            else:
                name = f"建版 · {label}"

        resolved = resolve_import(result, vid)
        manifest = compose_manifest(
            version_id=vid,
            name=name,
            parent=parent,
            source=source,
            resolved=resolved,
            created_at=created_at,
        )
        manifest["stats"]["segment_count"] = len(result.segments)

        vdir = self.version_dir(vid)
        os.makedirs(vdir, exist_ok=True)
        # Preserve the exact imported bytes for audit / offline re-check.
        archived_source = os.path.join(vdir, "source.bin")
        try:
            os.link(source_path, archived_source)
        except OSError:
            shutil.copyfile(source_path, archived_source)

        atomic_write_json(self.manifest_path(vid), manifest)

        summary = {
            "id": vid,
            "name": manifest["name"],
            "parent_id": parent_id,
            "created_at": created_at,
            "source": source,
            "stats": {
                **manifest["stats"],
                "segment_count": len(result.segments),
            },
            "download_url": f"/api/versions/{vid}/download",
            "detail_url": f"/api/versions/{vid}",
        }
        with self._lock:
            self._index["versions"].append(summary)
            self._save_index_locked()
        return manifest

    def create_from_sample(self, sample: dict[str, Any], *, name: str | None = None,
                           parent_id: str | None = None) -> dict[str, Any]:
        sample_path_str = sample.get("path") or os.path.join(
            self.samples_dir, f"{sample['id']}.bin"
        )
        source = {
            "type": "sample",
            "sample_id": sample["id"],
            "filename": sample.get("filename") or f"{sample['id']}.cpio",
            "label": sample.get("name", sample["id"]),
            "size": sample.get("size"),
        }
        return self.create_version(
            source_path=sample_path_str,
            source=source,
            name=name,
            parent_id=parent_id,
        )

    def create_from_upload(
        self,
        spool_path: str,
        *,
        filename: str,
        size: int,
        name: str | None = None,
        parent_id: str | None = None,
        cleanup_spool: bool = True,
    ) -> dict[str, Any]:
        source = {
            "type": "upload",
            "filename": filename,
            "label": filename,
            "size": size,
        }
        try:
            return self.create_version(
                source_path=spool_path,
                source=source,
                name=name,
                parent_id=parent_id,
            )
        finally:
            if cleanup_spool:
                try:
                    os.unlink(spool_path)
                except OSError:
                    pass
