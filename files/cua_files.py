#!/usr/bin/env python3
"""cua-files: one-time, short-lived upload/download links for a single path on a Space.

  cua_files.py mint upload   --space example-worker --path /srv/cua-transfer/x.tar.gz [--ttl 600] [--overwrite]
  cua_files.py mint download --space example-gateway --path /srv/cua-transfer/report.pdf [--ttl 600]
  cua_files.py serve        (systemd: cua-mcp-files.service, 127.0.0.1:18700, behind Pomerium at /f/)

The link's token is the only credential: random 256-bit, stored hashed, valid once, expires (max 1h),
bound to one operation, one Space and one absolute path. Minting needs a shell on example-gateway
(e.g. the cua connector's space_bash), so only someone who can already run commands can mint.
Files for example-gateway are written/read directly; any other Space goes through `cua sandbox cp`.
"""
import argparse, hashlib, http.server, json, os, secrets, shutil, socketserver, subprocess, sys, tempfile, time

STATE = os.path.expanduser("~/.local/state/cua-mcp-server/files")
TOKENS = os.path.join(STATE, "tokens")
STAGE = os.path.join(STATE, "staging")
BASE_URL = "https://mcp.example.net/f/"
LOCAL_SPACE = "example-gateway"
CUA = os.path.expanduser("~/.local/bin/cua")
MAX_TTL, DEFAULT_TTL = 3600, 600
MAX_BYTES = 250 * 1024**2  # 单个上传上限 250 MB（MiB）
CHUNK = 1024 * 1024


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def tpath(token):
    return os.path.join(TOKENS, hashlib.sha256(token.encode()).hexdigest())


