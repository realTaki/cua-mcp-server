"""Offline protocol and credential-boundary tests; values are synthetic."""
import contextlib
import io
import json
import unittest
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from unittest.mock import patch
from scripts import device_mcp as d

R="https://resource.example.invalid/diagnostics/mcp"
I="https://issuer.example.invalid/realms/operators"
O="https://issuer.example.invalid"
CLIENT="diagnostics-cli"
SCOPE="diagnostics:repo"
D=I+"/device"
T=I+"/token"
H="a"*40
GOOD={"token_type":"bearer","access_token":"test.access-token","scope":SCOPE}
PRM={"resource":R,"authorization_servers":[I],"scopes_supported":[SCOPE]}
ASM={"issuer":I,"grant_types_supported":[d.GRANT],"device_authorization_endpoint":D,"token_endpoint":T}
CHALLENGE={"device_code":"synthetic-hidden-device","user_code":"ABCD-EFGH",
           "verification_uri":I+"/verify","expires_in":300}
ROW={"repository":"demo","branch":"main","head":H,"clean":True,"cached_origin_main":H,
     "public_remote_main":None,"state":"ok","other":"must-not-be-printed"}


class Clock:
    def __init__(self):
        self.t=0;self.waits=[]

    def now(self):
        return self.t

    def sleep(self,n):
        self.t+=n
        self.waits.append(n)


class Flow:
    def __init__(self, replies=None):
        self.replies=list(replies if replies is not None else [(200,PRM),(200,ASM),(200,CHALLENGE),(200,GOOD)])
        self.seen=[]
        self.display=[]
        self.clock=Clock()

    def request(self,url,form=None):
        self.seen.append((url,form))
        reply=self.replies.pop(0)
        if isinstance(reply,Exception): raise reply
        return reply

    def run(self,**kw):
        return d.authorize(self,R,I,CLIENT,SCOPE,lambda uri,code:self.display.append((uri,code)),
                           now=self.clock.now,sleep=self.clock.sleep,**kw)


class Reply(io.BytesIO):
    def __init__(self,url,body,code=200,media="application/json"):
        super().__init__(body)
        self.status=code
        self.url=url
        self.headers=Message()
        self.headers["Content-Type"]=media

    def geturl(self): return self.url


class MCPPeer:
    def __init__(self,catalog=None,rows=None):
        self.calls=[]
        self.catalog=["repo_status"] if catalog is None else catalog
        self.rows=[ROW,dict(ROW,repository="second")] if rows is None else rows
        self.opener=self

    def open(self,req,*,timeout):
        self.calls.append(req)
        body=json.loads(req.data);method=body["method"]
        if method=="notifications/initialized": return Reply(R,b"",202)
        if method=="initialize":
            assert body["params"]["clientInfo"]["name"]=="cua-device-cli"
            result={"protocolVersion":d.mcp.PROTOCOL}
        elif method=="tools/list":
            result={"tools":[{"name":k,"inputSchema":{"type":"object","properties":{}}} for k in self.catalog]}
        elif method=="tools/call":
            assert body["params"]=={"name":"repo_status","arguments":{}}
            result={"structuredContent":{"repositories":self.rows}}
        else: raise AssertionError("unexpected method")
        return Reply(R,json.dumps({"jsonrpc":"2.0","id":body["id"],"result":result}).encode())


