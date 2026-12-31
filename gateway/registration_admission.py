"""Bounded, recoverable DCR admission for the pinned FastMCP FileTreeStore.

Counts retained client metadata and pending reservations, not lifetime admissions.
No credential values are read. Only explicit offline maintenance may reclaim
new, demonstrably unused registrations; existing/unknown/used records stay protected.
"""
import asyncio
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import stat
import time
from contextvars import ContextVar
from pathlib import Path
from starlette.responses import JSONResponse
from mcp.server.auth.provider import RegistrationError
from key_value.aio.stores.filetree import (
    FileTreeV1CollectionSanitizationStrategy, FileTreeV1KeySanitizationStrategy,
)

DEFAULTS = {"max_clients": 12, "max_metadata_bytes": 4 * 1024 * 1024,
            "max_registrations_per_window": 12, "window_seconds": 60}
BOUNDS = {"max_clients": (1, 4096), "max_metadata_bytes": (16 * 1024, 16 * 1024 * 1024),
          "max_registrations_per_window": (1, 1000), "window_seconds": (1, 3600)}
SERVICE = "cua-mcp-native-gateway.service"
SERVICE_FIELDS = ("Id", "LoadState", "ActiveState", "InvocationID", "MainPID",
                  "ExecMainPID", "ExecMainStartTimestampMonotonic",
                  "ExecMainExitTimestampMonotonic")
WAIT_SECONDS = 0.75
BUSY_MS = 250
_attempted = ContextVar("cua_dcr_attempted", default=False)


class QuotaError(Exception):
    # Internal exception: the SDK's frozen RegistrationError cannot cross
    # Python generator context managers safely (Python 3.14 traceback writes).
    def __init__(self, error, error_description, status=503, retry_after=1):
        super().__init__(error_description)
        self.error = error
        self.error_description = error_description
        self.status = status
        self.retry_after = retry_after


def unavailable():
    return QuotaError("invalid_client_metadata", "Registration temporarily unavailable; retry later.")


def limits(value):
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError("Invalid registration_limits configuration")
    result = {**DEFAULTS, **value}
    for key, item in result.items():
        lo, hi = BOUNDS[key]
        if type(item) is not int or not lo <= item <= hi:
            raise ValueError(f"Invalid registration limit: {key}")
    return result


def digest(value):
    return hashlib.sha256(value).hexdigest()


