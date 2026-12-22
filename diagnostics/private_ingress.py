"""Fixed, source-pinned Tailscale HTTP ingress to the local Workbench Ten worker."""
import argparse
import http.client
import ipaddress
import json
import re
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TEN_PATH = "/workbench-ten/mcp"
TAILNET = ipaddress.IPv4Network("100.64.0.0/10")
INTERFACE = b"tailscale0"
LISTEN_PORT = 18614
UPSTREAM_PORT = 18612
MAX_BODY = 16384
MAX_REPLY = 192 * 1024
MAX_ACTIVE = 8
CONTENT_LENGTH = re.compile(r"[1-9][0-9]{0,4}\Z")
AUTHORIZATION = re.compile(r"Bearer [A-Za-z0-9._~+/-]+=*\Z", re.ASCII | re.IGNORECASE)
CHALLENGE = 'Bearer realm="cua-diagnostics"'
STABLE_ID = re.compile(r"[A-Za-z0-9_-]{5,128}\Z")
PASSTHRU_STATUS = frozenset((200, 202, 400, 401, 404, 405, 413, 415))


def tailnet_address(value):
    address = ipaddress.IPv4Address(value)
    if address not in TAILNET:
        raise ValueError("Expected a Tailscale IPv4 node address")
    return str(address)


def bind_tailscale(sock):
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, INTERFACE + b"\0")
    if sock.getsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, 16).rstrip(b"\0") != INTERFACE:
        raise OSError("The Workbench ingress was not bound to tailscale0")


def peer_identity(address):
    # Official LocalAPI via the installed CLI; nothing else can choose this destination.
    try:
        p = subprocess.run(["/usr/bin/tailscale", "--socket=/run/tailscale/tailscaled.sock", "whois", "--json", address], check=True,
                           timeout=2, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL)
        stable = json.loads(p.stdout)["Node"]["StableID"]
        return stable if isinstance(stable, str) and STABLE_ID.fullmatch(stable) else None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        return None


class Ingress(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    allow_reuse_port = False
    request_queue_size = 16

    def __init__(self, address, peer, peer_id, upstream_port):
        self.allowed_peer = peer
        self.allowed_peer_id = peer_id
        self.upstream_port = upstream_port
        self.slots = threading.BoundedSemaphore(MAX_ACTIVE)
        super().__init__(address, Handler)

    def server_bind(self):
        bind_tailscale(self.socket)
        super().server_bind()

    def verify_request(self, request, client_address):
        # TCP peer is supplied by the kernel, never by a request header.
        return client_address[0] == self.allowed_peer

    def handle_error(self, request, client_address):
        pass

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            if peer_identity(self.allowed_peer) == self.allowed_peer_id:
                super().process_request_thread(request, client_address)
            else:
                self.shutdown_request(request)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cua-private-ingress"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *_args):
        pass

    def reply(self, status, body=b"", *, challenge=False):
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if body:
            self.send_header("Content-Type", "application/json")
        if challenge:
            self.send_header("WWW-Authenticate", CHALLENGE)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        self.reply(code)

    def handle_expect_100(self):
        self.reply(417)
        return False

    def exact_path(self):
        # BaseHTTPRequestHandler canonicalizes a double slash; use the actual request target.
        fields = self.requestline.split()
        return len(fields) == 3 and fields[1] == TEN_PATH

    def do_GET(self):
        self.reply(405 if self.exact_path() else 404)

    do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = do_GET

    def do_POST(self):
        if not self.exact_path():
            return self.reply(404)
        if any(self.headers.get_all(name) for name in ("Transfer-Encoding", "Content-Encoding", "Expect")):
            return self.reply(400)
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not CONTENT_LENGTH.fullmatch(lengths[0]):
            return self.reply(400)
        length = int(lengths[0])
        if length > MAX_BODY:
            return self.reply(413)
        if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
            return self.reply(415)
        auth = self.headers.get_all("Authorization", [])
        if len(auth) > 1 or (auth and (len(auth[0]) > 4096 or not AUTHORIZATION.fullmatch(auth[0]))):
            return self.reply(400)
        try:
            body = self.rfile.read(length)
        except OSError:
            return self.reply(408)
        if len(body) != length:
            return self.reply(400)
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Connection": "close"}
        if auth:
            headers["Authorization"] = auth[0]
        conn = http.client.HTTPConnection("127.0.0.1", self.server.upstream_port, timeout=24)
        try:
            conn.request("POST", TEN_PATH, body=body, headers=headers)
            res = conn.getresponse()
            size = res.headers.get_all("Content-Length", [])
            if (res.status not in PASSTHRU_STATUS or len(size) != 1 or
                    not re.fullmatch(r"[0-9]{1,6}", size[0]) or int(size[0]) > MAX_REPLY or
                    res.headers.get_all("Content-Encoding") or res.headers.get_all("Transfer-Encoding")):
                return self.reply(502)
            reply = res.read(int(size[0]) + 1)
            if len(reply) != int(size[0]) or (reply and res.headers.get_content_type() != "application/json"):
                return self.reply(502)
            challenge = res.status == 401 and res.headers.get_all("WWW-Authenticate") == [CHALLENGE]
            if res.status == 401 and not challenge:
                return self.reply(502)
            result = (res.status, reply, challenge)
        except (OSError, http.client.HTTPException):
            result = (502, b"", False)
        finally:
            conn.close()
        return self.reply(result[0], result[1], challenge=result[2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind-ip", type=tailnet_address, required=True)
    parser.add_argument("--allowed-peer-ip", type=tailnet_address, required=True)
    parser.add_argument("--allowed-peer-id", required=True)
    args = parser.parse_args()
    if args.bind_ip == args.allowed_peer_ip or not STABLE_ID.fullmatch(args.allowed_peer_id):
        parser.error("Expected an independent Tailscale peer IP and stable node identity")
    if peer_identity(args.allowed_peer_ip) != args.allowed_peer_id:
        parser.error("The configured Tailscale peer identity is not confirmed")
    with Ingress((args.bind_ip, LISTEN_PORT), args.allowed_peer_ip, args.allowed_peer_id, UPSTREAM_PORT) as proxy:
        print("workbench_private_ingress=ready bound_interface=tailscale0 fixed_peer=true", flush=True)
        proxy.serve_forever()


if __name__ == "__main__":
    main()
