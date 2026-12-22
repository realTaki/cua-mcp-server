"""Opt-in scoped Workbench owner credential. State is a verifier, never a bearer."""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import time
from urllib.parse import urlsplit

DAY = 86400
DEFAULT_DAYS, MAX_DAYS = 14, 30
STATE_NAME = "csw-owner-credential.json"
PREFIX = "cua_owner_v1_"
TOKEN = re.compile(re.escape(PREFIX) + r"[A-Za-z0-9_-]{43}", re.ASCII)
HEX = re.compile(r"[0-9a-f]{64}", re.ASCII)
ID = re.compile(r"[0-9a-f]{32}", re.ASCII)
ROLES = {
    "test1": ("/workbench-readonly/mcp", frozenset({"repo_status"})),
    "ten": ("/workbench-ten/mcp", frozenset({"repo_status", "read_project_source",
         "read_project_artifact", "verify_lean", "submit_lean_candidate", "verify_lean_candidate"})),
}


def private_dir(path):
    p = Path(path)
    if not p.is_absolute() or p.resolve(strict=True) != p:
        raise ValueError("Use an existing absolute private directory without symlinks.")
    s = p.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.geteuid() or stat.S_IMODE(s.st_mode) != 0o700:
        raise ValueError("An owner-only 0700 directory is required.")
    return p


def private_bytes(path, *, limit=8192, private_parent=True):
    p = Path(path)
    if private_parent:
        private_dir(p.parent)
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        s = os.fstat(fd)
        if (not stat.S_ISREG(s.st_mode) or s.st_uid not in (0, os.geteuid())
                or stat.S_IMODE(s.st_mode) not in (0o400, 0o600) or s.st_nlink != 1 or s.st_size > limit):
            raise ValueError("Invalid private file identity or size.")
        b = f.read(limit + 1)
        if len(b) > limit:
            raise ValueError("Oversized private file.")
        return b


def document(path):
    def unique(pairs):
        d = {}
        for k,v in pairs:
            if k in d:
                raise ValueError("Duplicate field.")
            d[k] = v
        return d
    return json.loads(private_bytes(path), object_pairs_hook=unique)


def validate_grants(grants, combined):
    if type(combined) is not bool or not isinstance(grants, list) or not 1 <= len(grants) <= 2:
        raise ValueError("Specify one fixed grant or explicitly approve both.")
    if (len(grants) == 2) != combined:
        raise ValueError("Two profiles require explicit same-owner delegation.")
    profiles, origins = set(), set()
    for g in grants:
        if type(g) is not dict or set(g) != {"profile", "resource", "topology_sha256"}:
            raise ValueError("Invalid grant fields.")
        profile, target, pin = g["profile"], g["resource"], g["topology_sha256"]
        if not isinstance(profile, str) or profile not in ROLES or profile in profiles:
            raise ValueError("Unexpected/duplicate profile.")
        if not isinstance(target, str) or not target.isascii() or len(target) > 512:
            raise ValueError("Use the exact HTTPS resource.")
        u = urlsplit(target)
        if (not u.hostname or not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", u.netloc)
                or (":" in u.netloc and not u.port) or u.path != ROLES[profile][0]
                or target != f"https://{u.netloc}{u.path}" or u.scheme != "https"):
            raise ValueError("Grant must match the exact HTTPS audience and fixed profile route.")
        if not isinstance(pin, str) or not HEX.fullmatch(pin):
            raise ValueError("Pin the exact operator-approved topology SHA-256.")
        profiles.add(profile)
        origins.add(u.netloc)
    if len(origins) != 1:
        raise ValueError("Combined grants must be on the same exact HTTPS origin.")
    return grants


def valid_state(s, now):
    return (type(s) is dict and set(s) == {"schema", "key_id", "digest", "issued_at", "expires_at",
                                           "combined_owner_grant", "grants"}
            and s["schema"] == "cua-owner-grant-v1" and isinstance(s["key_id"], str) and ID.fullmatch(s["key_id"])
            and isinstance(s["digest"], str) and HEX.fullmatch(s["digest"]) and s["digest"] != "0" * 64
            and type(s["issued_at"]) is int and type(s["expires_at"]) is int
            and 0 < s["expires_at"] - s["issued_at"] <= MAX_DAYS * DAY and s["issued_at"] <= now < s["expires_at"]
            and validate_grants(s["grants"], s["combined_owner_grant"]))


