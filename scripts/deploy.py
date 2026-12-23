#!/usr/bin/env python3
"""Load validated private settings for the native gateway and the file service."""
import os
from pathlib import Path
import re
import stat
import sys
from urllib.parse import urlsplit

CFG = Path.home() / ".config/cua-mcp-server"
REQUIRED = {
    "CUA_PUBLIC_ORIGIN",
    "CUA_SPACE_NAMES", "CUA_LOCAL_SPACE", "CUA_TRANSFER_ROOT",
}
OPTIONAL = {"CUA_TMP_ALIAS_HOST", "CUA_TMP_ALIAS_TARGET", "CUA_SPACE_URL_OPENER", "CUA_CLI_PATH"}
# Older private .env files may still contain these unused entries; do not export them.
IGNORED = {"CUA_AUTH_ORIGIN", "CUA_GITHUB_USER"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
HOST = re.compile(r"(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z][A-Za-z0-9-]{0,62}")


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
            or value != f"https://{url.hostname}"):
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
        if sep and k in IGNORED:
            continue
        if (not sep or k not in REQUIRED | OPTIONAL or k in values
                or any(ord(c) < 32 or ord(c) == 127 for c in v)):
            raise ValueError(f"invalid deployment setting on line {lineno}")
        values[k] = v
    if REQUIRED - {k for k, v in values.items() if v}:
        raise ValueError("missing required deployment settings")
    origin(values["CUA_PUBLIC_ORIGIN"])
    for setting in ("CUA_SPACE_URL_OPENER", "CUA_CLI_PATH"):
        if values.get(setting) and not canonical_path(values[setting]):
            raise ValueError(f"{setting} must be an absolute executable path")
    spaces = values["CUA_SPACE_NAMES"].split(",")
    if len(spaces) != len(set(spaces)) or any(not NAME.fullmatch(x) for x in spaces) or values["CUA_LOCAL_SPACE"] not in spaces:
        raise ValueError("invalid registered Spaces or local Space")
    if not canonical_path(values["CUA_TRANSFER_ROOT"]):
        raise ValueError("invalid transfer root")
    h, p = (values.get(k, "") for k in ("CUA_TMP_ALIAS_HOST", "CUA_TMP_ALIAS_TARGET"))
    if bool(h) != bool(p) or (h and (not NAME.fullmatch(h) or not canonical_path(p))):
        raise ValueError("invalid temporary alias")
    return {**{k: "" for k in OPTIONAL}, **values}


def main(argv):
    if argv[:1] not in (["check"], ["run"]):
        raise ValueError("expected check or run")
    cfg = CFG
    values = settings(cfg / ".env")
    if argv == ["check"]:
        return
    if argv[0] == "run" and len(argv) >= 2 and os.path.isabs(argv[1]):
        os.execve(argv[1], argv[1:], {**os.environ, **values})
    raise ValueError("expected an absolute component command")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, UnicodeError):
        sys.exit("Invalid deployment configuration; see the README and check private file permissions.")
