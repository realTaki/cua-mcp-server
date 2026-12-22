#!/usr/bin/env python3
"""Provision one public OAuth client for the gateway's fixed HTTPS key page; never mint tokens."""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from deploy import origin

PRM = "/.well-known/oauth-protected-resource/mcp"
AS_METADATA = "/.well-known/oauth-authorization-server"
SCOPE = "read:user"
NATIVE_ENDPOINTS = {
    "authorization_endpoint": "/authorize",
    "token_endpoint": "/token",
    "registration_endpoint": "/register",
}
CLIENT_ID = re.compile(r"[A-Za-z0-9._~:-]{1,8192}")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

def supports(document, field, value):
    choices = document.get(field)
    return isinstance(choices, list) and value in choices

def discover(base, transport):
    resource = base + "/mcp"
    protected = transport(base + PRM, None)
    authorization = transport(base + AS_METADATA, None)
    if not isinstance(protected, dict) or not isinstance(authorization, dict):
        raise ValueError("invalid resource or issuer metadata")
    issuer = authorization.get("issuer")
    # Allow only the deployment's root authorization server. These pinned
    # native routes keep registration off the previous issuer's endpoints.
    if (protected.get("resource") != resource
            or protected.get("authorization_servers") != [issuer]
            or issuer not in (base, base + "/")
            or any(authorization.get(key) != base + path for key, path in NATIVE_ENDPOINTS.items())
            or not supports(authorization, "response_types_supported", "code")
            or not supports(authorization, "grant_types_supported", "authorization_code")
            or not supports(authorization, "code_challenge_methods_supported", "S256")
            or not supports(authorization, "token_endpoint_auth_methods_supported", "none")
            or not supports(authorization, "scopes_supported", SCOPE)):
        raise ValueError("issuer metadata does not match the approved FastMCP deployment")
    return {"redirect_uri": base + "/workbench-key/callback", "resource": resource,
            "issuer": issuer, "scope": SCOPE, **{key: authorization[key] for key in NATIVE_ENDPOINTS}}

def provision(base, target, transport):
    expected = discover(origin(base), transport)
    if target.exists() or target.is_symlink():
        fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_size > 16384:
                raise ValueError("unsafe client metadata")
            rec = json.load(f)
        if (not isinstance(rec, dict) or set(rec) != set(expected) | {"client_id"}
                or any(rec.get(k) != v for k,v in expected.items())
                or not isinstance(rec.get("client_id"), str) or not CLIENT_ID.fullmatch(rec["client_id"])):
            raise ValueError("existing registration does not match this issuer; retain it and re-enroll explicitly")
        return "Existing public client registration verified."
    f = transport(expected["registration_endpoint"], {"client_name":"CUA Workbench browser key page",
        "application_type":"web", "redirect_uris":[expected["redirect_uri"]], "response_types":["code"],
        "grant_types":["authorization_code"], "token_endpoint_auth_method":"none", "scope":SCOPE})
    if not isinstance(f, dict):
        raise ValueError("invalid registration response")
    cid=f.get("client_id")
    if (not isinstance(cid,str) or not CLIENT_ID.fullmatch(cid)
            or f.get("client_secret") or f.get("token_endpoint_auth_method") != "none" or f.get("scope") != SCOPE
            or f.get("redirect_uris") != [expected["redirect_uri"]]):
        raise ValueError("issuer did not create the expected public client")
    rec={"client_id":cid,**expected}
    fd=os.open(target, os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"w") as out:
        json.dump(rec,out);out.flush();os.fsync(out.fileno())
    return "Public client registered; only its public ID, issuer endpoints, resource and callback were saved."

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--origin",required=True)
    args=ap.parse_args()
    dest=Path.home()/".config/cua-mcp-server/workbench-key-native-public-client.json"
    op=urllib.request.build_opener(NoRedirect)
    def transport(url, obj):
        req=urllib.request.Request(url, json.dumps(obj).encode() if obj else None,
                                   {"Accept":"application/json","Content-Type":"application/json"})
        with op.open(req,timeout=15) as r:
            data=r.read(65537)
            if r.status not in (200,201) or len(data)>65536: raise ValueError("invalid response")
            return json.loads(data)
    os.umask(0o077)
    print(provision(args.origin,dest,transport))

if __name__=="__main__":
    try: main()
    except (OSError,TypeError,ValueError) as exc:
        print("Registration unavailable: "+("HTTP "+str(exc.code) if isinstance(exc,urllib.error.HTTPError) else type(exc).__name__),file=sys.stderr)
        sys.exit(1)
