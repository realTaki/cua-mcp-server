import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
import sys
import types

# Load real candidate source, inject a stub backend: tests never contact a real service.
stub = types.ModuleType("fastmcp")
stub.Client = None
source = (Path(__file__).resolve().parents[1] / "diagnostics" / "server.py").read_text(encoding="utf-8")
dummy = {"__name__": "diagnostics_test"}
with patch.dict(sys.modules, {"fastmcp": stub}):
    exec(compile(source, "diagnostics/server.py", "exec"), dummy)
globals().update({k: dummy[k] for k in ("allowed", "hashlib", "topology", "has_exact_hostname", "Handler")})

class DiagnosticsTests(unittest.TestCase):
 def test_realistic_auth_and_expiry(self):
  b="A"*43
  s={"sha256":hashlib.sha256(b.encode()).hexdigest(),"issued_at":1000,"expires_at":1900}
  h=Message(); h["Authorization"]="Bearer "+b
  with patch.dict(dummy,{"configured_json": lambda *a,**kw:s}):
   self.assertTrue(allowed(h,"unused",1001))
   self.assertFalse(allowed(h,"unused",1900))
   self.assertFalse(allowed(h,"unused",999))
   h2=Message();h2["Authorization"]="Bearer "+"B"*43
   self.assertFalse(allowed(h2,"unused",1001))
   self.assertFalse(allowed(Message(),"unused",1001))
   h["Authorization"]="Bearer "+b
   self.assertFalse(allowed(h,"unused",1001))
   h3=Message();h3["Authorization"]="Bearer "+b
   s["expires_at"]=1901
   self.assertFalse(allowed(h3,"unused",1001))
 def test_topology_allowlist_confines_endpoint(self):
  v={"native_mcp_url":"http://127.0.0.1:18000/mcp","hosts":{"primary":"example-primary"},"path":"/mcp/diagnostics"}
  with patch.dict(dummy,{"configured_json":lambda *a,**kw:v}):
   self.assertEqual(topology("unused")[2],"/mcp/diagnostics")
   for url in ("https://example.com/mcp","http://127.0.0.1:99999/mcp","http://127.0.0.1:18000/mcp?other=1","http://127.0.0.2:18000/mcp","http://127.0.0.1:18000"):
    with self.subTest(url=url):
     old=v["native_mcp_url"];v["native_mcp_url"]=url
     with self.assertRaises(ValueError):topology("unused")
     v["native_mcp_url"]=old
   for path in ("/mcp","/a//b","/../mcp","/a?b=1","/mcp/"):
    old=v["path"];v["path"]=path
    with self.assertRaises(ValueError):topology("unused")
    v["path"]=old
   v["hosts"]={"a":"same","b":"same"}
   with self.assertRaises(ValueError):topology("unused")
 def test_hostname_exactness(self):
  self.assertTrue(has_exact_hostname({"content":[{"text":"example-primary\n"}]},"example-primary"))
  self.assertFalse(has_exact_hostname({"content":[{"text":"example-primary-wrong"}]},"example-primary"))
  self.assertFalse(has_exact_hostname({"arbitrary":"example-primary"},"example-primary"))
 def test_hostname_only_from_good_stdout(self):
  host="example-primary"
  for text in (host+"\n[exit 0]",host+"\r\n[exit 0]\r\n"):
   self.assertTrue(has_exact_hostname({"content":[{"text":text}]},host))
  for text in (host+"\n[exit 1]","[stderr]\n"+host+"\n[exit 0]",
               host+"\n[signal 9]",host+"\nextra\n[exit 0]"):
   self.assertFalse(has_exact_hostname({"content":[{"text":text}],"data":host},host))
  for bad in ({"stdout":host,"exit_code":1},{"stdout":host,"stderr":"bad"},
              {"stdout":host,"signal":9},{"stdout":host,"exit_code":False}):
   self.assertFalse(has_exact_hostname(bad,host))
 def test_protocol_tools_and_no_unrestricted_dispatch(self):
  import io, json
  class Fake:
   route="/mcp/diagnostics"
   clock=staticmethod(lambda:1234)
   credential_path="unused"
  for method,params,code in [("initialize",{},None),("tools/list",{},None),("tools/call",{"name":"space_bash","arguments":{}},-32602),("tools/call",{"name":"ping","arguments":{"space":"elsewhere"}},-32602),("files/read",{},-32601),("tools/call",{"name":"ping"},None)]:
   h=object.__new__(Handler);h.server=Fake();h.path=h.server.route
   raw=json.dumps({"jsonrpc":"2.0","id":1,"method":method,"params":params}).encode()
   h.headers=Message();h.headers["Content-Length"]=str(len(raw));h.headers["Content-Type"]="application/json"
   h.rfile=io.BytesIO(raw)
   results=[];calls=[]
   h.reply=lambda c,b=None,**kwargs: results.append((c,b))
   def heartbeat(_srv,_now):calls.append(1);return {"hosts":[]}
   with patch.dict(dummy,{"allowed":lambda *a:True,"heartbeat":heartbeat}):h.do_POST()
   self.assertEqual(results[0][0],200)
   if code:self.assertEqual(results[0][1]["error"]["code"],code)
   if method=="tools/list":self.assertEqual([t["name"] for t in results[0][1]["result"]["tools"]],["ping"])
   self.assertEqual(len(calls),int(method=="tools/call" and code is None))
if __name__ == "__main__":
 unittest.main(verbosity=2)
