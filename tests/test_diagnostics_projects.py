import copy
import hashlib
import io
import json
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from email.message import Message
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
stub = types.ModuleType("fastmcp")
stub.Client = object
with mock.patch.dict(sys.modules, {"fastmcp": stub}):
    server = runpy.run_path(str(ROOT / "diagnostics/server.py"))
    kit = runpy.run_path(str(ROOT / "diagnostics/project_tools.py"))

PROFILE = {
    "audience":"https://mcp.example.invalid/workbench-project/mcp",
    "node":"research","revision":"a"*40,
    "sources":{"proof":{"path":"Proof.lean","first_line":1,"last_line":2}},
    "artifact_root":"/srv/private/receipts",
    "artifacts":{"audit":{"path":"audit.txt","sha256":"b"*64}},
    "runner":"/usr/local/bin/verify-lean","runner_sha256":"c"*64,
}
HOSTS={"research":"fixture-worker"}
REPOS={"research":{"label":"fixture-repo","path":"/srv/fixture"}}
ROUTE="/workbench-project/mcp"
TOKEN="x"*48
NOW=1000


def auth_headers(token=TOKEN):
    h=Message()
    h["Authorization"]="Bearer "+token
    return h


def state(audience=None):
    d={"sha256":hashlib.sha256(TOKEN.encode()).hexdigest(),"issued_at":NOW-5,"expires_at":NOW+5}
    if audience is not None: d["audience"]=audience
    return d


class Profiles(unittest.TestCase):
    def test_distinct_audiences(self):
        f=server["allowed"]
        with mock.patch.dict(f.__globals__, {"configured_json": lambda *a,**k:state()}):
            self.assertTrue(f(auth_headers(),"/unused",NOW))
            self.assertFalse(f(auth_headers(),"/unused",NOW,audience=PROFILE["audience"]))
        with mock.patch.dict(f.__globals__, {"configured_json": lambda *a,**k:state(PROFILE["audience"])}):
            self.assertFalse(f(auth_headers(),"/unused",NOW))
            self.assertFalse(f(auth_headers(),"/unused",NOW,audience="https://other.example.invalid/workbench-project/mcp"))
            self.assertTrue(f(auth_headers(),"/unused",NOW,audience=PROFILE["audience"]))
            self.assertFalse(f(auth_headers(),"/unused",NOW+10,audience=PROFILE["audience"]))

    def test_project_validation_stays_fixed(self):
        f=kit["project_config"]
        self.assertEqual(f(PROFILE,ROUTE,HOSTS,REPOS),PROFILE)
        with self.assertRaises(ValueError):
            f(PROFILE,ROUTE,HOSTS,{"research":dict(REPOS["research"],public_github="owner/repo")})
        for mutation in [
            dict(PROFILE,audience="http://mcp.example.invalid"+ROUTE),
            dict(PROFILE,audience="https://mcp.example.invalid/mcp"),
            dict(PROFILE,sources={"x":{"path":"../private","first_line":1,"last_line":2}}),
            dict(PROFILE,runner="/srv/../bin/anything"),
        ]:
            with self.assertRaises(ValueError): f(mutation,ROUTE,HOSTS,REPOS)

    def test_arguments_reject_any_command_or_path(self):
        f=kit["check_arguments"]
        self.assertTrue(f("read_project_source",{"name":"proof"},PROFILE))
        self.assertTrue(f("verify_lean",{},PROFILE))
        for name,args in [
            ("space_bash",{"command":"anything"}),
            ("verify_lean",{"job":"other"}),
            ("read_project_source",{"name":"proof","path":"other"}),
            ("read_project_artifact",{"name":"../audit"}),
            ("ping",{}),
        ]: self.assertFalse(f(name,args,PROFILE))

    def test_handler_catalog_legacy_and_project(self):
        def call(p, credential, method, params):
            h=object.__new__(server["Handler"])
            h.path=ROUTE
            h.headers=auth_headers()
            data=json.dumps({"jsonrpc":"2.0","id":7,"method":method,"params":params}).encode()
            h.headers["Content-Length"]=str(len(data))
            h.headers["Content-Type"]="application/json"
            h.rfile=io.BytesIO(data)
            response=[]
            h.reply=lambda *a,**k:response.append((a,k))
            h.server=types.SimpleNamespace(route=ROUTE,clock=lambda:NOW,project=p,project_kit=kit,
                                           repos=REPOS,credential_path="/unused")
            with mock.patch.dict(server["allowed"].__globals__,{"configured_json":lambda *a,**k:credential}):
                h.do_POST()
            return response[0][0]
        a=call(None,state(),"tools/list",{})
        self.assertEqual([x["name"] for x in a[1]["result"]["tools"]],["ping","repo_status"])
        self.assertEqual(call(PROFILE,state(),"tools/list",{})[0],401)
        b=call(PROFILE,state(PROFILE["audience"]),"tools/list",{})
        self.assertEqual([x["name"] for x in b[1]["result"]["tools"]],
                         ["repo_status","read_project_source","read_project_artifact","verify_lean"])
        self.assertEqual(call(PROFILE,state(PROFILE["audience"]),"tools/call",
                              {"name":"read_project_source","arguments":{"name":"other"}})[1]["error"]["code"],-32602)

    def test_native_job_uses_fixed_capability_and_returns_no_log(self):
        fakecalls=[]
        class Fake:
            def __init__(self,*_a,**_k):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self,*_a):
                return False
            async def call_tool(self,name,args):
                fakecalls.append((name,args))
                return types.SimpleNamespace(is_error=False,content=[],data=None,structured_content={
                    "job":"j1234567890ab","state":"running" if args["action"]=="start" else "exited",
                    "exit_code":0 if args["action"]=="status" else None, "log":"must never be returned",
                })
        srv=types.SimpleNamespace(project=PROFILE,hosts=HOSTS,repos=REPOS,endpoint="http://127.0.0.1:1/mcp",
                                  project_attempted=False,project_job=None,project_lock=threading.Lock())
        f=kit["dispatch"]
        with mock.patch.dict(kit["_inner"].__globals__,{"Client":Fake}):
            start=f(srv,"verify_lean",{})
            end=f(srv,"verify_lean",{})
        self.assertEqual(start["state"],"running")
        self.assertEqual(end,{"state":"exited","job":"j1234567890ab","revision":"a"*40,"exit_code":0})
        self.assertEqual(fakecalls[1],("space_job",{"action":"status","space":"fixture-worker","job":"j1234567890ab"}))
        self.assertEqual(fakecalls[0][1]["timeout"],900)
        self.assertEqual(fakecalls[0][0],"space_job")


