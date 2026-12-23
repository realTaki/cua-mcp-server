/* Single-origin OAuth public client. Credentials never enter a URL, DOM, log or storage. */
(() => {
  'use strict';
  const O = location.origin, HOME = '/workbench-key/', CALLBACK = HOME + 'callback';
  const REDIRECT = O + CALLBACK, RESOURCE = O + '/mcp', KEY = 'cua.oauth.pkce.native.v1';
  const ENDPOINTS = ['authorization_endpoint','token_endpoint','registration_endpoint'];
  const SCOPE = 'read:user';
  const callback = location.pathname === CALLBACK;
  const q = new URLSearchParams(location.search);
  if (location.search || location.hash || callback) history.replaceState(null, '', HOME);
  const el = id => document.getElementById(id);
  const status = s => { el('status').textContent = s; };
  const fail = () => { throw new Error('Authorization did not pass verification.'); };
  let bearer = '', timer, expires;
  const wipe = () => { bearer = ''; clearTimeout(timer); el('copy').hidden = true; el('clear').hidden = true; el('receipt').textContent = ''; el('login').hidden = false; };
  addEventListener('pagehide', wipe);
  const one = (params, k) => params.getAll(k).length === 1 ? params.get(k) : null;
  const b64 = bytes => btoa(String.fromCharCode(...bytes)).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');
  const random = () => b64(crypto.getRandomValues(new Uint8Array(32)));
  const opts = {credentials:'omit', cache:'no-store', redirect:'error', referrerPolicy:'no-referrer'};
  async function getJson(path, init={}) {
    const r = await fetch(path,{...opts,signal:AbortSignal.timeout(20000),...init});
    if (!r.ok) fail();
    const d=await r.json(); if (!d || typeof d!=='object' || Array.isArray(d)) fail(); return d;
  }
  const same = v => {
    if(typeof v!=='string')return false;
    const u = new URL(v);
    return u.origin===O && u.protocol==='https:' && !u.username && !u.password
      && !u.search && !u.hash && u.href===v;
  };
  const supports = (o,k,v) => Array.isArray(o[k]) && o[k].includes(v);
  async function endpoints() {
    const p = await getJson('/.well-known/oauth-protected-resource/mcp');
    if(location.protocol!=='https:' || p.resource!==RESOURCE || !Array.isArray(p.authorization_servers)
        || p.authorization_servers.length!==1 || ![O,O+'/'].includes(p.authorization_servers[0])) fail();
    const issuer = p.authorization_servers[0];
    // RFC 8414 metadata for this deployment's approved root issuer.
    const [a,c] = await Promise.all([getJson(new URL('/.well-known/oauth-authorization-server',issuer).href),getJson(HOME+'client.json')]);
    if(a.issuer!==issuer || c.issuer!==issuer || !supports(a,'response_types_supported','code')
        || !supports(a,'grant_types_supported','authorization_code') || !supports(a,'code_challenge_methods_supported','S256')
        || !supports(a,'token_endpoint_auth_methods_supported','none') || !supports(a,'scopes_supported',SCOPE)
        || c.redirect_uri!==REDIRECT || c.resource!==RESOURCE || c.scope!==SCOPE
        || typeof c.client_id!=='string' || !/^[A-Za-z0-9._~:-]{1,8192}$/.test(c.client_id)
        || ENDPOINTS.some(k=>!same(a[k]) || new URL(a[k]).pathname==='/' || c[k]!==a[k])
        || new Set(ENDPOINTS.map(k=>a[k])).size!==ENDPOINTS.length) fail();
    return {a,c,binding:JSON.stringify([issuer,c.client_id,...ENDPOINTS.map(k=>a[k]),SCOPE,a.authorization_response_iss_parameter_supported===true])};
  }
  async function start() {
    el('login').disabled=true; status('Opening your CUA sign-in…');
    try {
      const {a,c,binding}=await endpoints(), state=random(), verifier=random();
      const challenge=b64(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(verifier))));
      sessionStorage.setItem(KEY,JSON.stringify({state,verifier,binding,issuer:a.issuer,at:Date.now()}));
      const u=new URL(a.authorization_endpoint);
      u.search=new URLSearchParams({response_type:'code',client_id:c.client_id,redirect_uri:REDIRECT,resource:RESOURCE,scope:SCOPE,state,code_challenge:challenge,code_challenge_method:'S256'});
      location.replace(u.toString());
    } catch {sessionStorage.removeItem(KEY);status('Sign-in could not start. Check the gateway configuration and try again.');el('login').disabled=false;}
  }
  async function rpc(key, method, id, params, sid, version) {
    const body={jsonrpc:'2.0',method}; if(id!==null)body.id=id; if(params)body.params=params;
    const headers={'Content-Type':'application/json',Accept:'application/json, text/event-stream',Authorization:'Bearer '+key};
    if(sid)headers['MCP-Session-Id']=sid;if(version)headers['MCP-Protocol-Version']=version;
    const r=await fetch(RESOURCE,{...opts,method:'POST',headers,body:JSON.stringify(body),signal:AbortSignal.timeout(30000)});
    if(!r.ok)fail();if(id===null){if(r.body)await r.body.cancel();return {};}
    let msg;
    if((r.headers.get('Content-Type')||'').includes('text/event-stream')){
      const reader=r.body.getReader(),dec=new TextDecoder();let buf='',bytes=0;
      try {
        while(!msg) {
          const {value,done}=await reader.read();if(done)break;bytes+=value.byteLength;if(bytes>1048576)fail();buf+=dec.decode(value,{stream:true});
          let e;while((e=buf.indexOf('\n'))!==-1){const line=buf.slice(0,e).trimEnd();buf=buf.slice(e+1);if(!line.startsWith('data:'))continue;const x=JSON.parse(line.slice(5).trim());if(x.id===id){msg=x;break;}}
        }
      }finally{await reader.cancel();}
    }else msg=await r.json();
    if(!msg || msg.id!==id || msg.error || !msg.result)fail();return {result:msg.result,sid:r.headers.get('Mcp-Session-Id')||sid};
  }
  async function finish() {
    const raw=sessionStorage.getItem(KEY);sessionStorage.removeItem(KEY);
    const s=raw?JSON.parse(raw):null, now=Date.now();
    if(!s || !/^[a-zA-Z0-9_-]{43}$/.test(s.verifier) || !s.state || one(q,'state')!==s.state || !Number.isFinite(s.at) || now<s.at || now-s.at>600000
        || q.has('error') || !one(q,'code') || (q.has('iss') && one(q,'iss')!==s.issuer)) fail();
    const {a,c,binding}=await endpoints();
    if(s.issuer!==a.issuer || s.binding!==binding
        || (a.authorization_response_iss_parameter_supported===true && one(q,'iss')!==a.issuer))fail();
    const d=await getJson(a.token_endpoint,{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams({grant_type:'authorization_code',client_id:c.client_id,redirect_uri:REDIRECT,code:one(q,'code'),code_verifier:s.verifier,resource:RESOURCE})});
    const token=d.access_token, ttl=d.expires_in;
    delete d.refresh_token;delete d.access_token;
    if(typeof token!=='string' || !/^[!-~]{12,32768}$/.test(token) || typeof d.token_type!=='string'||d.token_type.toLowerCase()!=='bearer'||!Number.isSafeInteger(ttl)||ttl<=0||ttl>315576000)fail();
    const init=await rpc(token,'initialize',1,{protocolVersion:'2025-03-26',capabilities:{},clientInfo:{name:'CUA Workbench key page',version:'1'}});
    const version=init.result.protocolVersion;if(!init.result.serverInfo||typeof version!=='string')fail();
    await rpc(token,'notifications/initialized',null,null,init.sid,version);
    const listed=await rpc(token,'tools/list',2,null,init.sid,version);
    const names=new Set(listed.result.tools?.map(t=>t.name));
    if(!['list_spaces','space_bash','space_write','computer_screenshot','find_more_tools','call_more_tool'].every(n=>names.has(n)))fail();
    expires=now+ttl*1000;bearer=token;
    el('login').hidden=true;el('copy').hidden=false;el('clear').hidden=false;
    status('Authorized / 已授权。The general MCP gateway accepted this key.');
    el('receipt').textContent=names.size+' tools listed · Expires '+new Date(expires).toISOString().replace('T',' ').replace('.000Z',' UTC')+' · Copy within 5 minutes.';
    timer=setTimeout(()=>{wipe();status('This page cleared its copy. Sign in again when needed.');},Math.min(300000,ttl*1000));
  }
  el('copy').addEventListener('click',async ev=>{
    if(!ev.isTrusted||!bearer||Date.now()>=expires||document.visibilityState!=='visible')return;
    try {await navigator.clipboard.writeText(bearer);status('Copied / 已复制。Paste into the intended Workbench credential’s masked Value, then clear your clipboard.');}
    catch {status('Your browser did not permit copying. Allow clipboard access for this page and try again.');}
  });
  el('clear').addEventListener('click',()=>{wipe();status('This page cleared its copy.');});
  el('login').addEventListener('click',start);
  if(callback){el('login').disabled=true;status('Verifying the authorization and gateway tools…');finish().catch(()=>{wipe();status('Sign-in was cancelled, expired, or was not authorized for this gateway. Start again.');}).finally(()=>{el('login').disabled=false;});}
})();
