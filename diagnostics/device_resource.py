"""Opt-in, loopback-only repo_status resource for a separately administered issuer.

Run with the gateway's pinned dependencies. No public route or issuer is installed.
"""
import argparse
import asyncio
import logging
from pathlib import Path
import re
import runpy
import time
from urllib.parse import quote_plus, urlsplit

import httpx2
from fastmcp import FastMCP
from fastmcp.server.auth import RemoteAuthProvider
from fastmcp.server.auth.providers.introspection import IntrospectionTokenVerifier

ROUTE = "/device-diagnostics/mcp"
SCOPE = "repo:read"
IDENT = re.compile(r"[A-Za-z0-9._:@/+~-]{1,200}", re.ASCII)
DOM = re.compile(r"[A-Za-z0-9.-]+", re.ASCII)


def https_url(value):
    if not isinstance(value, str) or len(value) > 2048 or not value.isascii():
        raise ValueError("Expected a fixed HTTPS URL.")
    u = urlsplit(value)
    if (u.scheme != "https" or not u.hostname or not DOM.fullmatch(u.hostname)
            or u.username is not None or u.password is not None or u.query or u.fragment
            or not u.path.startswith("/") or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)+", u.path)
            or any(s in (".", "..") for s in u.path.split("/"))
            or not re.fullmatch(r"[a-z0-9.-]+(?::[1-9][0-9]{0,4})?", u.netloc)
            or value != f"https://{u.netloc}{u.path}" or u.port == 0):
        raise ValueError("Invalid endpoint; use an exact canonical HTTPS URL.")
    return u


class Policy:
    def __init__(self, cfg):
        if not isinstance(cfg, dict) or set(cfg) != {
                "resource", "issuer", "introspection_url", "introspection_client_id",
                "device_client_id", "subjects"}:
            raise ValueError("Invalid protected-resource configuration.")
        r = https_url(cfg["resource"])
        i = https_url(cfg["issuer"])
        e = https_url(cfg["introspection_url"])
        if (r.path != ROUTE or r.netloc == i.netloc or i.netloc != e.netloc
                or e.path == i.path or not e.path.startswith(i.path + "/")):
            raise ValueError("Use the dedicated resource and the fixed issuer's introspection endpoint.")
        subjects = cfg["subjects"]
        ids = (cfg["introspection_client_id"], cfg["device_client_id"])
        server_id, device_id = ids
        # For an issuer which requires the introspector itself in aud, permit
        # exactly the resource URL as its client ID (not an arbitrary URL).
        if (not isinstance(subjects, list) or not 1 <= len(subjects) <= 32
                or not all(isinstance(x, str) and IDENT.fullmatch(x) for x in (*subjects, device_id))
                or not isinstance(server_id, str)
                or (server_id != cfg["resource"] and not re.fullmatch(r"[A-Za-z0-9._~-]{1,200}", server_id))
                or len(set(subjects)) != len(subjects) or server_id == device_id):
            raise ValueError("Expected distinct server and device clients plus approved stable subject IDs.")
        self.origin = "https://" + r.netloc
        self.resource, self.issuer = cfg["resource"], cfg["issuer"]
        self.introspection_url = cfg["introspection_url"]
        self.api_client_id, self.device_client_id = ids
        self.subjects = frozenset(subjects)

    def accepts(self, c, now):
        if not isinstance(c, dict) or c.get("active") is not True:
            return False
        aud, exp, sub = c.get("aud"), c.get("exp"), c.get("sub")
        # A shared or multiple resource audience is not a dedicated resource token.
        if not (c.get("iss") == self.issuer and (aud == self.resource or aud == [self.resource])
                and c.get("client_id") == self.device_client_id and isinstance(sub, str)
                and sub in self.subjects and c.get("scope") == SCOPE
                and isinstance(c.get("token_type"), str) and c["token_type"].lower() == "bearer"
                and type(exp) is int and now < exp):
            return False
        for key in ("iat", "nbf"):
            if key in c and (type(c[key]) is not int or c[key] > now or c[key] >= exp):
                return False
        return True


class PinnedVerifier(IntrospectionTokenVerifier):
    def __init__(self, policy, secret, outbound):
        if not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{1,2048}", secret):
            raise ValueError("Expected the protected introspection credential.")
        # RFC 6749 client_secret_basic requires form encoding before Basic.
        # FastMCP's Basic transport separates the supplied strings with ":".
        super().__init__(introspection_url=policy.introspection_url,
                         client_id=quote_plus(policy.api_client_id), client_secret=quote_plus(secret),
                         required_scopes=[SCOPE], audience=policy.resource, http_client=outbound,
                         cache_ttl_seconds=None)
        self.policy = policy
        # Do not propagate library debug logs containing introspection error bodies.
        self.logger = logging.getLogger("cua.device.introspection.silent")
        self.logger.disabled = True

    async def verify_token(self, token):
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,8192}={0,4}", token):
            return None
        access = await super().verify_token(token)
        return access if access is not None and self.policy.accepts(access.claims, time.time()) else None


def build(policy, secret, outbound, report):
    verifier = PinnedVerifier(policy, secret, outbound)
    auth = RemoteAuthProvider(token_verifier=verifier, authorization_servers=[policy.issuer],
                              base_url=policy.origin, scopes_supported=[SCOPE], required_scopes=[SCOPE])
    server = FastMCP("Device-authorized repository diagnostics", auth=auth)

    @server.tool
    async def repo_status() -> dict:
        """Read the two configured repositories' live local and remote comparison state."""
        return await report()

    return server


async def serve(args):
    # Reuse the production fixed-map diagnostic probe and owner-only bounded config loader.
    diagnostics = runpy.run_path(str(Path(__file__).with_name("server.py")))
    read = diagnostics["configured_json"]
    policy = Policy(read(args.config, private=True))
    secret = read(args.secret_file, private=True)
    if type(secret) is not dict or set(secret) != {"client_secret"}:
        raise ValueError("Invalid confidential-client credential file.")
    endpoint, hosts, route, repos = diagnostics["topology"](args.topology)
    if route != ROUTE:
        raise ValueError("Use a dedicated topology for this fixed route.")
    if len(hosts) != 2 or set(repos) != set(hosts) or len({v["label"] for v in repos.values()}) != 2:
        raise ValueError("Configure exactly two registered repositories.")
    async def report():
        return await diagnostics["verified_repositories"](endpoint, hosts, repos)
    async with httpx2.AsyncClient(trust_env=False, follow_redirects=False, timeout=5) as outbound:
        server = build(policy, secret["client_secret"], outbound, report)
        await server.run_http_async(host="127.0.0.1", port=args.port, path=ROUTE, stateless_http=True,
                                    json_response=True, show_banner=False, log_level="warning",
                                    uvicorn_config={"access_log": False})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("config", "secret-file", "topology"):
        parser.add_argument("--"+k, required=True, type=Path)
    parser.add_argument("--port", type=int, required=True)
    opts = parser.parse_args()
    if not 1024 <= opts.port <= 65535:
        parser.error("Use an explicit unused high loopback port.")
    asyncio.run(serve(opts))