class RemoteFixture(unittest.TestCase):
    def test_real_git_object_and_digest_pinned_file(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("CUA_FIXTURE_ROOT")) as d:
            base=pathlib.Path(d).resolve()
            repo=base/"repo"
            repo.mkdir()
            root=base/"receipts"
            root.mkdir(mode=0o700)
            def git(*args):
                return subprocess.check_output(["git","-c","user.name=Fixture","-c","user.email=fixture@example.invalid",
                                                "-c","commit.gpgsign=false",*args],cwd=repo,text=True,stderr=subprocess.DEVNULL)
            git("init","-q")
            (repo/"Proof.lean").write_text("def pinned : Nat := 1\n#check pinned\n")
            git("add","Proof.lean")
            git("commit","-qm","Fixture proof")
            commit=git("rev-parse","HEAD").strip()
            (repo/"Proof.lean").write_text("noncommitted mutation")
            def remote(op,spec):
                q=subprocess.run([sys.executable,"-I","-c",kit["REMOTE_HELPER"],op,str(repo),commit,str(root),json.dumps(spec)],
                                  check=True,timeout=12,text=True,capture_output=True)
                return json.loads(q.stdout)
            answer=remote("source",{"path":"Proof.lean","first_line":1,"last_line":2})
            self.assertEqual(answer["revision"],commit)
            self.assertIn("#check pinned",answer["text"])
            self.assertNotIn("noncommitted",answer["text"])
            a=root/"audit.txt"
            a.write_bytes(b"fixed validation receipt\n")
            a.chmod(0o600)
            digest=hashlib.sha256(a.read_bytes()).hexdigest()
            self.assertEqual(remote("artifact",{"path":"audit.txt","sha256":digest})["text"],"fixed validation receipt\n")
            self.assertEqual(remote("artifact",{"path":"audit.txt","sha256":"0"*64})["state"],"unavailable")
            # Use the real fixed helper and the real native-frame parser on
            # worst-case UTF-8, escaped quotes/backslashes, and control data.
            for sample in ("测"*4000, "\x00"*12000, ('"\\'*6000), "x"*12000, "🦜"*3000):
                data=sample.encode("utf-8")
                self.assertEqual(len(data),12000)
                (repo/"Proof.lean").write_bytes(data)
                git("add","Proof.lean"); git("commit","-qm","Boundary fixture")
                commit=git("rev-parse","HEAD").strip()
                a.write_bytes(data)
                for kind,spec in (("source",{"path":"Proof.lean","first_line":1,"last_line":1}),
                                  ("artifact",{"path":"audit.txt","sha256":hashlib.sha256(data).hexdigest()})):
                    proc=subprocess.run([sys.executable,"-I","-c",kit["REMOTE_HELPER"],kind,str(repo),commit,
                                         str(root),json.dumps(spec)],check=True,timeout=12,capture_output=True)
                    self.assertFalse(proc.stderr)
                    framed=proc.stdout+b"[exit 0]"
                    self.assertLessEqual(len(framed),16000)
                    row=kit["_find"]({"content":[{"text":framed.decode()}]},
                                     lambda x:x.get("probe")=="cua-project-v1",space_bash=True)
                    self.assertEqual(row["state"],"ok")
                    self.assertEqual(kit["_read_text"](row),sample)
                    if "\x00" in sample or sample.startswith('"'):
                        self.assertIn("text_b85",row)
            for bad in ({"text":"x","text_b85":"00"},{"text_b85":"é"},{"text_b85":"0"},
                        {"text":"x"*12001},{"text_b85":"0"*15001}):
                self.assertIsNone(kit["_read_text"](bad))
            (root/"alias").symlink_to(a)
            self.assertEqual(remote("artifact",{"path":"alias","sha256":digest})["state"],"unavailable")


if __name__ == "__main__":
    unittest.main()
