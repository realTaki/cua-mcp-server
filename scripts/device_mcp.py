#!/usr/bin/env python3
"""Read fixed repository status with a separately provisioned RFC 8628 grant."""
import argparse
import base64
import hashlib
import secrets
from http.client import HTTPException
import json
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

if __package__:
    from . import workbench_mcp as mcp
else:
    import workbench_mcp as mcp

GRANT = "urn:ietf:params:oauth:grant-type:device_code"
LIMIT = 65536
SAFE_ID = re.compile(r"[a-zA-Z0-9._:-]{1,160}\Z")
SCOPE = re.compile(r"[a-zA-Z0-9._:/-]{1,128}\Z")
BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*\Z")
SHA = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?\Z")


class Problem(Exception):
    """Only constant labels and numeric HTTP statuses may reach the CLI."""


def at_origin(url, origin, *, path=True):
    if not isinstance(url, str) or len(url) > 2048:
        raise Problem("Invalid HTTPS endpoint.")
    try:
        parts, actual = mcp._parse_url(url)
        expected, permitted = mcp._parse_url(origin)
        if expected.path not in ("", "/") or actual != permitted:
            raise Problem("Unexpected endpoint origin.")
        if any(s in (".", "..") for s in urllib.parse.unquote(parts.path).split("/")):
            raise Problem("Unexpected endpoint path.")
        if path and (not parts.path.strip("/") or parts.path.startswith("//")):
            raise Problem("An endpoint path is required.")
    except (ValueError, mcp.MCPError):
        raise Problem("Invalid HTTPS endpoint.") from None
    return url


def origin(url):
    try:
        parts, _ = mcp._parse_url(url)
    except (ValueError, mcp.MCPError):
        raise Problem("Invalid HTTPS URL.") from None
    return "https://" + parts.netloc


def bounded_int(value, label, maximum=None):
    if type(value) is not int or value <= 0 or (maximum is not None and value > maximum):
        raise Problem(label)
    return value


def member(obj, key, expected):
    return type(obj.get(key)) is list and expected in obj[key]


def read_object(resp):
    if resp.headers.get_content_type() != "application/json":
        raise Problem("Expected a JSON response.")
    raw = resp.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise Problem("OAuth document exceeds size limit.")
    def invalid_constant(_):
        raise ValueError("nonstandard number")
    def unique(pairs):
        result = {}
        for k,v in pairs:
            if k in result:
                raise ValueError("duplicate")
            result[k]=v
        return result
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise Problem("Invalid OAuth JSON.") from None
    if type(obj) is not dict:
        raise Problem("Invalid OAuth document.")
    return obj


class HTTP:
    def __init__(self):
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), mcp.NoRedirect())

    def request(self, url, form=None):
        headers = {"Accept": "application/json"}
        data = None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urllib.parse.urlencode(form).encode("ascii")
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with self.opener.open(req, timeout=10) as resp:
                if resp.geturl()!=url or resp.status != 200:
                    raise Problem("Unexpected OAuth HTTP response.")
                return 200, read_object(resp)
        except urllib.error.HTTPError as err:
            with err:
                if err.code == 400:
                    return err.code, read_object(err)
                return err.code, {}
        except urllib.error.URLError as err:
            if isinstance(err.reason, (TimeoutError,socket.timeout)):
                raise TimeoutError from None
            raise Problem("TLS or network request failed.") from None


