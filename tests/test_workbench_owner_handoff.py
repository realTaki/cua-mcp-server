import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import time
import unittest
from unittest.mock import patch

base=Path(__file__).resolve().parents[1]
m=runpy.run_path(str(base/"scripts/workbench_owner_handoff.py"))
issuer=runpy.run_path(str(base/"diagnostics/owner_credential.py"))
synth=b"cua_owner_v1_"+b"A"*43  # fixed public test vector, never issued to a service

class OwnerHandoff(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name).resolve();self.root=self.home/"settings";self.rt=self.home/"runtime"
        self.root.mkdir(mode=0o700);self.rt.mkdir(mode=0o700)
        self.g=[dict(profile="test1",resource="https://example.invalid/workbench-readonly/mcp",topology_sha256="7"*64)]
        self.put("grants.json",self.g);self.put("settings.json",{"days":3,"combined":False})
        self.calls=0
    def put(self,name,obj):
        p=self.root/name;p.write_text(json.dumps(obj));p.chmod(0o600)
    def issue(self,g,s,h,c):
        self.calls+=1
        with patch("secrets.token_urlsafe",return_value="A"*43),patch("secrets.token_hex",return_value="2"*32):
            issuer["issue"](s,h,json.loads(g.read_text()),c["days"],c["combined"])
    def runflow(self,ready=lambda x:True,copy=lambda secret:secret==synth,issue=None):
        return m["enroll"](self.root,self.rt,issue or self.issue,ready,copy)
    def test_confirmed_digest_only(self):
        cap=io.StringIO()
        with contextlib.redirect_stdout(cap),contextlib.redirect_stderr(cap):
            self.assertTrue(self.runflow())
        self.assertEqual(cap.getvalue(),"")
        p=self.root/m["STATE"];self.assertEqual(p.stat().st_mode&0o777,0o600)
        j=json.loads(p.read_text());self.assertEqual(j["grants"],self.g);self.assertEqual(j["digest"],hashlib.sha256(synth).hexdigest())
        self.assertFalse(any(synth in f.read_bytes() for f in self.home.rglob("*") if f.is_file()))
        self.assertEqual(list(self.rt.iterdir()),[])
    def test_cancel_before_issue(self):
        self.assertFalse(self.runflow(ready=lambda _:False));self.assertEqual(self.calls,0)
    def test_cancel_after_issue(self):
        self.assertFalse(self.runflow(copy=lambda _:False));self.assertEqual(self.calls,1)
        self.assertFalse((self.root/m["STATE"]).exists());self.assertEqual(list(self.rt.iterdir()),[])
    def test_duplicate_untouched(self):
        self.assertTrue(self.runflow());p=self.root/m["STATE"];old=p.read_bytes()
        with self.assertRaises(ValueError):self.runflow()
        self.assertEqual(self.calls,1);self.assertEqual(p.read_bytes(),old)
    def test_pending_refuses_to_issue(self):
        self.put(m["STATE"]+".pending",{"previous":"preserved"})
        with self.assertRaises(ValueError): self.runflow()
        self.assertEqual(self.calls,0)
    def test_bad_state_blocks_ui(self):
        def bad(g,s,h,c):
            self.issue(g,s,h,c);j=json.loads(s.read_text());j['digest']='0'*64;s.write_text(json.dumps(j))
        with self.assertRaises(ValueError):self.runflow(issue=bad,copy=lambda _:self.fail("bad token delivered"))
        self.assertEqual(list(self.rt.iterdir()),[])
    def test_unsafe_settings(self):
        (self.root/"settings.json").chmod(0o644)
        with self.assertRaises(ValueError):self.runflow()
    def test_config_cannot_broaden(self):
        self.put("settings.json",{"days":14,"combined":True})
        with self.assertRaises(ValueError):self.runflow()
    def test_secret_transport_not_argv(self):
        import subprocess
        with patch("subprocess.run",return_value=subprocess.CompletedProcess([],0,stdout=b"saved")) as run:
            result=m["osa"](m["COPY"],data=synth)
        argv=run.call_args.args[0];self.assertTrue(all(synth.decode() not in a for a in argv))
        self.assertEqual(run.call_args.kwargs["input"],synth);self.assertEqual(result,b"saved")

if __name__=="__main__":unittest.main()
