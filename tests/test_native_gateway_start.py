"""Process-level fail-closed and loopback smoke for the production CLI with synthetic config."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

ROOT = Path(__file__).resolve().parents[1]
HOST = "mcp.example.invalid"

class NativeStart(unittest.TestCase):
    def test_cli_startup_and_boundaries(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / ".config/cua-mcp-server"
            cfg.mkdir(parents=True, mode=0o700)
            state = Path(home) / "state"; state.mkdir(mode=0o700)
            with socket.socket() as port_probe:
                port_probe.bind(("127.0.0.1",0))
                port = port_probe.getsockname()[1]
            env = {"PATH":os.environ.get("PATH",""), "HOME":home, "FASTMCP_HOME":str(state),
                   "CUA_PUBLIC_ORIGIN":"https://"+HOST, "CUA_GATEWAY_PORT":str(port),
                   "CUA_GATEWAY_BACKEND":"http://127.0.0.1:1/mcp", "FASTMCP_LOG_LEVEL":"WARNING"}
            cmd = [sys.executable,"-IB",str(ROOT/"gateway/gateway.py")]
            for args in ([],["--native-oauth"]):
                r = subprocess.run(cmd+args,env=env,capture_output=True,timeout=15)
                self.assertNotEqual(r.returncode,0)
                with socket.socket() as s: self.assertNotEqual(s.connect_ex(("127.0.0.1",port)),0)
            config={"github_client_id":"fixture", "github_owner_id":"123",
                    "client_redirect_uris":["https://"+HOST+"/workbench-key/callback",
                                             "https://oauth-redirect.googleusercontent.com/r/*",
                                             "https://oauth-redirect.googleusercontent.com/a/*"],"cimd_hosts":["claude.ai"]}
            (cfg/"native-oauth.json").write_text(json.dumps(config))
            (cfg/"github-client-secret").write_text("only-a-local-test-no-account")
            for f in cfg.iterdir(): f.chmod(0o600)
            invalid = subprocess.run(cmd,env={**env, "CUA_GATEWAY_AUTH_MODE":"external-proxy"},
                                     capture_output=True,timeout=15)
            self.assertNotEqual(invalid.returncode,0)
            with socket.socket() as s: self.assertNotEqual(s.connect_ex(("127.0.0.1",port)),0)
            opener=build_opener(ProxyHandler({}))
            ids=[]
            def result(r):
                ids.append(r.headers.get("X-CUA-Request-ID"))
                return r.status,r.read()
            def req(path,body=None,extra=None):
                q=Request(f"http://127.0.0.1:{port}"+path, data=body,headers={"Host":HOST,**(extra or {})})
                try:
                    with opener.open(q,timeout=2) as r:return result(r)
                except HTTPError as e:
                    with e:return result(e)
            proc=subprocess.Popen(cmd,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True)
            try:
                deadline=time.monotonic()+15
                while True:
                    if proc.poll() is not None:
                        self.fail("Native listener exited before accepting requests")
                    try: code,data=req("/.well-known/oauth-authorization-server");break
                    except OSError:
                        if time.monotonic()>=deadline:raise
                        time.sleep(.1)
                self.assertEqual(code,200)
                issuer=json.loads(data)
                for key,route in (("authorization_endpoint","/authorize"),("token_endpoint","/token"),
                                  ("revocation_endpoint","/revoke"),("registration_endpoint","/register")):
                    self.assertEqual(issuer[key],"https://"+HOST+route)
                self.assertIn("S256",issuer["code_challenge_methods_supported"])
                self.assertIn("none",issuer["token_endpoint_auth_methods_supported"])
                self.assertTrue(issuer["client_id_metadata_document_supported"])
                code,body=req("/.well-known/oauth-protected-resource/mcp")
                self.assertEqual(code,200)
                resource=json.loads(body)
                self.assertEqual(resource["resource"],"https://"+HOST+"/mcp")
                self.assertEqual(resource["authorization_servers"],[issuer["issuer"]])
                self.assertEqual(req("/mcp",b"{}")[0],401)
                self.assertEqual(req("/mcp",b"{}",{"Content-Length":str(16*1024**2+1)})[0],413)
                marker = "SYNTHETIC-DO-NOT-LOG-EXAMPLE"
                headers = {"Content-Type":"application/json", "X-Request-ID": marker,
                           "X-CUA-Request-ID": marker, "Cookie":"client="+marker}
                self.assertEqual(req("/mcp/.well-known/oauth-authorization-server?state="+marker)[0],404)
                self.assertEqual(req("/unknown/"+marker+"?code="+marker)[0],404)
                base = {"client_name":marker,"application_type":"web",
                        "redirect_uris":["https://oauth-redirect.googleusercontent.com/r/"+marker],
                        "token_endpoint_auth_method":"client_secret_basic"}
                def reg(**overrides):
                    return req("/register?state="+marker,json.dumps({**base,**overrides}).encode(),headers)
                code, reply=reg()
                self.assertEqual(code,201)
                self.assertEqual(json.loads(reply)["token_endpoint_auth_method"],"none")
                self.assertNotIn("client_secret",json.loads(reply))
                code,reply=reg(redirect_uris=["https://example.invalid/"+marker+"?client_secret="+marker])
                self.assertEqual((code,json.loads(reply)["error"]),(400,"invalid_redirect_uri"))
                code,reply=reg(token_endpoint_auth_method="private_key_jwt")
                self.assertEqual((code,json.loads(reply)["error"]),(400,"invalid_client_metadata"))
                # An upstream description can quote a callback. Check the response
                # really contains it, then assert it didn't enter any log below.
                code,reply=reg(redirect_uris=["https://example.invalid/"+marker])
                self.assertEqual((code,json.loads(reply)["error"]),(400,"invalid_redirect_uri"))
                self.assertIn(marker,json.loads(reply)["error_description"])
                mixed = [f"https://oauth-redirect{env}.googleusercontent.com/{path}/{marker}"
                         for env in ("","-sandbox","-test") for path in ("r","a")]
                code,reply=reg(redirect_uris=mixed)
                self.assertEqual((code,json.loads(reply)["error"]),(400,"invalid_redirect_uri"))
                self.assertEqual(req("/mcp?access_token="+marker,b"{}",
                                     {"Authorization":"Bearer "+marker})[0],401)
            finally:
                proc.terminate()
                try: proc.wait(timeout=5)
                except subprocess.TimeoutExpired: proc.kill();proc.wait(timeout=5)
                logs = proc.stderr.read()
                proc.stderr.close()
            self.assertNotIn(marker,logs)
            rows=[json.loads(line) for line in logs.splitlines() if line.startswith('{"event":"cua.http"')]
            self.assertEqual(len(rows), len(ids))
            self.assertEqual(len(set(ids)),len(ids))
            self.assertEqual({row["id"] for row in rows},set(ids))
            for row in rows:
                self.assertRegex(row["id"],r"^[0-9a-f]{32}$")
                self.assertGreaterEqual(row["elapsed_ms"],0)
                self.assertLessEqual(set(row),{"event","id","method","route","status","elapsed_ms",
                                               "callback_class","callback_count","callback_classes","rejected_callback_class",
                                               "redirect_reason","dcr_error","registration_profile"})
            events={(r["route"],r["status"]) for r in rows}
            self.assertLessEqual({("issuer_metadata",200),("resource_metadata",200),
                                  ("nested_issuer_probe",404),("other",404),("mcp",401),("mcp",413)}, events)
            dcr=[(r["status"],r["callback_class"],r.get("registration_profile",r.get("dcr_error")))
                 for r in rows if r["route"]=="register"]
            self.assertEqual(dcr,[(201,"google_r","public_no_secret"),
                                  (400,"other_https","invalid_redirect_uri"),
                                  (400,"not_observed","invalid_client_metadata"),
                                  (400,"other_https","invalid_redirect_uri"),
                                  (400,"multiple","invalid_redirect_uri")])
            multi=next(r for r in rows if r.get("callback_count")==6)
            self.assertEqual(multi["callback_classes"], sorted(["google_r","google_a","google_sandbox_r",
                             "google_sandbox_a","google_test_r","google_test_a"]))
            self.assertEqual((multi["rejected_callback_class"],multi["redirect_reason"]),
                             ("google_sandbox_r","outside_allowlist"))
            self.assertEqual({r["redirect_reason"] for r in rows if r.get("callback_class")=="other_https"},
                             {"non_concrete","outside_allowlist"})