def mint(a):
    if not os.path.isabs(a.path) or "\0" in a.path:
        sys.exit("path must be absolute")
    path = os.path.normpath(a.path)
    ttl = max(30, min(a.ttl, MAX_TTL))
    if a.space == LOCAL_SPACE:
        if a.op == "download" and not os.path.isfile(path):
            sys.exit(f"no such file: {path}")
        if a.op == "upload" and os.path.exists(path) and not a.overwrite:
            sys.exit(f"exists (use --overwrite): {path}")
    else:
        r = subprocess.run([CUA, "sandbox", "exec", a.space, "test", "-e", path], capture_output=True, timeout=60)
        exists = r.returncode == 0
        if a.op == "download" and not exists:
            sys.exit(f"no such file on {a.space}: {path}")
        if a.op == "upload" and exists and not a.overwrite:
            sys.exit(f"exists on {a.space} (use --overwrite): {path}")
    os.makedirs(TOKENS, mode=0o700, exist_ok=True)
    token = secrets.token_urlsafe(32)
    rec = {"op": a.op, "space": a.space, "path": path, "exp": int(time.time()) + ttl, "overwrite": a.overwrite}
    fd = os.open(tpath(token), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
    url = BASE_URL + token
    curl = (f"curl -fsS --upload-file ./FILE '{url}'" if a.op == "upload" else f"curl -fsS -o ./FILE '{url}'")
    print(json.dumps({"url": url, "op": a.op, "space": a.space, "path": path,
                      "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(rec["exp"])),
                      "single_use": True, "curl": curl}, ensure_ascii=False, indent=1))


def take(token):
    """Atomically consume a token. Returns its record, or None if unknown/used/expired."""
    if not token or len(token) > 100:
        return None
    p = tpath(token)
    used = p + ".used"
    try:
        os.rename(p, used)  # only one request can win this
    except OSError:
        return None
    try:
        with open(used) as f:
            rec = json.load(f)
    finally:
        os.unlink(used)
    return rec if rec.get("exp", 0) >= time.time() else None


def sweep():
    now = time.time()
    for n in os.listdir(TOKENS):
        p = os.path.join(TOKENS, n)
        try:
            with open(p) as f:
                if json.load(f).get("exp", 0) < now - 60:
                    os.unlink(p)
        except Exception:
            pass


def cp(src, dst):
    r = subprocess.run([CUA, "sandbox", "cp", src, dst], capture_output=True, text=True, timeout=3600)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:])


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cua-files"

    def log_message(self, fmt, *args):
        pass  # the URL holds the token; log our own summary lines instead

    def reply(self, code, text):
        b = (text + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def token(self):
        p = self.path.split("?", 1)[0]
        return p[len("/f/"):] if p.startswith("/f/") else ""

    def do_GET(self):
        rec = take(self.token())
        if not rec or rec["op"] != "download":
            return self.reply(404, "link not valid (unknown, used or expired)")
        tmp = None
        try:
            src = rec["path"]
            if rec["space"] != LOCAL_SPACE:
                fd, tmp = tempfile.mkstemp(dir=STAGE); os.close(fd)
                cp(f"{rec['space']}:{src}", tmp)
                src = tmp
            size = os.path.getsize(src)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f"attachment; filename=\"{os.path.basename(rec['path'])}\"")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(src, "rb") as f:
                shutil.copyfileobj(f, self.wfile, CHUNK)
            log(f"download ok {rec['space']}:{rec['path']} {size}B")
        except Exception as e:
            log(f"download failed {rec['space']}:{rec['path']}: {e}")
            try: self.reply(502, "download failed")
            except Exception: pass
        finally:
            if tmp and os.path.exists(tmp): os.unlink(tmp)

    def do_PUT(self):
        n = self.headers.get("Content-Length")
        if n is None or not n.isdigit():
            return self.reply(411, "Content-Length required (use curl --upload-file)")
        n = int(n)
        if n > MAX_BYTES:
            return self.reply(413, f"file too large: {n / 1024**2:.1f} MB, limit is {MAX_BYTES // 1024**2} MB per upload; the link was not used")
        rec = take(self.token())
        if not rec or rec["op"] != "upload":
            return self.reply(404, "link not valid (unknown, used or expired)")
        fd, tmp = tempfile.mkstemp(dir=STAGE)
        try:
            with os.fdopen(fd, "wb") as f:
                left = n
                while left:
                    b = self.rfile.read(min(CHUNK, left))
                    if not b:
                        raise IOError("client closed early")
                    f.write(b); left -= len(b)
            dst = rec["path"]
            if rec["space"] == LOCAL_SPACE:
                if os.path.exists(dst) and not rec.get("overwrite"):
                    raise FileExistsError(dst)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(tmp, dst); tmp = None
            else:
                cp(tmp, f"{rec['space']}:{dst}")
            log(f"upload ok {rec['space']}:{dst} {n}B")
            self.reply(201, f"stored {n} bytes at {rec['space']}:{dst}")
        except Exception as e:
            log(f"upload failed {rec['space']}:{rec['path']}: {e}")
            try: self.reply(500, "upload failed")
            except Exception: pass  # client already gone
        finally:
            if tmp and os.path.exists(tmp): os.unlink(tmp)

    do_POST = do_PUT


class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def serve(_):
    for d in (TOKENS, STAGE):
        os.makedirs(d, mode=0o700, exist_ok=True)
    for n in os.listdir(STAGE):
        os.unlink(os.path.join(STAGE, n))
    srv = S(("127.0.0.1", 18700), H)
    import threading
    def sweeper():
        while True:
            sweep(); time.sleep(60)
    threading.Thread(target=sweeper, daemon=True).start()
    log("cua-files listening on 127.0.0.1:18700")
    srv.serve_forever()


def main():
    p = argparse.ArgumentParser(prog="cua-files")
    sp = p.add_subparsers(dest="cmd", required=True)
    m = sp.add_parser("mint", help="make a one-time link")
    m.add_argument("op", choices=["upload", "download"])
    m.add_argument("--space", required=True)
    m.add_argument("--path", required=True)
    m.add_argument("--ttl", type=int, default=DEFAULT_TTL, help="seconds, max 3600")
    m.add_argument("--overwrite", action="store_true")
    m.set_defaults(fn=mint)
    sp.add_parser("serve").set_defaults(fn=serve)
    a = p.parse_args(); a.fn(a)


if __name__ == "__main__":
    main()
