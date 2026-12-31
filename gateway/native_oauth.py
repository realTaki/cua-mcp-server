"""Single-issuer native OAuth for CUA. Bearer clients use the same MCP access token."""
import json
import os
import re
from runpy import run_path
import stat
from pathlib import Path
from urllib.parse import urlsplit

from fastmcp import settings
from fastmcp.server.auth.providers.github import GitHubProvider
from fastmcp.server.auth.redirect_validation import validate_redirect_uri
from mcp.server.auth.provider import AuthorizeError, RegistrationError, TokenError
from mcp.server.auth.settings import RevocationOptions


# Exact host/path patterns from Google's Connected Apps OAuth guide. These are
# opt-in operator policy. A client registers concrete URIs, never the patterns.
GEMINI_CALLBACK_PATTERNS = frozenset(
    f"https://oauth-redirect{env}.googleusercontent.com/{path}/*"
    for env in ("", "-sandbox", "-test") for path in ("r", "a")
)

_admission = run_path(str(Path(__file__).resolve().with_name("registration_admission.py")))
_registration_limits = _admission["limits"]
_RegistrationQuota = _admission["RegistrationQuota"]
_RegistrationAdmissionMiddleware = _admission["RegistrationAdmissionMiddleware"]
_quota_error = _admission["unavailable"]
_QuotaError = _admission["QuotaError"]
_digest = _admission["digest"]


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
    registration_admission_middleware = _RegistrationAdmissionMiddleware
    """Let the upstream provider authenticate; authorize only the configured GitHub ID."""
    def __init__(self, *, owner_id, cimd_hosts, registration_observer=None,
                 registration_limits=None, registration_limit_path=None,
                 registration_continuity=None, **kwargs):
        if not isinstance(owner_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", owner_id):
            raise ValueError("A numeric GitHub owner ID is required")
        if (not isinstance(cimd_hosts, list) or
                any(not isinstance(h, str) or not re.fullmatch(r"[a-z0-9]+(?:[-.][a-z0-9]+)*", h) for h in cimd_hosts)):
            raise ValueError("Expected explicit CIMD hosts")
        self._cua_cimd_hosts = frozenset(cimd_hosts)
        self._registration_observer = registration_observer
        self._owner_id = owner_id
        super().__init__(**kwargs)
        if self._default_file_store is None:
            raise ValueError("Registration admission requires the pinned native FileTreeStore")
        inventory = _admission["ClientInventory"](Path(str(self._default_file_store._data_directory)))
        self._registration_quota = _RegistrationQuota(
            registration_limit_path or settings.home / "registration-limits.sqlite3",
            registration_limits, inventory, registration_continuity,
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
            # Protect tracked registrations before returning them to an OAuth
            # flow. Grandfathered and already-protected clients bypass this DB.
            try:
                await self._protect_registration(client_id)
            except _QuotaError:
                return None
            # FastMCP ordinarily applies all configured patterns to every DCR
            # client at /authorize. Intersect with THIS registration instead.
            result.allowed_redirect_uri_patterns = [
                str(uri) for uri in (result.redirect_uris or [])
                if _concrete(uri) and validate_redirect_uri(uri, self._allowed_client_redirect_uris)
            ]
        return result

    async def _protect_registration(self, client_id):
        if client_id is None:
            return
        key = _digest(client_id.encode())
        quota = self._registration_quota
        if key in quota.unprotected:
            await quota.call(quota.protect, key)
            quota.unprotected.discard(key)

    async def register_client(self, client_info):
        quota = self._registration_quota
        reserved = None
        try:
            if not _admission["_attempted"].get():
                await quota.call(quota.attempt)
            if self._registration_observer is not None:
                self._registration_observer(client_info)
            if not client_info.redirect_uris or not all(_concrete(uri) for uri in client_info.redirect_uris):
                raise RegistrationError("invalid_redirect_uri", "Register a concrete callback URI.")
            if client_info.client_id is None:
                raise RegistrationError("invalid_client_metadata", "Client ID is required.")
            key = _digest(client_info.client_id.encode())
            budget = _admission["metadata_budget"](client_info, self._allowed_client_redirect_uris)
            await quota.call(quota.reserve, key, quota.inventory.file_key(client_info.client_id), budget)
            reserved = key
            quota.unprotected.add(key)
            await super().register_client(client_info)
            await quota.call(quota.complete, key)
        except (RegistrationError, _QuotaError) as error:
            if reserved is not None:
                # The release routine never removes a persisted record.
                try:
                    await quota.call(quota.release, reserved)
                    quota.unprotected.discard(reserved)
                except _QuotaError:
                    pass  # uncertain reservation is retained conservatively
            if isinstance(error, _QuotaError):
                error = RegistrationError(error.error, error.error_description)
            if self._registration_observer is not None:
                self._registration_observer(client_info, rejection=error)
            raise error from None
        except Exception:
            # The store may have committed before failing; keep the reservation
            # until actual retained metadata is reconciled at a safe restart.
            e = _quota_error()
            raise RegistrationError(e.error, e.error_description) from None
        if self._registration_observer is not None:
            self._registration_observer(client_info, registered=True)

    def _owner(self, token):
        return bool(token and token.subject == self._owner_id and
                    token.claims.get("sub") == self._owner_id)

    async def authorize(self, client, params):
        try:
            await self._protect_registration(client.client_id)
        except _QuotaError:
            raise AuthorizeError("temporarily_unavailable", "Registration temporarily unavailable.") from None
        return await super().authorize(client, params)

    async def exchange_authorization_code(self, client, authorization_code):
        try:
            await self._protect_registration(client.client_id)
        except _QuotaError:
            raise TokenError("invalid_grant", "Registration temporarily unavailable.") from None
        # Check before OAuthProxy persists the long-lived upstream credential.
        # Framework validates client, redirect URI and S256 before this method.
        state = await self._code_store.get(key=authorization_code.code)
        if state is None or state.client_id != client.client_id:
            raise TokenError("invalid_grant", "Invalid authorization code.")
        await self._extract_upstream_claims(state.idp_tokens)
        return await super().exchange_authorization_code(client, authorization_code)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        try:
            await self._protect_registration(client.client_id)
        except _QuotaError:
            raise TokenError("invalid_grant", "Registration temporarily unavailable.") from None
        return await super().exchange_refresh_token(client, refresh_token, scopes)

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
        registration_continuity=_admission["guarded_start_identity"](),
        owner_id=cfg["github_owner_id"], cimd_hosts=cfg["cimd_hosts"], client_id=cfg["github_client_id"], client_secret=secret,
        base_url=public, issuer_url=public, resource_base_url=public,
        required_scopes=["read:user"], allowed_client_redirect_uris=redirects,
        redirect_path="/oauth2/callback", fastmcp_access_token_expiry_seconds=30*24*3600,
        cache_ttl_seconds=None, require_authorization_consent=True,
        forward_resource=False, enable_cimd=True,
    )
