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
                   "CUA_GATEWAY_BACKEND":"http://127.0.0.1:1/mcp", "FASTMCP_LOG_LEVEL":"ERROR"}
            cmd = [sys.executable,"-IB",str(ROOT/"gateway/gateway.py")]
            for args in ([],["--native-oauth"]):
                r = subprocess.run(cmd+args,env=env,capture_output=True,timeout=15)
                self.assertNotEqual(r.returncode,0)
                with socket.socket() as s: self.assertNotEqual(s.connect_ex(("127.0.0.1",port)),0)
            config={"github_client_id":"fixture", "github_owner_id":"123",
                    "client_redirect_uris":["https://"+HOST+"/workbench-key/callback"],"cimd_hosts":["claude.ai"]}
            (cfg/"native-oauth.json").write_text(json.dumps(config))
            (cfg/"github-client-secret").write_text("only-a-local-test-no-account")
            for f in cfg.iterdir(): f.chmod(0o600)
            invalid = subprocess.run(cmd,env={**env, "CUA_GATEWAY_AUTH_MODE":"external-proxy"},
                                     capture_output=True,timeout=15)
            self.assertNotEqual(invalid.returncode,0)
            with socket.socket() as s: self.assertNotEqual(s.connect_ex(("127.0.0.1",port)),0)
            opener=build_opener(ProxyHandler({}))
            def req(path,body=None,extra=None):
                q=Request(f"http://127.0.0.1:{port}"+path, data=body,headers={"Host":HOST,**(extra or {})})
                try:
                    with opener.open(q,timeout=2) as r:return r.status,r.read()
                except HTTPError as e:
                    with e:return e.code,e.read()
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
            finally:
                proc.terminate()
                try: proc.wait(timeout=5)
                except subprocess.TimeoutExpired: proc.kill();proc.wait(timeout=5)
                proc.stderr.close()
