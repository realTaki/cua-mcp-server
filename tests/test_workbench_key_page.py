import base64, hashlib, http.server, importlib.util, json, os, sys, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch
from http.client import HTTPConnection

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import register_workbench_key as reg
spec=importlib.util.spec_from_file_location('keyweb_files',ROOT/'files/cua_files.py')
files=importlib.util.module_from_spec(spec);spec.loader.exec_module(files)
BASE="https://mcp.example.invalid"
class Reg(unittest.TestCase):
    def test_public_client_idempotence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'pub';calls=[]
            def tx(u,o):
                calls.append((u,o))
                if not o:return {'issuer':BASE,'registration_endpoint':BASE+'/.pomerium/mcp/register','code_challenge_methods_supported':['S256'],'token_endpoint_auth_methods_supported':['none']}
                self.assertEqual(o['redirect_uris'],[BASE+'/workbench-key/callback']);self.assertEqual(o['grant_types'],['authorization_code']);return dict(o,client_id='public-test-client')
            reg.provision(BASE,path,tx);reg.provision(BASE,path,tx)
            self.assertEqual(len(calls),2);self.assertEqual(path.stat().st_mode&0o777,0o600)
            self.assertEqual(set(json.loads(path.read_bytes())),{'resource','redirect_uri','client_id'})
            with self.assertRaises(ValueError):reg.provision('https://other.example.invalid',path,tx)
    def test_foreign_reg_rejected_before_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'pub';calls=[]
            def tx(u,o):calls.append(u);return {'issuer':BASE,'registration_endpoint':'https://other.example.invalid/register'}
            with self.assertRaises(ValueError):reg.provision(BASE,path,tx)
            self.assertEqual(len(calls),1);self.assertFalse(path.exists())
class Page(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.cfg=Path(self.temp.name)/'.config/cua-mcp-server/workbench-key-public-client.json';self.cfg.parent.mkdir(parents=True)
        self.patch=patch.object(Path,'home',return_value=Path(self.temp.name));self.patch.start();self.addCleanup(self.patch.stop)
        self.po=patch.object(files,'PUBLIC_ORIGIN',BASE);self.po.start();self.addCleanup(self.po.stop)
        self.server=http.server.ThreadingHTTPServer(('127.0.0.1',0),files.H)
        self.t=threading.Thread(target=self.server.serve_forever,daemon=True);self.t.start()
    def tearDown(self):self.server.shutdown();self.server.server_close();self.t.join(1)
    def req(self,method,path):
        c=HTTPConnection('127.0.0.1',self.server.server_port,timeout=2);c.request(method,path);r=c.getresponse();h=dict(r.getheaders());b=r.read();s=r.status;c.close();return s,h,b
    def test_pages_never_reflect_callback_tokens(self):
        a,h,x=self.req('GET','/workbench-key/');b,hh,y=self.req('GET','/workbench-key/callback?state=FIXTURE_X&code=FIXTURE_C')
        self.assertEqual((a,b),(200,200));self.assertEqual(x,y);self.assertNotIn(b'FIXTURE',y)
        self.assertEqual(h['Cache-Control'],'no-store');self.assertEqual(h['Referrer-Policy'],'no-referrer');self.assertEqual(h['X-Frame-Options'],'DENY')
        self.assertIn("frame-ancestors 'none'",h['Content-Security-Policy']);self.assertNotIn("unsafe-inline",h['Content-Security-Policy'])
        _,_,js=self.req('GET','/workbench-key/app.js');self.assertIn(base64.b64encode(hashlib.sha256(js).digest()),x)
    def test_closed_asset_and_method_table(self):
        for m,p,expect in [('POST','/workbench-key/',405),('PUT','/workbench-key/app.js',405),('GET','/workbench-key/unknown',404),('GET','/workbench-key/client.json',503),('HEAD','/workbench-key/app.css',200)]:
            self.assertEqual(self.req(m,p)[0],expect)
    def test_public_metadata_owner_file_allowlist(self):
        d={'client_id':'public-fixture','resource':BASE+'/mcp','redirect_uri':BASE+'/workbench-key/callback'}
        self.cfg.write_text(json.dumps(d));os.chmod(self.cfg,0o600)
        self.assertEqual(json.loads(self.req('GET','/workbench-key/client.json')[2]),d)
        self.cfg.write_text(json.dumps(dict(d,client_secret='FIXTURE')));self.assertEqual(self.req('GET','/workbench-key/client.json')[0],503)
        self.cfg.write_text(json.dumps(d));os.chmod(self.cfg,0o644);self.assertEqual(self.req('GET','/workbench-key/client.json')[0],503)
if __name__=='__main__':unittest.main()
