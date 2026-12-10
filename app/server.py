"""HTTP workbench server (stdlib only, threaded).

Run locally::

    python -m app.server            # listens on 0.0.0.0:8080
    WORKBENCH_PORT=9000 python -m app.server

Environment:
    WORKBENCH_HOST   bind address (default 0.0.0.0)
    WORKBENCH_PORT   bind port   (default 8080)
    WORKBENCH_HOME   data directory (default ./data)

Every connection is handled in its own thread; version metadata is immutable
after publication and downloads stream straight from blob files, so a slow
download cannot block a concurrent merge.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .compare import compare_manifests
from .errors import ApiError, ArchiveError
from .model import compacted_size, write_compacted
from .multipart import parse_multipart_upload
from .samplegen import CATALOG, CATALOG_BY_ID, ensure_samples, sample_path
from .store import VersionStore
from .multipart import LimitedPushbackReader

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

MAX_JSON_BODY = 2 * 1024 * 1024


class WorkbenchHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CpioWorkbench/1.0"

    # Quieter logs; errors still go to stderr.
    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(
            "[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args)
        )

    @property
    def store(self) -> VersionStore:
        return self.server.store  # type: ignore[attr-defined]

    # -- response helpers --------------------------------------------------

    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_error(self, status: int, code: str, message: str,
                    detail: dict | None = None) -> None:
        self._send_json(status, {"ok": False, "error": {
            "code": code, "message": message, **(detail or {})
        }})

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_JSON_BODY:
            raise ApiError(413, "body_too_large", "JSON request body too large")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "bad_json", f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "bad_json", "JSON body must be an object")
        return data

    def _spool_raw_upload(self) -> tuple[str, str, int]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise ApiError(400, "empty_upload", "upload body is empty")
        filename = self.headers.get("X-Filename") or "upload.cpio"
        filename = os.path.basename(urllib.parse.unquote(filename)) or "upload.cpio"
        spool = os.path.join(
            self.store.uploads_dir, f"raw-{threading.get_ident()}-{time.time_ns()}.bin"
        )
        reader = LimitedPushbackReader(self.rfile, length)
        total = 0
        with open(spool, "wb") as out:
            while True:
                chunk = reader.read(1 << 16)
                if not chunk:
                    break
                out.write(chunk)
                total += len(chunk)
        return spool, filename, total

    def _handle_upload_create(self, parent_id: str | None) -> None:
        ctype = self.headers.get("Content-Type", "")
        name = self.headers.get("X-Version-Name")
        name = urllib.parse.unquote(name) if name else None

        if "application/json" in ctype:
            payload = self._read_json_body()
            sample_id = payload.get("sample_id")
            if not sample_id:
                raise ApiError(400, "missing_sample", "JSON body must provide sample_id")
            try:
                spec = next(s for s in CATALOG if s.id == sample_id)
            except StopIteration:
                raise ApiError(404, "unknown_sample", f"unknown sample: {sample_id}")
            sample_path_str = sample_path(self.store.samples_dir, sample_id)
            # Ensure the sample file exists (startup normally built it).
            ensure_samples(self.store.samples_dir)
            parent = parent_id or payload.get("parent_id")
            manifest = self.store.create_from_sample(
                spec.public(sample_path_str), name=payload.get("name") or name,
                parent_id=parent,
            )
            self._send_json(201, {"ok": True, "version": self._summary(manifest)})
            return

        if ctype.startswith("multipart/form-data"):
            match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype)
            if not match:
                raise ApiError(400, "bad_multipart", "multipart Content-Type missing boundary")
            boundary = (match.group(1) or match.group(2) or "").strip()
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                raise ApiError(400, "empty_upload", "multipart body is empty")
            spool, filename, fields, size = parse_multipart_upload(
                self.rfile, length, boundary, self.store.uploads_dir
            )
            name = fields.get("name") or name
            try:
                manifest = self.store.create_from_upload(
                    spool, filename=filename or "upload.cpio", size=size,
                    name=name, parent_id=parent_id,
                )
            finally:
                try:
                    os.unlink(spool)
                except OSError:
                    pass
            self._send_json(201, {"ok": True, "version": self._summary(manifest)})
            return

        # Default: raw application/octet-stream archive body (the web UI uses
        # fetch() with a File body and X-Filename).
        spool, filename, size = self._spool_raw_upload()
        try:
            manifest = self.store.create_from_upload(
                spool, filename=filename, size=size, name=name, parent_id=parent_id
            )
        finally:
            try:
                os.unlink(spool)
            except OSError:
                pass
        self._send_json(201, {"ok": True, "version": self._summary(manifest)})

    @staticmethod
    def _summary(manifest: dict) -> dict:
        return {
            "id": manifest["id"],
            "name": manifest["name"],
            "parent_id": manifest.get("parent_id"),
            "created_at": manifest["created_at"],
            "source": manifest.get("source"),
            "stats": manifest.get("stats"),
            "download_url": f"/api/versions/{manifest['id']}/download",
        }

    # -- GET routes --------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path)
            query = urllib.parse.parse_qs(parsed.query)

            if path in STATIC_FILES:
                self._serve_static(path)
                return
            if path == "/api/health":
                self._send_json(200, {
                    "ok": True,
                    "service": "cpio-multi-segment-workbench",
                    "home": self.store.home,
                    "sample_count": len(CATALOG),
                    "version_count": len(self.store.list_versions()),
                })
                return
            if path == "/api/samples":
                samples = ensure_samples(self.store.samples_dir)
                self._send_json(200, {"samples": samples})
                return
            if path == "/api/versions":
                self._send_json(200, {"versions": self.store.list_versions()})
                return

            m = re.fullmatch(r"/api/versions/([^/]+)(/download|/file)?", path)
            if m:
                vid = m.group(1)
                action = m.group(2) or ""
                if not self.store.manifest_exists(vid):
                    raise ApiError(404, "version_not_found", f"version {vid} does not exist")
                if action == "/download":
                    self._serve_download(vid)
                    return
                if action == "/file":
                    self._serve_file(vid, query)
                    return
                manifest = self.store.get_manifest(vid)
                self._send_json(200, {"ok": True, "version": manifest})
                return

            self._send_error(404, "not_found", f"no route for {path}")
        except ApiError as exc:
            self._send_error(exc.status, exc.code, exc.message, exc.detail)
        except ArchiveError as exc:
            self._send_json(422, {"ok": False, "error": exc.to_dict()})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # pragma: no cover - defensive boundary
            traceback.print_exc()
            self._send_error(500, "internal", f"server error: {exc}")

    # -- POST routes -------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802
        try:
            if self.headers.get("Expect", "").lower() == "100-continue":
                # Let curl-style clients send the body immediately.
                self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                self.wfile.flush()
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path)

            if path == "/api/versions":
                self._handle_upload_create(parent_id=None)
                return

            m = re.fullmatch(r"/api/versions/([^/]+)/patches", path)
            if m:
                vid = m.group(1)
                if not self.store.manifest_exists(vid):
                    raise ApiError(404, "version_not_found", f"parent version {vid} missing")
                self._handle_upload_create(parent_id=vid)
                return

            m = re.fullmatch(r"/api/versions/([^/]+)/reimport", path)
            if m:
                self._serve_reimport(m.group(1))
                return

            self._send_error(404, "not_found", f"no route for POST {path}")
        except ApiError as exc:
            self._send_error(exc.status, exc.code, exc.message, exc.detail)
        except ArchiveError as exc:
            self._send_json(422, {"ok": False, "error": exc.to_dict()})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # pragma: no cover
            traceback.print_exc()
            self._send_error(500, "internal", f"server error: {exc}")

    # -- static / downloads ------------------------------------------------

    def _serve_static(self, key: str) -> None:
        filename, ctype = STATIC_FILES[key]
        full = os.path.join(WEB_DIR, filename)
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            self._send_error(404, "static_missing", filename)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_download(self, vid: str) -> None:
        manifest = self.store.get_manifest(vid)
        blob_root = self.store.blobs.blobs_dir
        total = compacted_size(manifest, blob_root)
        ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", manifest["name"])[:60].strip("_") or "version"
        encoded = urllib.parse.quote(f"{manifest['name']}-compacted.cpio")
        self.send_response(200)
        self.send_header("Content-Type", "application/x-cpio; charset=binary")
        self.send_header("Content-Length", str(total))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{ascii_name}-compacted.cpio"; filename*=UTF-8\'\'{encoded}',
        )
        self.send_header("X-Cpio-Format", "newc-070701-single-segment-uncompressed")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        # Streaming write; a slow client only blocks this handler thread.
        written = write_compacted(manifest, blob_root, self.wfile)
        if written != total:
            sys.stderr.write(
                f"download {vid}: size mismatch planned={total} written={written}\n"
            )

    def _serve_file(self, vid: str, query: dict[str, list[str]]) -> None:
        manifest = self.store.get_manifest(vid)
        wanted = (query.get("path") or [""])[0]
        entry = next((e for e in manifest["paths"] if e["path"] == wanted), None)
        if entry is None:
            raise ApiError(404, "entry_not_found", f"path {wanted!r} not in version {vid}")
        if entry["type"] == "dir":
            self._send_json(200, {"ok": True, "entry": entry, "is_dir": True})
            return
        sha = entry.get("sha256")
        if not sha:
            raise ApiError(404, "body_missing", f"no body stored for {wanted!r}")
        blob_path = self.store.blobs.blob_path(sha)
        if not os.path.exists(blob_path):
            raise ApiError(404, "blob_missing", f"blob {sha} is unavailable")
        size = os.path.getsize(blob_path)
        ctype = "text/plain; charset=utf-8" if entry["type"] == "symlink" else (
            mimetypes.guess_type(wanted)[0] or "application/octet-stream"
        )
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        if entry["type"] == "symlink":
            target = self.store.blobs.read_bytes(sha, limit=4096).decode(
                "utf-8", errors="replace"
            )
            self.send_header("X-Cpio-Type", "symlink")
            self.send_header("X-Symlink-Target", urllib.parse.quote(target))
        if (query.get("download") or [""])[0] == "1":
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{os.path.basename(wanted)}"',
            )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(blob_path, "rb") as f:
                while True:
                    chunk = f.read(1 << 16)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_reimport(self, vid: str) -> None:
        original = self.store.get_manifest(vid)
        tmp_path = os.path.join(
            self.store.home, "tmp", f"reimport-{vid}-{time.time_ns()}.cpio"
        )
        os.makedirs(os.path.dirname(tmp_path), exist_ok=True)
        try:
            with open(tmp_path, "wb") as out:
                write_compacted(original, self.store.blobs.blobs_dir, out)
            reimported = self.store.create_version(
                source_path=tmp_path,
                source={
                    "type": "reimport",
                    "filename": f"{vid}-compacted.cpio",
                    "label": f"重导入 {original['name']}",
                    "size": os.path.getsize(tmp_path),
                    "reimport_of": vid,
                },
                name=f"重导入校验 · {original['name']}",
            )
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        comparison = compare_manifests(original, reimported)
        self._send_json(201, {
            "ok": True,
            "version": self._summary(reimported),
            "comparison": comparison,
        })


def build_server(home: str, host: str, port: int) -> ThreadingHTTPServer:
    store = VersionStore(home)
    ensure_samples(store.samples_dir)
    server = ThreadingHTTPServer((host, port), WorkbenchHandler)
    server.daemon_threads = True
    server.allow_reuse_address = True
    server.store = store  # type: ignore[attr-defined]
    return server


def seed_demo_version(store: VersionStore) -> None:
    """On a completely empty data home, publish the flagship sample so the
    workbench opens with a real multi-segment/hardlink example."""
    if store.list_versions():
        return
    try:
        ensure_samples(store.samples_dir)
        spec = CATALOG_BY_ID["legal-multiseg"]
        store.create_from_sample(
            spec.public(sample_path(store.samples_dir, spec.id)),
            name="演示版 · 三段多段硬链接末体覆盖",
        )
        print("seeded demo version from legal-multiseg sample")
    except Exception:  # noqa: BLE001 - seeding must never block startup
        traceback.print_exc()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    host = os.environ.get("WORKBENCH_HOST", "0.0.0.0")
    port = int(os.environ.get("WORKBENCH_PORT", "8080"))
    home = os.environ.get("WORKBENCH_HOME", os.path.join(os.getcwd(), "data"))
    if argv:
        if argv[0] in ("-h", "--help"):
            print("usage: python -m app.server [port]")
            return 0
        port = int(argv[0])
    server = build_server(home, host, port)
    store = server.store
    seed_demo_version(store)
    print(f"CPIO multi-segment workbench listening on http://{host}:{port}")
    print(f"data home: {store.home}")
    print(f"samples: {len(CATALOG)} built in {store.samples_dir}")
    print(f"published versions: {len(store.list_versions())}")

    import signal

    def _shutdown(signum, frame):  # noqa: ARG001
        print(f"\nreceived signal {signum}, shutting down…")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
