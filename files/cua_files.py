#!/usr/bin/env python3
"""Single-use file transfers confined to ordinary files below the configured transfer root."""
import argparse
import base64
import contextlib
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote

STATE = os.path.expanduser("~/.local/state/cua-mcp-server/files")
TOKENS = os.path.join(STATE, "tokens")
STAGE = os.path.join(STATE, "staging")
PUBLIC_ORIGIN = os.environ.get("CUA_PUBLIC_ORIGIN", "")
NATIVE_KEY_PAGE = os.environ.get("CUA_WORKBENCH_KEY_NATIVE") == "1"
BASE_URL = PUBLIC_ORIGIN + "/f/"
LOCAL_SPACE = os.environ.get("CUA_LOCAL_SPACE", "")
SPACES = frozenset(filter(None, os.environ.get("CUA_SPACE_NAMES", "").split(",")))
WORKSPACE = os.environ.get("CUA_TRANSFER_ROOT", "")
TMP_ALIAS_HOST = os.environ.get("CUA_TMP_ALIAS_HOST", "")
TMP_ALIAS_TARGET = os.environ.get("CUA_TMP_ALIAS_TARGET", "")
CUA = os.path.expanduser("~/.local/bin/cua")
MAX_TTL, DEFAULT_TTL = 3600, 600
MAX_BYTES = 250 * 1024**2
MAX_DOWNLOAD = 1024**3
CHUNK = 1024 * 1024
IO_TIMEOUT = 45
TRANSFER_TIMEOUT = 1800
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}", re.ASCII)
TOKEN_RECORD = re.compile(r"[a-f0-9]{64}(?:\.used)?", re.ASCII)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class TransferError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def path_parts(path):
    prefix = WORKSPACE + "/"
    if not WORKSPACE or not isinstance(path, str) or not path.startswith(prefix) or len(path) > 4095:
        raise TransferError(400, "path must name a file below the configured transfer root")
    parts = path[len(prefix):].split("/")
    if any(p in ("", ".", "..") or any(ord(c) < 32 or ord(c) == 127 for c in p) for p in parts):
        raise TransferError(400, "path must use canonical workspace components")
    return parts


