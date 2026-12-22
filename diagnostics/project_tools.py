"""Opt-in, credential-audience-bound tooling for one fixed research checkout."""
import asyncio
import base64
import hashlib
import json
import re
import runpy
from pathlib import Path
import shlex
import threading
from urllib.parse import urlsplit

from fastmcp import Client

KEY = re.compile(r"[a-z][a-z0-9_-]{0,31}", re.ASCII)
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
JOB = re.compile(r"j[0-9a-f]{12}", re.ASCII)
PART = re.compile(r"[A-Za-z0-9._-]{1,100}", re.ASCII)
MAX_RESULT = 12000
MAX_BLOB = 262144


def _path(value, absolute):
    if not isinstance(value, str) or value.startswith("/") != absolute or len(value) > 380:
        return False
    chunks = value[1:].split("/") if absolute else value.split("/")
    return bool(chunks) and all(PART.fullmatch(x) and x not in (".","..",".git",".env") for x in chunks)


def _key(value):
    return isinstance(value, str) and KEY.fullmatch(value) is not None


def candidate_kit():
    return runpy.run_path(str(Path(__file__).with_name("candidate_slot.py")))


def project_config(x, route, hosts, repos):
    required = {"audience","node","revision","sources","artifact_root","artifacts","runner","runner_sha256"}
    if type(x) is not dict or set(x) not in (required, required | {"candidate"}):
        raise ValueError("Invalid project profile")
    a = x["audience"]
    if type(a) is not str or len(a) > 512:
        raise ValueError("Invalid project credential audience")
    u = urlsplit(a)
    if (u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment or
            u.path != route or a != "https://" + u.netloc + route):
        raise ValueError("Invalid project credential audience")
    node = x["node"]
    if not _key(node) or set(hosts) != {node} or set(repos) != {node} or "public_github" in repos[node]:
        raise ValueError("Project profile requires one private fixed repository")
    if (type(x["revision"]) is not str or not SHA.fullmatch(x["revision"]) or
            type(x["runner_sha256"]) is not str or not SHA256.fullmatch(x["runner_sha256"]) or
            not _path(x["runner"], True) or not _path(x["artifact_root"], True)):
        raise ValueError("Invalid fixed revision, runner or artifact root")
    for field in ("sources","artifacts"):
        mm = x[field]
        if type(mm) is not dict or not 1 <= len(mm) <= 16 or not all(_key(k) for k in mm):
            raise ValueError("Invalid project selection")
        for item in mm.values():
            if type(item) is not dict or not _path(item.get("path"), False):
                raise ValueError("Invalid selected path")
            if field == "sources":
                if set(item) != {"path","first_line","last_line"}:
                    raise ValueError("Source requires an explicit line range")
                lo, hi = item["first_line"], item["last_line"]
                if type(lo) is not int or type(hi) is not int or not 1 <= lo <= hi <= 100000 or hi-lo >= 160:
                    raise ValueError("Invalid selected line range")
            elif (set(item) != {"path","sha256"} or type(item["sha256"]) is not str or
                    not SHA256.fullmatch(item["sha256"])):
                raise ValueError("Named artifact requires an exact digest")
    if "candidate" in x:
        kit=candidate_kit()
        kit["shape"](x["candidate"])
        kit["boot_check"](x,repos[node]["path"])
    return x


def _schema(name, description, choices=None, read=True):
    p = {} if choices is None else {"name":{"type":"string","enum":sorted(choices)}}
    schema = {"type":"object","properties":p,"additionalProperties":False}
    if p:
        schema["required"] = ["name"]
    return {"name":name,"description":description,"inputSchema":schema,
            "annotations":{"readOnlyHint":read,"destructiveHint":False,"openWorldHint":False}}


