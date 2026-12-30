"""Portable local contract: real FastMCP HTTP handlers, synthetic upstream GitHub."""
import asyncio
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

native = runpy.run_path(str(Path(__file__).resolve().parents[1] / "gateway/native_oauth.py"))
Provider = native["OwnerGitHubProvider"]
GOOGLE = "https://oauth-redirect.googleusercontent.com"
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
            allowed_client_redirect_uris=native["_redirect_policy"]([REDIRECT,GOOGLE+"/r/*",GOOGLE+"/a/*"]),http_client=self.upstream)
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
    async def test_google_production_callbacks_bound_to_registered_client(self):
        from pydantic import AnyUrl
        from mcp.shared.auth import InvalidRedirectUriError
        for path in ("r", "a"):
            callback = GOOGLE + "/" + path + "/fixture-project"
            body = {"redirect_uris":[callback],"application_type":"web","scope":"read:user",
                    "token_endpoint_auth_method":"none","response_types":["code"]}
            response = await self.http.post("/register", json=body)
            self.assertEqual(response.status_code, 201)
            registered = await self.auth.get_client(response.json()["client_id"])
            self.assertEqual(str(registered.validate_redirect_uri(AnyUrl(callback))), callback)
            with self.assertRaises(InvalidRedirectUriError):
                registered.validate_redirect_uri(AnyUrl(GOOGLE + "/" + path + "/another-project"))
        for callback in (GOOGLE+"/other/demo", "https://example.invalid/r/demo",
                         "https://sub.oauth-redirect.googleusercontent.com/r/demo",
                         "https://oauth-redirect-sandbox.googleusercontent.com/a/demo",
                         GOOGLE+"/r/*"):
            with self.subTest(callback=callback):
                response = await self.http.post("/register", json=dict(body, redirect_uris=[callback]))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "invalid_redirect_uri")
        for p in (GOOGLE+"/*","https://*.googleusercontent.com/r/*",GOOGLE+"/other/*"):
            with self.assertRaises(ValueError):
                native["_redirect_policy"]([p])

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

class RegistrationMatrix(unittest.IsolatedAsyncioTestCase):
    async def test_six_google_callback_classes_and_one_mixed_registration(self):
        from key_value.aio.stores.memory import MemoryStore

        td = self.enterContext(tempfile.TemporaryDirectory())
        provider=Provider(owner_id="42",cimd_hosts=[],client_id="fixture",
            client_secret="synthetic-unconnected-provider",base_url=ORIGIN,
            allowed_client_redirect_uris=[GOOGLE+"/r/*",GOOGLE+"/a/*"],client_storage=MemoryStore(),
            registration_limit_path=Path(td)/"registration-limits.sqlite3")
        app=FastMCP("fixture",auth=provider).http_app(path="/mcp",stateless_http=True)
        async with app.router.lifespan_context(app), httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),base_url=ORIGIN) as client:
            callbacks=[f"https://oauth-redirect{env}.googleusercontent.com/{path}/fixture"
                       for env in ("","-sandbox","-test") for path in ("r","a")]
            for uris,status in [*[([u],201 if i < 2 else 400) for i,u in enumerate(callbacks)],
                                (callbacks[:2],201),(callbacks,400)]:
                with self.subTest(callbacks=uris):
                    response=await client.post("/register",json={"application_type":"web",
                        "token_endpoint_auth_method":"none","redirect_uris":uris})
                    self.assertEqual(response.status_code,status)
                    if status==400: self.assertEqual(response.json()["error"],"invalid_redirect_uri")

    async def test_opt_in_all_documented_environments_preserves_per_client_callbacks(self):
        from key_value.aio.stores.memory import MemoryStore
        from mcp.shared.auth import InvalidRedirectUriError
        from pydantic import AnyUrl

        td = self.enterContext(tempfile.TemporaryDirectory())
        patterns=sorted(native["GEMINI_CALLBACK_PATTERNS"])
        self.assertEqual(len(patterns),6)
        provider=Provider(owner_id="42",cimd_hosts=[],client_id="fixture",
            client_secret="synthetic-unconnected-provider",base_url=ORIGIN,client_storage=MemoryStore(),
            allowed_client_redirect_uris=native["_redirect_policy"](patterns),
            registration_limit_path=Path(td)/"registration-limits.sqlite3")
        app=FastMCP("fixture",auth=provider).http_app(path="/mcp",stateless_http=True)
        async with app.router.lifespan_context(app), httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),base_url=ORIGIN) as client:
            concrete=[p[:-1]+"fixture-client" for p in patterns]
            def metadata(uris):
                return {"application_type":"web","redirect_uris":uris,"token_endpoint_auth_method":"none"}
            r=await client.post("/register",json=metadata(concrete))
            self.assertEqual(r.status_code,201)
            self.assertIsNone(r.json().get("client_secret"))
            record=await provider.get_client(r.json()["client_id"])
            for uri in concrete:
                self.assertEqual(str(record.validate_redirect_uri(AnyUrl(uri))),uri)
                with self.assertRaises(InvalidRedirectUriError):
                    record.validate_redirect_uri(AnyUrl(uri+"-different-client"))
            for bad in [patterns[0],"https://oauth-redirect-test.googleusercontent.com/x/fixture",
                        "https://oauth-redirect-staging.googleusercontent.com/r/fixture"]:
                rejected=await client.post("/register",json=metadata([*concrete,bad]))
                self.assertEqual((rejected.status_code,rejected.json().get("error")),(400,"invalid_redirect_uri"))
            for bad in ["https://*.googleusercontent.com/r/*","https://oauth-redirect-test.googleusercontent.com/*"]:
                with self.assertRaises(ValueError): native["_redirect_policy"]([bad])


