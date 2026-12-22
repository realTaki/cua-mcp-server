import base64, hashlib, http.server, importlib.util, json, os, sys, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch
from http.client import HTTPConnection

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import register_workbench_native_key as reg
spec=importlib.util.spec_from_file_location('keyweb_files',ROOT/'files/cua_files.py')
files=importlib.util.module_from_spec(spec);spec.loader.exec_module(files)
BASE="https://mcp.example.invalid"
RESOURCE, CALLBACK = BASE+"/mcp", BASE+"/workbench-key/callback"
AUTH_ENDPOINTS = {key: BASE+path for key,path in reg.NATIVE_ENDPOINTS.items()}
AS = {"issuer":BASE+"/", **AUTH_ENDPOINTS, "response_types_supported":["code"],
      "grant_types_supported":["authorization_code","refresh_token"],
      "code_challenge_methods_supported":["S256"],"token_endpoint_auth_methods_supported":["none"],
      "scopes_supported":["read:user"]}
PRM = {"resource":RESOURCE, "authorization_servers":[AS["issuer"]]}
PUBLIC = {"client_id":"public-fixture","resource":RESOURCE,"redirect_uri":CALLBACK,
          "issuer":AS["issuer"],"scope":"read:user",**AUTH_ENDPOINTS}

class Reg(unittest.TestCase):
    def wire(self, url, data, *, metadata=AS, protected=PRM, registration=None):
        if url==BASE+reg.PRM: return protected
        if url==BASE+reg.AS_METADATA: return metadata
        self.assertEqual(url,BASE+"/register")
        self.assertEqual(data["redirect_uris"],[CALLBACK])
        self.assertEqual(data["response_types"],["code"])
        self.assertEqual(data["grant_types"],["authorization_code"])
        self.assertEqual(data["token_endpoint_auth_method"],"none")
        self.assertEqual(data["application_type"],"web")
        self.assertEqual(data["scope"],"read:user")
        return dict(data,client_id="public-fixture") if registration is None else registration

    def test_public_client_idempotence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'pub';calls=[]
            def tx(u,o):
                calls.append((u,o))
                return self.wire(u,o)
            reg.provision(BASE,path,tx);reg.provision(BASE,path,tx)
            self.assertEqual(len(calls),5);self.assertEqual(path.stat().st_mode&0o777,0o600)
            self.assertEqual(json.loads(path.read_bytes()),PUBLIC)
            self.assertEqual([u for u,o in calls if o],[BASE+"/register"])

    def test_legacy_registration_is_not_reused_or_modified(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"pub"
            original=json.dumps({k:PUBLIC[k] for k in ["client_id","resource","redirect_uri"]})
            path.write_text(original);os.chmod(path,0o600)
            def tx(u,o):
                self.assertIsNone(o)
                return self.wire(u,o)
            with self.assertRaisesRegex(ValueError,"re-enroll"):reg.provision(BASE,path,tx)
            self.assertEqual(path.read_text(),original)

    def test_wrong_discovery_rejected_before_registration(self):
        for metadata,protected in [
            (dict(AS,registration_endpoint="https://other.example.invalid/register"),PRM),
            (dict(AS,registration_endpoint=BASE+"/.pomerium/mcp/register"),PRM),
            (dict(AS,token_endpoint=BASE+"/other-token"),PRM),
            (dict(AS,code_challenge_methods_supported="plain,S256"),PRM),
            (dict(AS,token_endpoint_auth_methods_supported=["client_secret_basic"]),PRM),
            (dict(AS,scopes_supported=["other:scope"]),PRM),
            (dict(AS,issuer=BASE),PRM),
            (AS,dict(PRM,resource=BASE+"/not-mcp")),
            (AS,dict(PRM,authorization_servers=[AS["issuer"],"https://other.example.invalid"])),
        ]:
            with self.subTest(metadata=metadata,protected=protected), tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"pub";calls=[]
                def tx(u,o):
                    calls.append((u,o))
                    return self.wire(u,o,metadata=metadata,protected=protected)
                with self.assertRaises(ValueError):reg.provision(BASE,path,tx)
                self.assertTrue(all(o is None for _,o in calls));self.assertFalse(path.exists())

    def test_registration_response_must_confirm_public_and_exact_callback(self):
        for registration in [
            {"client_id":"public","redirect_uris":[CALLBACK],"token_endpoint_auth_method":"client_secret_post"},
            {"client_id":"public","redirect_uris":[CALLBACK],"token_endpoint_auth_method":"none","client_secret":"fixture"},
            {"client_id":"public","redirect_uris":[BASE+"/other"],"token_endpoint_auth_method":"none"},
        ]:
            with self.subTest(registration=registration), tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"pub"
                with self.assertRaises(ValueError):
                    reg.provision(BASE,path,lambda u,o:self.wire(u,o,registration=registration))
                self.assertFalse(path.exists())

class Page(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.cfg=Path(self.temp.name)/'.config/cua-mcp-server/workbench-key-native-public-client.json';self.cfg.parent.mkdir(parents=True)
        self.patch=patch.object(Path,'home',return_value=Path(self.temp.name));self.patch.start();self.addCleanup(self.patch.stop)
        self.po=patch.object(files,'PUBLIC_ORIGIN',BASE);self.po.start();self.addCleanup(self.po.stop)
        native=patch.object(files,'NATIVE_KEY_PAGE',True);native.start();self.addCleanup(native.stop)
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
        legacy=self.cfg.with_name("workbench-key-public-client.json")
        legacy.write_text(json.dumps({k:PUBLIC[k] for k in ["client_id","resource","redirect_uri"]}))
        os.chmod(legacy,0o600)
        self.assertEqual(self.req('GET','/workbench-key/client.json')[0],503)
        self.cfg.write_text(json.dumps(PUBLIC));os.chmod(self.cfg,0o600)
        self.assertEqual(json.loads(self.req('GET','/workbench-key/client.json')[2]),PUBLIC)
        for invalid in [dict(PUBLIC,client_secret='FIXTURE'),dict(PUBLIC,token_endpoint=BASE+"/other")]:
            self.cfg.write_text(json.dumps(invalid));self.assertEqual(self.req('GET','/workbench-key/client.json')[0],503)
        self.cfg.write_text(json.dumps(PUBLIC));os.chmod(self.cfg,0o644);self.assertEqual(self.req('GET','/workbench-key/client.json')[0],503)

    def test_process_selected_assets_do_not_change_default_page(self):
        legacy = self.cfg.with_name("workbench-key-public-client.json")
        self.cfg.write_text(json.dumps(PUBLIC));os.chmod(self.cfg,0o600)
        old = {k:PUBLIC[k] for k in ["client_id","resource","redirect_uri"]}
        legacy.write_text(json.dumps(old));os.chmod(legacy,0o600)
        native_asset = (ROOT/"web/workbench-key-native/app.js").read_bytes()
        legacy_asset = (ROOT/"web/workbench-key/app.js").read_bytes()
        self.assertNotEqual(native_asset,legacy_asset)
        self.assertEqual(self.req('GET','/workbench-key/app.js')[2],native_asset)
        with patch.object(files,"NATIVE_KEY_PAGE",False):
            self.assertEqual(self.req('GET','/workbench-key/app.js')[2],legacy_asset)
            self.assertEqual(json.loads(self.req('GET','/workbench-key/client.json')[2]),old)
            self.assertEqual(self.req('GET','/workbench-key/callback?code=SYNTHETIC')[0],200)
        self.assertEqual(self.req('GET','/workbench-key/app.js')[2],native_asset)
if __name__=='__main__':unittest.main()