class DeviceFlowTests(unittest.TestCase):
    def test_happy_path_exact_urls_and_forms(self):
        f=Flow()
        token=f.run()
        self.assertEqual(token,GOOD["access_token"])
        self.assertEqual(f.seen,[
            ("https://resource.example.invalid/.well-known/oauth-protected-resource/diagnostics/mcp",None),
            (O+"/.well-known/oauth-authorization-server/realms/operators",None),
            (D,{"client_id":CLIENT,"scope":SCOPE,"resource":R}),
            (T,{"grant_type":d.GRANT,"client_id":CLIENT,"device_code":CHALLENGE["device_code"],"resource":R})])
        self.assertEqual(f.display,[(I+"/verify","ABCD-EFGH")])
        self.assertNotIn(CHALLENGE["device_code"],str(f.display))
        self.assertEqual(f.clock.waits,[5])

    def test_device_pkce_rfc7636_vector_and_retries(self):
        # Public Appendix B vector. Only the pinned token endpoint gets the verifier.
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        challenge = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        f = Flow([(200, PRM), (200, ASM), (200, CHALLENGE),
                  (400, {"error": "authorization_pending"}), TimeoutError(),
                  (400, {"error": "slow_down"}), (200, GOOD)])
        with patch.object(d.secrets, "token_urlsafe", return_value=verifier) as entropy:
            self.assertEqual(f.run(device_pkce_s256=True), GOOD["access_token"])
        entropy.assert_called_once_with(32)
        self.assertEqual(f.seen[2], (D, {"client_id": CLIENT, "scope": SCOPE, "resource": R,
                                        "code_challenge": challenge, "code_challenge_method": "S256"}))
        for url, form in f.seen[3:]:
            self.assertEqual((url, form), (T, {"client_id": CLIENT, "grant_type": d.GRANT,
                "device_code": CHALLENGE["device_code"], "resource": R, "code_verifier": verifier}))
        self.assertEqual(f.display, [(I + "/verify", "ABCD-EFGH")])

    def test_device_pkce_fresh_verifier_per_flow(self):
        a, b = Flow(), Flow()
        for f in (a, b):
            f.run(device_pkce_s256=True)
            self.assertRegex(f.seen[3][1]["code_verifier"], r"^[A-Za-z0-9_-]{43}$")
        self.assertNotEqual(a.seen[3][1]["code_verifier"], b.seen[3][1]["code_verifier"])
        self.assertNotEqual(a.seen[2][1]["code_challenge"], b.seen[2][1]["code_challenge"])

    def test_device_pkce_rejection_no_downgrade(self):
        for steps in ([(400, {"error": "invalid_request"})],
                      [(200, CHALLENGE), (400, {"error": "invalid_grant"})]):
            f = Flow([(200, PRM), (200, ASM)] + steps)
            with self.assertRaises(d.Problem):
                f.run(device_pkce_s256=True)
            self.assertEqual(len(f.seen), 2 + len(steps))
            self.assertEqual(f.seen[2][1]["code_challenge_method"], "S256")

    def test_device_pkce_cli_flag(self):
        for flag in ([], ["--device-pkce-s256"]):
            with patch.object(d.sys.stderr, "isatty", return_value=True), patch.object(d, "HTTP"), \
                 patch.object(d, "authorize", return_value="synthetic") as auth, \
                 patch.object(d, "run_report", return_value={}), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(d.main(["--resource", R, "--issuer", I, "--client-id", CLIENT,
                                         "--scope", SCOPE] + flag), 0)
                self.assertIs(auth.call_args.kwargs["device_pkce_s256"], bool(flag))

    def test_pending_slowdown_and_timeout(self):
        pending=(400,{"error":"authorization_pending"})
        f=Flow([(200,PRM),(200,ASM),(200,dict(CHALLENGE,interval=2)),pending,
                (400,{"error":"slow_down"}),TimeoutError(),pending,(200,GOOD)])
        self.assertEqual(f.run(),GOOD["access_token"])
        self.assertEqual(f.clock.waits,[2,2,7,14,14])

    def test_discovery_fallback_only_when_not_found(self):
        f=Flow([(404,{}),(200,PRM),(404,{}),(200,ASM),(200,CHALLENGE),(200,GOOD)])
        self.assertEqual(f.run(),GOOD["access_token"])
        self.assertEqual(f.seen[1],("https://resource.example.invalid/.well-known/oauth-protected-resource",None))
        self.assertEqual(f.seen[3],(I+"/.well-known/openid-configuration",None))
        for bad in (301,401,500):
            f=Flow([(bad,{})])
            with self.subTest(bad=bad),self.assertRaises(d.Problem): f.run()
            self.assertEqual(len(f.seen),1)

    def test_resource_issuer_and_endpoints_bound(self):
        for prm,asm in [(dict(PRM,resource=R+"/other"),ASM),
                        (dict(PRM,authorization_servers=[I+"-other"]),ASM),
                        (dict(PRM,scopes_supported=["different"]),ASM),
                        (PRM,dict(ASM,issuer=I+"-other")),(PRM,dict(ASM,grant_types_supported=["refresh_token"])),
                        (PRM,dict(ASM,token_endpoint=D)),(PRM,dict(ASM,device_authorization_endpoint="http://issuer.example.invalid/device")),
                        (PRM,dict(ASM,token_endpoint="https://other.example.invalid/token"))]:
            f=Flow([(200,prm),(200,asm)])
            with self.subTest(prm=prm,asm=asm),self.assertRaises(d.Problem):f.run()
            self.assertFalse(any(form for _,form in f.seen))

    def test_expired_denied_and_other_error_no_leak(self):
        for err in ["expired_token","access_denied","example-sensitive-server-error"]:
            f=Flow([(200,PRM),(200,ASM),(200,CHALLENGE),(400,{"error":err,"error_description":"private-body"})])
            with self.subTest(err=err),self.assertRaises(d.Problem) as exc:f.run()
            self.assertNotIn("private-body",str(exc.exception))
            self.assertNotIn("example-sensitive",str(exc.exception))
            self.assertEqual(len(f.seen),4)

    def test_deadline_and_oversleep_stop_poll(self):
        for extra in (0,30):
            f=Flow([(200,PRM),(200,ASM),(200,dict(CHALLENGE,expires_in=5+extra))])
            if extra:f.clock.sleep=lambda n:setattr(f.clock,"t",60)
            with self.assertRaisesRegex(d.Problem,"expired"):f.run()
            self.assertEqual(len(f.seen),3)

    def test_verification_origin_and_non_secret_terminal_text(self):
        other="https://login.example.invalid/verify"
        for changes in ({"verification_uri":other},{"verification_uri":I+"/verify?device=ignored"},
                        {"user_code":"ABCD\ncommand"},{"user_code":CHALLENGE["device_code"]},
                        {"device_code":"bad\nvalue"},{"interval":False}):
            f=Flow([(200,PRM),(200,ASM),(200,{**CHALLENGE,**changes})])
            with self.subTest(changes=changes),self.assertRaises(d.Problem):f.run()
            self.assertEqual(f.display,[])
        f=Flow([(200,PRM),(200,ASM),(200,dict(CHALLENGE,verification_uri=other)),(200,GOOD)])
        self.assertEqual(f.run(verification_origin="https://login.example.invalid"),GOOD["access_token"])

    def test_bad_success_replies_never_become_bearers(self):
        for reply in ({},dict(GOOD,token_type="mac"),dict(GOOD,access_token="bad\r\nheader"),
                      dict(GOOD,scope="diagnostics:repo other"),dict(GOOD,error="denied"),
                      {"id_token":"not-an-access-token","token_type":"bearer"}):
            f=Flow([(200,PRM),(200,ASM),(200,CHALLENGE),(200,reply)])
            with self.subTest(reply=reply),self.assertRaises(d.Problem):f.run()

    def test_request_decoder_and_no_redirect(self):
        for body in (b'{"a":1,"a":2}',b'bad',b'[]',b'X'*(d.LIMIT+1)):
            with self.subTest(size=len(body)),self.assertRaises(d.Problem):d.read_object(Reply(I,body))
        self.assertIsNone(d.mcp.NoRedirect().redirect_request(None,None,302,"",None,T))
        # Inspect the exact production form encoded by the standard-library transport.
        http=d.HTTP()
        class Opener:
            def open(_,req,*,timeout):
                self.assertEqual(req.get_method(),"POST")
                self.assertEqual(req.get_header("Content-type"),"application/x-www-form-urlencoded")
                self.assertEqual(urllib.parse.parse_qs(req.data.decode()),{"resource":[R],"client_id":[CLIENT]})
                self.assertFalse(req.has_header("Authorization"))
                return Reply(D,b'{"example":true}')
        http.opener=Opener()
        self.assertEqual(http.request(D,{"resource":R,"client_id":CLIENT}),(200,{"example":True}))

    def test_mcp_report_real_transport_handshake_and_discovery(self):
        peer=MCPPeer()
        report=d.run_report(peer,R,GOOD["access_token"])
        self.assertEqual(len(report["repositories"]),2)
        self.assertEqual(report["repositories"][0],{"repository":"demo","branch":"main","head":H,"clean":True,
                                                  "public_remote_main":None,"cached_origin_main":H})
        self.assertEqual([json.loads(req.data)["method"] for req in peer.calls],
                         ["initialize","notifications/initialized","tools/list","tools/call"])
        self.assertTrue(all(req.full_url==R and req.get_header("Authorization")=="Bearer "+GOOD["access_token"]
                            for req in peer.calls))
        class Forbidden:
            def open(self,*a,**kw): raise AssertionError("credential escaped boundary")
        wrapper=d.ResourceBearer(R,GOOD["access_token"],Forbidden())
        for req in (urllib.request.Request(I,data=b"{}"),urllib.request.Request(R)):
            with self.assertRaises(d.Problem):wrapper.open(req,timeout=1)
            self.assertFalse(req.has_header("Authorization"))

    def test_rejects_overbroad_catalog_and_incomplete_business_result(self):
        for peer in [MCPPeer(catalog=[]),MCPPeer(catalog=["repo_status","other"]),
                     MCPPeer(rows=[]),MCPPeer(rows=[ROW]),MCPPeer(rows=[ROW,ROW]),
                     MCPPeer(rows=[ROW,{"state":"unavailable"}]),
                     MCPPeer(rows=[ROW,dict(ROW,head="broken")]),MCPPeer(rows=[ROW,dict(ROW,public_remote_main="partial")])]:
            with self.subTest(c=peer.catalog),self.assertRaises(d.Problem):d.run_report(peer,R,"token")

    def test_can_explicitly_select_one_configured_row(self):
        report=d.run_report(MCPPeer(rows=[ROW]),R,"token",expected_count=1)
        self.assertEqual(len(report["repositories"]),1)

    def test_non_interactive_cli_stops_before_any_traffic(self):
        stream=io.StringIO()
        with contextlib.redirect_stderr(stream),patch.object(d,"HTTP",side_effect=AssertionError("network")):
            self.assertEqual(d.main(["--resource",R,"--issuer",I,"--client-id",CLIENT,"--scope",SCOPE]),2)
        self.assertNotIn("ABCD",stream.getvalue())


if __name__=="__main__": unittest.main()