def trusted_temp_alias(parts, fd):
    """Open the declared trusted temporary alias when the link still matches it."""
    expected = TMP_ALIAS_TARGET if TMP_ALIAS_HOST and socket.gethostname() == TMP_ALIAS_HOST else None
    if not expected or len(parts) < 2 or parts[0] != "tmp":
        return None
    st = os.stat("tmp", dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISLNK(st.st_mode):
        return None
    if st.st_uid not in (0, os.getuid()) or os.readlink("tmp", dir_fd=fd) != expected:
        raise TransferError(400, "temporary workspace alias does not match its configured target")
    tmp_fd = os.open(expected, DIR_FLAGS)
    st = os.fstat(tmp_fd)
    if st.st_uid != 0 or not (st.st_mode & stat.S_ISVTX):
        os.close(tmp_fd)
        raise TransferError(400, "temporary workspace alias is not a root-owned sticky directory")
    return tmp_fd


@contextlib.contextmanager
def parent_fd(path, create=False):
    *parents, name = path_parts(path)
    fd = os.open(WORKSPACE, DIR_FLAGS)
    try:
        alias_fd = trusted_temp_alias([*parents, name], fd)
        restricted = alias_fd is not None
        if restricted:
            os.close(fd)
            fd = alias_fd
            parents = parents[1:]
        for component in parents:
            if create:
                try:
                    os.mkdir(component, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            next_fd = os.open(component, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            if restricted:
                st = os.fstat(fd)
                if st.st_uid != os.getuid() or st.st_mode & 0o022:
                    raise TransferError(400, "temporary workspace directories must be private to the transfer user")
        yield fd, name, restricted
    finally:
        os.close(fd)


def existing_regular(fd, name, restricted=False):
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or (restricted and st.st_uid != os.getuid()):
        raise TransferError(400, "target must be an ordinary permitted file, not a symlink or directory")
    return True


@contextlib.contextmanager
def open_download(path):
    with parent_fd(path) as (fd, name, restricted):
        src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(src, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or (restricted and st.st_uid != os.getuid()):
                raise TransferError(400, "target must be an ordinary file")
            if st.st_size > MAX_DOWNLOAD:
                raise TransferError(413, "download exceeds the 1 GiB limit")
            yield f, st.st_size


def copy_exact(src, dst, size, deadline=None):
    read = getattr(src, "read1", src.read)
    while size:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError
        data = read(min(CHUNK, size))
        if not data:
            raise TransferError(400, "transfer ended early")
        dst.write(data)
        size -= len(data)


def inspect_target(op, path, overwrite):
    if op == "download":
        with open_download(path):
            return
    try:
        with parent_fd(path) as (fd, name, restricted):
            if existing_regular(fd, name, restricted) and not overwrite:
                raise FileExistsError
    except FileNotFoundError:
        pass  # missing parent directories are created on upload, not at mint


def store_upload(path, overwrite, src, size):
    if not 0 <= size <= MAX_BYTES:
        raise TransferError(413, "upload exceeds the 250 MiB limit")
    with parent_fd(path, create=True) as (fd, name, restricted):
        if existing_regular(fd, name, restricted) and not overwrite:
            raise FileExistsError
        pending = ".cua-upload-" + secrets.token_hex(16) + ".part"
        out = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            with os.fdopen(out, "wb") as dst:
                copy_exact(src, dst, size, time.monotonic() + TRANSFER_TIMEOUT)
                dst.flush()
                os.fsync(dst.fileno())
            if overwrite:
                # replace() changes the name, not the target of a symlink.
                existing_regular(fd, name, restricted)
                os.replace(pending, name, src_dir_fd=fd, dst_dir_fd=fd)
            else:
                # Publish the complete file atomically only if the destination does not exist.
                os.link(pending, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(pending, dir_fd=fd)


REMOTE_ERRORS = {
    20: (404, "file not found"), 21: (409, "file already exists"),
    22: (400, "target is outside the allowed file boundary or invalid"),
    23: (413, "transfer exceeds the size limit"),
    24: (504, "transfer timed out"),
}


def remote_helper(mode, path, value):
    # Called as argv, never through a shell. Exit codes carry bounded, non-sensitive errors.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(24))
    try:
        if mode in ("inspect-download", "inspect-upload"):
            inspect_target(mode[8:], path, value == "1")
        elif mode == "read":
            with open_download(path) as (f, size):
                copy_exact(f, sys.stdout.buffer, size, time.monotonic() + TRANSFER_TIMEOUT)
                sys.stdout.buffer.flush()
        elif mode == "write" and value.isascii() and value.isdecimal():
            size, overwrite = divmod(int(value), 2)
            store_upload(path, bool(overwrite), sys.stdin.buffer, size)
        else:
            return 22
    except FileNotFoundError:
        return 20
    except FileExistsError:
        return 21
    except TimeoutError:
        return 24
    except TransferError as exc:
        return {413: 23, 504: 24}.get(exc.status, 22)
    except OSError:
        return 22
    return 0


def remote(space, mode, path, value="0", *, src=None, dst=None, timeout=TRANSFER_TIMEOUT):
    if space not in SPACES or space == LOCAL_SPACE:
        raise TransferError(400, "unknown remote space")
    path_parts(path)
    code = Path(__file__).read_text(encoding="utf-8")
    argv = [CUA, "sandbox", "exec", "-i", space, "--", "env", f"CUA_TRANSFER_ROOT={WORKSPACE}", f"CUA_TMP_ALIAS_HOST={TMP_ALIAS_HOST}",
            f"CUA_TMP_ALIAS_TARGET={TMP_ALIAS_TARGET}", "python3", "-I", "-c",
            code, "remote-helper", mode, path, value]
    try:
        result = subprocess.run(argv, stdin=src if src is not None else subprocess.DEVNULL,
                                stdout=dst if dst is not None else subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TransferError(504, "remote transfer timed out") from None
    if result.returncode:
        raise TransferError(*REMOTE_ERRORS.get(result.returncode, (502, "remote transfer failed")))


def secure_dirs():
    for path in (STATE, TOKENS, STAGE):
        os.makedirs(path, mode=0o700, exist_ok=True)
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise RuntimeError("invalid transfer state directory")
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(path, 0o700, follow_symlinks=False)


def tpath(token):
    return os.path.join(TOKENS, hashlib.sha256(token.encode("ascii")).hexdigest())


def valid_record(rec):
    try:
        return (isinstance(rec, dict) and rec["space"] in SPACES
                and rec["op"] in ("upload", "download") and type(rec["exp"]) is int
                and type(rec["overwrite"]) is bool and bool(path_parts(rec["path"])))
    except (KeyError, TypeError, TransferError):
        return False


def mint(a):
    if a.space not in SPACES:
        raise TransferError(400, "unknown space")
    path_parts(a.path)
    if a.space == LOCAL_SPACE:
        inspect_target(a.op, a.path, a.overwrite)
    else:
        remote(a.space, "inspect-" + a.op, a.path, "1" if a.overwrite else "0", timeout=60)
    secure_dirs()
    token = secrets.token_urlsafe(32)
    exp = int(time.time()) + max(30, min(a.ttl, MAX_TTL))
    rec = dict(op=a.op, space=a.space, path=a.path, exp=exp, overwrite=a.overwrite)
    fd = os.open(tpath(token), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
    url = BASE_URL + token
    curl = (f"curl -fsS --upload-file ./FILE '{url}'" if a.op == "upload" else f"curl -fsS -o ./FILE '{url}'")
    print(json.dumps(dict(url=url, op=a.op, space=a.space, path=a.path,
                          expires_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp)),
                          single_use=True, curl=curl), ensure_ascii=False, indent=1))


def read_record(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("not an ordinary record")
        return json.loads(f.read(65536))


def take(token, op):
    """Only the correct operation can claim a fresh record, once, across processes."""
    if not TOKEN.fullmatch(token):
        return None
    p = tpath(token)
    used = p + ".used"
    try:
        rec = read_record(p)
        if not valid_record(rec) or rec["op"] != op or rec["exp"] <= time.time():
            return None
        os.rename(p, used)
    except (OSError, ValueError, RecursionError):
        return None
    with contextlib.suppress(FileNotFoundError):
        os.unlink(used)
    return rec if rec["exp"] > time.time() else None


def sweep():
    now = time.time()
    for name in os.listdir(TOKENS):
        if not TOKEN_RECORD.fullmatch(name):
            continue
        p = os.path.join(TOKENS, name)
        try:
            if now - os.lstat(p).st_mtime < 120:
                continue  # avoid touching a record that is being written or claimed
            rec = read_record(p)
            if name.endswith(".used") or not valid_record(rec) or rec["exp"] <= now:
                os.unlink(p)
        except (ValueError, RecursionError):
            with contextlib.suppress(OSError):
                os.unlink(p)
        except OSError:
            pass


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cua-files"

    def setup(self):
        self.request.settimeout(IO_TIMEOUT)
        super().setup()

    def log_message(self, _fmt, *_args):
        pass  # request targets contain bearer credentials

    def common_headers(self):
        self.close_connection = True
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")

    def reply(self, code, text):
        body = (text + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.common_headers()
        self.end_headers()
        self.wfile.write(body)

    def record(self, op):
        token = self.path.removeprefix("/f/") if self.path.startswith("/f/") else ""
        rec = take(token, op)
        if not rec:
            raise TransferError(404, "link not valid (unknown, wrong operation, used or expired)")
        return rec

    def transfer_error(self, op, exc, headers_sent=False):
        if isinstance(exc, TransferError):
            status, detail = exc.status, str(exc)
        elif isinstance(exc, FileExistsError):
            status, detail = 409, "file already exists"
        elif isinstance(exc, FileNotFoundError):
            status, detail = 404, "file not found"
        elif isinstance(exc, TimeoutError):
            status, detail = 504, "transfer timed out"
        else:
            status, detail = 502, "transfer failed"
        log(f"{op} failed ({status})")
        self.close_connection = True
        if not headers_sent:
            with contextlib.suppress(OSError):
                self.reply(status, detail)

    def key_page(self, head=False):
        # This is a fixed static OAuth public client, not a token broker.
        # Callback query strings are never parsed, reflected or logged here.
        route = self.path.partition("?")[0]
        if not route.startswith("/workbench-key/"):
            return False
        if self.command not in ("GET", "HEAD"):
            self.reply(405, "method not allowed")
            return True
        root = Path(__file__).resolve().parents[1] / "web" / "workbench-key"
        script = (root.with_name("workbench-key-native") if NATIVE_KEY_PAGE else root) / "app.js"
        try:
            if route in ("/workbench-key/", "/workbench-key/callback"):
                src = script.read_bytes()
                sha = base64.b64encode(hashlib.sha256(src).digest())
                body = (root / "index.html").read_bytes().replace(b"@@JS_INTEGRITY@@", b"sha256-" + sha)
                mime = "text/html; charset=utf-8"
            elif route in ("/workbench-key/app.js", "/workbench-key/app.css"):
                body = (script if route.endswith(".js") else root / "app.css").read_bytes()
                mime = "application/javascript" if route.endswith(".js") else "text/css"
            elif route == "/workbench-key/client.json":
                name = ("workbench-key-native-public-client.json" if NATIVE_KEY_PAGE
                        else "workbench-key-public-client.json")
                config = Path.home() / ".config/cua-mcp-server" / name
                fd = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as f:
                    st = os.fstat(f.fileno())
                    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                            or st.st_mode & 0o077 or st.st_size > 16384):
                        raise ValueError("invalid public client configuration")
                    c = json.load(f)
                expected = {"client_id", "redirect_uri", "resource"}
                endpoints = {"authorization_endpoint": "/authorize", "token_endpoint": "/token",
                             "registration_endpoint": "/register"}
                if NATIVE_KEY_PAGE:
                    expected.update({"issuer", "scope", *endpoints})
                if (not isinstance(c, dict) or set(c) != expected
                        or not isinstance(c["client_id"], str)
                        or not re.fullmatch(r"[A-Za-z0-9._~:-]{1,8192}", c["client_id"])
                        or not PUBLIC_ORIGIN.startswith("https://")
                        or c["redirect_uri"] != PUBLIC_ORIGIN + "/workbench-key/callback"
                        or c["resource"] != PUBLIC_ORIGIN + "/mcp"):
                    raise ValueError("invalid public client configuration")
                if NATIVE_KEY_PAGE and (c["issuer"] not in (PUBLIC_ORIGIN, PUBLIC_ORIGIN + "/") or c["scope"] != "read:user"
                        or any(c[field] != PUBLIC_ORIGIN + path for field, path in endpoints.items())):
                    raise ValueError("invalid native public client issuer")
                body, mime = json.dumps(c).encode(), "application/json"
            else:
                self.reply(404, "not found")
                return True
        except (OSError, ValueError, TypeError):
            self.reply(503, "key page not configured")
            return True
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src data:; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'none'")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "clipboard-write=(self), camera=(), microphone=(), geolocation=()")
        self.send_header("X-Frame-Options", "DENY")
        self.common_headers()
        self.end_headers()
        if not head:
            self.wfile.write(body)
        return True

    def do_HEAD(self):
        if not self.key_page(head=True):
            self.reply(405, "method not allowed")

    def do_GET(self):
        if self.key_page():
            return
        started = False
        try:
            rec = self.record("download")
            with contextlib.ExitStack() as stack:
                if rec["space"] == LOCAL_SPACE:
                    f, size = stack.enter_context(open_download(rec["path"]))
                else:
                    f = stack.enter_context(tempfile.TemporaryFile(dir=STAGE))
                    remote(rec["space"], "read", rec["path"], dst=f)
                    size = f.seek(0, os.SEEK_END)
                    if size > MAX_DOWNLOAD:
                        raise TransferError(413, "download exceeds the 1 GiB limit")
                    f.seek(0)
                name = quote(os.path.basename(rec["path"]), safe="")
                started = True
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", f"attachment; filename=download; filename*=UTF-8''{name}")
                self.common_headers()
                self.end_headers()
                copy_exact(f, self.wfile, size, time.monotonic() + TRANSFER_TIMEOUT)
            log(f"download ok ({size} bytes)")
        except (TransferError, OSError) as exc:
            self.transfer_error("download", exc, started)

    def do_PUT(self):
        if self.path.partition("?")[0].startswith("/workbench-key/"):
            self.key_page()
            return
        started = False
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding"):
                raise TransferError(400, "Transfer-Encoding is not accepted")
            if not lengths:
                raise TransferError(411, "Content-Length required (use curl --upload-file)")
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,19}", lengths[0]):
                raise TransferError(400, "invalid Content-Length")
            size = int(lengths[0])
            if size > MAX_BYTES:
                raise TransferError(413, "upload exceeds the 250 MiB limit; the link was not used")
            rec = self.record("upload")
            with tempfile.TemporaryFile(dir=STAGE) as f:
                copy_exact(self.rfile, f, size, time.monotonic() + TRANSFER_TIMEOUT)
                f.seek(0)
                if rec["space"] == LOCAL_SPACE:
                    store_upload(rec["path"], rec["overwrite"], f, size)
                else:
                    remote(rec["space"], "write", rec["path"], str(size * 2 + rec["overwrite"]), src=f)
            started = True
            self.reply(201, f"stored {size} bytes")
            log(f"upload ok ({size} bytes)")
        except (TransferError, OSError) as exc:
            self.transfer_error("upload", exc, started)

    do_POST = do_PUT


class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            with contextlib.suppress(OSError):
                request.settimeout(1)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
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

    def handle_error(self, _request, _address):
        log("file request failed unexpectedly")


def serve(_):
    secure_dirs()
    # Only old visible staging files remain from previous versions; current staging is anonymous.
    for entry in os.scandir(STAGE):
        if entry.is_file(follow_symlinks=False):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(entry.path)

    def sweeper():
        while True:
            try:
                sweep()
            except OSError:
                log("file record sweep failed")
            time.sleep(60)

    with S(("127.0.0.1", 18700), H) as srv:
        threading.Thread(target=sweeper, daemon=True).start()
        log("cua-files ready")
        srv.serve_forever()


def main():
    os.umask(0o077)
    if len(sys.argv) == 5 and sys.argv[1] == "remote-helper":
        sys.exit(remote_helper(*sys.argv[2:]))
    if not PUBLIC_ORIGIN or not WORKSPACE or not LOCAL_SPACE or LOCAL_SPACE not in SPACES:
        sys.exit("Use the deployment wrapper and its private .env configuration.")
    p = argparse.ArgumentParser(prog="cua-files")
    sp = p.add_subparsers(dest="cmd", required=True)
    m = sp.add_parser("mint", help="make a one-time link")
    m.add_argument("op", choices=["upload", "download"])
    m.add_argument("--space", required=True, choices=sorted(SPACES))
    m.add_argument("--path", required=True)
    m.add_argument("--ttl", type=int, default=DEFAULT_TTL, help="seconds, max 3600")
    m.add_argument("--overwrite", action="store_true")
    m.set_defaults(fn=mint)
    sp.add_parser("serve").set_defaults(fn=serve)
    a = p.parse_args()
    try:
        a.fn(a)
    except TransferError as exc:
        log(str(exc))
        sys.exit(1)
    except FileExistsError:
        sys.exit("file already exists (use --overwrite to replace it)")
    except FileNotFoundError:
        sys.exit("file not found")
    except OSError:
        sys.exit("file operation unavailable or path rejected")


if __name__ == "__main__":
    main()
