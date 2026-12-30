"""Single-issuer native OAuth for CUA. Bearer clients use the same MCP access token."""
import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastmcp import settings
from fastmcp.server.auth.providers.github import GitHubProvider
from fastmcp.server.auth.redirect_validation import validate_redirect_uri
from mcp.server.auth.provider import RegistrationError, TokenError
from mcp.server.auth.settings import RevocationOptions


# Exact host/path patterns from Google's Connected Apps OAuth guide. These are
# opt-in operator policy. A client registers concrete URIs, never the patterns.
GEMINI_CALLBACK_PATTERNS = frozenset(
    f"https://oauth-redirect{env}.googleusercontent.com/{path}/*"
    for env in ("", "-sandbox", "-test") for path in ("r", "a")
)

_REGISTRATION_LIMIT_DEFAULTS = {
    "max_clients": 512,
    "max_metadata_bytes": 4 * 1024 * 1024,
    "max_registrations_per_window": 20,
    "window_seconds": 60,
}
_REGISTRATION_LIMIT_BOUNDS = {
    "max_clients": (1, 4096),
    "max_metadata_bytes": (16 * 1024, 16 * 1024 * 1024),
    "max_registrations_per_window": (1, 1000),
    "window_seconds": (1, 3600),
}


def _registration_limits(value):
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - set(_REGISTRATION_LIMIT_DEFAULTS):
        raise ValueError("Invalid registration_limits configuration")
    result = {**_REGISTRATION_LIMIT_DEFAULTS, **value}
    for key, item in result.items():
        low, high = _REGISTRATION_LIMIT_BOUNDS[key]
        if type(item) is not int or not low <= item <= high:
            raise ValueError(f"Invalid registration limit: {key}")
    return result


def _registration_metadata_size(client_info):
    try:
        encoded = client_info.model_dump_json(exclude_none=True).encode("utf-8")
    except (AttributeError, TypeError, ValueError):
        raise RegistrationError("invalid_client_metadata", "Client metadata is not serializable.") from None
    if not encoded:
        raise RegistrationError("invalid_client_metadata", "Client metadata is empty.")
    return len(encoded)