def discover(http, resource, issuer, scope):
    ro, io = origin(resource), origin(issuer)
    at_origin(resource, ro)
    at_origin(issuer,io,path=False)
    uri_path = urllib.parse.urlsplit(resource).path
    code, prm = http.request(ro+"/.well-known/oauth-protected-resource"+uri_path)
    if code==404:
        code,prm=http.request(ro+"/.well-known/oauth-protected-resource")
    if code!=200 or prm.get("resource")!=resource or not member(prm,"authorization_servers",issuer):
        raise Problem("Resource metadata does not bind this resource to the pinned issuer.")
    ip = urllib.parse.urlsplit(issuer).path.rstrip("/")
    code, asm = http.request(io+"/.well-known/oauth-authorization-server"+ip)
    if code==404:  # Issuers such as Keycloak publish OIDC discovery below their realm path.
        code,asm=http.request(issuer.rstrip("/")+"/.well-known/openid-configuration")
    if code!=200 or asm.get("issuer")!=issuer or not member(asm,"grant_types_supported",GRANT):
        raise Problem("Pinned issuer does not advertise the device grant.")
    ep = at_origin(asm.get("device_authorization_endpoint"),io)
    tp = at_origin(asm.get("token_endpoint"),io)
    if ep==tp or resource in (ep,tp):
        raise Problem("Device and token endpoints must be distinct.")
    if "scopes_supported" in prm and not member(prm,"scopes_supported",scope):
        raise Problem("Resource does not advertise the requested diagnostic scope.")
    return ep,tp


def authorize(http, resource, issuer, client_id, scope, display, *,
              verification_origin=None, device_pkce_s256=False, now=time.monotonic, sleep=time.sleep):
    if not SAFE_ID.fullmatch(client_id) or not SCOPE.fullmatch(scope):
        raise Problem("Supply one public client ID and one diagnostic scope.")
    ep,tp = discover(http, resource, issuer, scope)
    started = now()
    request_form = {"client_id": client_id, "scope": scope, "resource": resource}
    verifier = None
    if device_pkce_s256:
        # Optional issuer extension; one fresh RFC 7636 verifier per device authorization.
        verifier = secrets.token_urlsafe(32)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        request_form.update(code_challenge=base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii"),
                            code_challenge_method="S256")
    status, d = http.request(ep, request_form)
    if status!=200 or "error" in d:
        raise Problem("Device authorization request failed (HTTP %d)." % status)
    code=d.get("device_code")
    user=d.get("user_code")
    if not isinstance(code,str) or not re.fullmatch(r"[!-~]{1,4096}",code):
        raise Problem("Invalid device challenge.")
    if not isinstance(user,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 -]{0,63}",user) or user==code:
        raise Problem("Invalid verification code.")
    verify=at_origin(d.get("verification_uri"),verification_origin or origin(issuer))
    deadline=started+min(bounded_int(d.get("expires_in"),"Invalid device-code lifetime."),1800)
    interval=bounded_int(d.get("interval",5),"Invalid polling interval.",3600)
    display(verify,user)
    form={"client_id":client_id,"grant_type":GRANT,"device_code":code,"resource":resource}
    if verifier is not None:
        form["code_verifier"] = verifier
    while now()+interval<deadline:
        sleep(interval)
        if now()>=deadline: break
        try:
            status,reply=http.request(tp,form)
        except TimeoutError:
            interval*=2
            continue
        if now()>=deadline: break
        if status==400:
            err=reply.get("error")
            if err=="authorization_pending": continue
            if err=="slow_down":
                interval+=5
                continue
            if err in ("expired_token","access_denied"):
                raise Problem(err)
        if status!=200 or "error" in reply:
            raise Problem("Token request failed (HTTP %d)." % status)
        token=reply.get("access_token")
        if not isinstance(token,str) or not 1<=len(token)<=8192 or not BEARER.fullmatch(token):
            raise Problem("Invalid access-token response.")
        if str(reply.get("token_type","")).lower()!="bearer":
            raise Problem("Expected an access token of type Bearer.")
        if "scope" in reply and reply["scope"]!=scope:
            raise Problem("Granted scope differs from the requested single scope.")
        return token
    raise Problem("Device authorization expired.")


