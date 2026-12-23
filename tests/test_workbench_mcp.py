import contextlib
from email.message import Message
import io
import json
import ssl
import unittest
from unittest import mock
import urllib.error
import urllib.request

from scripts import workbench_mcp as cli


URL = "https://mcp.example.invalid/mcp"
ORIGIN = "https://mcp.example.invalid"


def rpc(i, result):
    return {"jsonrpc": "2.0", "id": i, "result": result}


class Response(io.BytesIO):
    def __init__(self, req, status, value, media="application/json", session=None):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        super().__init__(raw)
        self.status = status
        self.url = req.full_url
        self.headers = Message()
        self.headers["Content-Type"] = media
        if session is not None:
            self.headers["Mcp-Session-Id"] = session

    def geturl(self):
        return self.url


class Transport:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def open(self, req, *, timeout):
        info = json.loads(req.data)
        self.calls.append((req.full_url, req.get_method(), dict(req.header_items()), info, timeout))
        item = next(self.replies)
        if isinstance(item, int):
            headers = Message()
            headers["WWW-Authenticate"] = "Bearer realm=\"not-for-output\""
            headers["Location"] = "https://other.example.invalid/"
            raise urllib.error.HTTPError(req.full_url, item, "private-error-detail",
                                         headers, io.BytesIO(b"should never print"))
        status, value, opts = item
        return Response(req, status, value, **opts)


def response(value, status=200, **kwargs):
    return (status, value, kwargs)


def boot(*, session=None):
    return [response(rpc(1, {"protocolVersion": cli.PROTOCOL}), session=session),
            response(b"", 202)]


def listed(*names, i=2, cursor=None):
    data = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in names]}
    if cursor is not None:
        data["nextCursor"] = cursor
    return response(rpc(i, data))


