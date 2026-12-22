#!/usr/bin/env python3
"""Owner-operated, Mac-only native handoff for the private CSW vault field."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

DEFAULT_ROOT = Path.home() / ".config/cua-mcp/csw-owner-enrollment"
STATE = "csw-owner-credential.json"
TOKEN = re.compile(rb"cua_owner_v1_[A-Za-z0-9_-]{43}")
HEX = re.compile(r"[a-f0-9]{64}")
POLICY = {"test1": "/workbench-readonly/mcp", "ten": "/workbench-ten/mcp"}

# Open the UI before putting a value on the pasteboard. Its local-only option
# prevents Universal Clipboard sync; local clipboard readers remain trusted.
DIALOG = r"""
function run(argv) {
  var app=Application.currentApplication(); app.includeStandardAdditions=true;
  try {
    var r=app.displayDialog(argv[0], {buttons:["Cancel","Continue"],defaultButton:"Continue",cancelButton:"Cancel"});
    return r.buttonReturned==="Continue" ? "ready" : "cancelled";
  } catch (_) {return "cancelled"}
}
"""
COPY = r"""
ObjC.import('AppKit');
function run() {
  var app=Application.currentApplication(); app.includeStandardAdditions=true;
  var data=$.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
  var value=$.NSString.alloc.initWithDataEncoding(data,$.NSUTF8StringEncoding);
  var pb=$.NSPasteboard.generalPasteboard, count=null;
  try {
    pb.prepareForNewContentsWithOptions($.NSPasteboardContentsCurrentHostOnly);
    count=pb.changeCount;
    if (!pb.setStringForType(value,$.NSPasteboardTypeString)) return 'error';
    count=pb.changeCount;
    var r=app.displayDialog("Paste once into the Workbench credential's masked token field on THIS Mac, then Save. Click Saved only after Workbench confirms. Clipboard expires in 90 seconds.",{buttons:["Cancel","Saved"],defaultButton:"Saved",cancelButton:"Cancel",givingUpAfter:90});
    return !r.gaveUp && r.buttonReturned==="Saved" ? "saved" : "cancelled";
  } catch (_) {return 'cancelled'}
  finally {if(count!==null && pb.changeCount===count) pb.clearContents;}
}
"""

def private_dir(p):
    s=p.lstat()
    if p.resolve(strict=True)!=p or not stat.S_ISDIR(s.st_mode) or s.st_uid!=os.geteuid() or stat.S_IMODE(s.st_mode)!=0o700:
        raise ValueError("Private directory must be owner-only and not a symlink.")
    return p

def private_read(p, maximum=8192):
    private_dir(p.parent)
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as f:
        s=os.fstat(fd)
        if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_nlink!=1 or stat.S_IMODE(s.st_mode) not in (0o400,0o600) or s.st_size>maximum:
            raise ValueError("Unsafe input file.")
        data=f.read(maximum+1)
        if len(data)>maximum: raise ValueError("Input too large.")
        return data

def conf(root):
    private_dir(root)
    raw=json.loads(private_read(root/"grants.json"))
    cfg=json.loads(private_read(root/"settings.json"))
    if type(cfg)!=dict or set(cfg)!={"days","combined"} or type(cfg["days"])!=int or not 1<=cfg["days"]<=30 or type(cfg["combined"])!=bool:
        raise ValueError("Invalid operator settings.")
    if not isinstance(raw,list) or len(raw)!=(2 if cfg["combined"] else 1):
        raise ValueError("Scope must be approved.")
    roles=set();origins=set()
    for g in raw:
        if type(g)!=dict or set(g)!={"profile","resource","topology_sha256"} or g["profile"] not in POLICY or g["profile"] in roles or not HEX.fullmatch(g["topology_sha256"]):
            raise ValueError("Invalid grant.")
        u=urlsplit(g["resource"])
        if u.scheme!="https" or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?",u.netloc) or g["resource"]!="https://"+u.netloc+POLICY[g["profile"]]:
            raise ValueError("Invalid resource.")
        roles.add(g["profile"]);origins.add(u.netloc)
    if len(origins)!=1: raise ValueError("Expected one resource origin.")
    return cfg,raw

def osa(script,args=(),data=None):
    p=subprocess.run(["/usr/bin/osascript","-l","JavaScript","-e",script,*args],
                     input=data or b"",stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=125)
    if p.returncode: raise ValueError("Local handoff did not complete.")
    return p.stdout.strip()

def new_state(path, data):
    fd=os.open(path,os.O_WRONLY|os.O_NOFOLLOW|os.O_CREAT|os.O_EXCL,0o600)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(data);f.flush();os.fsync(f.fileno())
    except BaseException:
        path.unlink(missing_ok=True);raise

def enroll(root,runtime,issue,ready,copy):
    cfg,grants=conf(root);private_dir(runtime)
    out=root/STATE
    if os.path.lexists(out) or os.path.lexists(root/(STATE+".pending")):raise ValueError("An owner verifier already awaits installation or rotation.")
    resources="\n".join(g["resource"] for g in grants)
    msg=("Prepare the masked Bearer token field in your signed-in Workbench Credentials page on this Mac. "
         "Pause clipboard history or screen sharing. The next step replaces your clipboard with a local-only value for 90 seconds.\n\n"
         +resources+"\nLifetime: "+str(cfg["days"])+" days. Continue only for the approved scope.")
    if not ready(msg): return False
    with tempfile.TemporaryDirectory(prefix="csw-owner-",dir=runtime) as temp:
        td=private_dir(Path(temp)); handoff=td/"handoff"; record=td/STATE
        issue(root/"grants.json",record,handoff,cfg)
        buf=private_read(handoff,128);t=buf.removesuffix(b"\n")
        raw=private_read(record);s=json.loads(raw)
        if (not TOKEN.fullmatch(t) or set(s)!={"schema","key_id","digest","issued_at","expires_at","combined_owner_grant","grants"}
                or s['schema']!="cua-owner-grant-v1" or not re.fullmatch(r'[0-9a-f]{32}',s['key_id'])
                or not hmac.compare_digest(hashlib.sha256(t).hexdigest(),s['digest'])
                or s['grants']!=grants or s['combined_owner_grant'] is not cfg['combined']
                or type(s['issued_at'])!=int or type(s['expires_at'])!=int
                or s['expires_at']-s['issued_at']!=cfg['days']*86400 or not s['issued_at']<=int(time.time())<s['expires_at']):
            raise ValueError("Issuer output verification failed.")
        # Do not lose the matching verifier if delivery succeeds and later
        # fails locally. The operator takes only the .json record on success.
        pending=root/(STATE+".pending")
        new_state(pending,raw)
        if not copy(t):
            pending.unlink();return False
        # Preserve .pending if final publication fails after the user saved.
        os.link(pending,out,follow_symlinks=False)
        pending.unlink()
    return True

def main():
    if sys.platform!="darwin":raise ValueError("Run on the owner's Mac.")
    root=DEFAULT_ROOT.resolve(strict=False)
    if DEFAULT_ROOT != root:raise ValueError("Private settings path must not be a symlink.")
    issuer=Path(__file__).resolve().parents[1]/"diagnostics"/"owner_credential.py"
    if not issuer.is_file():raise ValueError("Official issuer missing.")
    runtime=Path(subprocess.check_output(["/usr/bin/getconf","DARWIN_USER_TEMP_DIR"],text=True).strip()).resolve(strict=True)
    def invoke(gr,state,handoff,cfg):
        cmd=[sys.executable,"-I",str(issuer),"issue","--grants",str(gr),"--state",str(state),"--handoff-file",str(handoff),"--days",str(cfg["days"])]
        if cfg["combined"]:cmd.append("--allow-combined-owner-grant")
        subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True)
    ok=enroll(root,runtime,invoke,lambda m:osa(DIALOG,[m])==b"ready",lambda t:osa(COPY,data=t)==b"saved")
    print("Vault save acknowledged. Verifier ready for authorized installation." if ok else "Cancelled. No verifier released.")
    return 0 if ok else 2

if __name__=="__main__":
    try: sys.exit(main())
    except (OSError,ValueError,TypeError,KeyError,subprocess.SubprocessError):
        sys.exit("Handoff did not complete. Check private configuration, official issuer and local access.")