def catalog(p, repo_tool):
    baseline = [repo_tool, _schema("read_project_source","Read one selected source excerpt at the fixed Git revision.",p["sources"]),
                _schema("read_project_artifact","Read one digest-pinned project artifact.",p["artifacts"]),
                _schema("verify_lean","Start the fixed Lean validation once; later calls read back its status.",read=False)]
    return baseline + (candidate_kit()["catalog"](p["candidate"]) if "candidate" in p else [])


def check_arguments(name, args, p):
    if type(args) is not dict:
        return False
    if name in ("repo_status","verify_lean"):
        return args == {}
    if name in ("submit_lean_candidate","verify_lean_candidate"):
        return "candidate" in p and candidate_kit()["check_arguments"](name,args,p["candidate"])
    field = {"read_project_source":"sources","read_project_artifact":"artifacts"}.get(name) if type(name) is str else None
    return bool(field and set(args) == {"name"} and _key(args["name"]) and args["name"] in p[field])


# This fixed operator-side program never forwards a caller path or command.
# It uses git object reads, O_NOFOLLOW for artifacts, and a digest-pinned local
# executable for the only mutating operation (a bounded isolated proof build).
REMOTE_HELPER = r"""
import base64, fcntl, hashlib, json, os, re, stat, subprocess, sys
operation, repo, revision, root, selection = sys.argv[1:]
spec = json.loads(selection)
env = {"HOME":"/nonexistent","PATH":"/usr/bin:/bin","LC_ALL":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null","GIT_OPTIONAL_LOCKS":"0","GIT_TERMINAL_PROMPT":"0","GIT_ASKPASS":"/bin/false"}
def git(*args):
    return subprocess.check_output(["/usr/bin/git","-c","credential.helper=","-c","core.fsmonitor=false","-c","core.hooksPath=/dev/null",*args],cwd=repo,env=env,timeout=3,stderr=subprocess.DEVNULL)
def filesource():
    target=spec["path"]
    row=git("ls-tree","-z",revision,"--",target).split(b"\0")
    if len(row)!=2 or not row[0].endswith(b"\t"+target.encode("ascii")): raise ValueError()
    bits=row[0].split(b"\t",1)[0].split()
    if len(bits)!=3 or bits[0] not in (b"100644",b"100755") or bits[1]!=b"blob": raise ValueError()
    blob=bits[2].decode("ascii")
    if int(git("cat-file","-s",blob))>262144: raise ValueError()
    data=git("cat-file","blob",blob).decode("utf-8")
    lo,hi=spec["first_line"],spec["last_line"]
    lines=data.splitlines(keepends=True)
    if lo>len(lines): raise ValueError()
    out="".join(lines[lo-1:hi])
    if len(out.encode("utf-8"))>12000: raise ValueError()
    return {"state":"ok","revision":revision,"git_blob":blob,"first_line":lo,"last_line":min(hi,len(lines)),"text":out}
def dirfd(path):
    flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC
    parent=os.open("/",flags)
    try:
        for part in path[1:].split("/"):
            n=os.open(part,flags,dir_fd=parent); os.close(parent); parent=n
        st=os.fstat(parent)
        if st.st_uid!=os.geteuid() or stat.S_IMODE(st.st_mode)!=0o700: raise ValueError()
        return parent
    except BaseException:
        os.close(parent); raise
def fileartifact():
    parent=dirfd(root)
    try:
        parts=spec["path"].split("/")
        for part in parts[:-1]:
            n=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC,dir_fd=parent)
            os.close(parent); parent=n
            d=os.fstat(parent)
            if d.st_uid!=os.geteuid() or stat.S_IMODE(d.st_mode)!=0o700: raise ValueError()
        fd=os.open(parts[-1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=parent)
        with os.fdopen(fd,"rb") as fh:
            s=os.fstat(fh.fileno())
            if (not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_nlink!=1 or
                    stat.S_IMODE(s.st_mode) not in (0o400,0o600) or s.st_size>12000): raise ValueError()
            data=fh.read(12001)
            if len(data)>12000 or hashlib.sha256(data).hexdigest()!=spec["sha256"]: raise ValueError()
            return {"state":"ok","revision":revision,"sha256":spec["sha256"],"text":data.decode("utf-8")}
    finally: os.close(parent)
def verify():
    if not os.path.isfile("/usr/bin/bwrap") or os.path.realpath(spec["path"])!=spec["path"]: raise ValueError()
    d=dirfd(root)
    fd=os.open(spec["path"],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0,os.geteuid()) or info.st_nlink!=1 or
                stat.S_IMODE(info.st_mode) not in (0o500,0o700) or not 1<=info.st_size<=131072): raise ValueError()
        raw=os.read(fd,131073)
        if hashlib.sha256(raw).hexdigest()!=spec["sha256"]: raise ValueError()
        lock=os.open(".cua-lean-verify.lock",os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,0o600,dir_fd=d)
        lock_st=os.fstat(lock)
        if not stat.S_ISREG(lock_st.st_mode) or lock_st.st_uid!=os.geteuid() or lock_st.st_nlink!=1 or stat.S_IMODE(lock_st.st_mode)!=0o600: raise ValueError()
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        os.set_inheritable(fd,True); os.set_inheritable(lock,True)
        os.execve(fd,[spec["path"],"--repo",repo,"--revision",revision,"--artifact-root",root],env)
    finally: os.close(fd); os.close(d)
try:
    if os.path.realpath(repo)!=repo or git("rev-parse","--show-toplevel").decode().strip()!=repo: raise ValueError()
    if git("rev-parse","--verify",revision+"^{commit}").decode().strip()!=revision: raise ValueError()
    if operation=="source": out=filesource()
    elif operation=="artifact": out=fileartifact()
    elif operation=="verify": verify(); raise ValueError()
    else: raise ValueError()
    packet={"probe":"cua-project-v1",**out}
    def wire(): return json.dumps(packet,ensure_ascii=False,separators=(",",":"))
    frame=wire()
    # CUA keeps only the final 16,000 characters of stdout. Bound UTF-8 bytes
    # too, reserving room for the wire status. In the worst case 12,000 input
    # bytes encode as 15,000 JSON-safe Base85 characters, in one fixed read.
    if len(frame.encode("utf-8"))>15980:
        packet["text_b85"]=base64.b85encode(packet.pop("text").encode("utf-8")).decode("ascii")
        frame=wire()
    if len(frame.encode("utf-8"))>15980: raise ValueError()
    print(frame)
except (OSError,ValueError,UnicodeError,subprocess.SubprocessError) as e:
    if operation=="verify":
        print("Fixed Lean runner prerequisite failed",file=sys.stderr)
        sys.exit(2)
    print('{"probe":"cua-project-v1","state":"unavailable"}')
"""


