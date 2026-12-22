"""Portable local contract: real FastMCP HTTP handlers, synthetic upstream GitHub."""
import base64
from contextlib import AsyncExitStack
from functools import wraps
import hashlib
import runpy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx2
from fastmcp import FastMCP, settings
from fastmcp.server.auth.oauth_proxy.models import ClientCode

Provider = runpy.run_path(str(Path(__file__).resolve().parents[1] / "gateway/native_oauth.py"))["OwnerGitHubProvider"]
ORIGIN = "https://mcp.example.invalid"
REDIRECT = ORIGIN + "/workbench-key/callback"


def lifecycle(fn):
    @wraps(fn)
    async def wrapped(self):
        async with AsyncExitStack() as self.stack:
            await self.configure()
            await fn(self)
    return wrapped


class NativeOAuth(unittest.IsolatedAsyncioTestCase):
    async def configure(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(patch.object(settings, "home", Path(self.tmp.name)))
        self.id = "42"
        self.denied = False
        def github(req):
            assert req.url.host == "api.github.com"
            if self.denied or req.headers.get("authorization") != "Bearer synthetic-upstream":
                return httpx2.Response(401)
            if req.url.path == "/user":
                return httpx2.Response(200, json={"id": int(self.id), "login": "fixture"})
            assert req.url.path == "/user/repos"
            return httpx2.Response(200, json=[], headers={"X-OAuth-Scopes": "read:user"})
        self.upstream = httpx2.AsyncClient(transport=httpx2.MockTransport(github))
        self.addAsyncCleanup(self.upstream.aclose)
        await self.start()
        r = await self.http.post("/register", json={"client_name":"fixture","application_type":"web",
            "redirect_uris":[REDIRECT], "token_endpoint_auth_method":"none", "scope":"read:user",
            "grant_types":["authorization_code","refresh_token"],"response_types":["code"]})
        self.assertEqual(r.status_code,201,r.text)
        self.client_id=r.json()["client_id"]
        self.assertIsNone(r.json().get("client_secret"))

    async def start(self):
        self.auth = Provider(owner_id="42",cimd_hosts=["client.example.invalid"],
            client_id="synthetic-client",client_secret="synthetic-not-a-real-secret-used-by-test",
            base_url=ORIGIN,resource_base_url=ORIGIN,issuer_url=ORIGIN,required_scopes=["read:user"],
            redirect_path="/oauth2/callback",fastmcp_access_token_expiry_seconds=2592000,
            allowed_client_redirect_uris=[REDIRECT],http_client=self.upstream)
        app=FastMCP("fixture",auth=self.auth).http_app(path="/mcp",stateless_http=True)
        await self.stack.enter_async_context(app.router.lifespan_context(app))
        self.http=await self.stack.enter_async_context(httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),base_url=ORIGIN))

    async def exchange(self, suffix="one", verifier=None):
        # This models only the callback receipt, not an actual browser or account.
        code="code-"+suffix
        v="v"*50
        ch=base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=")
        await self.auth._code_store.put(key=code,value=ClientCode(
            code=code,client_id=self.client_id,redirect_uri=REDIRECT,code_challenge=ch,
            code_challenge_method="S256",scopes=["read:user"],idp_tokens={"access_token":"synthetic-upstream",
            "scope":"read:user"},created_at=time.time(),expires_at=time.time()+60))
        return await self.http.post("/token", data={"grant_type":"authorization_code","client_id":self.client_id,
            "code":code,"redirect_uri":REDIRECT,"code_verifier":verifier or v,"resource":ORIGIN+"/mcp"})

    async def initialize(self,token=None):
        h={"accept":"application/json, text/event-stream"}
        if token: h["authorization"]="Bearer "+token
        return await self.http.post("/mcp",headers=h,json={"jsonrpc":"2.0","id":1,"method":"initialize",
            "params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}}})

    @lifecycle
    async def test_metadata_and_denials(self):
        self.assertEqual((await self.initialize()).status_code,401)
        self.assertEqual((await self.initialize("synthetic-upstream")).status_code,401)
        prm=(await self.http.get("/.well-known/oauth-protected-resource/mcp")).json()
        meta=(await self.http.get("/.well-known/oauth-authorization-server")).json()
        self.assertEqual(prm["resource"],ORIGIN+"/mcp")
        self.assertEqual(meta["token_endpoint_auth_methods_supported"],["none","private_key_jwt"])
        self.assertTrue(meta["client_id_metadata_document_supported"])
        self.assertEqual(meta["revocation_endpoint"],ORIGIN+"/revoke")
        self.assertIsNone(await self.auth.get_client("https://rejected.example.invalid/client.json"))
        pkce = await self.exchange("wrongpkce","x"*50)
        self.assertIn(pkce.status_code,(400,401))
        self.assertNotIn("access_token",pkce.json())
        self.id="43"
        foreign=await self.exchange("not-owner")
        self.assertIn(foreign.status_code,(400,401))
        self.assertEqual(foreign.json()["error"],"invalid_grant",foreign.text)

    @lifecycle
    async def test_owner_same_access_after_restart_and_revocation(self):
        r=await self.exchange()
        self.assertEqual(r.status_code,200,r.text if r.status_code!=200 else "")
        tok=r.json()
        self.assertEqual(tok["expires_in"],2592000)
        self.assertFalse(tok.get("refresh_token"))
        access=tok["access_token"]
        # A second, independently authorized grant must survive revoking the first.
        second = await self.exchange("independent")
        self.assertEqual(second.status_code,200)
        other = second.json()["access_token"]
        self.assertNotEqual(other, access)
        claims = self.auth.jwt_issuer.verify_token(access)
        discovery = (await self.http.get("/.well-known/oauth-authorization-server")).json()
        self.assertEqual(claims["iss"], discovery["issuer"])
        self.assertEqual(claims["aud"], ORIGIN + "/mcp")
        self.assertNotEqual(access,"synthetic-upstream")
        self.assertEqual((await self.initialize(access)).status_code,200)
        for p in Path(self.tmp.name).rglob("*"):
            if p.is_file(): self.assertNotIn(b"synthetic-upstream",p.read_bytes())
        await self.start()
        self.assertEqual((await self.initialize(access)).status_code,200)
        self.id="50"
        self.assertEqual((await self.initialize(access)).status_code,401)
        self.id="42"
        self.denied=True
        self.assertEqual((await self.initialize(access)).status_code,401)
        self.denied=False
        r=await self.http.post("/revoke",data={"client_id":self.client_id,"token":access,"token_type_hint":"access_token"})
        self.assertEqual(r.status_code,200)
        self.assertEqual((await self.initialize(access)).status_code,401)
        self.assertEqual((await self.initialize(other)).status_code,200)
