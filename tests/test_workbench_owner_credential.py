"""Fixed-scope owner enrollment and real MCP HTTP handler tests; no network or real credentials."""
import hashlib
from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import threading
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

if "_SOURCES" not in globals():
    _base = Path(__file__).resolve().parents[1] / "diagnostics"
    _SOURCES = {n: _base / n for n in ("owner_credential.py","server.py","project_tools.py")}
G=runpy.run_path(str(_SOURCES["owner_credential.py"]))
fake=ModuleType("fastmcp")
fake.Client=None
with patch.dict(sys.modules,{"fastmcp":fake}):
    S=runpy.run_path(str(_SOURCES["server.py"]))
    P=runpy.run_path(str(_SOURCES["project_tools.py"]))

TEST = dict(profile="test1",resource="https://lab.example.invalid/workbench-readonly/mcp",topology_sha256="a"*64)
TEN = dict(profile="ten",resource="https://lab.example.invalid/workbench-ten/mcp",topology_sha256="b"*64)
NOW = 1700000000

def headers(token):
    h=Message()
    if token is not None: h["Authorization"]="Bearer "+token
    return h

class Wire:
    def __init__(self,body): self.input=BytesIO(body); self.output=bytearray()
    def settimeout(self,_): pass
    def makefile(self,mode,*_):
        assert mode=="rb"
        return self.input
    def sendall(self,data): self.output.extend(data)

