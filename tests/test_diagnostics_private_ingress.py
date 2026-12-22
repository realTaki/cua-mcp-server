import http.client
import json
import threading
import unittest
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from diagnostics import private_ingress as edge


class BindAndIdentityTests(unittest.TestCase):
    def test_tailnet_only(self):
        self.assertEqual(edge.tailnet_address("100.64.0.1"), "100.64.0.1")
        for addr in ("0.0.0.0", "127.0.0.1", "192.0.2.1", "::1"):
            with self.assertRaises(ValueError):
                edge.tailnet_address(addr)
        self.assertEqual(edge.INTERFACE, b"tailscale0")
        self.assertNotEqual(edge.LISTEN_PORT, edge.UPSTREAM_PORT)

    def test_interface_must_roundtrip(self):
        class Sock:
            value = b""
            def setsockopt(self, *_args):
                self.value = _args[-1]
            def getsockopt(self, *_args):
                return self.value
        s = Sock()
        edge.bind_tailscale(s)
        self.assertEqual(s.value, b"tailscale0\0")
        with patch.object(s, "getsockopt", return_value=b""):
            with self.assertRaises(OSError):
                edge.bind_tailscale(s)

    def test_whois_fails_closed(self):
        good = json.dumps({"Node": {"StableID": "n-verified"}}).encode()
        with patch.object(edge.subprocess, "run") as cmd:
            cmd.return_value.stdout = good
            self.assertEqual(edge.peer_identity("100.64.0.1"), "n-verified")
            self.assertEqual(cmd.call_args.args[0][-1], "100.64.0.1")
            for invalid in (b"bad json", b'{"Node":{"StableID":""}}', b'{"Node":0}'):
                cmd.return_value.stdout = invalid
                self.assertIsNone(edge.peer_identity("100.64.0.1"))
            cmd.side_effect = edge.subprocess.TimeoutExpired("redacted", 2)
            self.assertIsNone(edge.peer_identity("100.64.0.1"))


class Worker(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers["Content-Length"])
        body = self.rfile.read(n)
        self.server.requests.append((self.path, dict(self.headers), body))
        auth = self.headers.get("Authorization")
        status = self.server.expected_status or (200 if auth == "Bearer synthetic-token" else 401)
        data = b'{"ok":true}' if status == 200 else b'{"error":"unauthorized"}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Set-Cookie", "not-forwarded")
        if status == 401:
            self.send_header("WWW-Authenticate", edge.CHALLENGE)
        self.end_headers()
        self.wfile.write(data)
    def log_message(self, *_args):
        pass


class SocketIntegrationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        # Normal local sockets for protocol tests; no real Tailscale addresses, credentials or calls.
        stack.enter_context(patch.object(edge, "bind_tailscale"))
        self.identity = stack.enter_context(patch.object(edge, "peer_identity", return_value="n-fixture"))
        self.worker = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Worker))
        self.worker.requests = []
        self.worker.expected_status = None
        self.proxy = stack.enter_context(edge.Ingress(("127.0.0.1", 0), "127.0.0.1", "n-fixture",
                                                      self.worker.server_port))
        for server in (self.worker, self.proxy):
            t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True)
            t.start()
            stack.callback(t.join, 2)
            stack.callback(server.shutdown)

    def http(self, path=edge.TEN_PATH, method="POST", args=None, *, source="127.0.0.1"):
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port,
                                         timeout=2, source_address=(source, 0))
        try:
            conn.request(method, path, body=b"{}", headers={"Content-Type": "application/json", **(args or {})})
            r = conn.getresponse()
            return r.status, dict(r.headers), r.read()
        finally:
            conn.close()

    def test_forward_requires_worker_auth_and_drops_nonessential_headers(self):
        sc, h, b = self.http()
        self.assertEqual((sc, h["WWW-Authenticate"], b), (401, edge.CHALLENGE, b'{"error":"unauthorized"}'))
        self.assertNotIn("Set-Cookie", h)
        self.assertEqual(self.http(args={"Authorization":"Bearer synthetic-token",
                                         "X-Forwarded-For":"127.0.0.2"})[0], 200)
        path, headers, body = self.worker.requests[-1]
        self.assertEqual((path, headers["Authorization"], body), (edge.TEN_PATH, "Bearer synthetic-token", b"{}"))
        self.assertNotIn("X-Forwarded-For", headers)

    def test_second_source_denied_even_with_claimed_forward_header(self):
        with self.assertRaises((BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected)):
            self.http(args={"X-Forwarded-For":"127.0.0.1"}, source="127.0.0.2")
        self.assertEqual(self.worker.requests, [])
        self.identity.assert_not_called()

    def test_unknown_stable_node_dropped_before_http(self):
        self.identity.return_value = "n-another"
        with self.assertRaises((BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected)):
            self.http()
        self.assertEqual(self.worker.requests, [])

    def test_other_targets_and_methods_do_not_dispatch(self):
        for path in ("/", "/mcp", edge.TEN_PATH + "/", edge.TEN_PATH + "?test=1",
                     edge.TEN_PATH + "-suffix", "/" + edge.TEN_PATH):
            self.assertEqual(self.http(path)[0], 404)
        for method in ("GET", "HEAD", "DELETE", "OPTIONS", "CONNECT", "PUT", "TRACE", "PATCH"):
            self.assertEqual(self.http(method=method)[0], 405)
        self.assertEqual(self.worker.requests, [])

    def test_bad_framing_is_denied(self):
        for headers, status in (({"Transfer-Encoding":"chunked"},400),
                                ({"Content-Encoding":"gzip"},400),
                                ({"Expect":"100-continue"},417),
                                ({"Content-Length":str(edge.MAX_BODY + 1)},413),
                                ({"Authorization":"invalid"},400),
                                ({"Content-Type":"text/plain"},415)):
            self.assertEqual(self.http(args=headers)[0],status)
        self.assertEqual(self.worker.requests, [])

    def test_worker_redirect_is_not_followed_or_returned(self):
        self.worker.expected_status = 302
        self.assertEqual(self.http()[0], 502)
        self.assertEqual(len(self.worker.requests), 1)


if __name__ == "__main__":
    unittest.main()
