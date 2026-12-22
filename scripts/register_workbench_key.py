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

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

def provision(base, target, transport):
    base = origin(base)
    expected = {"redirect_uri": base + "/workbench-key/callback", "resource": base + "/mcp"}
    if target.exists() or target.is_symlink():
        fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_size > 16384:
                raise ValueError("unsafe client metadata")
            rec = json.load(f)
        if not isinstance(rec, dict) or set(rec) != set(expected) | {"client_id"} or any(rec.get(k) != v for k,v in expected.items()) or not re.fullmatch(r"[A-Za-z0-9._~:-]{1,8192}", rec.get("client_id","")):
            raise ValueError("existing registration does not match this deployment")
        return "Existing public client registration verified."
    d = transport(base + "/.well-known/oauth-authorization-server", None)
    if (d.get("issuer") not in (base,base+"/") or d.get("registration_endpoint") != base + "/.pomerium/mcp/register"
            or "S256" not in d.get("code_challenge_methods_supported",[]) or "none" not in d.get("token_endpoint_auth_methods_supported",[])):
        raise ValueError("issuer metadata disagrees with this deployment")
    f = transport(d["registration_endpoint"], {"client_name":"CUA Workbench browser key page",
        "redirect_uris":[expected["redirect_uri"]],"response_types":["code"],"grant_types":["authorization_code"],"token_endpoint_auth_method":"none"})
    cid=f.get("client_id")
    if (not isinstance(cid,str) or not re.fullmatch(r"[A-Za-z0-9._~:-]{1,8192}",cid)
            or f.get("client_secret") or f.get("token_endpoint_auth_method","none") != "none"
            or f.get("redirect_uris") != [expected["redirect_uri"]]):
        raise ValueError("issuer did not create the expected public client")
    rec={"client_id":cid,**expected}
    fd=os.open(target, os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"w") as out:
        json.dump(rec,out);out.flush();os.fsync(out.fileno())
    return "Public client registered; only ID, resource and callback saved."

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--origin",required=True)
    args=ap.parse_args()
    dest=Path.home()/".config/cua-mcp-server/workbench-key-public-client.json"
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