class RegistrationLimits(unittest.IsolatedAsyncioTestCase):
    def provider(self, store, path, **limits):
        return Provider(owner_id="42", cimd_hosts=[], client_id="fixture",
            client_secret="synthetic-unconnected-provider", base_url=ORIGIN,
            client_storage=store, registration_limit_path=path, registration_limits=limits)

    @staticmethod
    def client(client_id, *, name="fixture"):
        from mcp.shared.auth import OAuthClientInformationFull
        return OAuthClientInformationFull(client_id=client_id, client_name=name,
            redirect_uris=["http://localhost:9999/callback"], scope="read:user")

    async def test_concurrent_total_cap_survives_restart_without_hiding_existing_client(self):
        from key_value.aio.stores.memory import MemoryStore
        from mcp.server.auth.provider import RegistrationError

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "registration-limits.sqlite3"
            store = MemoryStore()
            limits = {"max_clients": 1}
            provider = self.provider(store, path, **limits)
            clients = [self.client("client-one"), self.client("client-two")]
            results = await asyncio.gather(
                *(provider.register_client(client) for client in clients), return_exceptions=True)
            self.assertEqual(sum(result is None for result in results), 1)
            rejection = next(result for result in results if result is not None)
            self.assertIsInstance(rejection, RegistrationError)
            self.assertEqual(rejection.error, "invalid_client_metadata")
            saved = [client.client_id for client in clients
                     if await provider.get_client(client.client_id) is not None]
            self.assertEqual(len(saved), 1)

            restarted = self.provider(store, path, **limits)
            self.assertIsNotNone(await restarted.get_client(saved[0]))
            with self.assertRaises(RegistrationError):
                await restarted.register_client(self.client("client-after-restart"))
            self.assertIsNone(await restarted.get_client("client-after-restart"))

    async def test_rate_and_metadata_byte_limits_reject_before_client_storage(self):
        from key_value.aio.stores.memory import MemoryStore
        from mcp.server.auth.provider import RegistrationError

        with tempfile.TemporaryDirectory() as td:
            rate_store = MemoryStore()
            rate = self.provider(rate_store, Path(td) / "rate.sqlite3",
                                 max_clients=5, max_registrations_per_window=1, window_seconds=3600)
            await rate.register_client(self.client("rate-one"))
            with self.assertRaises(RegistrationError) as rejection:
                await rate.register_client(self.client("rate-two"))
            self.assertIn("rate limit", rejection.exception.error_description)
            self.assertIsNone(await rate.get_client("rate-two"))

            size_store = MemoryStore()
            size = self.provider(size_store, Path(td) / "size.sqlite3",
                                 max_clients=5, max_metadata_bytes=16 * 1024)
            with self.assertRaises(RegistrationError) as rejection:
                await size.register_client(self.client("oversized", name="x" * (17 * 1024)))
            self.assertIn("storage limit", rejection.exception.error_description)
            self.assertIsNone(await size.get_client("oversized"))

    def test_registration_limit_configuration_is_bounded(self):
        defaults = native["_registration_limits"](None)
        self.assertEqual(defaults["max_clients"], 512)
        self.assertEqual(defaults["max_metadata_bytes"], 4 * 1024 * 1024)
        for value in ({"unknown": 1}, {"max_clients": True}, {"max_clients": 4097},
                      {"max_metadata_bytes": 16 * 1024 * 1024 + 1}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                native["_registration_limits"](value)
