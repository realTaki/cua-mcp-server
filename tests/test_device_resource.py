"""Offline RFC 7662, RFC 9728 and MCP application integration; never contacts an issuer."""
import asyncio
import base64
import json
from pathlib import Path
import runpy
import time
import unittest
from urllib.parse import parse_qs, unquote_plus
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
                        ("introspection_client_id","cli"),
                        ("introspection_client_id","https://other.example.invalid/device-diagnostics/mcp"),
                        ("introspection_client_id",RESOURCE+"/"), ("introspection_client_id","checker:other"),
                        ("subjects",[]),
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

    async def test_keycloak_profile(self):
        template = Path(__file__).resolve().parents[1] / "config/keycloak/cua-device-realm.json"
        raw = template.read_text()
        self.assertEqual(raw.count("${CUA_DEVICE_RESOURCE}"), 2)
        def no_duplicates(items):
            result = dict(items)
            self.assertEqual(len(result), len(items))
            return result
        # Use the same environment substitution in the import, and a resource
        # URL with both a scheme separator and an explicit TLS port.
        resource = RESOURCE.replace(".invalid/", ".invalid:8443/")
        realm = json.loads(raw.replace("${CUA_DEVICE_RESOURCE}", resource), object_pairs_hook=no_duplicates)
        self.assertEqual(template.name, realm["realm"] + "-realm.json")
        self.assertIs(realm["enabled"], False)
        self.assertEqual(realm["sslRequired"], "all")
        self.assertIs(realm["registrationAllowed"], False)
        self.assertEqual((realm["oauth2DeviceCodeLifespan"], realm["accessTokenLifespan"],
                          realm["oauth2DevicePollingInterval"]), (300, 300, 5))
        for key in ("users", "federatedUsers", "privateKey", "identityProviders", "defaultRoles"):
            self.assertNotIn(key, realm)

        public, checker = realm["clients"]
        self.assertEqual(public["clientId"], "cua-diagnostics-cli")
        self.assertIs(public["publicClient"], True)
        self.assertIs(public["consentRequired"], True)
        self.assertEqual(public["attributes"]["oauth2.device.authorization.grant.enabled"], "true")
        self.assertEqual(public["attributes"]["pkce.code.challenge.method"], "S256")
        self.assertEqual(public["optionalClientScopes"], ["repo:read"])
        self.assertEqual(checker["clientId"], resource)
        self.assertEqual(checker["clientAuthenticatorType"], "client-secret")
        self.assertIs(checker["publicClient"], False)
        self.assertIs(checker["bearerOnly"], False)
        self.assertEqual(checker["attributes"]["oauth2.device.authorization.grant.enabled"], "false")
        self.assertEqual(checker["attributes"]["client.secret.authentication.allowed.method"], "client_secret_basic")
        self.assertEqual(checker["optionalClientScopes"], [])
        for client in (public, checker):
            self.assertEqual(client["protocol"], "openid-connect")
            self.assertNotIn("secret", client)
            self.assertNotIn("credentials", client)
            for flag in ("enabled", "standardFlowEnabled", "implicitFlowEnabled",
                         "directAccessGrantsEnabled", "serviceAccountsEnabled", "fullScopeAllowed"):
                self.assertIs(client[flag], False)
            self.assertEqual(client["attributes"]["use.refresh.tokens"], "false")
            self.assertEqual(client["defaultClientScopes"], [])
            self.assertEqual(client["webOrigins"], [])
            self.assertEqual(client["redirectUris"], [])

        (scope,) = realm["clientScopes"]
        self.assertEqual(realm["scopeMappings"], [{"clientScope": scope["name"], "roles": ["cua-device-operator"]}])
        self.assertEqual(realm["roles"]["realm"], [{"name":"cua-device-operator"}])
        self.assertEqual(scope["name"], "repo:read")
        self.assertEqual(scope["attributes"]["include.in.token.scope"], "true")
        audience, subject = scope["protocolMappers"]
        self.assertEqual(audience["protocolMapper"], "oidc-audience-mapper")
        self.assertEqual(audience["config"]["included.client.audience"], resource)
        self.assertNotIn("included.custom.audience", audience["config"])
        self.assertEqual(subject["protocolMapper"], "oidc-sub-mapper")
        for mapper in (audience, subject):
            self.assertEqual(mapper["config"]["introspection.token.claim"], "true")
            self.assertEqual(mapper["config"]["access.token.claim"], "true")

        issuer = "https://id.example.invalid/realms/" + realm["realm"]
        endpoint = issuer + "/protocol/openid-connect/token/introspect"
        cfg = {**CONFIG, "resource":resource, "issuer":issuer, "introspection_url":endpoint,
               "introspection_client_id":checker["clientId"], "device_client_id":public["clientId"]}
        claims = dict(self.claims(), iss=issuer, aud=[resource], client_id=public["clientId"])
        p = P["Policy"](cfg)
        with self.assertRaises(ValueError):
            P["Policy"]({**cfg, "introspection_client_id":resource.replace(":8443", "")})
        def introspect(req):
            self.assertEqual(str(req.url), endpoint)
            decoded = base64.b64decode(req.headers["authorization"].removeprefix("Basic ")).decode()
            encoded = "https%3A%2F%2Fresource.example.invalid%3A8443%2Fdevice-diagnostics%2Fmcp"
            self.assertEqual(decoded, encoded + ":fixture-only")
            client_raw, secret = map(unquote_plus, decoded.split(":", 1))
            self.assertEqual(secret, "fixture-only")
            # Mirror Keycloak 26.8.4's authenticated-client audience check.
            return httpx2.Response(200, json=claims if client_raw in claims["aud"] else {"active":False})
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(introspect)) as outgoing:
            verifier = P["PinnedVerifier"](p, "fixture-only", outgoing)
            self.assertIsNotNone(await verifier.verify_token("fixture-only"))
            claims["aud"].append("https://other.example.invalid/mcp")
            self.assertIsNone(await verifier.verify_token("fixture-only"))
            claims["aud"] = ["https://other.example.invalid/mcp"]
            self.assertIsNone(await verifier.verify_token("fixture-only"))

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