def _command(op, p, repo, spec):
    return shlex.join(("/usr/bin/python3","-I","-c",REMOTE_HELPER,op,repo,p["revision"],p["artifact_root"],
                       json.dumps(spec,sort_keys=True,separators=(",",":"))))


def _find(value, predicate, depth=0, *, space_bash=False):
    if depth > 5:
        return None
    if isinstance(value, str):
        if len(value) > 80000:
            return None
        if space_bash:
            value=value.rstrip("\r\n").removesuffix("\n[exit 0]")
        try: parsed=json.loads(value)
        except (ValueError,RecursionError): return None
        return None if isinstance(parsed,str) else _find(parsed,predicate,depth+1,space_bash=space_bash)
    if type(value) is dict:
        if predicate(value):
            return value
        for k in ("content","structuredContent","result","data","value","stdout","text","output"):
            v=_find(value.get(k),predicate,depth+1,space_bash=space_bash)
            if v is not None: return v
    elif isinstance(value,list):
        for child in value[:10]:
            v=_find(child,predicate,depth+1,space_bash=space_bash)
            if v is not None: return v
    return None


def _view(result):
    if getattr(result,"is_error",True):
        return None
    return {"content":[getattr(x,"text","") for x in result.content],
            "structuredContent":getattr(result,"structured_content",None),"data":getattr(result,"data",None)}