class _RegistrationQuota:
    """A fixed-size, durable admission ledger for new DCR records."""
    def __init__(self, path, limits):
        self._path = Path(path)
        self._limits = _registration_limits(limits)
        if not self._path.is_absolute():
            raise ValueError("Registration limit state must use an absolute path")
        fd = os.open(self._path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                raise ValueError("Registration limit state must be an owner-only regular file")
        finally:
            os.close(fd)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode = DELETE")
            db.execute("""CREATE TABLE IF NOT EXISTS registration_quota (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                accepted_count INTEGER NOT NULL CHECK (accepted_count >= 0),
                accepted_bytes INTEGER NOT NULL CHECK (accepted_bytes >= 0),
                window_started INTEGER NOT NULL CHECK (window_started >= 0),
                window_count INTEGER NOT NULL CHECK (window_count >= 0)
            )""")
            db.execute("""INSERT OR IGNORE INTO registration_quota
                (id, accepted_count, accepted_bytes, window_started, window_count)
                VALUES (1, 0, 0, 0, 0)""")

    def _connect(self):
        db = sqlite3.connect(self._path, timeout=5, isolation_level=None)
        db.execute("PRAGMA busy_timeout = 5000")
        return db

    def reserve(self, metadata_bytes):
        now = int(time.time())
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("""SELECT accepted_count, accepted_bytes,
                    window_started, window_count FROM registration_quota WHERE id = 1""").fetchone()
                if row is None:
                    raise RuntimeError("Registration limit state is missing")
                count, total_bytes, window_started, window_count = row
                window_seconds = self._limits["window_seconds"]
                if now < window_started or now - window_started >= window_seconds:
                    window_started, window_count = now, 0
                if window_count >= self._limits["max_registrations_per_window"]:
                    raise RegistrationError(
                        "invalid_client_metadata", "Registration rate limit exceeded; retry later."
                    )
                if (count >= self._limits["max_clients"] or
                        metadata_bytes > self._limits["max_metadata_bytes"] - total_bytes):
                    raise RegistrationError(
                        "invalid_client_metadata", "Registration storage limit reached; contact the operator."
                    )
                db.execute("""UPDATE registration_quota SET accepted_count = ?, accepted_bytes = ?,
                    window_started = ?, window_count = ? WHERE id = 1""",
                    (count + 1, total_bytes + metadata_bytes, window_started, window_count + 1))
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def release(self, metadata_bytes):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                changed = db.execute("""UPDATE registration_quota
                    SET accepted_count = accepted_count - 1, accepted_bytes = accepted_bytes - ?
                    WHERE id = 1 AND accepted_count > 0 AND accepted_bytes >= ?""",
                    (metadata_bytes, metadata_bytes))
                if changed.rowcount != 1:
                    raise RuntimeError("Registration limit reservation is inconsistent")
                db.commit()
            except BaseException:
                db.rollback()
                raise


def _private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fp:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise ValueError("OAuth config must be an owner-only regular file")
        data = fp.read(16385)
    if len(data) > 16384:
        raise ValueError("OAuth config exceeds the size limit")
    return data.decode("utf-8")


def _dir(path):
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("OAuth directory must be an absolute non-symlink path")
    st = path.stat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise ValueError("OAuth directory must be private (0700)")


class OwnerGitHubProvider(GitHubProvider):
    """Let the upstream provider authenticate; authorize only the configured GitHub ID."""
    def __init__(self, *, owner_id, cimd_hosts, registration_observer=None,
                 registration_limits=None, registration_limit_path=None, **kwargs):
        if not isinstance(owner_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", owner_id):
            raise ValueError("A numeric GitHub owner ID is required")
        if (not isinstance(cimd_hosts, list) or
                any(not isinstance(h, str) or not re.fullmatch(r"[a-z0-9]+(?:[-.][a-z0-9]+)*", h) for h in cimd_hosts)):
            raise ValueError("Expected explicit CIMD hosts")
        self._cua_cimd_hosts = frozenset(cimd_hosts)
        self._registration_observer = registration_observer
        self._owner_id = owner_id
        super().__init__(**kwargs)
        self._registration_quota = _RegistrationQuota(
            registration_limit_path or settings.home / "registration-limits.sqlite3",
            registration_limits,
        )
        # GitHub has no RFC 7009 URL. Enable FastMCP's native downstream
        # JTI/grant revocation handler, without attempting upstream revocation.
        self.revocation_options = RevocationOptions(enabled=True)

    async def get_client(self, client_id):
        if "://" in client_id:
            url = urlsplit(client_id)
            if url.scheme != "https" or url.netloc not in self._cua_cimd_hosts:
                return None
        result = await super().get_client(client_id)
        if result is not None and result.cimd_document is None:
            # FastMCP ordinarily applies all configured patterns to every DCR
            # client at /authorize. Intersect with THIS registration instead.
            result.allowed_redirect_uri_patterns = [
                str(uri) for uri in (result.redirect_uris or [])
                if _concrete(uri) and validate_redirect_uri(uri, self._allowed_client_redirect_uris)
            ]
        return result

    async def register_client(self, client_info):
        if self._registration_observer is not None:
            self._registration_observer(client_info)
        reserved_bytes = None
        try:
            if not client_info.redirect_uris or not all(_concrete(uri) for uri in client_info.redirect_uris):
                raise RegistrationError("invalid_redirect_uri", "Register a concrete callback URI.")
            metadata_bytes = _registration_metadata_size(client_info)
            self._registration_quota.reserve(metadata_bytes)
            reserved_bytes = metadata_bytes
            await super().register_client(client_info)
        except RegistrationError as error:
            if reserved_bytes is not None:
                self._registration_quota.release(reserved_bytes)
            if self._registration_observer is not None:
                self._registration_observer(client_info, rejection=error)
            raise
        if self._registration_observer is not None:
            self._registration_observer(client_info, registered=True)

    def _owner(self, token):
        return bool(token and token.subject == self._owner_id and
                    token.claims.get("sub") == self._owner_id)

    async def exchange_authorization_code(self, client, authorization_code):
        # Check before OAuthProxy persists the long-lived upstream credential.
        # Framework validates client, redirect URI and S256 before this method.
        state = await self._code_store.get(key=authorization_code.code)
        if state is None or state.client_id != client.client_id:
            raise TokenError("invalid_grant", "Invalid authorization code.")
        await self._extract_upstream_claims(state.idp_tokens)
        return await super().exchange_authorization_code(client, authorization_code)

    async def _extract_upstream_claims(self, idp_tokens):
        # Documented OAuthProxy hook. A foreign user must not receive a usable grant.
        raw = idp_tokens.get("access_token")
        identity = await self._token_validator.verify_token(raw) if isinstance(raw, str) and raw else None
        if not self._owner(identity):
            raise TokenError("invalid_grant", "This account is not authorized for this resource.")
        return {"sub": self._owner_id}

    async def load_access_token(self, token):
        # Super verifies issuer, audience, JTI, grant state and GitHub identity.
        result = await super().load_access_token(token)
        return result if self._owner(result) else None


def _concrete(uri):
    return not any(ch in str(uri) for ch in "*?[]#")


def _redirect_policy(redirects):
    if not isinstance(redirects, list) or not redirects or len(redirects) > 32:
        raise ValueError("Configure operator-approved client redirects")
    for uri in redirects:
        if isinstance(uri, str) and uri in GEMINI_CALLBACK_PATTERNS:
            continue
        if not isinstance(uri, str) or not _concrete(uri) or any(ord(ch) <= 32 for ch in uri):
            raise ValueError("Expected a literal HTTPS callback or an documented Gemini callback prefix")
        dest = urlsplit(uri)
        if (not dest.hostname or dest.username or dest.password or
                not (dest.scheme == "https" or dest.scheme == "http" and dest.hostname in {"127.0.0.1","localhost"})):
            raise ValueError("Invalid client redirect URI")
    return redirects


def create_native_auth(*, registration_observer=None):
    cfgdir = Path.home() / ".config/cua-mcp-server"
    _dir(cfgdir)
    cfg = json.loads(_private(cfgdir / "native-oauth.json"))
    required = {"github_client_id", "github_owner_id", "client_redirect_uris", "cimd_hosts"}
    if not required <= set(cfg) or set(cfg) - required - {"registration_limits"}:
        raise ValueError("Invalid native OAuth configuration keys")
    public = os.environ["CUA_PUBLIC_ORIGIN"]
    u = urlsplit(public)
    if not (u.scheme == "https" and u.hostname and u.netloc == u.hostname and
            public == f"https://{u.hostname}"):
        raise ValueError("CUA_PUBLIC_ORIGIN must be a canonical HTTPS origin")
    redirects = _redirect_policy(cfg["client_redirect_uris"])
    state = Path(os.environ["FASTMCP_HOME"])
    _dir(state)
    if settings.home.resolve() != state or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", cfg["github_client_id"]):
        raise ValueError("Invalid native OAuth home or GitHub client ID")
    secret = _private(cfgdir / "github-client-secret").strip()
    if not secret:
        raise ValueError("Empty GitHub client secret")
    return OwnerGitHubProvider(
        registration_observer=registration_observer,
        registration_limits=cfg.get("registration_limits"),
        registration_limit_path=state / "registration-limits.sqlite3",
        owner_id=cfg["github_owner_id"], cimd_hosts=cfg["cimd_hosts"], client_id=cfg["github_client_id"], client_secret=secret,
        base_url=public, issuer_url=public, resource_base_url=public,
        required_scopes=["read:user"], allowed_client_redirect_uris=redirects,
        redirect_path="/oauth2/callback", fastmcp_access_token_expiry_seconds=30*24*3600,
        cache_ttl_seconds=None, require_authorization_consent=True,
        forward_resource=False, enable_cimd=True,
    )