def private_fd(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise ValueError("Registration state must use owner-only regular files")
        return fd
    except BaseException:
        os.close(fd)
        raise


def service_status():
    """Only the standard managed issuer is supported by offline maintenance."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", SERVICE, "--no-pager",
             *[f"--property={field}" for field in SERVICE_FIELDS]],
            capture_output=True, text=True, timeout=3, check=True)
        pairs = [line.split("=", 1) for line in result.stdout.splitlines()]
        if any(len(pair) != 2 for pair in pairs):
            return None
        fields = dict(pairs)
        if (len(pairs) != len(SERVICE_FIELDS) or set(fields) != set(SERVICE_FIELDS)
                or fields["Id"] != SERVICE or fields["LoadState"] != "loaded"):
            return None
        return fields
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def run_identity(fields):
    """Use the manager's last actual main execution identity within this boot.

    Some systemd versions clear these properties when the service is stopped.
    Missing/zero values never establish continuity.
    """
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        pid = int(fields["ExecMainPID"])
        started = int(fields["ExecMainStartTimestampMonotonic"])
        if not re.fullmatch(r"[a-f0-9-]{36}", boot) or pid <= 0 or started <= 0:
            return None
        return f"{boot}:{pid}:{started}"
    except (OSError, ValueError, TypeError, KeyError):
        return None


def guarded_start_identity():
    # INVOCATION_ID is supplied by systemd only for the managed invocation.
    invocation = os.environ.get("INVOCATION_ID", "")
    if not re.fullmatch(r"[a-f0-9]{32}", invocation) or not int(invocation, 16):
        return None
    fields = service_status()
    if (not fields or fields["ActiveState"] not in ("active", "activating")
            or fields["InvocationID"] != invocation
            or fields["MainPID"] != str(os.getpid())
            or fields["ExecMainPID"] != str(os.getpid())):
        return None
    return run_identity(fields)


def stopped_identity():
    fields = service_status()
    if (not fields or fields["ActiveState"] not in ("inactive", "failed")
            or fields["MainPID"] != "0"):
        raise ValueError("Stop the known loaded native gateway before maintenance")
    try:
        if (int(fields["ExecMainExitTimestampMonotonic"])
                < int(fields["ExecMainStartTimestampMonotonic"])
                or int(fields["ExecMainExitTimestampMonotonic"]) <= 0):
            return None
    except (ValueError, KeyError):
        return None
    return run_identity(fields)


class ClientInventory:
    """Metadata only, pinned FastMCP4.2.11 FileTreeStore layout."""
    def __init__(self, storage_dir):
        self.root = Path(storage_dir)
        if not self.root.is_absolute() or not self.root.is_dir() or self.root.is_symlink():
            raise ValueError("Invalid client storage directory")
        self.directory = self.root / FileTreeV1CollectionSanitizationStrategy(
            self.root).sanitize("mcp-oauth-proxy-clients")
        self.keys = FileTreeV1KeySanitizationStrategy(self.root)

    def file_key(self, client_id):
        return digest((self.keys.sanitize(client_id) + ".json").encode())

    def snapshot(self):
        if self.directory.is_symlink():
            raise RuntimeError("Client metadata collection is not a real directory")
        if not self.directory.exists():
            return {}
        entries = {}
        for file in self.directory.iterdir():
            if file.suffix != ".json":
                continue
            st = file.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
                raise RuntimeError("Unexpected client metadata entry")
            entries[digest(file.name.encode())] = (file, st.st_size)
        return entries


class RegistrationQuota:
    def __init__(self, path, config, inventory, continuity=None):
        self.path = Path(path)
        self.limits = limits(config)
        self.inventory = inventory
        if not self.path.is_absolute():
            raise ValueError("Registration state must use an absolute path")
        self._guard = private_fd(self.path.with_suffix(".lock"))
        try:
            # One live instance per issuer ledger; maintenance also takes this
            # lock. No use of a live store by an offline maintenance command.
            fcntl.flock(self._guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd = private_fd(self.path)
            os.close(fd)
            with self.connect() as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='registration_quota'").fetchone():
                    raise ValueError("Previous lifetime quota schema requires reviewed migration")
                db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                    id INTEGER PRIMARY KEY, at_ms INTEGER NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS records (
                    id_hash TEXT PRIMARY KEY, file_key TEXT UNIQUE NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','unused','protected')),
                    reserved_bytes INTEGER NOT NULL, created_ms INTEGER NOT NULL,
                    record_sha TEXT)""")
                db.execute("""CREATE TABLE IF NOT EXISTS maintenance_epoch (
                    identity TEXT NOT NULL)""")
                db.execute("BEGIN IMMEDIATE")
                try:
                    actual = inventory.snapshot()
                    # A restart proves exclusivity now, not past continuity.
                    # The old implementation could have issued grants without
                    # changing client ciphertext or this ledger. Protect ALL
                    # retained prior records, even byte-identical unused ones.
                    for client_hash, file_key in db.execute(
                        "SELECT id_hash,file_key FROM records"
                    ).fetchall():
                        if file_key not in actual:
                            db.execute("DELETE FROM records WHERE id_hash=?", (client_hash,))
                    db.execute("UPDATE records SET state='protected' WHERE state!='protected'")
                    db.execute("DELETE FROM maintenance_epoch")
                    if continuity is not None:
                        db.execute("INSERT INTO maintenance_epoch VALUES(?)", (continuity,))
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
                self.unprotected = set()
            self._operation_lock = asyncio.Lock()
        except BaseException:
            self.close()
            raise

    def close(self):
        if getattr(self, "_guard", None) is not None:
            os.close(self._guard)
            self._guard = None

    def __del__(self):
        self.close()

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=BUSY_MS / 1000,
                                               isolation_level=None)) as db:
            db.execute(f"PRAGMA busy_timeout={BUSY_MS}")
            yield db

    async def call(self, operation, *args):
        """Bound queue/DB wait; hold slot until actual worker exits on timeout."""
        try:
            await asyncio.wait_for(self._operation_lock.acquire(), WAIT_SECONDS)
        except TimeoutError:
            raise unavailable() from None
        task = asyncio.create_task(asyncio.to_thread(operation, *args))
        def finished(worker):
            try:
                worker.exception()
            except asyncio.CancelledError:
                pass
            self._operation_lock.release()
        task.add_done_callback(finished)
        try:
            return await asyncio.wait_for(asyncio.shield(task), WAIT_SECONDS)
        except QuotaError:
            raise
        except (TimeoutError, sqlite3.Error, OSError, RuntimeError, ValueError, KeyError):
            raise unavailable() from None

    def attempt(self):
        now = int(time.time() * 1000)
        window = self.limits["window_seconds"] * 1000
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("DELETE FROM attempts WHERE at_ms <= ?", (now - window,))
                count, oldest = db.execute("SELECT COUNT(*),MIN(at_ms) FROM attempts").fetchone()
                if count >= self.limits["max_registrations_per_window"]:
                    raise QuotaError("invalid_client_metadata",
                        "Registration rate limit reached; retry later.", 429,
                        max(1, math.ceil((oldest + window - now) / 1000)))
                db.execute("INSERT INTO attempts(at_ms) VALUES(?)", (now,))
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def reserve(self, client_hash, file_key, metadata_bytes):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                actual = self.inventory.snapshot()
                pending = db.execute(
                    "SELECT file_key,reserved_bytes FROM records WHERE state='pending'").fetchall()
                count = len(actual) + sum(k not in actual for k, _ in pending)
                size = sum(v[1] for v in actual.values()) + sum(
                    max(0, n - (actual[k][1] if k in actual else 0)) for k, n in pending)
                if file_key in actual or db.execute(
                    "SELECT 1 FROM records WHERE id_hash=? OR file_key=?", (client_hash, file_key)
                ).fetchone():
                    raise QuotaError("invalid_client_metadata", "Client registration already exists.", 400)
                if count >= self.limits["max_clients"] or metadata_bytes > self.limits["max_metadata_bytes"] - size:
                    raise QuotaError("invalid_client_metadata",
                                     "Registration storage limit reached; contact the operator.", 400)
                db.execute("INSERT INTO records VALUES(?,?,'pending',?,?,NULL)",
                           (client_hash, file_key, metadata_bytes, int(time.time() * 1000)))
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def complete(self, client_hash):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT file_key,reserved_bytes,state FROM records WHERE id_hash=?",
                                 (client_hash,)).fetchone()
                if row is None:
                    raise RuntimeError("Missing registration reservation")
                key, budget, state = row
                path, size = self.inventory.snapshot()[key]
                # Actual encrypted bytes are hashed only for later unchanged-file
                # maintenance proof. Never decrypt or expose the client record.
                record_hash = digest(path.read_bytes())
                if size > budget:
                    db.execute("UPDATE records SET state='protected' WHERE id_hash=?", (client_hash,))
                    db.commit()
                    raise RuntimeError("Registration storage exceeded reserved bytes")
                db.execute("UPDATE records SET state=?,record_sha=? WHERE id_hash=?",
                           ("protected" if state == "protected" else "unused", record_hash, client_hash))
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def release(self, client_hash):
        """Only release a validated rejection if no file was persisted."""
        with self.connect() as db:
            row = db.execute("SELECT file_key FROM records WHERE id_hash=?", (client_hash,)).fetchone()
            if row is None:
                raise RuntimeError("Missing registration reservation")
            if row[0] in self.inventory.snapshot():
                db.execute("UPDATE records SET state='protected' WHERE id_hash=?", (client_hash,))
            else:
                db.execute("DELETE FROM records WHERE id_hash=?", (client_hash,))

    def protect(self, client_hash):
        with self.connect() as db:
            db.execute("UPDATE records SET state='protected' WHERE id_hash=?", (client_hash,))


