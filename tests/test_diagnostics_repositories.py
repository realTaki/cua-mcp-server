import asyncio
from email.message import Message
import io
import json
from pathlib import Path
import shlex
import runpy
import sys
import types
import unittest
from unittest.mock import patch

source = (Path(__file__).resolve().parents[1] / "diagnostics" / "server.py").read_text(encoding="utf-8")
n = {"__name__": "diagnostic_repo"}
stub = types.ModuleType("fastmcp")
stub.Client = None
with patch.dict(sys.modules, {"fastmcp": stub}):
    exec(compile(source, "diagnostics/server.py", "exec"), n)


class RepoChecks(unittest.TestCase):
    def config(self):
        return {
            "path": "/mcp/diagnostics", "native_mcp_url": "http://127.0.0.1:18000/mcp",
            "hosts": {"primary": "example-primary", "worker": "example-worker"},
            "repositories": {
                "primary": {"label": "gateway", "path": "/srv/projects/example-gateway"},
                "worker": {"label": "analysis", "path": "/srv/projects/example-analysis",
                           "public_github": "example-org/example-analysis"},
            },
        }

    def test_repo_path_and_hosts_are_operator_configured(self):
        conf = self.config()
        parse = n["topology"]
        with patch.dict(n, {"configured_json":lambda *a, **kw: conf}):
            self.assertEqual(set(parse("unused")[3]), {"primary", "worker"})
            repo = conf["repositories"]["worker"]
            for field, invalid in [("path", "repo"), ("path", "/srv/../etc"), ("path", "/srv/repo;true"),
                                   ("public_github", "https://other.invalid/owner/repo"),
                                   ("public_github", "owner/repo.git")]:
                with self.subTest(field=field, invalid=invalid):
                    old = repo[field]
                    repo[field] = invalid
                    with self.assertRaises(ValueError):
                        parse("unused")
                    repo[field] = old
            conf["repositories"]["unknown"] = repo
            with self.assertRaises(ValueError):
                parse("unused")

    def test_results_forward_only_fields_and_validate_revision(self):
        response = {"state": "ok", "head": "a" * 40, "branch":"main",
                    "tracked_changes": 1, "untracked_entries": 0,
                    "cached_origin_main":"a" * 40, "public_remote_main":"b" * 40,
                    "stdout": "private-filename-never-forwarded"}
        convert = n["checked_repo_result"]
        row = convert(response,"primary","gateway",True)
        self.assertEqual(row["public_remote_matches_head"], False)
        self.assertEqual(row["clean"], False)
        self.assertNotIn("stdout",row)
        self.assertIsNone(convert(response,"primary","gateway",False)["public_remote_main"])
        response["head"] = "no-value"
        self.assertEqual(convert(response,"primary","gateway",True)["state"],"unavailable")

    def test_each_target_uses_exact_preassigned_checkout_and_fixed_program(self):
        conf = self.config()
        calls = []
        valid = {"content":[types.SimpleNamespace(text=json.dumps({
            "probe":"cua-repo-status", "state":"ok", "branch":"main", "head":"a"*40,
            "tracked_changes":0, "untracked_entries":0,
            "cached_origin_main":"a"*40, "public_remote_main":"a"*40,
        }) + "\n[exit 0]")], "is_error":False}
        class Native:
            def __init__(self, endpoint, timeout):
                if endpoint != "http://127.0.0.1:18000/mcp":
                    raise AssertionError(endpoint)
            async def __aenter__(self):
                return self
            async def __aexit__(self,*args):
                pass
            async def call_tool(self, name, args):
                calls.append((name,args))
                return types.SimpleNamespace(**valid)
        with patch.dict(n, {"Client":Native}):
            result = asyncio.run(n["verified_repositories"](conf["native_mcp_url"], conf["hosts"], conf["repositories"]))
        self.assertEqual([r["state"] for r in result["repositories"]], ["ok","ok"])
        self.assertEqual(len(calls), 2)
        for name,args in calls:
            self.assertEqual(name,"space_bash")
            self.assertIn(args["space"],conf["hosts"].values())
            alias = next(k for k,v in conf["hosts"].items() if v==args["space"])
            self.assertEqual(shlex.split(args["command"]), [
                "/usr/bin/python3", "-I", "-c", n["REPO_PROBE"],
                conf["repositories"][alias]["path"], conf["repositories"][alias].get("public_github","")])

    def test_space_bash_json_framing(self):
        # CUA Spaces space_bash returns text: stdout, optional stderr, and [exit N].
        with patch.dict(sys.modules, {"fastmcp": stub}):
            project = runpy.run_path(str(Path(__file__).resolve().parents[1] / "diagnostics/project_tools.py"))
        marker = lambda d: d.get("probe") == "cua-project-v1"
        for tag, decode in (
            ("cua-repo-status", n["probe_payload"]),
            ("cua-project-v1", lambda x: project["_find"](x, marker, space_bash=True)),
        ):
            row = {"probe": tag, "state": "ok", "text": "proof\n[exit 6]"}
            body = json.dumps(row)
            for value in (row, body, body+"\n[exit 0]", body+"\r\n[exit 0]\r\n"):
                with self.subTest(tag=tag, positive=value):
                    self.assertEqual(decode({"content": [{"text": value}]}), row)
            for value in (body+"\n[exit 1]", body+"\n[signal 9]", body+"\n[stderr]\nerr\n[exit 0]",
                          body+"\n"+body+"\n[exit 0]", "noise\n"+body+"\n[exit 0]",
                          body+"\n[exit 0]\ntrailing", "x"*81000+"\n[exit 0]"):
                with self.subTest(tag=tag, negative=value[:32]):
                    self.assertIsNone(decode({"content": [{"text": value}]}))
        # space_job is a JSON contract, not shell output.
        self.assertIsNone(project["_find"]('{"job":"valid"}\n[exit 0]', lambda x: "job" in x))

    def test_rpc_cannot_select_other_repos_or_inject_args(self):
        configs = self.config()["repositories"]
        cases = [(configs,"tools/list",{},["ping","repo_status"]),
                 (configs,"tools/call",{"name":"repo_status","arguments":{}},None),
                 (configs,"tools/call",{"name":"repo_status","arguments":{"path":"/etc"}},-32602),
                 (configs,"tools/call",{"name":"space_bash","arguments":{}},-32602),
                 ({}, "tools/call",{"name":"repo_status","arguments":{}},-32602)]
        for repos, method, params, expected in cases:
            calls=[]
            h=object.__new__(n["Handler"])
            h.server=types.SimpleNamespace(clock=lambda:1234,credential_path="unused",route="/mcp/diagnostics",repos=repos)
            h.path=h.server.route
            raw=json.dumps({"jsonrpc":"2.0","method":method,"params":params,"id":1}).encode()
            h.rfile=io.BytesIO(raw)
            h.headers=Message();h.headers["Content-Length"]=str(len(raw));h.headers["Content-Type"]="application/json"
            out=[]
            h.reply=lambda status,value=None,**kw:out.append(value)
            def seen(srv, now):
                calls.append((srv,now))
                return {"repositories":[]}
            with patch.dict(n,{"allowed":lambda *a:True,"repository_status":seen}):
                h.do_POST()
            if type(expected) is list:
                self.assertEqual([t["name"] for t in out[0]["result"]["tools"]],expected)
            elif expected is not None:
                self.assertEqual(out[0]["error"]["code"],expected)
            self.assertEqual(len(calls),int(expected is None))

if __name__ == "__main__":
    unittest.main(verbosity=2)