class ResourceBearer:
    def __init__(self, endpoint, token, opener):
        self.endpoint,self.token,self.opener=endpoint,token,opener

    def open(self,req,*,timeout):
        if req.full_url!=self.endpoint or req.get_method()!="POST":
            raise Problem("Refused to send a bearer to another resource.")
        req.add_unredirected_header("Authorization","Bearer "+self.token)
        return self.opener.open(req,timeout=timeout)


class RepoClient(mcp.Client):
    def _post(self,method,params=None,*,notify=False):
        if method=="initialize":
            params={**params,"clientInfo":{"name":"cua-device-cli","version":mcp.VERSION}}
        return super()._post(method,params,notify=notify)

    def list_tools(self):
        tools=super().list_tools()
        if [t["name"] for t in tools]!=["repo_status"]:
            raise Problem("The dedicated grant must advertise only repo_status.")
        return tools


def run_report(http,resource,token,*,expected_count=2):
    bounded_int(expected_count,"Invalid expected repository count.",32)
    client=RepoClient(resource,origin(resource),timeout=30,
                      opener=ResourceBearer(resource,token,http.opener))
    result=client.run("call","repo_status",{},("repo_status",))["result"]
    payload=result.get("structuredContent")
    rows=payload.get("repositories") if isinstance(payload,dict) else None
    if not isinstance(rows,list) or len(rows)!=expected_count:
        raise Problem("Unexpected number of repository status rows.")
    out=[]
    labels=set()
    for row in rows:
        if not isinstance(row,dict) or row.get("state")!="ok":
            raise Problem("A registered repository did not return an available status.")
        name,branch,head,clean=(row.get(k) for k in ("repository","branch","head","clean"))
        if not (isinstance(name,str) and SAFE_ID.fullmatch(name)
                and (branch is None or (isinstance(branch,str) and re.fullmatch(r"[\w./-]{1,160}",branch,re.ASCII)))
                and isinstance(head,str) and SHA.fullmatch(head) and type(clean) is bool):
            raise Problem("Invalid repository status.")
        if name in labels:
            raise Problem("Duplicate repository label.")
        labels.add(name)
        item=dict(repository=name,branch=branch,head=head,clean=clean)
        for k in ("public_remote_main","cached_origin_main"):
            v=row.get(k)
            if v is not None and (not isinstance(v,str) or not SHA.fullmatch(v)):
                raise Problem("Invalid comparison revision.")
            item[k]=v
        out.append(item)
    return {"repositories":out}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    for opt in ("resource","issuer","client-id","scope"): p.add_argument("--"+opt,required=True)
    p.add_argument("--expect-count",type=int,choices=range(1,33),default=2,metavar="1..32",
                   help="Expected distinct repository rows (default: two).")
    p.add_argument("--verification-origin",help="Explicit trusted HTTPS origin if the human verification page is separate.")
    p.add_argument("--device-pkce-s256", action="store_true",
                   help="Bind device authorization to token polling with S256 on supporting issuers (e.g. Keycloak).")
    args=p.parse_args(argv)
    if not sys.stderr.isatty():
        print("Device login needs an interactive terminal to display the user code.",file=sys.stderr)
        return 2
    def display(uri,user):
        print("On a trusted browser open",uri,"and enter",user,
              "(approve only your current login).",file=sys.stderr)
    try:
        http=HTTP()
        token=authorize(http,args.resource,args.issuer,args.client_id,args.scope,display,
                        verification_origin=args.verification_origin, device_pkce_s256=args.device_pkce_s256)
        print(json.dumps(run_report(http,args.resource,token,expected_count=args.expect_count),separators=(",",":")))
        return 0
    except (Problem,mcp.MCPError) as err:
        print("device-mcp:",str(err),file=sys.stderr)
    except (ValueError,OSError,UnicodeError,HTTPException):
        print("device-mcp: Network or response processing failed.",file=sys.stderr)
    except KeyboardInterrupt:
        print("Device login cancelled.",file=sys.stderr)
    return 1


if __name__=="__main__":
    sys.exit(main())
