#!/usr/bin/env python3
"""Single-endpoint MCP Streamable HTTP client for Workbench-managed credentials."""

import argparse
import json
import math
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

VERSION = "0.1.0"
PROTOCOL = "2025-06-18"
LIMIT = 4 * 1024 * 1024
MAX_PAGES = 10


class MCPError(Exception):
    """A safe diagnostic without any credential, header value, or response body."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _parse_url(value):
    if not value or any(ord(ch) <= 32 or ord(ch) >= 127 or ch in "\\?#" for ch in value):
        raise MCPError("Use an exact absolute HTTPS URL, without credentials, queries, or fragments.")
    try:
        u = urllib.parse.urlsplit(value)
        port = 443 if u.port is None else u.port
        if (u.scheme != "https" or not u.hostname or u.username is not None
                or u.password is not None or not 1 <= port <= 65535):
            raise ValueError
    except ValueError:
        raise MCPError("Use an absolute HTTPS URL without embedded credentials.") from None
    return u, (u.hostname.lower(), port)


def _endpoint(value, allowed_origin):
    u, actual = _parse_url(value)
    admitted, expected = _parse_url(allowed_origin)
    if admitted.path not in ("", "/") or actual != expected:
        raise MCPError("The endpoint must match the explicit allowed HTTPS origin.")
    if not u.path or u.path == "/" or u.path.startswith("//"):
        raise MCPError("An explicit MCP endpoint path is required.")
    parts = urllib.parse.unquote(u.path).split("/")
    if any(part in (".", "..") for part in parts):
        raise MCPError("The endpoint path must not contain dot segments.")
    return value


def _decode(raw):
    def invalid_constant(_value):
        raise ValueError
    try:
        return json.loads(raw.decode("utf-8"), parse_constant=invalid_constant)
    except (UnicodeError, ValueError, RecursionError, AttributeError):
        raise MCPError("The MCP peer returned invalid UTF-8 JSON.") from None


def _matching_sse(response, message_id):
    # Streaming: return the matching response without waiting for the server to close.
    data, seen = [], 0
    while True:
        raw = response.readline(min(LIMIT - seen + 1, 256 * 1024))
        if not raw:
            break
        seen += len(raw)
        if seen > LIMIT or not raw.endswith(b"\n"):
            raise MCPError("MCP SSE exceeded its stream or line limit.")
        line = raw.rstrip(b"\r\n")
        if not line:
            if data:
                event = _decode(b"\n".join(data))
                if (isinstance(event, dict) and type(event.get("id")) is int
                        and event["id"] == message_id):
                    return event
                data.clear()
            continue
        if line.startswith(b"data:"):
            payload = line[5:]
            data.append(payload[1:] if payload.startswith(b" ") else payload)
    raise MCPError("The MCP SSE stream ended before the matching response.")


class Client:
    def __init__(self, endpoint, allowed_origin, timeout=12.0, *, opener=None):
        self.endpoint = _endpoint(endpoint, allowed_origin)
        if not math.isfinite(timeout) or not 0 < timeout <= 30:
            raise MCPError("Timeout must be greater than 0 and at most 30 seconds.")
        self.timeout = timeout
        # Retain the supported managed egress path that actually worked in Test1.
        # No custom proxy, bearer authenticator, token file, or disabled TLS.
        self.opener = opener if opener is not None else urllib.request.build_opener(
            urllib.request.ProxyHandler(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
            NoRedirect(),
        )
        self.session = None
        self.protocol = None
        self.next_id = 1
        self.status = {}

    def _post(self, method, params=None, *, notify=False):
        body = {"jsonrpc": "2.0", "method": method}
        sent_id = None
        if not notify:
            sent_id = body["id"] = self.next_id
            self.next_id += 1
        if params is not None:
            body["params"] = params
        try:
            body_encoded = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        except (ValueError, UnicodeError, RecursionError):
            raise MCPError("MCP parameters must be valid JSON.") from None
        if len(body_encoded) > LIMIT:
            raise MCPError("MCP request exceeds its size limit.")
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self.protocol is not None:
            headers["MCP-Protocol-Version"] = self.protocol
        if self.session is not None:
            headers["Mcp-Session-Id"] = self.session
        req = urllib.request.Request(self.endpoint, data=body_encoded,
                                     headers=headers, method="POST")
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                self.status[method] = resp.status
                if resp.geturl() != self.endpoint:
                    raise MCPError("MCP transport attempted to change the endpoint.")
                if notify:
                    if resp.status != 202:
                        raise MCPError("MCP initialization notification was not accepted (expected 202).")
                    return None
                if resp.status != 200:
                    raise MCPError("Unexpected MCP HTTP status: " + str(resp.status) + ".")
                media = resp.headers.get_content_type()
                if media == "text/event-stream":
                    message = _matching_sse(resp, sent_id)
                elif media == "application/json":
                    raw = resp.read(LIMIT + 1)
                    if len(raw) > LIMIT:
                        raise MCPError("MCP JSON exceeded its response size limit.")
                    message = _decode(raw)
                else:
                    raise MCPError("MCP reply was neither JSON nor SSE.")
                if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                        or type(message.get("id")) is not int or message["id"] != sent_id):
                    raise MCPError("Unexpected JSON-RPC response identity.")
                if "error" in message:
                    code = message["error"].get("code") if isinstance(message["error"], dict) else None
                    detail = f" ({code})" if type(code) is int else ""
                    raise MCPError("MCP returned a JSON-RPC error" + detail + ".")
                if not isinstance(message.get("result"), dict):
                    raise MCPError("MCP reply did not contain a result object.")
                if method == "initialize":
                    values = resp.headers.get_all("Mcp-Session-Id", [])
                    if values:
                        if len(values) != 1 or not re.fullmatch(r"[!-~]{1,512}", values[0]):
                            raise MCPError("Invalid MCP session header.")
                        self.session = values[0]
                return message["result"]
        except urllib.error.HTTPError as err:
            status = err.code
            challenged = bool(err.headers and err.headers.get("WWW-Authenticate"))
            err.close()
            if 300 <= status < 400:
                raise MCPError("Redirect refused (HTTP " + str(status) + ").") from None
            if status == 401:
                raise MCPError(f"HTTP 401: Workbench authorization was not accepted "
                               f"(challenge present: {str(challenged).lower()}).") from None
            if status == 403:
                raise MCPError("HTTP 403: the endpoint or the tool is not authorized.") from None
            if status == 404 and self.session is not None:
                raise MCPError("HTTP 404: MCP session unavailable; no request was retried.") from None
            raise MCPError("MCP HTTP error " + str(status) + ".") from None
        except urllib.error.URLError as err:
            kind = type(err.reason).__name__
            raise MCPError(f"HTTPS transport failed ({kind}); check Workbench managed egress and TLS.") from None
        except (OSError, ValueError) as err:
            kind = type(err).__name__
            raise MCPError(f"HTTPS transport failed ({kind}); check Workbench managed egress and TLS.") from None

    def initialize(self):
        result = self._post("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                            "clientInfo": {"name": "workbench-mcp-cli", "version": VERSION}})
        if result.get("protocolVersion") != PROTOCOL:
            raise MCPError("The peer did not negotiate supported MCP version " + PROTOCOL + ".")
        self.protocol = PROTOCOL
        self._post("notifications/initialized", notify=True)

    def list_tools(self):
        tools, names, seen = [], set(), set()
        cursor = None
        for _i in range(MAX_PAGES):
            res = self._post("tools/list", {"cursor": cursor} if cursor is not None else {})
            page = res.get("tools")
            if not isinstance(page, list):
                raise MCPError("MCP tools/list returned an invalid tools array.")
            for tool in page:
                name = tool.get("name") if isinstance(tool, dict) else None
                if not isinstance(name, str) or not name or name in names:
                    raise MCPError("MCP tools/list returned an invalid or duplicate name.")
                names.add(name)
                tools.append(tool)
            cursor = res.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or not cursor or len(cursor) > 4096 or cursor in seen:
                raise MCPError("MCP tools/list returned an invalid or repeated cursor.")
            seen.add(cursor)
        raise MCPError("MCP tools/list exceeded its page limit.")

    def run(self, action, name=None, arguments=None, allowed=()):
        if action not in ("list", "ping", "call"):
            raise MCPError("Unsupported operation.")
        if action == "call" and (not name or name not in allowed or not isinstance(arguments, dict)):
            raise MCPError("A call requires an explicit --allow-tool match and a JSON object.")
        self.initialize()
        tools = self.list_tools()
        report = {"protocol_version": self.protocol, "http_status": self.status,
                  "tool_names": [tool["name"] for tool in tools]}
        if action == "list":
            report["tools"] = tools
            return report
        if action == "ping":
            if report["tool_names"] != ["ping"]:
                raise MCPError("Fixed ping requires an endpoint that lists exactly one tool: ping.")
            name, arguments = "ping", {}
        elif name not in report["tool_names"]:
            raise MCPError("The requested tool is not listed by the authorized endpoint.")
        result = self._post("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError") is True:
            raise MCPError("The permitted tool returned isError=true; result details were not printed.")
        report["result"] = result
        return report


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--endpoint", required=True)
    p.add_argument("--allowed-origin", required=True)
    p.add_argument("--timeout", type=float, default=12.0)
    modes = p.add_subparsers(dest="action", required=True)
    modes.add_parser("list", help="Discover tools and schemas; never call a tool")
    modes.add_parser("ping", help="One fixed ping only if it is the endpoint's sole tool")
    call = modes.add_parser("call", help="Call one explicitly allowed, discovered tool")
    call.add_argument("name")
    call.add_argument("--allow-tool", action="append", required=True)
    payload = call.add_mutually_exclusive_group()
    payload.add_argument("--arguments", default="{}")
    payload.add_argument("--arguments-stdin", action="store_true", help="Read the JSON object from stdin (max 16384 bytes)")
    a = p.parse_args(argv)
    try:
        args = None
        if a.action == "call":
            raw = sys.stdin.buffer.read(16385) if a.arguments_stdin else a.arguments.encode("utf-8")
            if len(raw)>16384:
                raise MCPError("Tool arguments exceed 16384 bytes.")
            args = _decode(raw)
        client = Client(a.endpoint, a.allowed_origin, a.timeout)
        report = client.run(a.action, getattr(a, "name", None), args, getattr(a, "allow_tool", ()))
        print(json.dumps(report, ensure_ascii=True, allow_nan=False))
        return 0
    except (MCPError, ValueError, UnicodeError, OSError) as err:
        print("workbench-mcp: " + (str(err) if isinstance(err, MCPError) else "Invalid JSON input."),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
