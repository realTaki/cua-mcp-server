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
        self.auth._registration_quota.close()  # simulate old issuer exit before restart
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
        self.enterContext(patch.object(settings, "home", Path(td)))
        provider=Provider(owner_id="42",cimd_hosts=[],client_id="fixture",
            client_secret="synthetic-unconnected-provider",base_url=ORIGIN,
            allowed_client_redirect_uris=[GOOGLE+"/r/*",GOOGLE+"/a/*"],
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
        self.enterContext(patch.object(settings, "home", Path(td)))
        patterns=sorted(native["GEMINI_CALLBACK_PATTERNS"])
        self.assertEqual(len(patterns),6)
        provider=Provider(owner_id="42",cimd_hosts=[],client_id="fixture",
            client_secret="synthetic-unconnected-provider",base_url=ORIGIN,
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
    def provider(self, path, *, continuity=None, **limits):
        home = path.parent / (path.stem + "-issuer")
        home.mkdir(exist_ok=True)
        with patch.object(settings, "home", home):
            return Provider(owner_id="42", cimd_hosts=[], client_id="fixture",
                client_secret="synthetic-unconnected-provider", base_url=ORIGIN,
                registration_limit_path=path, registration_limits=limits,
                registration_continuity=continuity)

    @staticmethod
    def client(client_id, *, name="fixture"):
        from mcp.shared.auth import OAuthClientInformationFull
        return OAuthClientInformationFull(client_id=client_id, client_name=name,
            redirect_uris=["http://localhost:9999/callback"], scope="read:user")

    async def test_concurrent_cap_restart_and_protected_client(self):
        from mcp.server.auth.provider import RegistrationError
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "registration-limits.sqlite3"
            provider = self.provider(path, max_clients=1)
            clients = [self.client("client-one"), self.client("client-two")]
            results = await asyncio.gather(
                *(provider.register_client(client) for client in clients), return_exceptions=True)
            self.assertEqual(sum(result is None for result in results), 1)
            self.assertIsInstance(next(r for r in results if r is not None), RegistrationError)
            saved = [c.client_id for c in clients if await provider.get_client(c.client_id) is not None]
            self.assertEqual(len(saved), 1)
            provider._registration_quota.close()
            restarted = self.provider(path, max_clients=1)
            self.assertIsNotNone(await restarted.get_client(saved[0]))
            with self.assertRaises(RegistrationError):
                await restarted.register_client(self.client("client-after-restart"))
            self.assertIsNone(await restarted.get_client("client-after-restart"))
            restarted._registration_quota.close()

    async def test_rate_and_metadata_byte_limits_before_client_storage(self):
        from mcp.server.auth.provider import RegistrationError
        with tempfile.TemporaryDirectory() as td:
            rate = self.provider(Path(td) / "rate.sqlite3",
                max_clients=5, max_registrations_per_window=1, window_seconds=1)
            await rate.register_client(self.client("rate-one"))
            with self.assertRaises(RegistrationError) as rejection:
                await rate.register_client(self.client("rate-two"))
            self.assertIn("rate limit", rejection.exception.error_description)
            self.assertIsNone(await rate.get_client("rate-two"))
            await asyncio.sleep(1.1)
            await rate.register_client(self.client("rate-two"))
            rate._registration_quota.close()
            size = self.provider(Path(td) / "size.sqlite3", max_clients=5, max_metadata_bytes=16*1024)
            with self.assertRaises(RegistrationError) as rejection:
                await size.register_client(self.client("oversized", name="x" * (17*1024)))
            self.assertIn("storage limit", rejection.exception.error_description)
            self.assertIsNone(await size.get_client("oversized"))
            size._registration_quota.close()

    def test_registration_limit_configuration_is_bounded(self):
        defaults = native["_registration_limits"](None)
        self.assertEqual(defaults["max_clients"], 12)
        self.assertEqual(defaults["max_registrations_per_window"], 12)
        self.assertEqual(defaults["window_seconds"], 60)
        self.assertEqual(defaults["max_metadata_bytes"], 4 * 1024 * 1024)
        for value in ({"unknown": 1}, {"max_clients": True}, {"max_clients": 4097},
                      {"max_metadata_bytes": 16 * 1024 * 1024 + 1}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                native["_registration_limits"](value)

    async def test_retained_default_12_grandfathered_and_reviewed_unused_recovery(self):
        from mcp.server.auth.provider import RegistrationError
        from runpy import run_path
        raw_maintenance = run_path(str(Path(__file__).resolve().parents[1] /
                                   "gateway/registration_admission.py"))["offline_maintenance"]
        identity = "synthetic-guarded-run"
        def maintenance(*args, **kwargs):
            return raw_maintenance(*args, continuity_check=lambda: identity, **kwargs)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)/"retained.sqlite3"
            p = self.provider(path, continuity=identity, window_seconds=1)
            q = p._registration_quota
            # The underlying pinned SDK writes a pre-upgrade client without a
            # quota record (same persistence semantics as legacy deployments).
            await Provider.__mro__[1].register_client(p, self.client("legacy"))
            self.assertIsNotNone(await p.get_client("legacy"))
            for i in range(11):
                await p.register_client(self.client(f"new-{i}"))
            self.assertEqual(len(q.inventory.snapshot()), 12)
            self.assertIsNotNone(await p.get_client("new-0"))  # protect before authorization
            self.assertEqual(len(q.inventory.snapshot()), 12)
            with self.assertRaises(RegistrationError):
                await p.register_client(self.client("above-cap"))
            self.assertEqual(len(q.inventory.snapshot()), 12)
            # Another live instance or maintenance cannot race the same store.
            with self.assertRaises(BlockingIOError):
                self.provider(path, window_seconds=1)
            with self.assertRaises(BlockingIOError):
                maintenance(path, q.inventory)
            protected_key = q.inventory.file_key("new-0")
            protected_record = q.inventory.snapshot()[protected_key][0].read_bytes()
            unused_hash = hashlib.sha256(b"new-1").hexdigest()
            p._registration_quota.close()
            # Changed encrypted bytes are unproven even if the logical client
            # was never looked up. Only this synthetic fixture is altered.
            changed = q.inventory.snapshot()[q.inventory.file_key("new-2")][0]
            original = changed.read_bytes()
            changed.write_bytes(original + b" ")
            altered = maintenance(path, q.inventory)
            self.assertEqual(len(altered["eligible_unused"]),9)
            with self.assertRaises(ValueError):
                maintenance(path,q.inventory,hashlib.sha256(b"new-2").hexdigest())
            changed.write_bytes(original)
            reviewed = maintenance(path, q.inventory)
            self.assertEqual(reviewed["retained"], 12)
            self.assertEqual(reviewed["protected_or_unproven"], 2)
            self.assertEqual(len(reviewed["eligible_unused"]), 10)
            with self.assertRaises(ValueError):
                maintenance(path, q.inventory, hashlib.sha256(b"legacy").hexdigest())
            with self.assertRaises(ValueError):
                maintenance(path, q.inventory, hashlib.sha256(b"new-0").hexdigest())
            reclaimed = maintenance(path, q.inventory, unused_hash)
            self.assertEqual(reclaimed["retained_after"], 11)
            self.assertEqual(q.inventory.snapshot()[protected_key][0].read_bytes(), protected_record)
            # Real retained count, not lifetime admissions; no token/record
            # deletion except the explicit reviewed never-used selection.
            await asyncio.sleep(1.1)
            restarted = self.provider(path, continuity="synthetic-new-run", window_seconds=1)
            self.assertIsNotNone(await restarted.get_client("legacy"))
            self.assertIsNotNone(await restarted.get_client("new-0"))
            self.assertIsNone(await restarted.get_client("new-1"))
            await restarted.register_client(self.client("replacement"))
            self.assertEqual(len(restarted._registration_quota.inventory.snapshot()), 12)
            restarted._registration_quota.close()

    async def test_rollback_continuity_protects_unchanged_metadata(self):
        from mcp.server.auth.provider import AuthorizationParams
        from pydantic import AnyUrl
        from runpy import run_path
        maintenance = run_path(str(Path(__file__).resolve().parents[1] /
                                   "gateway/registration_admission.py"))["offline_maintenance"]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "rollback.sqlite3"
            p = self.provider(path, continuity="guarded-one")
            await p.register_client(self.client("used-during-rollback"))
            q = p._registration_quota
            key = q.inventory.file_key("used-during-rollback")
            target = q.inventory.snapshot()[key][0]
            before = target.read_bytes()
            opaque = hashlib.sha256(b"used-during-rollback").hexdigest()
            q.close()
            # Reproduce the exact native SDK unguarded legacy behavior: an
            # actual authorization transaction can start without changing the
            # client's encrypted registration or touching the quota ledger.
            parent = Provider.__mro__[1]
            client = await parent.get_client(p, "used-during-rollback")
            self.assertIsNotNone(client)
            result = await parent.authorize(p, client, AuthorizationParams(
                state="fixture", scopes=["read:user"], code_challenge="c"*43,
                redirect_uri=AnyUrl("http://localhost:9999/callback"),
                redirect_uri_provided_explicitly=True))
            self.assertIn("/consent?", result)
            self.assertEqual(target.read_bytes(), before)
            # A rollback invocation is not the guarded interval. Even before
            # re-upgrade, unknown/mismatching continuity cannot delete a record.
            for current in (None, "unguarded-rollback"):
                with self.subTest(current=current):
                    checked = maintenance(path, q.inventory, continuity_check=lambda: current)
                    self.assertFalse(checked["continuity_proven"])
                    self.assertEqual(checked["eligible_unused"], [])
                    with self.assertRaises(ValueError):
                        maintenance(path, q.inventory, opaque, continuity_check=lambda: current)
                    self.assertEqual(target.read_bytes(), before)
            # Startup must protect every old marker even with identical bytes.
            restarted = self.provider(path, continuity="guarded-two")
            restarted._registration_quota.close()
            checked = maintenance(path, q.inventory, continuity_check=lambda: "guarded-two")
            self.assertTrue(checked["continuity_proven"])
            self.assertEqual(checked["eligible_unused"], [])
            with self.assertRaises(ValueError):
                maintenance(path, q.inventory, opaque, continuity_check=lambda: "guarded-two")
            self.assertEqual(target.read_bytes(), before)
            # New admissions in the current guarded interval still recover
            # capacity when an exact matching stopped invocation is proven.
            p = self.provider(path, continuity="guarded-three")
            self.assertIsNotNone(await p.get_client("used-during-rollback"))
            await p.register_client(self.client("new-unused"))
            p._registration_quota.close()
            new_opaque = hashlib.sha256(b"new-unused").hexdigest()
            checked = maintenance(path, q.inventory, continuity_check=lambda: "guarded-three")
            self.assertEqual([item["id"] for item in checked["eligible_unused"]], [new_opaque])
            # Recheck immediately before deletion; changed invocation fails closed.
            check = iter(("guarded-three", "unexpected-next-run"))
            with self.assertRaises(ValueError):
                maintenance(path, q.inventory, new_opaque, continuity_check=lambda: next(check))
            self.assertEqual(len(q.inventory.snapshot()), 2)
            protected = maintenance(path, q.inventory, protect_all=True)
            self.assertTrue(protected["protected_all"])
            self.assertEqual(len(q.inventory.snapshot()), 2)
            checked = maintenance(path, q.inventory, continuity_check=lambda: "guarded-three")
            self.assertFalse(checked["continuity_proven"])
            self.assertEqual(checked["eligible_unused"], [])
            self.assertEqual(target.read_bytes(), before)

    def test_systemd_continuity_requires_loaded_exact_known_invocation(self):
        from runpy import run_path
        from unittest.mock import patch
        import os, subprocess
        a = run_path(str(Path(__file__).resolve().parents[1] /
                           "gateway/registration_admission.py"))
        invocation = "1"*32
        fields = {"Id": a["SERVICE"], "LoadState": "loaded", "ActiveState": "active",
                  "InvocationID": invocation, "MainPID": str(os.getpid()),
                  "ExecMainPID": str(os.getpid()), "ExecMainStartTimestampMonotonic": "123",
                  "ExecMainExitTimestampMonotonic": "0"}
        def run_response(overrides):
            d = {**fields, **overrides}
            return subprocess.CompletedProcess([], 0, stdout="".join(f"{k}={v}\n" for k,v in d.items()), stderr="")
        with patch.dict(os.environ, {"INVOCATION_ID": invocation}):
            with patch("subprocess.run", return_value=run_response({})):
                current = a["guarded_start_identity"]()
                self.assertIsNotNone(current)
                with self.assertRaises(ValueError):
                    a["stopped_identity"]()
            for invalid in ({"Id": "different.service"}, {"LoadState": "not-found"},
                            {"MainPID":"0"}, {"InvocationID":"2"*32}):
                with patch("subprocess.run", return_value=run_response(invalid)):
                    self.assertIsNone(a["guarded_start_identity"]())
            stopped = {"ActiveState":"inactive","MainPID":"0",
                       "ExecMainExitTimestampMonotonic":"456"}
            with patch("subprocess.run", return_value=run_response(stopped)):
                self.assertEqual(a["stopped_identity"](), current)
            with patch("subprocess.run", return_value=run_response({**stopped,"ExecMainStartTimestampMonotonic":"0"})):
                self.assertIsNone(a["stopped_identity"]())
            with patch("subprocess.run", return_value=run_response({**stopped,"ExecMainStartTimestampMonotonic":"234"})):
                self.assertNotEqual(a["stopped_identity"](), current)
            with patch("subprocess.run", return_value=run_response({**stopped,"LoadState":"not-found"})):
                with self.assertRaises(ValueError):
                    a["stopped_identity"]()
            with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "systemctl")):
                with self.assertRaises(ValueError):
                    a["stopped_identity"]()

    def test_rolling_minute_default_12_across_windows_and_restart(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)/"rolling.sqlite3"
            p = self.provider(path)
            q = p._registration_quota
            # Local deterministic wall clock; no writes to system time.
            for when in (100.0,130.0):
                with patch("time.time", return_value=when):
                    for _ in range(6): q.attempt()
            with patch("time.time",return_value=159.99),self.assertRaises(Exception) as e:
                q.attempt()
            self.assertEqual(e.exception.status,429)
            q.close()
            restarted=self.provider(path)
            with patch("time.time",return_value=159.99),self.assertRaises(Exception) as e:
                restarted._registration_quota.attempt()
            self.assertEqual(e.exception.status,429)
            with patch("time.time",return_value=160.01):
                for _ in range(6): restarted._registration_quota.attempt()
                with self.assertRaises(Exception) as e: restarted._registration_quota.attempt()
            self.assertEqual(e.exception.status,429)
            restarted._registration_quota.close()

    async def test_http_attempt_before_parsing_and_structured_db_failure(self):
        from unittest.mock import patch
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            home=Path(td)
            with patch.object(settings,"home",home):
                p=Provider(owner_id="42",cimd_hosts=[],client_id="fixture",
                    client_secret="synthetic-unconnected-provider",base_url=ORIGIN,
                    resource_base_url=ORIGIN, issuer_url=ORIGIN, required_scopes=["read:user"],
                    allowed_client_redirect_uris=[REDIRECT],registration_limits={
                      "max_registrations_per_window":2})
            app=FastMCP("fixture",auth=p).http_app(path="/mcp",stateless_http=True)
            app.add_middleware(p.registration_admission_middleware,provider=p)
            body={"client_name":"fixture","application_type":"web","redirect_uris":[REDIRECT],
                  "token_endpoint_auth_method":"none","scope":"read:user",
                  "grant_types":["authorization_code","refresh_token"],"response_types":["code"]}
            async with app.router.lifespan_context(app),httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),base_url=ORIGIN) as c:
                # Invalid JSON must consume one real endpoint admission, too.
                rejected=await c.post("/register",content=b"{",headers={"content-type":"application/json"})
                self.assertEqual(rejected.status_code,400)
                valid=await c.post("/register",json=body)
                self.assertEqual(valid.status_code,201,valid.json().get("error_description") if valid.status_code!=201 else "")
                rate=await c.post("/register",json=body)
                self.assertEqual(rate.status_code,429)
                self.assertIn("retry-after",rate.headers)
                self.assertEqual(rate.json()["error"],"invalid_client_metadata")
                with patch.object(p._registration_quota,"attempt",side_effect=sqlite3.OperationalError("fixture")):
                    unavailable=await c.post("/register",json=body)
                self.assertEqual(unavailable.status_code,503)
                self.assertEqual(unavailable.json()["error"],"invalid_client_metadata")
                self.assertNotIn("fixture",unavailable.json()["error_description"])
            self.assertEqual(len(p._registration_quota.inventory.snapshot()),1)
            p._registration_quota.close()

    async def test_uncertain_reservation_restart_and_existing_clients(self):
        from unittest.mock import AsyncMock,patch
        from mcp.server.auth.provider import RegistrationError
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"uncertain.sqlite3"
            p=self.provider(path,max_clients=2)
            await p.register_client(self.client("existing"))
            self.assertIsNotNone(await p.get_client("existing"))
            with patch.object(Provider.__mro__[1],"register_client",AsyncMock(side_effect=RuntimeError("fixture write failed"))):
                with self.assertRaises(RegistrationError):
                    await p.register_client(self.client("uncertain"))
            self.assertIsNone(await p.get_client("uncertain"))
            with self.assertRaises(RegistrationError):
                await p.register_client(self.client("other"))
            self.assertIsNotNone(await p.get_client("existing"))
            p._registration_quota.close()
            # Exclusive restart: no actual record for the uncertain reservation,
            # so only that reservation is reclaimed; existing survives.
            p=self.provider(path,max_clients=2)
            self.assertIsNotNone(await p.get_client("existing"))
            await p.register_client(self.client("other"))
            self.assertEqual(len(p._registration_quota.inventory.snapshot()),2)
            p._registration_quota.close()

    async def test_offloop_bounded_contention(self):
        import sqlite3,threading,time
        from contextlib import closing
        with tempfile.TemporaryDirectory() as td:
            p=self.provider(Path(td)/"busy.sqlite3")
            q=p._registration_quota
            ready=threading.Event()
            def hold():
                with closing(sqlite3.connect(q.path,isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE");ready.set()
                    time.sleep(.35);db.rollback()
            worker=threading.Thread(target=hold)
            worker.start()
            self.assertTrue(ready.wait(2))
            begin=time.monotonic()
            try:
                task=asyncio.create_task(q.call(q.attempt))
                await asyncio.sleep(.02)
                heartbeat=time.monotonic()-begin
                with self.assertRaises(Exception) as error:
                    await task
                self.assertEqual(error.exception.status,503)
                self.assertLess(heartbeat,.15) # actual event loop stays responsive while DB waits
                self.assertLess(time.monotonic()-begin,1.2)
            finally:
                worker.join(2)
                q.close()

    async def test_protected_refresh_forwarding_does_not_depend_on_admission_db(self):
        from unittest.mock import AsyncMock,patch
        with tempfile.TemporaryDirectory() as td:
            p=self.provider(Path(td)/"protected-refresh.sqlite3")
            await p.register_client(self.client("protected"))
            saved=await p.get_client("protected")
            self.assertIsNotNone(saved)
            synthetic_refresh=object()
            sentinel=object()
            with patch.object(p._registration_quota,"call",AsyncMock(side_effect=RuntimeError("admission unavailable"))), \
                 patch.object(Provider.__mro__[1],"exchange_refresh_token",AsyncMock(return_value=sentinel)) as exchange:
                self.assertIs(await p.exchange_refresh_token(saved,synthetic_refresh,["read:user"]),sentinel)
                exchange.assert_awaited_once_with(saved,synthetic_refresh,["read:user"])
            p._registration_quota.close()

    async def test_persisted_uncertain_record_is_never_reclaimed(self):
        from unittest.mock import patch
        from runpy import run_path
        from mcp.server.auth.provider import RegistrationError
        maintenance=run_path(str(Path(__file__).resolve().parents[1]/
                                 "gateway/registration_admission.py"))["offline_maintenance"]
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"partial.sqlite3"
            p=self.provider(path,max_clients=2)
            parent=Provider.__mro__[1]
            original=parent.register_client
            async def fails_after_write(instance,info):
                await original(instance,info)
                raise RuntimeError("synthetic error after persistence")
            with patch.object(parent,"register_client",fails_after_write):
                with self.assertRaises(RegistrationError):
                    await p.register_client(self.client("uncertain-persisted"))
            q=p._registration_quota
            record=q.inventory.snapshot()[q.inventory.file_key("uncertain-persisted")][0]
            b=record.read_bytes()
            q.close()
            reviewed=maintenance(path,q.inventory)
            self.assertEqual(reviewed["retained"],1)
            self.assertEqual(reviewed["eligible_unused"],[])
            p=self.provider(path,max_clients=2)
            self.assertIsNotNone(await p.get_client("uncertain-persisted"))
            self.assertEqual(record.read_bytes(),b)
            p._registration_quota.close()

    async def test_late_worker_does_not_release_serialization_before_completion(self):
        import threading,time
        with tempfile.TemporaryDirectory() as td:
            p=self.provider(Path(td)/"late.sqlite3")
            q=p._registration_quota
            finished=threading.Event()
            def slow():
                time.sleep(1.05)
                finished.set()
            started=time.monotonic()
            with self.assertRaises(Exception) as error:
                await q.call(slow)
            self.assertEqual(error.exception.status,503)
            self.assertLess(time.monotonic()-started,1.4)
            if not finished.is_set():
                self.assertTrue(q._operation_lock.locked())
            def after():
                return finished.is_set()
            self.assertTrue(await q.call(after))
            p._registration_quota.close()