def authorize(headers, state_path, binding, now):
    """Return fixed tool names or None. Re-read on every request so revocation is immediate."""
    try:
        rows = headers.get_all("Authorization", [])
        if len(rows) != 1:
            return None
        scheme, _, token = rows[0].partition(" ")
        if scheme.lower() != "bearer" or not TOKEN.fullmatch(token) or Path(state_path).name != STATE_NAME:
            return None
        s = document(state_path)
        if not valid_state(s, now) or binding not in s["grants"]:
            return None
        actual = hashlib.sha256(token.encode("ascii")).hexdigest()
        return ROLES[binding["profile"]][1] if hmac.compare_digest(s["digest"], actual) else None
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        return None


def create_exclusive(path, data):
    p = Path(path)
    directory = private_dir(p.parent)
    fd, tmp = tempfile.mkstemp(prefix=".unpublished-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, p, follow_symlinks=False)
    finally:
        os.unlink(tmp)
    df = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try: os.fsync(df)
    finally: os.close(df)


@contextlib.contextmanager
def writer_lock(parent):
    fd = os.open(private_dir(parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def issue(state_path, handoff, grants, days, combined, *, now=None):
    with writer_lock(Path(state_path).parent):
        return _issue(state_path, handoff, grants, days, combined, now=now)


def _issue(state_path, handoff, grants, days, combined, *, now=None):
    p, handoff = Path(state_path), Path(handoff)
    if p.name != STATE_NAME or p == handoff or type(days) is not int or not 1 <= days <= MAX_DAYS:
        raise ValueError("Use a distinct private state and a lifetime of 1–30 days.")
    private_dir(p.parent)
    private_dir(handoff.parent)
    if os.path.lexists(p) or os.path.lexists(handoff):
        raise ValueError("An existing credential is never extended or overwritten; revoke it first.")
    validate_grants(grants, combined)
    token = PREFIX + secrets.token_urlsafe(32)
    ts = int(time.time()) if now is None else now
    s = dict(schema="cua-owner-grant-v1", key_id=secrets.token_hex(16),
             digest=hashlib.sha256(token.encode("ascii")).hexdigest(), issued_at=ts,
             expires_at=ts+days*DAY, combined_owner_grant=combined, grants=grants)
    create_exclusive(handoff, token.encode("ascii")+b"\n")
    try:
        create_exclusive(p, json.dumps(s,separators=(",",":")).encode()+b"\n")
    except BaseException:
        handoff.unlink()
        raise
    return s["key_id"], s["expires_at"]


def revoke(path, key_id):
    p = Path(path)
    if p.name != STATE_NAME or not isinstance(key_id,str) or not ID.fullmatch(key_id):
        raise ValueError("Use the exact managed state and non-secret key ID.")
    with writer_lock(p.parent) as fd:
        s = document(p)
        if (type(s) is not dict or s.get("schema")!="cua-owner-grant-v1" or s.get("key_id")!=key_id):
            raise ValueError("Credential ID does not match; nothing revoked.")
        p.unlink()
        os.fsync(fd)


def runtime_root():
    if sys.platform.startswith("linux"):
        return private_dir(Path("/run/user") / str(os.geteuid()))
    if sys.platform == "darwin":
        # Use the OS-provided per-user temporary directory, not TMPDIR from the environment.
        import subprocess
        v = subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"],
                                    timeout=3, env={"PATH":"/usr/bin:/bin", "LC_ALL":"C"}).strip()
        if not v or len(v)>4096:
            raise ValueError("Could not resolve the protected macOS user runtime.")
        return private_dir(Path(os.fsdecode(v)).resolve(strict=True))
    raise ValueError("No verified owner runtime handoff directory on this platform.")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(required=True,dest="action")
    new=sub.add_parser("issue")
    for name in ("state","handoff-file","grants"):
        new.add_argument("--"+name,required=True,type=Path)
    new.add_argument("--days",type=int,default=DEFAULT_DAYS)
    new.add_argument("--allow-combined-owner-grant", action="store_true")
    rm=sub.add_parser("revoke")
    rm.add_argument("--state",required=True,type=Path)
    rm.add_argument("--key-id",required=True)
    a=p.parse_args()
    if a.action=="issue":
        # Raw export is permitted only under the owner's private OS runtime directory,
        # never a synchronized home directory, checkout, browser transcript, or stdout.
        runtime=runtime_root()
        if not a.handoff_file.is_relative_to(runtime):
            p.error("Use a distinct protected handoff file under the user's runtime directory.")
        key,exp=issue(a.state,a.handoff_file,document(a.grants),a.days,a.allow_combined_owner_grant)
        print("Issued key ID",key,"until",datetime.datetime.fromtimestamp(exp,datetime.timezone.utc).isoformat())
    else:
        revoke(a.state,a.key_id)
        print("Revoked key ID",a.key_id)


if __name__ == "__main__": main()