class OwnerGrant(unittest.TestCase):
    def setUp(self):
        self.root=tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.dir=Path(self.root.name)
        self.state=self.dir/G["STATE_NAME"]
        self.handoff=self.dir/"test-only-delivery"
        self.old=self.dir/"legacy.json"

    def issue(self,grants=None,days=14,both=False):
        key,exp=G["issue"](self.state,self.handoff,grants or [TEST],days,both,now=NOW)
        token=self.handoff.read_text().strip()
        self.assertNotIn(token,self.state.read_text())
        self.assertEqual(self.handoff.stat().st_mode & 0o777,0o600)
        return key,exp,token

    def auth(self,token,binding=TEST,t=NOW+1):
        return G["authorize"](headers(token),self.state,binding,t)

    def test_fresh_issuance_and_hard_expiry(self):
        key,exp,token=self.issue()
        self.assertEqual(exp-NOW,14*86400)
        self.assertEqual(self.auth(token),{"repo_status"})
        self.assertIsNone(self.auth(token,t=NOW-1))
        self.assertIsNone(self.auth(token,t=exp))
        wrong=token[:-1]+("Q" if token[-1]!="Q" else "Z")
        self.assertIsNone(self.auth(wrong))
        self.assertIsNone(self.auth(None))
        self.assertIsNone(self.auth(token,TEN))
        self.assertIsNone(self.auth(token,{**TEST,"topology_sha256":"c"*64}))
        self.assertIsNone(self.auth(token,{**TEST,"resource":TEST["resource"].replace("lab.","other.")}))
        h=headers(token); h["Authorization"]="Bearer "+token
        self.assertIsNone(G["authorize"](h,self.state,TEST,NOW+1))
        with self.assertRaises(ValueError): self.issue()

    def test_duration_and_schema(self):
        for days in (0,31,True):
            with self.subTest(days=days), self.assertRaises(ValueError): self.issue(days=days)
        _,_,token=self.issue(days=30)
        for mut in ({"issued_at":False},{"expires_at":NOW+31*86400},{"digest":"0"*64},
                    {"grants":[{**TEST,"arbitrary_tool":"space_bash"}]},{"combined_owner_grant":True}):
            state=json.loads(self.state.read_text()); self.state.write_text(json.dumps({**state,**mut}))
            self.assertIsNone(self.auth(token)); self.state.write_text(json.dumps(state))

    def test_combined_policy_is_explicit(self):
        with self.assertRaises(ValueError): self.issue([TEST,TEN],both=False)
        with self.assertRaises(ValueError): self.issue([TEST],both=True)
        for g in ({**TEN,"profile":"general"},{**TEN,"resource":TEST["resource"]},
                  {**TEN,"resource":TEN["resource"]+"?x=1"},{**TEN,"resource":TEN["resource"].replace("https:","http:")}):
            with self.subTest(grant=g), self.assertRaises(ValueError): self.issue([g])
        with self.assertRaises(ValueError):
            self.issue([TEST,{**TEN,"resource":TEN["resource"].replace("lab.","other.")}],both=True)
        _,_,token=self.issue([TEST,TEN],both=True)
        self.assertEqual(self.auth(token),{"repo_status"})
        self.assertEqual(len(self.auth(token,TEN)),6)
        self.assertNotIn("space_bash",self.auth(token,TEN))

    def test_revocation_is_immediate_and_id_guarded(self):
        key,_,token=self.issue()
        with self.assertRaises(ValueError): G["revoke"](self.state,"0"*32)
        self.assertEqual(self.auth(token),{"repo_status"})
        G["revoke"](self.state,key)
        self.assertIsNone(self.auth(token))
        self.handoff.unlink()
        new,_,replacement=self.issue()
        self.assertNotEqual(new,key); self.assertNotEqual(token,replacement)
        self.assertIsNone(self.auth(token))
        self.assertEqual(self.auth(replacement),{"repo_status"})

    def test_permissions_and_links(self):
        _,_,token=self.issue()
        os.chmod(self.state,0o644); self.assertIsNone(self.auth(token))
        os.chmod(self.state,0o600)
        os.link(self.state,self.dir/"alias"); self.assertIsNone(self.auth(token))
        (self.dir/"alias").unlink()
        self.state.rename(self.dir/"original"); self.state.symlink_to(self.dir/"original")
        self.assertIsNone(self.auth(token))

    def request(self, token, method, params=None, *, binding=TEST, legacy=False, request_path=None):
        owner=lambda h,n:G["authorize"](h,self.state,binding,n)
        project=None if binding==TEST else dict(audience=TEN["resource"],sources={"proof":{}},artifacts={"receipt":{}},candidate={"name":"bounded-example"})
        path=G["ROLES"][binding["profile"]][0]
        srv=SimpleNamespace(route=path,project=project,project_kit=P,owner_auth=None if legacy else owner,
                            credential_path=self.old,clock=lambda:NOW+1,repos={1:1},
                            repo_lock=threading.Lock(),repo_cache=(NOW,{"repositories":[{"state":"ok"}]}))
        obj=dict(jsonrpc="2.0",id=1,method=method)
        if params is not None:obj["params"]=params
        payload=json.dumps(obj).encode()
        header=f"POST {request_path or path} HTTP/1.1\r\nHost: unrelated.example.invalid\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n"
        if token:header+="Authorization: Bearer "+token+"\r\n"
        wire=Wire(header.encode()+b"\r\n"+payload)
        S["Handler"](wire,("127.0.0.1",1234),srv)
        hdr,body=bytes(wire.output).split(b"\r\n\r\n",1)
        return int(hdr.split()[1]),json.loads(body) if body else {}

    def test_test1_real_handler_scope(self):
        _,_,token=self.issue()
        for method,params in (("initialize",{"protocolVersion":"2025-06-18"}),("tools/list",{})):
            status,response=self.request(token,method,params)
            self.assertEqual(status,200)
            if method=="tools/list":self.assertEqual([x["name"] for x in response["result"]["tools"]],["repo_status"])
        st,response=self.request(token,"tools/call",{"name":"repo_status","arguments":{}})
        self.assertEqual(response["result"]["structuredContent"]["repositories"][0]["state"],"ok")
        for name in ("ping","space_bash","read_project_source","verify_lean",[]):
            _,response=self.request(token,"tools/call",{"name":name,"arguments":{}})
            self.assertIn("error",response)
        for method in ("ping","prompts/list"):
            self.assertIn("error",self.request(token,method)[1])
        self.assertEqual(self.request(None,"tools/list")[0],401)
        self.assertEqual(self.request(token,"tools/list",binding=TEN)[0],401)
        self.assertEqual(self.request(token,"tools/list",request_path="/mcp")[0],404)

    def test_ten_catalog_and_fixed_args(self):
        _,_,token=self.issue([TEN])
        st,r=self.request(token,"tools/list",binding=TEN)
        self.assertEqual(st,200)
        self.assertEqual({t["name"] for t in r["result"]["tools"]},G["ROLES"]["ten"][1])
        for name,args in (("space_bash",{}),("read_project_source",{"name":"unregistered"}),
                          ("read_project_source",{"path":"/arbitrary"}),("verify_lean",{"cmd":"foo"})):
            _,r=self.request(token,"tools/call",{"name":name,"arguments":args},binding=TEN)
            self.assertIn("error",r)
        self.assertEqual(self.request(token,"tools/list",binding=TEST)[0],401)

    def test_legacy_keeps_original_window_and_catalog(self):
        legacy="A"*48
        self.old.write_text(json.dumps(dict(sha256=hashlib.sha256(legacy.encode()).hexdigest(),issued_at=NOW,expires_at=NOW+900)))
        self.old.chmod(0o600)
        for disabled in (True,False):
            _,r=self.request(legacy,"tools/list",legacy=disabled)
            self.assertEqual([x["name"] for x in r["result"]["tools"]],["ping","repo_status"])
        before=self.old.read_bytes()
        self.issue()
        self.assertEqual(self.old.read_bytes(),before)
        s=json.loads(before);s["expires_at"]=NOW;self.old.write_text(json.dumps(s))
        self.assertEqual(self.request(legacy,"tools/list")[0],401)

    def test_flag_pair_and_real_topology_binding(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from unittest.mock import MagicMock
        topo=self.dir/"topology.json"
        topo.write_text(json.dumps({
            "native_mcp_url":"http://127.0.0.1:18000/mcp","path":"/workbench-readonly/mcp",
            "hosts":{"a":"one","b":"two"},"repositories":{"a":{"label":"one","path":"/srv/one"},
                                                          "b":{"label":"two","path":"/srv/two"}}}))
        topo.chmod(0o600)
        binding={**TEST,"topology_sha256":hashlib.sha256(topo.read_bytes()).hexdigest()}
        _,_,key=self.issue([binding])
        args=["diag","--listen-port","18000","--credential-state",str(self.old),"--topology",str(topo)]
        real_runpy=runpy.run_path
        def load(path,*a,**kw):
            if Path(path).name=="owner_credential.py": return G
            return real_runpy(path,*a,**kw)
        mock=MagicMock()
        with patch.dict(S["main"].__globals__,{"Server":mock}),patch.object(runpy,"run_path",load):
            with patch.object(sys,"argv",args):
                S["main"]()
                self.assertIsNone(mock.call_args.kwargs["owner_auth"])
            with patch.object(sys,"argv",args+["--owner-resource",binding["resource"]]),redirect_stderr(StringIO()),self.assertRaises(SystemExit):
                S["main"]()
            both=args+["--owner-resource",binding["resource"],"--owner-credential-state",str(self.state)]
            with patch.object(sys,"argv",both):
                S["main"]()
                guard=mock.call_args.kwargs["owner_auth"]
                self.assertEqual(guard(headers(key),NOW+1),{"repo_status"})
                t=json.loads(topo.read_text());t["repositories"]["a"]["path"]="/srv/different";topo.write_text(json.dumps(t))
                S["main"]()
                self.assertIsNone(mock.call_args.kwargs["owner_auth"](headers(key),NOW+1))
            with patch.object(sys,"argv",args+["--owner-resource",TEN["resource"],"--owner-credential-state",str(self.state)]),self.assertRaises(ValueError):
                S["main"]()
