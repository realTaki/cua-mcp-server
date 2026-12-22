"""Optional, colocated, one-candidate Lean slot. Never sends proof via native shell tools."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
import unicodedata

MAX_PROOF_BYTES = 6000
TIME_BOUND = 780
DIGEST = re.compile(r"[a-f0-9]{64}", re.ASCII)
KEY = re.compile(r"[a-z][a-z0-9_-]{0,31}", re.ASCII)
FULL_PATH = re.compile(r"/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", re.ASCII)
PROOF_FILE = "candidate-proof.leanfrag"
START_FILE = "candidate-start.json"
RESULT_FILE = "candidate-result.json"
BASELINE_FILE = "candidate-admission.json"
TOOL_NAMES = ("submit_lean_candidate", "verify_lean_candidate")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# A guard against admitting commands as proof text. The trusted host runner
# still parses the complete Lean term, audits its axioms and confines Lean.
DENY_IDENTIFIERS = re.compile(
    r"\b(?:admit|axiom|constant|deriving|def|elab|end|export|import|initialize|"
    r"instance|IO|macro|module|namespace|native_decide|opaque|open|private|public|"
    r"run_cmd|run_elab|run_tac|set_option|sorry|syntax|theorem|unsafe|setOption)\b"
)

def validate_proof(text):
    if type(text) is not str or len(text) > MAX_PROOF_BYTES:
        return False
    try:
        raw = text.encode("utf-8")
    except UnicodeError:
        return False
    if not (1 <= len(raw) <= MAX_PROOF_BYTES) or "\x00" in text:
        return False
    rows = text.split("\n")
    if len(rows) < 2 or len(rows) > 160 or rows[0] != "by":
        return False
    if any(c in text for c in ('#','"','\x60','--','/-','-/','\\')):
        return False
    if any(c != "\n" and unicodedata.category(c)[0] == "C" for c in text):
        return False
    if any(r.strip() and not r.startswith("  ") for r in rows[1:]):
        return False
    if DENY_IDENTIFIERS.search(text):
        return False
    depth, pairs = [], dict(zip(")]}⟩", "([{⟨"))
    for c in text:
        if c in "([{⟨":
            depth.append(c)
            if len(depth) > 64:
                return False
        if c in pairs:
            if not depth or depth.pop() != pairs[c]:
                return False
    return not depth and any(x.strip() for x in rows[1:])

def shape(spec):
    if type(spec) is not dict or set(spec) != {"name","runner","runner_sha256","gate_sha256"}:
        raise ValueError("Invalid candidate slot profile")
    if (not all(type(v) is str for v in spec.values()) or not KEY.fullmatch(spec["name"]) or
            not FULL_PATH.fullmatch(spec["runner"]) or len(spec["runner"]) > 380 or
            set(spec["runner"].split("/")) & {".","..",".git",".env"} or
            not DIGEST.fullmatch(spec["runner_sha256"]) or not DIGEST.fullmatch(spec["gate_sha256"])):
        raise ValueError("Invalid candidate slot policy")
    return spec

@contextlib.contextmanager
def private_dir(path, *, create_slot=False):
    # Open each component relative to a stable fd. The final directory and the
    # dedicated slot cannot be writable by a second UID or group.
    parts = Path(path).parts
    if not parts or parts[0] != "/" or set(parts[1:]) & {".",".."}:
        raise ValueError("Expected an exact owner directory")
    parent = os.open("/", DIR_FLAGS)
    try:
        for part in parts[1:]:
            child = os.open(part, DIR_FLAGS, dir_fd=parent)
            os.close(parent)
            parent = child
        s = os.fstat(parent)
        if s.st_uid != os.geteuid() or stat.S_IMODE(s.st_mode) != 0o700:
            raise ValueError("Candidate artifacts must be owner-only")
        if create_slot:
            try:
                os.mkdir("candidate-slot", mode=0o700, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError:
                pass
            child = os.open("candidate-slot", DIR_FLAGS, dir_fd=parent)
            os.close(parent)
            parent = child
            s = os.fstat(parent)
            if s.st_uid != os.geteuid() or stat.S_IMODE(s.st_mode) != 0o700:
                raise ValueError("Candidate slot must be owner-only")
        yield parent
    finally:
        os.close(parent)

def private_read(parent, name, limit, modes=(0o400,)):
    with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=parent), "rb") as fd:
        s = os.fstat(fd.fileno())
        if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.geteuid() or s.st_nlink != 1 or
                stat.S_IMODE(s.st_mode) not in modes or not 1 <= s.st_size <= limit):
            raise ValueError("Unexpected private artifact metadata")
        rows = fd.read(limit+1)
        if len(rows) != s.st_size:
            raise ValueError("Unexpected private artifact size")
        return rows

def persist(parent, name, contents):
    # Publish the read-only final name only after every byte has been fsynced.
    tmp = "." + name + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o400, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as opened:
            os.fchmod(opened.fileno(),0o400)
            opened.write(contents)
            opened.flush()
            os.fsync(opened.fileno())
        os.link(tmp,name,src_dir_fd=parent,dst_dir_fd=parent,follow_symlinks=False)
    finally:
        os.unlink(tmp,dir_fd=parent)
        os.fsync(parent)

@contextlib.contextmanager
def lock(parent):
    f = os.open(".lock",os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK,0o600,dir_fd=parent)
    try:
        s=os.fstat(f)
        if (not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or s.st_uid!=os.geteuid() or
                stat.S_IMODE(s.st_mode)!=0o600):
            raise ValueError("Unexpected project slot lock")
        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        os.close(f)

def boot_check(project, repo):
    if str(Path(repo).resolve(strict=True)) != repo or not Path(repo).is_dir():
        raise ValueError("Candidate publisher must be colocated with the approved checkout")
    p=project["candidate"]
    with private_dir(project["artifact_root"]) as root:
        raw=private_read(root,BASELINE_FILE,12000)
    if hashlib.sha256(raw).hexdigest()!=p["gate_sha256"]:
        raise ValueError("Missing pinned live isolation admission")
    report=json.loads(raw)
    if (type(report) is not dict or report.get("revision")!=project["revision"] or
            report.get("network_namespace_distinct") is not True or report.get("interfaces")!=["lo"] or
            report.get("strict") is not True or type(report.get("mounts_checked")) is not int or
            report["mounts_checked"] < 3 or not isinstance(report.get("modules"),list) or
            not report["modules"] or any(type(m) is not dict or type(m.get("exit")) is not int or
                                         m["exit"]!=0 for m in report["modules"])):
        raise ValueError("Isolation/Lean admission is not a verified success")

def catalog(spec):
    def tool(name, prop, desc):
        fields={"name":{"type":"string","enum":[spec["name"]]}, **prop}
        return {"name":name,"description":desc,"inputSchema":{"type":"object","properties":fields,
               "required":list(fields),"additionalProperties":False},
               "annotations":{"readOnlyHint":False,"destructiveHint":False,"openWorldHint":False}}
    return [
        tool(TOOL_NAMES[0],{"proof":{"type":"string","maxLength":MAX_PROOF_BYTES}},
             "Save one proof term for the fixed theorem in the private immutable project slot."),
        tool(TOOL_NAMES[1],{"sha256":{"type":"string","pattern":"^[a-f0-9]{64}$"}},
             "Start or read the bounded isolated Lean verification for the saved proof digest."),
    ]

def check_arguments(name,args,spec):
    if args.get("name")!=spec["name"]:
        return False
    if name==TOOL_NAMES[0]:
        return set(args)=={"name","proof"} and validate_proof(args["proof"])
    return (name==TOOL_NAMES[1] and set(args)=={"name","sha256"} and
            type(args["sha256"]) is str and bool(DIGEST.fullmatch(args["sha256"])))

def checked_runner(path, digest):
    if str(Path(path).resolve(strict=True)) != path:
        raise ValueError("Unexpected candidate runner location")
    fd=os.open(path,FILE_FLAGS)
    try:
        s=os.fstat(fd)
        if (not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or s.st_uid not in {0,os.geteuid()} or
                stat.S_IMODE(s.st_mode) not in {0o500,0o700} or not 1<=s.st_size<=131072):
            raise ValueError("Unexpected candidate runner")
        file_hash=hashlib.sha256()
        while chunk:=os.read(fd,65536):
            file_hash.update(chunk)
        if file_hash.hexdigest()!=digest:
            raise ValueError("Unexpected candidate runner digest")
        return fd
    except BaseException:
        os.close(fd)
        raise

def start_runner(project, repo, sha):
    p=project["candidate"]
    fd=checked_runner(p["runner"],p["runner_sha256"])
    try:
        child=subprocess.Popen(
            [f"/proc/self/fd/{fd}","--repo",repo,"--revision",project["revision"],
             "--artifact-root",project["artifact_root"],"--candidate-sha256",sha],
            env={"HOME":"/nonexistent","PATH":"/usr/bin","LANG":"C.UTF-8"},
            cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(fd,), start_new_session=True,
        )
    finally:
        os.close(fd)
    def reap():
        try:
            child.wait(timeout=TIME_BOUND)
        except subprocess.TimeoutExpired:
            child.kill()  # the already-pinned runner's own process only
            child.wait()
    threading.Thread(target=reap,daemon=True).start()

def public_receipt(parent,project,sha):
    try:
        doc=json.loads(private_read(parent,RESULT_FILE,8000))
    except FileNotFoundError:
        return None
    keys={"state","revision","sha256","source_sha256","strict","network_isolated",
          "axioms","elapsed_ms","completed_utc","reason"}
    if (type(doc) is not dict or set(doc)!=keys or doc["revision"]!=project["revision"] or doc["sha256"]!=sha or
            doc["state"] not in {"verified","rejected","unavailable"} or
            type(doc["reason"]) is not str or doc["reason"] not in
            {"verified","proof_not_a_term","lean_rejected","axiom_policy","isolation_unavailable","runner_failed","runner_timeout"} or
            type(doc["elapsed_ms"]) is not int or not 0<=doc["elapsed_ms"]<=900000 or
            type(doc["completed_utc"]) is not str or
            not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",doc["completed_utc"])):
        raise ValueError("Unexpected candidate receipt")
    if doc["state"]=="verified":
        if (doc["reason"]!="verified" or doc["strict"] is not True or doc["network_isolated"] is not True or
                type(doc["source_sha256"]) is not str or not DIGEST.fullmatch(doc["source_sha256"]) or
                type(doc["axioms"]) is not list or len(doc["axioms"])>3 or
                any(type(a) is not str or a not in {"propext","Classical.choice","Quot.sound"}
                    for a in doc["axioms"])):
            raise ValueError("Unverified candidate receipt")
    elif (doc["source_sha256"] is not None or doc["axioms"]!=[] or
          doc["strict"] is not False or doc["network_isolated"] is not False or doc["reason"]=="verified"):
        raise ValueError("Unexpected failure receipt")
    return doc

def dispatch(project,repo,name,args):
    if not check_arguments(name,args,project["candidate"]):
        return {"state":"invalid_arguments"}
    try:
        boot_check(project,repo)
        with private_dir(project["artifact_root"],create_slot=True) as slot, lock(slot):
            try:
                proof=private_read(slot,PROOF_FILE,MAX_PROOF_BYTES)
            except FileNotFoundError:
                proof=None
            if name==TOOL_NAMES[0]:
                incoming=args["proof"].encode("utf-8")
                digest=hashlib.sha256(incoming).hexdigest()
                if proof is not None and proof!=incoming:
                    return {"state":"slot_occupied"}
                if proof is None:
                    persist(slot,PROOF_FILE,incoming)
                return {"state":"accepted","name":args["name"],"revision":project["revision"],
                        "sha256":digest,"bytes":len(incoming)}
            sha=args["sha256"]
            if proof is None or hashlib.sha256(proof).hexdigest()!=sha:
                return {"state":"candidate_not_found"}
            done=public_receipt(slot,project,sha)
            if done is not None:
                return done
            try:
                started=json.loads(private_read(slot,START_FILE,1024))
                if (type(started) is not dict or started.get("sha256")!=sha or type(started.get("time")) is not int):
                    raise ValueError("Unexpected start receipt")
                return {"state":"running" if time.time()<started["time"]+TIME_BOUND else "unavailable",
                        "sha256":sha,"revision":project["revision"]}
            except FileNotFoundError:
                # Journal intent before executing. In a crash/failed admission,
                # retain it and never run the possibly-started proof twice.
                persist(slot,START_FILE,json.dumps({"sha256":sha,"time":int(time.time())}).encode())
                start_runner(project,repo,sha)
                return {"state":"running","sha256":sha,"revision":project["revision"]}
    except BlockingIOError:
        return {"state":"busy","revision":project["revision"]}
    except (OSError,ValueError,RecursionError,subprocess.SubprocessError):
        return {"state":"unavailable","revision":project["revision"]}
