'use strict';
const {test}=require('node:test'), assert=require('node:assert/strict'),vm=require('node:vm'), fs=require('node:fs');
const {webcrypto}=require('node:crypto');
const source=fs.readFileSync(require('node:path').resolve(__dirname,'../web/workbench-key/app.js'),'utf8');
const O='https://mcp.example.invalid', CB=O+'/workbench-key/callback', KEY='cua.oauth.pkce.v1', token='synthetic.only.credential';
const catalog=['space_bash','list_spaces','space_write','computer_screenshot','call_more_tool','find_more_tools'];
async function run({cb=false,state='s',sState='s',foreign=false,without=false,issuer=O,expire=3600}={}){
 const ui={},storage=new Map(),calls=[],written=[],history=[],nav=[];
 const doc={visibilityState:'visible',getElementById(id){return ui[id]??={hidden:true,disabled:false,textContent:'',events:{},addEventListener(n,f){this.events[n]=f;}};}};
 const stored={state:sState,verifier:'v'.repeat(43),at:Date.now(),issuer:O,client:'pub'};
 if(cb)storage.set(KEY,JSON.stringify(stored));
 const loc={origin:O,protocol:'https:',search:cb?'?state='+state+'&code=fixture&iss='+encodeURIComponent(issuer):'',hash:'',pathname:cb?'/workbench-key/callback':'/workbench-key/',replace(x){nav.push(x);}};
 const meta={issuer:O,authorization_endpoint:O+'/.pomerium/mcp/authorize',token_endpoint:O+'/.pomerium/mcp/token',grant_types_supported:['authorization_code'],token_endpoint_auth_methods_supported:['none'],code_challenge_methods_supported:['S256']};
 const plain=(d)=>({ok:true,headers:new Headers({'Content-Type':'application/json'}),json:async()=>d});
 const f=async (url,init)=>{
  calls.push({url,init});assert.equal(init.credentials,'omit');assert.equal(init.redirect,'error');assert.equal(init.cache,'no-store');
  if(url.startsWith('/.well-known/oauth-protected'))return plain({resource:O+'/mcp',authorization_servers:[O]});
  if(url.startsWith('/.well-known/oauth-authorization'))return plain({...meta,...(foreign?{token_endpoint:'https://other.example.invalid/token'}:{})});
  if(url==='/workbench-key/client.json')return plain({client_id:'pub',redirect_uri:CB,resource:O+'/mcp'});
  if(url===meta.token_endpoint){assert.equal(init.method,'POST');assert.equal(init.body.get('code_verifier'),'v'.repeat(43));return plain({access_token:token,refresh_token:'not-retained',expires_in:expire,token_type:'Bearer'});}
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
 const r=await run();await r.ui.login.events.click();const u=new URL(r.nav[0]),s=JSON.parse(r.storage.get(KEY));assert.equal(u.searchParams.get('response_type'),'code');assert.equal(u.searchParams.get('code_challenge_method'),'S256');assert.equal(u.searchParams.get('resource'),O+'/mcp');assert.equal(u.searchParams.get('redirect_uri'),CB);assert.equal(s.verifier.length,43);assert.equal(u.searchParams.has('code_verifier'),false);});
test('authorized: resource really checked, no raw token in DOM/storage, user must click copy',async()=>{
 const r=await run({cb:true});assert.deepEqual(r.history,['/workbench-key/']);assert.equal(r.storage.size,0);assert.equal(r.ui.copy.hidden,false);assert(!JSON.stringify(r.ui).includes(token));assert(!JSON.stringify(r.ui).includes('not-retained'));assert.equal(r.written.length,0);assert.equal(r.calls.filter(x=>x.url===O+'/mcp').length,3);await r.ui.copy.events.click({isTrusted:false});assert.equal(r.written.length,0);await r.ui.copy.events.click({isTrusted:true});assert.deepEqual(r.written,[token]);});
for(const [label,args] of Object.entries({state:{sState:'wrong'},iss:{issuer:'https://wrong.example.invalid'},origin:{foreign:true},catalog:{without:true},expiry:{expire:0}}))test('fail closed: '+label,async()=>{
 const r=await run({cb:true,...args});assert.equal(r.ui.copy.hidden,true);assert.equal(r.storage.size,0);assert.equal(r.written.length,0);if(['state','iss','origin'].includes(label))assert(!r.calls.some(x=>x.url===O+'/.pomerium/mcp/token'));});
