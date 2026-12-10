"""End-to-end core tests for the CPIO workbench (stdlib unittest).

Run:  python -I tests/test_core.py
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from app.compare import compare_manifests  # noqa: E402
from app.errors import ArchiveError  # noqa: E402
from app.model import write_compacted  # noqa: E402
from app.samplegen import CATALOG, ensure_samples, sample_path  # noqa: E402
from app.segment import parse_archive  # noqa: E402
from app.store import VersionStore  # noqa: E402
from app.server import build_server  # noqa: E402


class CoreTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.mkdtemp(prefix="cpio-wb-test-")
        cls.samples_dir = os.path.join(cls.home, "samples")
        ensure_samples(cls.samples_dir)
        cls.store = VersionStore(cls.home)
        cls.server = build_server(cls.home, "127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.server_thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True
        )
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=5)
        shutil.rmtree(cls.home, ignore_errors=True)

    def _sample(self, sample_id):
        return next(s for s in CATALOG if s.id == sample_id)

    def _create(self, sample_id, parent_id=None, name=None):
        spec = self._sample(sample_id)
        return self.store.create_from_sample(
            spec.public(sample_path(self.samples_dir, sample_id)),
            name=name, parent_id=parent_id,
        )

    def _entry(self, manifest, path):
        return next(e for e in manifest["paths"] if e["path"] == path)

    # -- sample inventory --------------------------------------------------

    def test_01_all_samples_built(self):
        ids = {s["id"] for s in ensure_samples(self.samples_dir)}
        self.assertEqual(len(ids), len(CATALOG))
        for spec in CATALOG:
            p = sample_path(self.samples_dir, spec.id)
            self.assertTrue(os.path.exists(p) and os.path.getsize(p) > 0, spec.id)

    def test_02_toobig_sample_is_small_on_disk(self):
        p = sample_path(self.samples_dir, "mal-gzip-toobig")
        self.assertLess(os.path.getsize(p), 2 * 1024 * 1024)

    # -- legal multiseg headline semantics ---------------------------------

    def test_10_multiseg_hardlink_last_body_pinned_after_override(self):
        m = self._create("legal-multiseg", name="T multiseg")
        # Tree contains the expected normalized paths.
        paths = {e["path"] for e in m["paths"]}
        for expected in [
            "etc", "etc/hostname", "etc/resolv.conf", "etc/motd",
            "etc/hosts-link", "data", "data/link-a", "data/link-last",
            "bin/sh", "var/log/boot.log",
        ]:
            self.assertIn(expected, paths, f"missing {expected}: {sorted(paths)}")
        # link-a keeps the pinned last-group body.
        a = self._entry(m, "data/link-a")
        self.assertEqual(a["type"], "regular")
        body_a = self.store.blobs.read_bytes(a["sha256"])
        self.assertEqual(body_a, b"SHARED-GROUP-BODY-v1\n")
        self.assertEqual(a["link_group"], m["links"][0]["id"])
        # link-last path was overridden by segment 2 with its own body.
        last = self._entry(m, "data/link-last")
        self.assertEqual(last["sha256"], __import__("hashlib").sha256(
            b"OVERRIDDEN-LAST-PATH\n").hexdigest())
        self.assertIsNone(last["link_group"])
        # Group record reports the last member overridden, sibling alive.
        g = m["links"][0]
        self.assertEqual(g["segment"], 1)
        self.assertEqual(g["device"], "0:0")
        self.assertEqual(g["inode"], 100)
        status = {mem["path"]: mem["survives"] for mem in g["members"]}
        self.assertEqual(status["data/link-a"], True)
        self.assertEqual(status["data/link-last"], False)
        self.assertIsNotNone(g["members"][1]["overridden_by"])
        # Segment list: raw, gzip, raw with right offsets/counts.
        comps = [s["compression"] for s in m["segments"]]
        self.assertEqual(comps, ["none", "gzip", "none"])
        self.assertEqual([s["entry_count"] for s in m["segments"]], [5, 4, 3])
        # Symlink target preserved.
        sh = self._entry(m, "bin/sh")
        self.assertEqual(self.store.blobs.read_bytes(sh["sha256"]), b"/bin/bash")
        self.assertEqual(sh["type"], "symlink")

    def test_11_gzip_prefix_normalization_and_dotdot_target(self):
        m = self._create("legal-gzip-prefix", name="T gzip prefix")
        paths = {e["path"] for e in m["paths"]}
        self.assertIn("root/secret.txt", paths)
        self.assertIn("relative.txt", paths)
        self.assertIn("deep/x.txt", paths)
        self.assertNotIn("/root/secret.txt", paths)
        self.assertNotIn("./relative.txt", paths)
        sec = self._entry(m, "root/secret.txt")
        self.assertEqual(self.store.blobs.read_bytes(sec["sha256"]), b"top-secret\n")
        link = self._entry(m, "etc/os-release")
        self.assertEqual(link["type"], "symlink")
        self.assertEqual(self.store.blobs.read_bytes(link["sha256"]),
                         b"../usr/lib/os-release")
        self.assertEqual(m["segments"][0]["compression"], "gzip")

    def test_12_intact_hardlink_group_and_roundtrip(self):
        m = self._create("legal-hardlink", name="T hardlink")
        g = next(g for g in m["links"] if g["inode"] == 500)
        self.assertEqual(len(g["members"]), 3)
        for p in ("assets/a.txt", "assets/b.txt", "assets/c.txt"):
            e = self._entry(m, p)
            self.assertEqual(e["sha256"], g["body_sha256"])
            self.assertEqual(
                self.store.blobs.read_bytes(e["sha256"]),
                b"LINKED-CONTENT-42\n",
            )
        # Download compacted image and re-import through the same pipeline.
        compact = os.path.join(self.home, "compact-hardlink.cpio")
        with open(compact, "wb") as f:
            n = write_compacted(m, self.store.blobs.blobs_dir, f)
        self.assertGreater(n, 0)
        parsed = parse_archive(compact, self.store.blobs)
        self.assertEqual(len(parsed.segments), 1)
        self.assertEqual(parsed.segments[0].compression, "none")
        rm = self.store.create_version(
            source_path=compact,
            source={"type": "reimport", "filename": "compact.cpio", "label": "rt"},
            name="T reimport hardlink",
        )
        diff = compare_manifests(m, rm)
        self.assertTrue(diff["equal"], json.dumps(diff, indent=2, ensure_ascii=False))

    def test_13_patch_override_last_group_path_across_versions(self):
        base = self._create("legal-hardlink", name="T hl base")
        patch = self._create("patch-override-link", parent_id=base["id"],
                             name="T patch c")
        # Chain linked.
        self.assertEqual(patch["parent_id"], base["id"])
        self.assertEqual(len(patch["chain"]), 1)
        a = self._entry(patch, "assets/a.txt")
        b = self._entry(patch, "assets/b.txt")
        c = self._entry(patch, "assets/c.txt")
        self.assertEqual(self.store.blobs.read_bytes(a["sha256"]),
                         b"LINKED-CONTENT-42\n")
        self.assertEqual(self.store.blobs.read_bytes(b["sha256"]),
                         b"LINKED-CONTENT-42\n")
        self.assertEqual(self.store.blobs.read_bytes(c["sha256"]),
                         b"PATCHED-C-LAST-BODY\n")
        self.assertEqual(
            c["sha256"],
            __import__("hashlib").sha256(b"PATCHED-C-LAST-BODY\n").hexdigest(),
        )
        # Base version manifest is immutable and unchanged.
        base_again = self.store.get_manifest(base["id"])
        self.assertEqual(self._entry(base_again, "assets/c.txt")["sha256"],
                         self._entry(base, "assets/c.txt")["sha256"])
        # Carried group now has only two survivors.
        carried = next(g for g in patch["links"] if g["id"] == base["id"] + ":g1")
        surv = {m["path"]: m["survives"] for m in carried["members"]}
        self.assertTrue(surv["assets/a.txt"])
        self.assertTrue(surv["assets/b.txt"])
        self.assertFalse(surv["assets/c.txt"])
        # Round-trip the patched version.
        compact = os.path.join(self.home, "compact-patched.cpio")
        with open(compact, "wb") as f:
            write_compacted(patch, self.store.blobs.blobs_dir, f)
        rm = self.store.create_version(
            source_path=compact,
            source={"type": "reimport", "filename": "p.cpio", "label": "rt2"},
            name="T reimport patched",
        )
        diff = compare_manifests(patch, rm)
        self.assertTrue(diff["equal"], json.dumps(diff, indent=2, ensure_ascii=False))

    def test_14_patch_update_overlays_paths(self):
        base = self._create("legal-multiseg", name="T multi base")
        patch = self._create("patch-update", parent_id=base["id"], name="T update")
        hosts = self._entry(patch, "etc/hosts")
        self.assertEqual(
            self.store.blobs.read_bytes(hosts["sha256"]),
            b"127.0.0.1 localhost\n10.0.0.99 edge\n",
        )
        conf = self._entry(patch, "etc/workbench.conf")
        self.assertEqual(self.store.blobs.read_bytes(conf["sha256"]),
                         b"feature=links\nfeature=stream\n")
        sh = self._entry(patch, "bin/sh")
        self.assertEqual(self.store.blobs.read_bytes(sh["sha256"]), b"/bin/dash")
        # Untouched base path remains.
        self.assertEqual(
            self.store.blobs.read_bytes(self._entry(patch, "etc/motd")["sha256"]),
            b"Welcome to the CPIO workbench\n",
        )

    # -- malformed samples -------------------------------------------------

    def test_20_malformed_samples_rejected_with_location(self):
        before = len(self.store.list_versions())
        expected = {
            "mal-bad-magic-head": ("bad_magic", 1),
            "mal-bad-magic-seg2": ("bad_magic", 2),
            "mal-gzip-bad-magic": ("bad_magic", 1),
            "mal-nonhex-header": ("non_hex_header", 1),
            "mal-name-no-nul": ("name_missing_nul", 1),
            "mal-dotdot": ("path_escape", 1),
            "mal-dir-body": ("dir_with_body", 1),
            "mal-trunc-header": ("truncated", 1),
            "mal-trunc-data": ("truncated", 1),
            "mal-no-trailer": ("missing_trailer", 1),
            "mal-gzip-corrupt": ("gzip_corrupt", 1),
            "mal-gzip-truncated": ("gzip_truncated", 1),
            "mal-gzip-toobig": ("gzip_too_large", 1),
            "mal-unsupported-type": ("unsupported_type", 1),
        }
        for sample_id, (code, seg) in expected.items():
            p = sample_path(self.samples_dir, sample_id)
            with self.subTest(sample=sample_id):
                try:
                    parse_archive(p, self.store.blobs)
                    self.fail(f"{sample_id} was accepted")
                except ArchiveError as exc:
                    self.assertEqual(exc.code, code,
                                     f"{sample_id}: code {exc.code} != {code} ({exc.reason})")
                    self.assertEqual(exc.segment, seg,
                                     f"{sample_id}: segment {exc.segment} != {seg}")
                    self.assertIsNotNone(exc.offset, f"{sample_id}: missing offset")
                    self.assertTrue(exc.reason)
        # No versions published by failures; service store intact.
        self.assertEqual(len(self.store.list_versions()), before)
        # A legal import still works after the storm of failures.
        ok = self._create("legal-gzip-prefix", name="T after failures")
        self.assertTrue(ok["id"])
        self.assertEqual(len(self.store.list_versions()), before + 1)

    def test_21_error_dict_shape(self):
        p = sample_path(self.samples_dir, "mal-bad-magic-seg2")
        try:
            parse_archive(p, self.store.blobs)
        except ArchiveError as exc:
            d = exc.to_dict()
            for key in ("code", "reason", "segment", "offset", "offset_hex"):
                self.assertIn(key, d)
            self.assertGreater(d["source_offset"], 0)
        else:
            self.fail("expected ArchiveError")

    # -- HTTP layer + concurrency ------------------------------------------

    def _http(self, method, path, body=None, headers=None, raw=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), data

    def test_30_health_and_samples_api(self):
        status, _, data = self._http("GET", "/api/health")
        self.assertEqual(status, 200)
        health = json.loads(data)
        self.assertTrue(health["ok"])
        status, _, data = self._http("GET", "/api/samples")
        self.assertEqual(status, 200)
        samples = json.loads(data)["samples"]
        self.assertEqual(len(samples), len(CATALOG))

    def test_31_json_create_and_download_roundtrip_http(self):
        payload = json.dumps({"sample_id": "legal-hardlink", "name": "HTTP hl"}).encode()
        status, _, data = self._http("POST", "/api/versions", payload,
                                     {"Content-Type": "application/json"})
        self.assertEqual(status, 201, data.decode())
        vid = json.loads(data)["version"]["id"]
        status, headers, data = self._http("GET", f"/api/versions/{vid}/download")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/x-cpio; charset=binary")
        self.assertTrue(data.startswith(b"070701"))
        self.assertIn(b"TRAILER!!!", data)
        # Content-Length matches the streamed body.
        self.assertEqual(int(headers["Content-Length"]), len(data))
        # Re-import via API and check comparison.
        status, _, data = self._http("POST", f"/api/versions/{vid}/reimport")
        self.assertEqual(status, 201, data.decode())
        comp = json.loads(data)["comparison"]
        self.assertTrue(comp["equal"], json.dumps(comp, indent=2))

    def test_32_raw_upload_malformed_returns_422_and_keeps_versions(self):
        before = len(self.store.list_versions())
        with open(sample_path(self.samples_dir, "mal-dotdot"), "rb") as fh:
            bad = fh.read()
        status, _, data = self._http(
            "POST", "/api/versions", bad,
            {"Content-Type": "application/octet-stream", "X-Filename": "evil.cpio"},
        )
        self.assertEqual(status, 422)
        err = json.loads(data)["error"]
        self.assertEqual(err["code"], "path_escape")
        self.assertEqual(err["segment"], 1)
        self.assertIsNotNone(err["offset"])
        self.assertEqual(len(self.store.list_versions()), before)

    def test_33_multipart_upload_legal(self):
        spec = self._sample("legal-gzip-prefix")
        with open(sample_path(self.samples_dir, spec.id), "rb") as fh:
            body_bytes = fh.read()
        boundary = "----wb-test-boundary-1234"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="name"\r\n\r\n'
            f"multipart 建版\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="g.cpio"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode() + body_bytes + f"\r\n--{boundary}--\r\n".encode()
        status, _, data = self._http(
            "POST", "/api/versions", body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}",
             "Content-Length": str(len(body))},
        )
        self.assertEqual(status, 201, data.decode())
        version = json.loads(data)["version"]
        self.assertEqual(version["source"]["type"], "upload")
        self.assertEqual(version["source"]["filename"], "g.cpio")

    def test_34_concurrent_download_does_not_block_merge(self):
        # Publish a sizable version (the toobig sample is rejected, so use
        # the multiseg sample which has many blobs; download in a thread
        # while another thread creates a new version).
        base = self._create("legal-multiseg", name="T concurrency base")
        results = {}

        def slow_download():
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
            conn.request("GET", f"/api/versions/{base['id']}/download")
            resp = conn.getresponse()
            buf = b""
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                buf += chunk
            results["download_status"] = resp.status
            results["download_len"] = len(buf)
            conn.close()

        t = threading.Thread(target=slow_download)
        t.start()
        time.sleep(0.05)
        # Merge while download is in flight.
        m = self._create("patch-update", parent_id=base["id"], name="T concurrent patch")
        results["merge_ok"] = bool(m["id"])
        t.join(timeout=30)
        self.assertTrue(results.get("merge_ok"))
        self.assertEqual(results.get("download_status"), 200)
        self.assertGreater(results.get("download_len", 0), 100)

    def test_35_slow_trickle_download_blocks_only_its_own_thread(self):
        """A client trickling a large download must not delay a new merge."""
        import socket
        from app.cpio import OutputEntry, write_trailer, write_entry

        big_path = os.path.join(self.home, "big-archive.cpio")
        big_size = 24 * 1024 * 1024
        body_path = os.path.join(self.home, "big-body.bin")
        with open(body_path, "wb") as bf:
            # Highly compressible? It is an uncompressed cpio body; use a
            # repeating pattern so the file is real bytes on disk.
            chunk = (b"cpio-slow-download-pattern-0123456789\n" * 1024)
            written = 0
            while written < big_size:
                take = min(len(chunk), big_size - written)
                bf.write(chunk[:take])
                written += take
        with open(big_path, "wb") as af:
            write_entry(af, OutputEntry(
                path="big/data.bin", mode=0o100644, ino=9001, nlink=1,
                blob_path=body_path, body_size=big_size,
            ))
            write_trailer(af)
        big = self.store.create_version(
            source_path=big_path,
            source={"type": "upload", "filename": "big.cpio", "label": "big slow"},
            name="T big slow download",
        )
        # Open a raw socket and request the download.
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=30)
        sock.sendall(
            f"GET /api/versions/{big['id']}/download HTTP/1.1\r\n"
            "Host: localhost\r\nConnection: close\r\n\r\n".encode()
        )
        # Read response headers.
        header_buf = b""
        while b"\r\n\r\n" not in header_buf:
            part = sock.recv(4096)
            if not part:
                break
            header_buf += part
        head_bytes, _, leftover = header_buf.partition(b"\r\n\r\n")
        self.assertIn(b"200 OK", head_bytes.split(b"\r\n")[0])
        headers = dict(
            (line.split(b":", 1)[0].decode().lower(), line.split(b":", 1)[1].strip().decode())
            for line in head_bytes.split(b"\r\n")[1:] if b":" in line
        )
        total_len = int(headers["content-length"])
        self.assertGreater(total_len, big_size)

        # Trickle the body slowly in a background reader thread.
        received = {"n": len(leftover)}
        stop = threading.Event()

        def trickle():
            buf = leftover
            while not stop.is_set():
                try:
                    chunk = sock.recv(65536)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                received["n"] += len(chunk)
                time.sleep(0.02)
            received["buf_len"] = len(buf)

        reader = threading.Thread(target=trickle, daemon=True)
        reader.start()
        time.sleep(0.4)  # let the server block on the slow socket

        # A new merge must complete quickly despite the stalled download.
        t0 = time.monotonic()
        status, _, data = self._http(
            "POST", "/api/versions",
            json.dumps({"sample_id": "legal-gzip-prefix", "name": "T merge during slow dl"}).encode(),
            {"Content-Type": "application/json"},
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(status, 201, data.decode())
        self.assertLess(elapsed, 15.0, f"merge took {elapsed:.1f}s while download was slow")
        stop.set()
        sock.close()
        reader.join(timeout=10)
        self.assertGreater(received["n"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
