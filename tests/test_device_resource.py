"""Offline RFC 7662, RFC 9728 and MCP application integration; never contacts an issuer."""
import asyncio
import base64
from pathlib import Path
import runpy
import time
import unittest
from urllib.parse import parse_qs
import httpx2

P = runpy.run_path(str(Path(__file__).resolve().parents[1] / "diagnostics/device_resource.py"))
RESOURCE = "https://resource.example.invalid/device-diagnostics/mcp"
ISS = "https://id.example.invalid/realms/demo"
INT = ISS + "/protocol/openid-connect/token/introspect"
CONFIG = dict(resource=RESOURCE, issuer=ISS, introspection_url=INT, device_client_id="cli",
              introspection_client_id="checker", subjects=["opaque-subject"])

class OfflineResource(unittest.IsolatedAsyncioTestCase):
    def claims(self):
        t = int(time.time())
        return dict(active=True, iss=ISS, sub="opaque-subject", aud=RESOURCE, exp=t+600, iat=t-1,
                    client_id="cli", scope="repo:read", token_type="Bearer")

    def test_policy(self):
        p = P["Policy"](CONFIG)
        for key,val in (("resource",RESOURCE.replace("device-diagnostics","other")),
                        ("issuer",ISS.replace("https:", "http:")),
                        ("introspection_url",INT.replace("id.", "other.")),
                        ("introspection_url",ISS+"/../bad"),
                        ("introspection_url",INT+"?token=abc"),
                        ("introspection_client_id","cli"), ("subjects",[]),
                        ("subjects",["same","same"])):
            with self.subTest(key=key,value=val), self.assertRaises(ValueError):
                P["Policy"]({**CONFIG,key:val})
        self.assertFalse(p.accepts({**self.claims(),"exp":float("nan")},time.time()))

    async def test_introspection(self):
        claims=self.claims(); seen=[]
        def respond(req):
            self.assertEqual(str(req.url),INT)
            self.assertEqual(req.method,"POST")
            self.assertEqual(req.headers["authorization"],"Basic "+base64.b64encode(b"checker:example-secret").decode())
            self.assertEqual(parse_qs(req.content.decode()),{"token":["fixture-only"],"token_type_hint":["access_token"]})
            seen.append(True)
            return httpx2.Response(200,json=claims)
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as outgoing:
            verify=P["PinnedVerifier"](P["Policy"](CONFIG),"example-secret",outgoing)
            self.assertIsNotNone(await verify.verify_token("fixture-only"))
            baseline=self.claims()
            for key,val in (("active",False),("active","true"),("iss",ISS+"/other"),("aud","other"),
                            ("aud",[RESOURCE,"other"]),("client_id","other"),("sub","unknown"),
                            ("scope","repo:write"),("scope","repo:read repo:write"),
                            ("token_type","Refresh"),("token_type",None),("exp",int(time.time())-1),("exp",True),
                            ("exp",None),("nbf",int(time.time())+60),("iat","yesterday")):
                with self.subTest(key=key,value=val):
                    claims.clear(); claims.update({**baseline,key:val})
                    self.assertIsNone(await verify.verify_token("fixture-only"))
            self.assertEqual(len(seen),17)
            self.assertIsNone(await verify.verify_token("not a bearer"))
            self.assertEqual(len(seen),17)

    async def test_provider_errors_deny(self):
        p = P["Policy"](CONFIG)
        for status in (401, 429, 500, 302):
            def reply(req):
                return httpx2.Response(status, headers={"location":"https://other.example.invalid/"})
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(reply),follow_redirects=False) as client:
                v=P["PinnedVerifier"](p,"fixture-only",client)
                self.assertIsNone(await v.verify_token("fixture-only"))

    async def test_mcp(self):
        state=self.claims()
        def issuer(req):
            return httpx2.Response(200,json=state)
        counter=[]
        async def report():
            counter.append(True)
            return {"repositories":[{"repository":"example-one","state":"ok"},{"repository":"example-two","state":"ok"}]}
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(issuer)) as outgoing:
            srv=P["build"](P["Policy"](CONFIG),"example-secret",outgoing,report)
            app=srv.http_app(path=P["ROUTE"],stateless_http=True,json_response=True)
            async with app.router.lifespan_context(app), httpx2.AsyncClient(
                    base_url="https://resource.example.invalid",transport=httpx2.ASGITransport(app=app)) as c:
                prm=await c.get("/.well-known/oauth-protected-resource"+P["ROUTE"])
                self.assertEqual(prm.status_code,200)
                self.assertEqual(prm.json()["resource"],RESOURCE)
                self.assertEqual(prm.json()["authorization_servers"],[ISS])
                self.assertEqual(prm.json()["scopes_supported"],["repo:read"])
                headers={"Accept":"application/json, text/event-stream"}
                async def rpc(method,params=None,auth=True):
                    req={"jsonrpc":"2.0","id":1,"method":method}
                    if params is not None: req["params"]=params
                    h=dict(headers)
                    if auth: h["Authorization"]="Bearer fixture-only"
                    return await c.post(P["ROUTE"],headers=h,json=req)
                denied=await rpc("tools/list",auth=False)
                self.assertEqual(denied.status_code,401)
                self.assertIn("resource_metadata",denied.headers.get("www-authenticate",""))
                cat=await rpc("tools/list")
                self.assertEqual(cat.status_code,200)
                self.assertEqual([t["name"] for t in cat.json()["result"]["tools"]],["repo_status"])
                answered=await rpc("tools/call",{"name":"repo_status","arguments":{}})
                self.assertEqual(answered.status_code,200)
                self.assertEqual(len(answered.json()["result"]["structuredContent"]["repositories"]),2)
                state["active"]=False
                self.assertEqual((await rpc("tools/call",{"name":"repo_status","arguments":{}})).status_code,401)
                self.assertEqual(len(counter),1)
                self.assertEqual((await c.get("/mcp")).status_code,404)