class WorkbenchMCP(unittest.TestCase):
    def client(self, replies):
        transport = Transport(replies)
        return cli.Client(URL, ORIGIN, opener=transport), transport

    def test_json_call_and_session_only_sent_to_pinned_endpoint(self):
        client, pipe = self.client(boot(session="synthetic-session") + [
            listed("list_spaces"), response(rpc(3, {"content": [{"text": "synthetic-ok"}]})),
        ])
        report = client.run("call","list_spaces",{},{"list_spaces"})
        self.assertEqual(report["tool_names"], ["list_spaces"])
        self.assertEqual(list(report["http_status"].values()), [200, 202, 200, 200])
        self.assertEqual(report["result"]["content"][0]["text"], "synthetic-ok")
        self.assertNotIn("synthetic-session", json.dumps(report))
        for index, (url, verb, headers, body, timeout) in enumerate(pipe.calls):
            self.assertEqual(url, URL)
            self.assertEqual(verb, "POST")
            self.assertEqual(timeout, 12.0)
            lower = {k.lower(): v for k, v in headers.items()}
            self.assertNotIn("authorization", lower)
            self.assertNotIn("cookie", lower)
            self.assertEqual(lower["accept"], "application/json, text/event-stream")
            self.assertEqual(lower["content-type"], "application/json")
            if index:
                self.assertEqual(lower["mcp-session-id"], "synthetic-session")
                self.assertEqual(lower["mcp-protocol-version"], cli.PROTOCOL)
            else:
                self.assertNotIn("mcp-session-id", lower)
                self.assertNotIn("mcp-protocol-version", lower)
        self.assertNotIn("id", pipe.calls[1][3])
        self.assertEqual(pipe.calls[-1][3]["params"], {"name": "list_spaces", "arguments": {}})

    def test_sse_skips_notifications_and_other_ids(self):
        sse = (b":heartbeat\n\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/message\"}\n\n"
               b"data: {\"jsonrpc\":\"2.0\",\"id\":99,\"result\":{}}\n\n"
               b"data: {\"jsonrpc\":\"2.0\",\"id\":2,\n"
               b"data: \"result\":{\"tools\":[{\"name\":\"list_spaces\"}]}}\n\n")
        client, pipe = self.client(boot() + [response(sse, media="text/event-stream")])
        self.assertEqual(client.run("list")["tool_names"], ["list_spaces"])
        self.assertEqual(len(pipe.calls), 3)

    def test_discovery_cursors_and_explicit_tool_call(self):
        client, pipe = self.client(boot() + [
            listed("one", cursor="page-two"), listed("two", i=3), response(rpc(4, {"content": []})),
        ])
        result = client.run("call", "two", {"sample": True}, {"two"})
        self.assertEqual(result["tool_names"], ["one", "two"])
        self.assertEqual(pipe.calls[-2][3]["params"], {"cursor": "page-two"})
        self.assertEqual(pipe.calls[-1][3]["params"], {"name": "two", "arguments": {"sample": True}})

    def test_unlisted_and_unapproved_tools_cannot_call(self):
        client, pipe = self.client([])
        with self.assertRaisesRegex(cli.MCPError, "explicit"):
            client.run("call", "target", {}, {"different"})
        self.assertEqual(pipe.calls, [])
        client, pipe = self.client(boot() + [listed("other")])
        with self.assertRaisesRegex(cli.MCPError, "not listed"):
            client.run("call", "target", {}, {"target"})
        self.assertEqual(len(pipe.calls), 3)

    def test_large_tool_arguments_use_generic_call(self):
        pipe = Transport(boot() + [listed("space_write"), response(rpc(3, {"content": []}))])
        payload="x"*(32*1024)
        with mock.patch("urllib.request.build_opener",return_value=pipe), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--endpoint",URL,"--allowed-origin",ORIGIN,"call","space_write",
                 "--allow-tool","space_write","--arguments",json.dumps({"content":payload})]),0)
        self.assertEqual(pipe.calls[-1][3]["params"]["arguments"]["content"], payload)

    def test_401_stops_without_printing_any_header_or_body(self):
        client, pipe = self.client([401])
        with self.assertRaisesRegex(cli.MCPError, "HTTP 401") as got:
            client.run("list")
        self.assertIn("challenge present: true", str(got.exception))
        self.assertNotIn("not-for-output", str(got.exception))
        self.assertNotIn("private-error-detail", str(got.exception))
        self.assertEqual(len(pipe.calls), 1)

    def test_redirect_blocked_and_no_second_request(self):
        client, pipe = self.client([302])
        with self.assertRaisesRegex(cli.MCPError, "Redirect refused"):
            client.run("list")
        self.assertEqual(len(pipe.calls), 1)
        self.assertIsNone(cli.NoRedirect().redirect_request(
            None, None, 302, None, None, "https://other.example.invalid/"))

    def test_rejects_other_origins_cleartext_userinfo_queries_fragments(self):
        cases = [
            (URL, "https://other.example.invalid"), (URL, ORIGIN + "/wrong"),
            (URL.replace("https:", "http:"), ORIGIN), (URL + "?token=x", ORIGIN),
            (URL + "#frag", ORIGIN), (URL.replace("mcp.example", "a@mcp.example"), ORIGIN),
            (ORIGIN, ORIGIN), (ORIGIN + "/a/%2e%2e/mcp", ORIGIN),
        ]
        for endpoint, origin in cases:
            with self.subTest(endpoint=endpoint, origin=origin):
                with self.assertRaises(cli.MCPError):
                    cli.Client(endpoint, origin, opener=Transport([]))
        cli.Client(URL.replace(".invalid", ".invalid:443"), ORIGIN, opener=Transport([]))

    def test_uses_default_proxy_and_enforces_tls(self):
        with mock.patch("urllib.request.getproxies",
                        return_value={"https": "http://proxy.example.invalid:8080"}):
            client = cli.Client(URL, ORIGIN)
        handlers = client.opener.handlers
        proxy = next(h for h in handlers if isinstance(h, urllib.request.ProxyHandler))
        self.assertIn("https", proxy.proxies)
        https = next(h for h in handlers if isinstance(h, urllib.request.HTTPSHandler))
        self.assertTrue(https._context.check_hostname)
        self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(any(isinstance(h, cli.NoRedirect) for h in handlers))

    def test_bad_rpc_id_wrong_protocol_and_repeated_cursor_fail_closed(self):
        cases = [
            ([response(rpc(9, {"protocolVersion": cli.PROTOCOL}))], "response identity"),
            ([response(rpc(1, {"protocolVersion": "bad"}))], "did not negotiate"),
            (boot() + [listed("one", cursor="cycle"), listed("two", i=3, cursor="cycle")], "repeated cursor"),
            (boot() + [response(b"{}" * cli.LIMIT)], "size limit"),
        ]
        for replies, reason in cases:
            with self.subTest(reason=reason):
                client, _ = self.client(replies)
                with self.assertRaisesRegex(cli.MCPError, reason):
                    client.run("list")

    def test_tool_error_does_not_echo_result(self):
        client, _ = self.client(boot() + [
            listed("list_spaces"), response(rpc(3, {"isError": True, "content": ["sensitive test detail"]})),
        ])
        with self.assertRaisesRegex(cli.MCPError, "isError=true") as got:
            client.run("call","list_spaces",{},{"list_spaces"})
        self.assertNotIn("sensitive test detail", str(got.exception))

    def test_cli_argv_json_output_and_one_explicit_action(self):
        pipe = Transport(boot() + [listed("only"), response(rpc(3, {"content": []}))])
        out = io.StringIO()
        with mock.patch("urllib.request.build_opener", return_value=pipe), contextlib.redirect_stdout(out):
            status = cli.main(["--endpoint", URL, "--allowed-origin", ORIGIN, "call",
                               "only", "--allow-tool", "only", "--arguments", '{"example": 1}'])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out.getvalue())["tool_names"], ["only"])
        self.assertEqual(pipe.calls[-1][3]["params"]["arguments"], {"example": 1})


if __name__ == "__main__":
    unittest.main()
