"""Opt-in, loopback-only diagnostics MCP for HTTP clients with secure Bearer headers.

There is one argument-free public tool. Host probes are fixed and go only to
an explicitly configured local bridge; caller inputs and headers are never forwarded.
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import re
import runpy
import shlex
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from fastmcp import Client

MAX_TTL = 900
MAX_TEST1_RENEWAL = 30 * 86400
MAX_BODY = 16384
PROTOCOLS = ("2025-06-18", "2025-03-26")
BEARER = re.compile(r"[A-Za-z0-9_-]{43,128}", re.ASCII)
DIGEST = re.compile(r"[a-f0-9]{64}", re.ASCII)
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", re.ASCII)
PING_TOOL = {
    "name": "ping",
    "description": "Return configured diagnostic aliases and coarse health.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}


REPO_TOOL = {
    "name": "repo_status",
    "description": "Inspect only the operator-configured Git checkouts. Returns branch, revision, and change counts without file names.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}
REPO_PATH = re.compile(r"/[A-Za-z0-9._/-]{1,239}", re.ASCII)
PUBLIC_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
REVISION = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", re.ASCII)
BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,160}", re.ASCII)

REPO_PROBE = "import json\nimport os\nimport re\nimport subprocess\nimport sys\n\nrepo = sys.argv[1]\npublic = sys.argv[2]\nsafe_env = {\n    \"HOME\": \"/nonexistent\",\n    \"PATH\": \"/usr/bin:/bin\",\n    \"LC_ALL\": \"C\",\n    \"GIT_CONFIG_NOSYSTEM\": \"1\",\n    \"GIT_CONFIG_GLOBAL\": \"/dev/null\",\n    \"GIT_OPTIONAL_LOCKS\": \"0\",\n    \"GIT_TERMINAL_PROMPT\": \"0\",\n    \"GIT_ASKPASS\": \"/bin/false\",\n}\ngit_bin = \"/usr/bin/git\"\n\ndef git(args, *, workdir=repo, timeout=2):\n    try:\n        p = subprocess.run(\n            [git_bin, \"-c\", \"credential.helper=\", \"-c\", \"core.fsmonitor=false\",\n             \"-c\", \"core.hooksPath=/dev/null\", \"-c\", \"http.followRedirects=false\", *args],\n            cwd=workdir, env=safe_env, capture_output=True, timeout=timeout, check=True)\n        return p.stdout\n    except (OSError, subprocess.SubprocessError):\n        return None\n\ndef text(args):\n    r = git(args)\n    return None if r is None else r.decode(\"utf-8\", \"replace\").strip()\n\ndef revision(v):\n    return v if isinstance(v, str) and re.fullmatch(r\"[0-9a-f]{40}(?:[0-9a-f]{24})?\", v) else None\n\nresult = {\"probe\": \"cua-repo-status\", \"state\": \"unavailable\"}\nif os.path.realpath(repo) == repo and text([\"rev-parse\", \"--show-toplevel\"]) == repo:\n    head = revision(text([\"rev-parse\", \"--verify\", \"HEAD\"]))\n    ref = text([\"symbolic-ref\", \"--quiet\", \"--short\", \"HEAD\"])\n    cached = revision(text([\"rev-parse\", \"--verify\", \"refs/remotes/origin/main\"]))\n    raw = git([\"status\", \"--porcelain=v1\", \"-z\", \"--untracked-files=normal\", \"--ignore-submodules=dirty\"])\n    if head and raw is not None and len(raw) <= 1048576:\n        tracked = untracked = 0\n        fields = iter(raw.split(b\"\\0\"))\n        for f in fields:\n            if f.startswith(b\"?? \"):\n                untracked += 1\n            elif len(f) > 3:\n                tracked += 1\n                if b\"R\" in f[:2] or b\"C\" in f[:2]:\n                    next(fields, b\"\")\n        fresh = None\n        if public and re.fullmatch(r\"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\", public):\n            remote = git([\"ls-remote\", \"--exit-code\", \"https://github.com/\" + public + \".git\", \"refs/heads/main\"],\n                         workdir=\"/\", timeout=3)\n            if remote:\n                fields = remote.decode(\"ascii\", \"replace\").strip().split(\"\\t\")\n                if len(fields) == 2 and fields[1] == \"refs/heads/main\":\n                    fresh = revision(fields[0])\n        result = {\n            \"probe\": \"cua-repo-status\", \"state\": \"ok\",\n            \"branch\": ref if ref and re.fullmatch(r\"[A-Za-z0-9._/-]{1,160}\", ref) else None,\n            \"head\": head, \"tracked_changes\": tracked, \"untracked_entries\": untracked,\n            \"cached_origin_main\": cached, \"public_remote_main\": fresh,\n        }\nprint(json.dumps(result, separators=(\",\", \":\")))"


def configured_json(path, *, private=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            raise ValueError("Invalid local configuration")
        if private and (
            info.st_uid not in (0, os.geteuid()) or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
        ):
            raise ValueError("Invalid credential file permissions")
        data = f.read(4097)
        if len(data) > 4096:
            raise ValueError("Invalid local configuration")
        return json.loads(data)


def topology(path, *, include_project=False):
    data = configured_json(path, private=True)
    project = None
    if type(data) is dict and "project" in data:
        project = data.pop("project")
        if type(project) is not dict:
            raise ValueError("Invalid project profile")
    if type(data) is not dict or set(data) not in ({"native_mcp_url", "hosts", "path"}, {"native_mcp_url", "hosts", "path", "repositories"}):
        raise ValueError("Invalid diagnostic topology")
    endpoint, hosts, route = data["native_mcp_url"], data["hosts"], data["path"]
    if type(route) is not str or not re.fullmatch(r"/[a-z0-9][a-z0-9/_.-]{0,62}", route) or route == "/mcp" or any(part in ("", ".", "..") for part in route[1:].split("/")):
        raise ValueError("Use a distinct exact diagnostic route")
    if type(endpoint) is not str or not re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]{1,5}/mcp", endpoint):
        raise ValueError("The native MCP endpoint must be local")
    split = urlsplit(endpoint)
    if split.port is None or not 1 <= split.port <= 65535:
        raise ValueError("Invalid native MCP port")
    if type(hosts) is not dict or not 1 <= len(hosts) <= 4 or not all(
        type(k) is str and type(v) is str and NAME.fullmatch(k) and NAME.fullmatch(v)
        for k, v in hosts.items()
    ) or len(set(hosts.values())) != len(hosts):
        raise ValueError("Invalid diagnostic host allowlist")
    repos = data.get("repositories", {})
    if type(repos) is not dict or not set(repos) <= set(hosts):
        raise ValueError("Invalid diagnostic repository map")
    for repo in repos.values():
        if type(repo) is not dict or set(repo) not in ({"label", "path"}, {"label", "path", "public_github"}):
            raise ValueError("Invalid configured repository")
        label, path, public = repo["label"], repo["path"], repo.get("public_github")
        if type(label) is not str or not NAME.fullmatch(label):
            raise ValueError("Invalid configured repository label")
        if type(path) is not str or not REPO_PATH.fullmatch(path) or any(p in ("", ".", "..") for p in path[1:].split("/")):
            raise ValueError("Invalid configured repository path")
        if public is not None and (type(public) is not str or not PUBLIC_REPO.fullmatch(public) or public.endswith(".git")):
            raise ValueError("Invalid public GitHub repository")
    if project is not None:
        if not include_project:
            raise ValueError("Project profile requires explicit project mode")
        kit = runpy.run_path(os.path.join(os.path.dirname(__file__), "project_tools.py"))
        project = (kit["project_config"](project, route, hosts, repos), kit)
    return (endpoint, hosts, route, repos, project) if include_project else (endpoint, hosts, route, repos)


def validate_test1_renewal(enabled, route, hosts, repos, project):
    if enabled and (project is not None or route != "/workbench-readonly/mcp"
                    or len(hosts) != 2 or set(repos) != set(hosts)
                    or len({r["label"] for r in repos.values()}) != 2):
        raise ValueError("Credential renewal belongs only to the fixed two-repository Test1 route.")


def allowed(headers, credential_path, now, *, audience=None, test1_renewal=False):
    # One RFC 6750 credential, never cookies, URLs, ambient identity headers or logs.
    rows = headers.get_all("Authorization", [])
    if len(rows) != 1:
        return False
    scheme, separator, token = rows[0].partition(" ")
    if scheme.lower() != "bearer" or separator != " " or not BEARER.fullmatch(token):
        return False
    try:
        state = configured_json(credential_path, private=True)
        expected = {"sha256", "issued_at", "expires_at"}
        if audience is not None:
            expected.add("audience")
        if type(state) is not dict:
            return False
        renewed = test1_renewal and audience is None and set(state) == expected | {"renewal"}
        if not renewed and set(state) != expected:
            return False
        if audience is not None and state.get("audience") != audience:
            return False
        digest, issued, expires = state["sha256"], state["issued_at"], state["expires_at"]
        if type(digest) is not str or not DIGEST.fullmatch(digest) or digest == "0" * 64:
            return False
        if type(issued) is not int or type(expires) is not int:
            return False
        if renewed:
            # An explicit operator-issued renewal is separate from the original lease;
            # the original issuance/expiration record is immutable. No client refresh.
            grant = state["renewal"]
            if (type(grant) is not dict or set(grant) != {"profile", "authorized_at", "expires_at"}
                    or grant["profile"] != "test1" or type(grant["authorized_at"]) is not int
                    or type(grant["expires_at"]) is not int
                    or not 0 < expires - issued <= MAX_TTL
                    or not expires <= grant["authorized_at"] <= now < grant["expires_at"]
                    or not 0 < grant["expires_at"] - grant["authorized_at"] <= MAX_TEST1_RENEWAL):
                return False
        elif not (issued <= now < expires and expires - issued <= MAX_TTL):
            return False
        return hmac.compare_digest(hashlib.sha256(token.encode("ascii")).hexdigest(), digest)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return False


def has_exact_hostname(x, expected, depth=0):
    """Check stdout, not incidental lines in diagnostic stderr or failed output."""
    if depth > 8:
        return False
    if type(x) is str and len(x) < 16384:
        stdout = x.rstrip("\r\n").removesuffix("\n[exit 0]").rstrip("\r\n")
        if stdout == expected:
            return True
        try:
            frame = json.loads(x)
        except (ValueError, RecursionError):
            return False
        return not isinstance(frame, str) and has_exact_hostname(frame, expected, depth+1)
    if type(x) is dict:
        if (x.get("stderr") or x.get("signal") or x.get("is_error") or
                any(type(x[k]) is not int or x[k] != 0
                    for k in ("exit_code", "returncode") if k in x)):
            return False
        # The first nonempty authoritative view wins. Never fall through from
        # an explicit failing stderr/exit frame to an SDK's convenience mirror.
        for k in ("content", "structuredContent", "stdout", "text", "output", "result", "data", "value"):
            if k in x and x[k] is not None and x[k] != []:
                return has_exact_hostname(x[k], expected, depth+1)
    if type(x) is list and len(x) == 1:
        return has_exact_hostname(x[0], expected, depth+1)
    return False

async def verified_native_hostnames(endpoint, hosts):
    # No caller input reaches this function or this request. Never forward an Authorization
    # header, a request body, arbitrary tool/arguments, backend content or local OS access.
    results = []
    try:
        async with Client(endpoint, timeout=12) as native:
            for alias, expected in hosts.items():
                try:
                    r = await native.call_tool("space_bash", {
                        "space": expected, "command": "hostname", "timeout": 6,
                    })
                    data = {"content": [getattr(x, "text", "") for x in r.content],
                            "structuredContent": getattr(r, "structured_content", None),
                            "data": getattr(r, "data", None)}
                    ok = not getattr(r, "is_error", False) and has_exact_hostname(data, expected)
                except Exception:
                    ok = False
                results.append({"node": alias, "health": "ok" if ok else "unknown",
                                "observed_at": int(time.time()) if ok else None})
    except Exception:
        results = []
    return {"service": "oracle-readonly",
            "hosts": results or [{"node": n, "health": "unknown", "observed_at": None} for n in hosts]}


def probe_payload(x, depth=0):
    if depth > 8:
        return None
    if type(x) is str and len(x) < 16384:
        # Native space_bash appends a status line to stdout. Accept only a
        # successful, single JSON document; stderr and nonzero exits fail closed.
        x = x.rstrip("\r\n").removesuffix("\n[exit 0]")
        try:
            return probe_payload(json.loads(x), depth + 1)
        except (ValueError, RecursionError):
            return None
    values = None
    if type(x) is dict:
        if x.get("probe") == "cua-repo-status":
            return x
        values = (x[k] for k in ("content", "structuredContent", "text", "stdout", "output", "result", "data", "value") if k in x)
    elif type(x) is list:
        values = x[:32]
    if values is not None:
        for value in values:
            result = probe_payload(value, depth + 1)
            if result is not None:
                return result
    return None


def checked_repo_result(x, alias, label, public_expected):
    unavailable = {"node": alias, "repository": label, "state": "unavailable"}
    if type(x) is not dict or x.get("state") != "ok":
        return unavailable
    head = x.get("head")
    counts = (x.get("tracked_changes"), x.get("untracked_entries"))
    if type(head) is not str or not REVISION.fullmatch(head) or not all(type(n) is int and 0 <= n <= 1000000 for n in counts):
        return unavailable
    branch = x.get("branch")
    cached, fresh = (x.get("cached_origin_main"), x.get("public_remote_main"))
    cached = cached if type(cached) is str and REVISION.fullmatch(cached) else None
    fresh = fresh if public_expected and type(fresh) is str and REVISION.fullmatch(fresh) else None
    return {
        "node": alias, "repository": label, "state": "ok", "head": head,
        "branch": branch if type(branch) is str and BRANCH.fullmatch(branch) else None,
        "clean": not any(counts), "tracked_changes": counts[0], "untracked_entries": counts[1],
        "cached_origin_main": cached, "public_remote_main": fresh,
        "public_remote_matches_head": (fresh == head) if fresh else None,
    }


async def verified_repositories(endpoint, hosts, repos):
    async def one(native, alias, repo):
        public = repo.get("public_github")
        command = shlex.join(("/usr/bin/python3", "-I", "-c", REPO_PROBE, repo["path"], public or ""))
        value = None
        try:
            r = await native.call_tool("space_bash", {
                "space": hosts[alias], "command": command, "timeout": 17,
            })
            if not getattr(r, "is_error", True):
                wrapped = {"content": [getattr(x, "text", "") for x in r.content],
                           "structuredContent": getattr(r, "structured_content", None),
                           "data": getattr(r, "data", None)}
                value = probe_payload(wrapped)
        except Exception:
            pass
        return checked_repo_result(value, alias, repo["label"], bool(public))

    try:
        async with Client(endpoint, timeout=20) as native:
            rows = await asyncio.gather(*(one(native, alias, repo) for alias, repo in repos.items()))
    except Exception:
        rows = [checked_repo_result(None, alias, repo["label"], False) for alias, repo in repos.items()]
    return {"repositories": rows}


def repository_status(server, now):
    with server.repo_lock:
        if server.repo_cache is None or now - server.repo_cache[0] >= 10:
            server.repo_cache = (now, asyncio.run(verified_repositories(server.endpoint, server.hosts, server.repos)))
        return server.repo_cache[1]


def heartbeat(server, now):
    # Prevent repeated tokens from generating unbounded legitimate health calls.
    with server.probe_lock:
        if server.probe_cache is None or now - server.probe_cache[0] >= 10:
            server.probe_cache = (now, asyncio.run(verified_native_hostnames(server.endpoint, server.hosts)))
        return server.probe_cache[1]


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, credential_path, endpoint, hosts, route, repos, clock=time.time, *, project=None, owner_auth=None, test1_renewal=False):
        validate_test1_renewal(test1_renewal, route, hosts, repos, project)
        self.test1_renewal = test1_renewal
        self.project, self.project_kit = project if project is not None else (None, None)
        self.project_lock = threading.Lock()
        self.project_attempted = False
        self.project_job = None
        self.owner_auth = owner_auth
        self.route = route
        self.endpoint = endpoint
        self.hosts = hosts
        self.repos = repos
        self.repo_lock = threading.Lock()
        self.repo_cache = None
        self.credential_path = os.fspath(credential_path)
        self.probe_lock = threading.Lock()
        self.probe_cache = None
        self.slots = threading.BoundedSemaphore(4)
        self.clock = clock
        super().__init__(("127.0.0.1", port), Handler)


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
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cua-diagnostics"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, _format, *_args):
        # Never write request targets, headers, bearer values, or response content.
        pass

    def reply(self, status, body=None, challenge=False):
        raw = b"" if body is None else json.dumps(body, separators=(",", ":")).encode("ascii")
        self.send_response(status)
        if raw:
            self.send_header("Content-Type", "application/json")
        if challenge:
            self.send_header("WWW-Authenticate", 'Bearer realm="cua-diagnostics"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        if raw:
            self.wfile.write(raw)
        self.close_connection = True

    def do_GET(self):
        self.reply(405 if self.path == self.server.route else 404)

    do_HEAD = do_GET
    do_PUT = do_GET
    do_DELETE = do_GET
    do_PATCH = do_GET
    do_OPTIONS = do_GET

    def do_POST(self):
        if self.path != self.server.route:
            return self.reply(404)
        srv = self.server
        now = int(srv.clock())
        project = getattr(srv, "project", None)
        # A durable key has a separate namespace, grant, expiry and catalog. It is
        # never converted into a legacy verifier or checked against its 15-minute lease.
        permitted = None
        owner_cfg = getattr(srv, "owner_auth", None)
        auth_rows = self.headers.get_all("Authorization", [])
        owner_token = owner_cfg is not None and len(auth_rows) == 1 and auth_rows[0].partition(" ")[2].startswith("cua_owner_v1_")
        if owner_token:
            permitted = owner_cfg(self.headers, now) if owner_cfg is not None else None
            authenticated = permitted is not None
        elif project is None and getattr(srv, "test1_renewal", False):
            authenticated = allowed(self.headers, srv.credential_path, now, test1_renewal=True)
        else:
            authenticated = (allowed(self.headers, srv.credential_path, now, audience=project["audience"]) if project else
                             allowed(self.headers, srv.credential_path, now))
        if not authenticated:
            return self.reply(401, {"error": "unauthorized"}, challenge=True)

        # No chunked request input, compression, batch calls or unbounded data.
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isdigit():
            return self.reply(400)
        if self.headers.get("Transfer-Encoding") is not None or self.headers.get("Content-Encoding"):
            return self.reply(400)
        if len(lengths[0]) > 5 or not 1 <= int(lengths[0]) <= MAX_BODY:
            return self.reply(413)
        if self.headers.get_content_type() != "application/json":
            return self.reply(415)
        try:
            req = json.loads(self.rfile.read(int(lengths[0])))
            if type(req) is not dict or req.get("jsonrpc") != "2.0" or type(req.get("method")) is not str:
                return self.reply(400)
        except (OSError, ValueError, UnicodeError, RecursionError):
            return self.reply(400)

        method = req["method"]
        if method == "notifications/initialized" and "id" not in req:
            return self.reply(202)
        req_id = req.get("id")
        if type(req_id) not in (str, int) or (type(req_id) is str and len(req_id) > 96):
            return self.reply(400)
        base = {"jsonrpc": "2.0", "id": req_id}
        params = req.get("params", {})
        if type(params) is not dict:
            return self.reply(200, {**base, "error": {"code": -32602, "message": "Invalid parameters"}})
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOLS else PROTOCOLS[0]
            result = {"protocolVersion": version,
                      "serverInfo": {"name": "oracle-readonly", "version": "0.1"},
                      "capabilities": {"tools": {"listChanged": False}}}
        elif method == "tools/list":
            result = {"tools": (srv.project_kit["catalog"](project, REPO_TOOL) if project else
                                [PING_TOOL] + ([REPO_TOOL] if getattr(srv, "repos", None) else []))}
            if permitted is not None:
                result["tools"] = [t for t in result["tools"] if t["name"] in permitted]
        elif method == "ping" and permitted is None:
            result = {}
        elif method == "tools/call":
            name = params.get("name")
            if permitted is not None and (not isinstance(name, str) or name not in permitted):
                return self.reply(200, {**base, "error": {"code": -32602, "message": "Tool outside registered scope"}})
            args = params.get("arguments", {})
            if project is not None:
                if not srv.project_kit["check_arguments"](name, args, project):
                    return self.reply(200, {**base, "error": {"code": -32602, "message": "Invalid project tool or selection"}})
                data = (repository_status(srv, now) if name == "repo_status" else
                        srv.project_kit["dispatch"](srv, name, args))
            else:
                if args != {} or (name != "ping" and not (name == "repo_status" and getattr(srv, "repos", None))):
                    return self.reply(200, {**base, "error": {"code": -32602, "message": "Unregistered tool or nonempty arguments"}})
                data = heartbeat(srv, now) if name == "ping" else repository_status(srv, now)
            result = {"content": [{"type": "text", "text": json.dumps(data)}],
                      "structuredContent": data, "isError": bool(project and data.get("state") == "unavailable")}
        else:
            return self.reply(200, {**base, "error": {"code": -32601, "message": "Method unavailable"}})
        return self.reply(200, {**base, "result": result})


def main():
    p = argparse.ArgumentParser(description="Read-only CUA diagnostics MCP backend; loopback only.")
    p.add_argument("--listen-port", type=int, required=True)
    p.add_argument("--credential-state", required=True, help="Private JSON with a digest and validity; no bearer value.")
    p.add_argument("--topology", required=True, help="Private local diagnostic topology JSON.")
    p.add_argument("--owner-credential-state", help="Opt in to a separate scoped owner verifier.")
    p.add_argument("--owner-resource", help="Exact HTTPS resource bound in the operator enrollment.")
    p.add_argument("--test1-renewal", type=int, choices=(0, 1), default=0,
                   help="Explicitly enable operator-issued renewal records only for fixed Test1.")
    a = p.parse_args()
    if bool(a.owner_credential_state) != bool(a.owner_resource):
        p.error("Specify both owner-credential options, or neither.")
    owner_auth = None
    if a.owner_credential_state:
        kit = runpy.run_path(os.path.join(os.path.dirname(__file__), "owner_credential.py"))
        def snapshot():
            return hashlib.sha256(kit["private_bytes"](a.topology, limit=4096, private_parent=False)).hexdigest()
        pin = snapshot()
    endpoint, hosts, route, repos, project = topology(a.topology, include_project=True)
    if a.owner_credential_state:
        if snapshot() != pin:
            raise ValueError("Fixed topology changed during startup.")
        domain = "ten" if project else "test1"
        count = 1 if project else 2
        if (route != kit["ROLES"][domain][0] or len(repos) != count or set(repos) != set(hosts)
                or len({r["label"] for r in repos.values()}) != count
                or (project and project[0]["audience"] != a.owner_resource)):
            raise ValueError("Invalid owner profile, fixed topology or audience.")
        binding = dict(profile=domain, resource=a.owner_resource, topology_sha256=pin)
        kit["validate_grants"]([binding], False)
        if os.path.basename(a.owner_credential_state) != kit["STATE_NAME"]:
            raise ValueError("The owner state must be separate from the legacy verifier.")
        def owner_auth(headers, now):
            return kit["authorize"](headers, a.owner_credential_state, binding, now)
    with Server(a.listen_port, a.credential_state, endpoint, hosts, route, repos, project=project, owner_auth=owner_auth,
                test1_renewal=bool(a.test1_renewal)) as srv:
        srv.serve_forever()


if __name__ == "__main__":
    main()
