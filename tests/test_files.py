import concurrent.futures
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("cua_files", Path(__file__).resolve().parents[1] / "files/cua_files.py")
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


class FileTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        base = Path(td.name)
        self.root = base / "workspace"
        self.root.mkdir()
        st = base / "state"
        config = patch.multiple(f, WORKSPACE=str(self.root), STATE=str(st),
                                LOCAL_SPACE="example-gateway", SPACES=frozenset({"example-gateway", "example-worker"}),
                                TOKENS=str(st / "tokens"), STAGE=str(st / "staging"),
                                log=lambda _msg: None)
        self.addCleanup(config.stop)
        config.start()
        f.secure_dirs()

    def record(self, op, name="sample.bin", expires=600):
        token = secrets.token_urlsafe(32)
        new = {"space": f.LOCAL_SPACE, "op": op, "path": str(self.root / name),
               "overwrite": False, "exp": int(time.time()) + expires}
        Path(f.tpath(token)).write_text(json.dumps(new), encoding="utf-8")
        return token

    def request(self, srv, method, token, body=None, headers=None):
        client = http.client.HTTPConnection(*srv.server_address, timeout=4)
        try:
            client.request(method, "/f/" + token, body=body, headers=headers or {})
            r = client.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            client.close()

    def server(self):
        srv = f.S(("127.0.0.1", 0), f.H)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        def stop():
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3)
        self.addCleanup(stop)
        return srv

    def test_token_operation_expiry_and_atomic_claim(self):
        token = self.record("download")
        self.assertIsNone(f.take(token, "upload"))
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as workers:
            results = list(workers.map(lambda _: f.take(token, "download"), range(24)))
        self.assertEqual(sum(x is not None for x in results), 1)
        self.assertIsNone(f.take(token, "download"))
        self.assertIsNone(f.take(self.record("download", expires=-1), "download"))

    def test_temporary_record_error_and_sweep(self):
        token = self.record("download")
        p = Path(f.tpath(token))
        p.write_text("incomplete", encoding="utf-8")
        self.assertIsNone(f.take(token, "download"))
        os.utime(p, (1, 1))
        f.sweep()
        self.assertFalse(p.exists())

    def test_canonical_workspace_target(self):
        for target in (str(self.root), str(self.root) + "/.", str(self.root) + "/x/../file",
                       str(self.root) + "//file", str(self.root / "control\nname"), "/tmp/file"):
            with self.subTest(target=target), self.assertRaises(f.TransferError):
                f.path_parts(target)
        self.assertEqual(f.path_parts(str(self.root / "sub" / "文档")), ["sub", "文档"])

    def test_normal_publication_and_atomic_no_overwrite(self):
        target = self.root / "nested" / "item"
        def store(i):
            try:
                f.store_upload(str(target), False, io.BytesIO(bytes([i])), 1)
                return i
            except FileExistsError:
                return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as workers:
            winners = tuple(x for x in workers.map(store, range(18)) if x is not None)
        self.assertEqual(len(winners), 1)
        self.assertEqual(target.read_bytes(), bytes(winners))
        f.store_upload(str(target), True, io.BytesIO(b"replacement"), 11)
        self.assertEqual(target.read_bytes(), b"replacement")
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_boundary_rejects_non_regular_and_linked_components(self):
        base = self.root.parent
        outside = base / "private"
        outside.mkdir()
        (outside / "item").write_bytes(b"inert")
        (self.root / "linked").symlink_to(outside, target_is_directory=True)
        (self.root / "linkedfile").symlink_to(outside / "item")
        os.mkfifo(self.root / "not-file")
        for target in (self.root / "linked" / "item", self.root / "linkedfile", self.root / "not-file"):
            with self.subTest(target=target), self.assertRaises((f.TransferError, OSError)):
                with f.open_download(str(target)):
                    pass
            with self.subTest(target=target), self.assertRaises((f.TransferError, OSError)):
                f.store_upload(str(target), True, io.BytesIO(b"new"), 3)
        self.assertEqual((outside / "item").read_bytes(), b"inert")

    def test_incomplete_upload_leaves_no_target(self):
        target = self.root / "sample.bin"
        with self.assertRaises(f.TransferError):
            f.store_upload(str(target), False, io.BytesIO(b"a"), 2)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_http_round_trip_and_no_reuse(self):
        srv = self.server()
        upload = self.record("upload", "文档.bin")
        self.assertEqual(self.request(srv, "GET", upload)[0], 404)
        self.assertEqual(self.request(srv, "PUT", upload, b"123456789")[0], 201)
        self.assertEqual(self.request(srv, "PUT", upload, b"a")[0], 404)
        download = self.record("download", "文档.bin")
        status, headers, content = self.request(srv, "GET", download)
        self.assertEqual((status, content), (200, b"123456789"))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("%E6%96%87%E6%A1%A3.bin", headers["Content-Disposition"])
        self.assertEqual(self.request(srv, "GET", download)[0], 404)

    def test_http_size_limit_does_not_spend_token(self):
        srv = self.server()
        token = self.record("upload")
        status, _, _ = self.request(srv, "PUT", token, headers={"Content-Length": str(f.MAX_BYTES + 1)})
        self.assertEqual(status, 413)
        self.assertEqual(self.request(srv, "PUT", token, b"1")[0], 201)
        self.assertEqual((self.root / "sample.bin").read_bytes(), b"1")


if __name__ == "__main__":
    unittest.main()