def _read_text(row):
    """Normalize the two fixed internal encodings to the public UTF-8 text."""
    try:
        if "text_b85" in row:
            s=row["text_b85"]
            if "text" in row or type(s) is not str or len(s)>15000:
                return None
            raw=base64.b85decode(s)
            if len(raw)>MAX_RESULT or base64.b85encode(raw).decode("ascii")!=s:
                return None
            return raw.decode("utf-8")
        text=row.get("text")
        return text if type(text) is str and len(text.encode("utf-8"))<=MAX_RESULT else None
    except (ValueError, UnicodeError):
        return None


def _jobinfo(x):
    return type(x.get("job")) is str and JOB.fullmatch(x["job"]) and x.get("state") in (
        "running","exited","cancelled","timed_out","lost")


async def _inner(srv, name, args):
    p=srv.project
    alias=p["node"]
    space=srv.hosts[alias]
    repo=srv.repos[alias]["path"]
    async with Client(srv.endpoint,timeout=19) as native:
        if name=="verify_lean":
            if srv.project_job is None:
                if srv.project_attempted:
                    return {"state":"unavailable","reason":"start_unconfirmed"}
                srv.project_attempted=True
                spec={"path":p["runner"],"sha256":p["runner_sha256"]}
                action={"action":"start","space":space,"command":_command("verify",p,repo,spec),"timeout":900,
                        "name":"Fixed Lean project validation"}
            else:
                action={"action":"status","space":space,"job":srv.project_job}
            raw=_find(_view(await native.call_tool("space_job",action)),_jobinfo)
            if raw is None or (srv.project_job is not None and raw["job"]!=srv.project_job):
                return {"state":"unavailable","revision":p["revision"]}
            srv.project_job=raw["job"]
            exit_code=raw.get("exit_code")
            return {"state":raw["state"],"job":raw["job"],"revision":p["revision"],
                    "exit_code":exit_code if type(exit_code) is int and 0<=exit_code<=255 else None}
        source = name=="read_project_source"
        spec=p["sources" if source else "artifacts"][args["name"]]
        call = {"space":space,"command":_command("source" if source else "artifact",p,repo,spec),"timeout":12}
        raw=_find(_view(await native.call_tool("space_bash",call)),lambda x:x.get("probe")=="cua-project-v1",space_bash=True)
        text=None if raw is None else _read_text(raw)
        if raw is None or raw.get("state")!="ok" or raw.get("revision")!=p["revision"] or text is None:
            return {"state":"unavailable","revision":p["revision"]}
        raw["text"]=text
        if source:
            sha=raw.get("git_blob")
            if (type(sha) is not str or not SHA.fullmatch(sha) or raw.get("first_line")!=spec["first_line"] or
                    type(raw.get("last_line")) is not int or not spec["first_line"]<=raw["last_line"]<=spec["last_line"]):
                return {"state":"unavailable","revision":p["revision"]}
            return {k:raw[k] for k in ("state","revision","git_blob","first_line","last_line","text")}
        if raw.get("sha256")!=spec["sha256"] or hashlib.sha256(text.encode("utf-8")).hexdigest()!=spec["sha256"]:
            return {"state":"unavailable","revision":p["revision"]}
        return {k:raw[k] for k in ("state","revision","sha256","text")}


def dispatch(srv, name, args):
    locked=False
    try:
        if name in ("submit_lean_candidate","verify_lean_candidate"):
            p=srv.project
            return candidate_kit()["dispatch"](p,srv.repos[p["node"]]["path"],name,args)
        if name=="verify_lean":
            locked=srv.project_lock.acquire(blocking=False)
            if not locked:
                return {"state":"busy","revision":srv.project["revision"]}
        return asyncio.run(_inner(srv,name,args))
    except (Exception,KeyboardInterrupt):
        return {"state":"unavailable","revision":srv.project["revision"]}
    finally:
        if locked:
            srv.project_lock.release()
