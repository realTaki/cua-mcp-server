'use strict';
const {test}=require('node:test'), assert=require('node:assert/strict'),vm=require('node:vm'), fs=require('node:fs');
const {webcrypto}=require('node:crypto');
const source=fs.readFileSync(require('node:path').resolve(__dirname,'../web/workbench-key-native/app.js'),'utf8');
const O='https://mcp.example.invalid', ISS=O+'/', CB=O+'/workbench-key/callback', KEY='cua.oauth.pkce.native.v1', token='synthetic.only.credential';
const E = {authorization_endpoint:O+'/authorize', token_endpoint:O+'/token', registration_endpoint:O+'/register'};
const MD = {issuer:ISS,...E,response_types_supported:['code'],grant_types_supported:['authorization_code'],
 token_endpoint_auth_methods_supported:['none'],code_challenge_methods_supported:['S256'],authorization_response_iss_parameter_supported:true,scopes_supported:['read:user']};
const CONF = {issuer:ISS,...E,client_id:'pub',redirect_uri:CB,resource:O+'/mcp',scope:'read:user'};
const BINDING = JSON.stringify([ISS,CONF.client_id,...Object.values(E),'read:user',true]);
const catalog=['space_bash','list_spaces','space_write','computer_screenshot','call_more_tool','find_more_tools'];
async function run({cb=false,state='s',sState='s',without=false,issuer=ISS,expire=3600,
 prm={},as={},conf={},legacy=false,bind=BINDING,duplicateIss=false}={}){
 const ui={},storage=new Map(),calls=[],written=[],history=[],nav=[];
 const doc={visibilityState:'visible',getElementById(id){return ui[id]??={hidden:true,disabled:false,textContent:'',events:{},addEventListener(n,f){this.events[n]=f;}};}};
 const stored={state:sState,verifier:'v'.repeat(43),at:Date.now(),issuer:ISS,binding:bind};
 if(cb)storage.set(KEY,JSON.stringify(stored));
 const qs=new URLSearchParams({state,code:'fixture'});if(issuer!==null)qs.append('iss',issuer);
 if(duplicateIss)qs.append('iss',ISS);
 const loc={origin:O,protocol:'https:',search:cb?'?'+qs.toString():'',hash:'',pathname:cb?'/workbench-key/callback':'/workbench-key/',replace(x){nav.push(x);}};
 const plain=(d)=>({ok:true,headers:new Headers({'Content-Type':'application/json'}),json:async()=>d});
 const f=async (url,init)=>{
  calls.push({url,init});assert.equal(init.credentials,'omit');assert.equal(init.redirect,'error');assert.equal(init.cache,'no-store');
  if(url==='/.well-known/oauth-protected-resource/mcp')return plain({resource:O+'/mcp',authorization_servers:[ISS],...prm});
  if(url===O+'/.well-known/oauth-authorization-server')return plain({...MD,...as});
  if(url==='/workbench-key/client.json')return plain(legacy?{client_id:'pub',redirect_uri:CB,resource:O+'/mcp'}:{...CONF,...conf});
  if(url===E.token_endpoint){
    assert.equal(init.method,'POST');assert.equal(init.body.get('code_verifier'),'v'.repeat(43));
    assert.equal(init.body.get('client_id'),CONF.client_id);assert.equal(init.body.get('redirect_uri'),CB);
    assert.equal(init.body.get('resource'),O+'/mcp');assert.equal(init.body.has('client_secret'),false);
    return plain({access_token:token,refresh_token:'not-retained',expires_in:expire,token_type:'Bearer'});
  }
  assert.equal(url,O+'/mcp');assert.equal(init.headers.Authorization,'Bearer '+token);
  const m=JSON.parse(init.body);
  if(m.method==='notifications/initialized')return {ok:true};
  return plain({jsonrpc:'2.0',id:m.id,result:m.method==='initialize'?{protocolVersion:'2025-03-26',serverInfo:{name:'fixture'}}:{tools:(without?['ping','repo_status']:catalog).map(name=>({name}))}});
 };
 const ctx={location:loc,history:{replaceState(a,b,x){history.push(x);}},document:doc,navigator:{clipboard:{writeText:async x=>written.push(x)}},
  sessionStorage:{setItem:(k,v)=>storage.set(k,v),getItem:k=>storage.get(k),removeItem:k=>storage.delete(k)},addEventListener(){},crypto:webcrypto,
  TextEncoder,TextDecoder,URL,URLSearchParams,AbortSignal,btoa,Date,fetch:f,setTimeout:()=>1,clearTimeout:()=>{}};
 vm.runInNewContext(source,ctx);for(let i=0;i<4;i++)await new Promise(r=>setImmediate(r));return {ui,storage,calls,written,history,nav};
}
test('login uses authorization code/S256, stores only transient PKCE fields',async()=>{
 const r=await run();await r.ui.login.events.click();const u=new URL(r.nav[0]),s=JSON.parse(r.storage.get(KEY));
 assert.equal(u.origin+u.pathname,E.authorization_endpoint);assert.equal(s.binding,BINDING);
 assert.equal(u.searchParams.get('scope'),'read:user');assert.equal(u.searchParams.get('response_type'),'code');assert.equal(u.searchParams.get('code_challenge_method'),'S256');assert.equal(u.searchParams.get('resource'),O+'/mcp');assert.equal(u.searchParams.get('redirect_uri'),CB);assert.equal(s.verifier.length,43);assert.equal(u.searchParams.has('code_verifier'),false);});
test('authorized: resource really checked, no raw token in DOM/storage, user must click copy',async()=>{
 const r=await run({cb:true});assert.deepEqual(r.history,['/workbench-key/']);assert.equal(r.storage.size,0);assert.equal(r.ui.copy.hidden,false);assert(!JSON.stringify(r.ui).includes(token));assert(!JSON.stringify(r.ui).includes('not-retained'));assert.equal(r.written.length,0);assert.equal(r.calls.filter(x=>x.url===O+'/mcp').length,3);await r.ui.copy.events.click({isTrusted:false});assert.equal(r.written.length,0);await r.ui.copy.events.click({isTrusted:true});assert.deepEqual(r.written,[token]);});
for(const [label,args] of Object.entries({
 state:{sState:'wrong'}, wrongIssuer:{issuer:'https://wrong.example.invalid'}, alteredIssuer:{issuer:O},
 missingIssuer:{issuer:null}, duplicateIssuer:{duplicateIss:true},
 foreignToken:{as:{token_endpoint:'https://other.example.invalid/token'}},
 differentToken:{as:{token_endpoint:O+'/different-token'}},
 differentRegistration:{as:{registration_endpoint:O+'/.pomerium/mcp/register'}},
 wrongResource:{prm:{resource:O+'/not-mcp'}}, multipleIssuers:{prm:{authorization_servers:[ISS,'https://other.example.invalid']}},
 notPublic:{as:{token_endpoint_auth_methods_supported:['client_secret_basic']}},
 wrongScope:{as:{scopes_supported:['other:scope']}}, staleScope:{conf:{scope:'other:scope'}},
 staleClient:{legacy:true}, changedBinding:{bind:'old-issuer-registration'},
 catalog:{without:true}, expiry:{expire:0}
}))test('fail closed: '+label,async()=>{
 const r=await run({cb:true,...args});assert.equal(r.ui.copy.hidden,true);assert.equal(r.storage.size,0);assert.equal(r.written.length,0);
 if(!['catalog','expiry'].includes(label))assert(!r.calls.some(x=>x.url===E.token_endpoint));});