def metadata_budget(client_info, redirects):
    try:
        raw = json.dumps(client_info.model_dump(mode="json", exclude_none=True),
                         ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        policy = json.dumps(redirects or [], ensure_ascii=True).encode("utf-8")
    except (AttributeError,TypeError,ValueError):
        raise RegistrationError("invalid_client_metadata", "Client metadata is not serializable.") from None
    # Conservative bound: pinned ProxyDCRClient retains a subset of the input
    # plus configured patterns; JSON wrapping/Fernet/base64 expansion included.
    return 4 * (len(raw) + len(policy) + 2048)


class RegistrationAdmissionMiddleware:
    def __init__(self, app, provider):
        self.app, self.provider = app, provider

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"].rstrip("/") != "/register":
            return await self.app(scope, receive, send)
        try:
            await self.provider._registration_quota.call(self.provider._registration_quota.attempt)
        except QuotaError as e:
            response = JSONResponse({"error": e.error, "error_description": e.error_description},
                                    status_code=e.status, headers={"Retry-After": str(e.retry_after)})
            return await response(scope, receive, send)
        token = _attempted.set(True)
        try:
            return await self.app(scope, receive, send)
        finally:
            _attempted.reset(token)


def offline_maintenance(path, inventory, reclaim=None, *, continuity_check=lambda: None,
                        protect_all=False):
    """Review and (only on explicit selection) reclaim unchanged never-used metadata.

    This is not a generic client/grant deletion API. A registration is eligible
    only if this revision recorded its successful write, no successful lookup
    has occurred, its encrypted record is still byte-identical, and the issuer
    is offline under the same exclusive guard and the most recent managed
    invocation is proven to be this guarded interval. Legacy/used/unknown
    records are never eligible. No token/grant records are read or touched.
    """
    if reclaim is not None and protect_all:
        raise ValueError("Protection and reclamation are distinct operations")
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise ValueError("Existing registration ledger required")
    guard = private_fd(path.with_suffix(".lock"))
    try:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fd = private_fd(path)
        os.close(fd)
        with contextlib.closing(sqlite3.connect(path, timeout=BUSY_MS/1000, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                actual = inventory.snapshot()
                rows = db.execute("SELECT id_hash,file_key,state,created_ms,record_sha FROM records").fetchall()
                # A guard-free rollback may have authorized a client without
                # changing the metadata file. Never infer continuity from SHA.
                current = continuity_check()
                epochs = db.execute("SELECT identity FROM maintenance_epoch").fetchall() if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='maintenance_epoch'").fetchone() else []
                continuous = current is not None and epochs == [(current,)]
                if protect_all:
                    db.execute("UPDATE records SET state='protected' WHERE state!='protected'")
                    if epochs:
                        db.execute("DELETE FROM maintenance_epoch")
                    db.commit()
                    return {"retained": len(actual), "eligible_unused": [],
                            "protected_or_unproven": len(actual), "protected_all": True}
                eligible = []
                matched = {}
                for client_hash, file_key, state, created_ms, record_sha in rows:
                    if not continuous or state != "unused" or file_key not in actual or not record_sha:
                        continue
                    record, size = actual[file_key]
                    if digest(record.read_bytes()) != record_sha:
                        continue
                    eligible.append({"id": client_hash, "created_ms": created_ms, "bytes": size})
                    matched[client_hash] = (record, record_sha)
                result = {"retained":len(actual),"retained_bytes":sum(v[1]for v in actual.values()),
                          "eligible_unused":eligible,
                          "protected_or_unproven":len(actual)-len(eligible),
                          "continuity_proven": continuous}
                if reclaim is not None:
                    if reclaim not in matched:
                        raise ValueError("Selected record is not demonstrably unused and unchanged")
                    if continuity_check() != current:
                        raise ValueError("Guarded issuer continuity changed")
                    record, expected = matched[reclaim]
                    st = record.lstat()
                    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or digest(record.read_bytes()) != expected:
                        raise ValueError("Selected client metadata changed")
                    record.unlink()
                    dir_fd = os.open(record.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                    db.execute("DELETE FROM records WHERE id_hash=? AND state='unused'", (reclaim,))
                    result["reclaimed_unused"] = reclaim
                    result["retained_after"] = len(inventory.snapshot())
                db.commit()
                return result
            except BaseException:
                db.rollback()
                raise
    finally:
        os.close(guard)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Offline owner review of unchanged unused DCR metadata")
    parser.add_argument("--state-dir", required=True, type=Path)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--reclaim", help="Explicitly selected opaque ID from the review")
    operation.add_argument("--protect-all", action="store_true",
                           help="Permanently protect all recorded candidates before rollback")
    parser.add_argument("--confirm-unused", action="store_true",
                        help="Owner confirms exclusive managed issuer use and accepts re-registration")
    args = parser.parse_args()
    if bool(args.reclaim) != args.confirm_unused:
        parser.error("A reclaim requires explicit --confirm-unused")
    # No service orchestration here. Only the exactly known loaded unit can
    # establish a stop, and its last invocation must match to permit deletion.
    # The operator must not run an unguarded/manual issuer for this same store.
    try:
        stopped_identity()
    except ValueError as error:
        parser.error(str(error))
    directory = args.state_dir.resolve(strict=True)
    stores = [p for p in (directory / "oauth-proxy").iterdir()
              if p.is_dir() and not p.is_symlink()]
    if len(stores) != 1:
        parser.error("Exactly one encrypted issuer store must be operator-qualified")
    print(json.dumps(offline_maintenance(directory/"registration-limits.sqlite3",
                                         ClientInventory(stores[0]), args.reclaim,
                                         continuity_check=stopped_identity,
                                         protect_all=args.protect_all)))
