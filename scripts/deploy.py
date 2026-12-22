#!/usr/bin/env python3
"""Load private deployment settings as data and render an owner-only Pomerium config."""
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
CFG = Path.home() / ".config/cua-mcp-server"
REQUIRED = {
    "CUA_PUBLIC_ORIGIN", "CUA_AUTH_ORIGIN", "CUA_GITHUB_USER",
    "CUA_SPACE_NAMES", "CUA_LOCAL_SPACE", "CUA_TRANSFER_ROOT",
}
OPTIONAL = {"CUA_TMP_ALIAS_HOST", "CUA_TMP_ALIAS_TARGET"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
USER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
HOST = re.compile(r"(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z][A-Za-z0-9-]{0,62}")
MARKER = re.compile(r"@@([A-Z_]+)@@")


def private_input(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        meta = os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise ValueError("deployment file must be owner-only and regular")
        data = f.read(8193)
    if len(data) > 8192:
        raise ValueError("deployment file is too large")
    return data.decode("utf-8")


def origin(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or not HOST.fullmatch(url.hostname)
            or url.path or url.query or url.fragment or url.username or url.password
            or url.netloc != (url.hostname if url.port is None else f"{url.hostname}:{url.port}")):
        raise ValueError("deployment URL must be an HTTPS origin")
    return value


def canonical_path(value):
    return (value.startswith("/") and Path(value).as_posix() == value and value != "/"
            and all(x not in (".", "..") for x in value.split("/")))


def settings(path):
    values = {}
    for lineno, line in enumerate(private_input(path).splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        k, sep, v = line.partition("=")
        v = v.strip()
        if (not sep or k not in REQUIRED | OPTIONAL or k in values
                or any(ord(c) < 32 or ord(c) == 127 for c in v)):
            raise ValueError(f"invalid deployment setting on line {lineno}")
        values[k] = v
    if REQUIRED - {k for k, v in values.items() if v}:
        raise ValueError("missing required deployment settings")
    origin(values["CUA_PUBLIC_ORIGIN"])
    origin(values["CUA_AUTH_ORIGIN"])
    if not USER.fullmatch(values["CUA_GITHUB_USER"]):
        raise ValueError("invalid GitHub allowlist name")
    spaces = values["CUA_SPACE_NAMES"].split(",")
    if len(spaces) != len(set(spaces)) or any(not NAME.fullmatch(x) for x in spaces) or values["CUA_LOCAL_SPACE"] not in spaces:
        raise ValueError("invalid registered Spaces or local Space")
    if not canonical_path(values["CUA_TRANSFER_ROOT"]):
        raise ValueError("invalid transfer root")
    h, p = (values.get(k, "") for k in ("CUA_TMP_ALIAS_HOST", "CUA_TMP_ALIAS_TARGET"))
    if bool(h) != bool(p) or (h and (not NAME.fullmatch(h) or not canonical_path(p))):
        raise ValueError("invalid temporary alias")
    return {**{k: "" for k in OPTIONAL}, **values}


def render(values, template, cfg, state):
    def local(p):
        return str(p)
    vals = {
        "PUBLIC_ORIGIN": values["CUA_PUBLIC_ORIGIN"],
        "AUTH_ORIGIN": values["CUA_AUTH_ORIGIN"],
        "GITHUB_USER": values["CUA_GITHUB_USER"],
        "GITHUB_SECRET_FILE": local(cfg / "github-client-secret"),
        "COOKIE_SECRET_FILE": local(cfg / "cookie-secret"),
        "SHARED_SECRET_FILE": local(cfg / "shared-secret"),
        "DATABROKER_URI": (state / "pomerium-databroker").absolute().as_uri(),
    }
    if set(MARKER.findall(template)) != set(vals):
        raise ValueError("expected Pomerium template markers are missing or unknown")
    return MARKER.sub(lambda match: json.dumps(vals[match.group(1)]), template)


def save_atomic(path, text):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
            tmp = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def main(argv):
    if argv[:1] not in (["render"], ["check"], ["run"]):
        raise ValueError("expected check, render, or run")
    cfg = CFG
    values = settings(cfg / ".env")
    if argv == ["check"]:
        return
    if argv == ["render"]:
        path = (cfg / "pomerium.generated.yaml")
        template = (ROOT / "config/pomerium.yaml").read_text(encoding="utf-8")
        state = Path(os.environ.get("STATE_DIRECTORY", str(Path.home() / ".local/state/cua-mcp-server/pomerium-databroker")))
        # The service's StateDirectory is the databroker directory itself.
        save_atomic(path, render(values, template, cfg, state.parent))
        return
    if argv[0] == "run" and len(argv) >= 2 and os.path.isabs(argv[1]):
        os.execve(argv[1], argv[1:], {**os.environ, **values})
    raise ValueError("expected an absolute component command")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, UnicodeError):
        sys.exit("Invalid deployment configuration; see the README and check private file permissions.")
