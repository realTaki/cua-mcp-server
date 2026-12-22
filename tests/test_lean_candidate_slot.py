"""Tests for private, fixed Lean candidate submission and status."""
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import threading
import sys
import types
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
SLOT=runpy.run_path(str(ROOT/"diagnostics"/"candidate_slot.py"))
CALL=SLOT["dispatch"]
PROOF="by\n  exact True.intro\n"

def digest(data):
    return hashlib.sha256(data).hexdigest()

def private(path, data, mode=0o400):
    path.write_bytes(data)
    path.chmod(mode)

class CandidateSlotTest(unittest.TestCase):
    def setUp(self):
        self.root=self.enterContext(tempfile.TemporaryDirectory())
        folder=Path(self.root).resolve()
        self.repo=folder/"repo"
        self.repo.mkdir()
        self.artifact=folder/"private"
        self.artifact.mkdir(mode=0o700)
        self.rev="a"*40
        self.runner=folder/"fake-runner"
        private(self.runner,b"#!/bin/sh\nexit 0\n",0o700)
        self.gate=self.artifact/SLOT["BASELINE_FILE"]
        self.mark={"revision":self.rev,"network_namespace_distinct":True,"interfaces":["lo"],
                   "strict":True,"mounts_checked":11,"modules":[{"exit":0}]}
        private(self.gate,json.dumps(self.mark).encode())
        self.conf={"revision":self.rev,"artifact_root":str(self.artifact),"candidate":{
            "name":"test-theorem", "gate_sha256":digest(self.gate.read_bytes()),
            "runner":str(self.runner), "runner_sha256":digest(self.runner.read_bytes())}}
        self.name="test-theorem"
        self.sha=digest(PROOF.encode())

    def call(self,tool,**kw):
        return CALL(self.conf,str(self.repo),tool,{"name":self.name,**kw})

    def submit(self,proof=PROOF):
        return self.call("submit_lean_candidate",proof=proof)

    def verify(self,sha=None):
        return self.call("verify_lean_candidate",sha256=self.sha if sha is None else sha)

    def test_catalog_is_fixed_and_no_secret_schema(self):
        tools=SLOT["catalog"](self.conf["candidate"])
        self.assertEqual([t["name"] for t in tools],list(SLOT["TOOL_NAMES"]))
        self.assertEqual([set(t["inputSchema"]["properties"]) for t in tools],
                         [{"name","proof"},{"name","sha256"}])

    def test_rejects_extra_args_paths_commands_full_modules_and_large_body(self):
        self.assertEqual(self.call("submit_lean_candidate",proof=PROOF,path="/file")["state"],"invalid_arguments")
        self.assertEqual(self.call("verify_lean_candidate",sha256=self.sha,command="x")["state"],"invalid_arguments")
        bad=["theorem X : True := by trivial", "by\n  sorry", "by\n  exact True.intro\nend X",
             "by\n  exact True.intro /\N{ZERO WIDTH JOINER}-", "by\n  exact True.intro\n  #check True",
             "by\n  exact (True.intro", "by\n  "+("x"*6000),"by\n  x\n"*160,
             "by\n  exact True.intro\r"]
        self.assertTrue(all(not SLOT["validate_proof"](s) for s in bad))
        self.assertFalse((self.artifact/"candidate-slot").exists())

    def test_requires_isolation_gate_and_exact_repo_before_any_writes(self):
        self.gate.unlink()
        self.assertEqual(self.submit()["state"],"unavailable")
        self.assertFalse((self.artifact/"candidate-slot").exists())
        self.mark["network_namespace_distinct"]=False
        private(self.gate,json.dumps(self.mark).encode())
        self.conf["candidate"]["gate_sha256"]=digest(self.gate.read_bytes())
        self.assertEqual(self.submit()["state"],"unavailable")

    def test_exact_project_catalog_integration_colocated_opt_in_only(self):
        fast=types.ModuleType("fastmcp")
        fast.Client=mock.Mock(side_effect=AssertionError("Candidate proof must stay in local worker"))
        with mock.patch.dict(sys.modules,{"fastmcp":fast}):
            p=runpy.run_path(str(ROOT/"diagnostics"/"project_tools.py"))
        p0={**self.conf, "audience":"https://example.invalid/workbench-project/mcp","node":"research",
            "sources":{"c2":{"path":"Example/Basic.lean","first_line":1,"last_line":20}},
            "artifacts":{"status":{"path":"receipt.json","sha256":"b"*64}},
            "runner":str(self.runner),"runner_sha256":"a"*64}
        hs={"research":"example-worker"}; rs={"research":{"path":str(self.repo),"label":"fixture"}}
        self.assertIs(p["project_config"](p0,"/workbench-project/mcp",hs,rs),p0)
        catalog=p["catalog"](p0,{"name":"repo_status"})
        self.assertEqual(len(catalog),6)
        off=dict(p0); del off["candidate"]
        self.assertEqual(len(p["catalog"](off,{"name":"repo_status"})),4)
        self.assertFalse(p["check_arguments"]("submit_lean_candidate",{"name":self.name,"proof":PROOF},off))
        fake=types.SimpleNamespace(project=p0,repos=rs)
        self.assertEqual(p["dispatch"](fake,"submit_lean_candidate",{"name":self.name,"proof":PROOF})["sha256"],self.sha)
        fast.Client.assert_not_called()
        self.gate.unlink()
        with self.assertRaises((OSError,ValueError)):
            p["project_config"](p0,"/workbench-project/mcp",hs,rs)

    def test_proof_immutable_idempotent_and_second_content_rejected(self):
        ok=self.submit()
        self.assertEqual(ok["sha256"],self.sha)
        self.assertEqual(ok["bytes"],len(PROOF.encode()))
        self.assertEqual(self.submit(),ok)
        self.assertEqual(self.submit("by\n  trivial")["state"],"slot_occupied")
        proof=self.artifact/"candidate-slot"/SLOT["PROOF_FILE"]
        self.assertEqual(proof.read_text(),PROOF)
        self.assertEqual(proof.stat().st_mode&0o777,0o400)
        self.assertEqual(proof.stat().st_nlink,1)
        self.assertNotIn("proof",ok)

    def test_proof_slot_never_follows_symlinks(self):
        i=self.artifact/"candidate-slot"
        i.symlink_to(self.repo,target_is_directory=True)
        self.assertEqual(self.submit()["state"],"unavailable")
        self.assertEqual(list(self.repo.iterdir()),[])

    def test_verify_only_one_start_and_rejects_wrong_digest(self):
        self.assertEqual(self.verify()["state"],"candidate_not_found")
        self.submit()
        start=mock.Mock()
        with mock.patch.dict(CALL.__globals__,{"start_runner":start}):
            self.assertEqual(self.verify("f"*64)["state"],"candidate_not_found")
            self.assertEqual(self.verify()["state"],"running")
            self.assertEqual(self.verify()["state"],"running")
        start.assert_called_once_with(self.conf,str(self.repo),self.sha)

    def test_failed_launch_journal_cannot_be_restarted(self):
        self.submit()
        start=mock.Mock(side_effect=OSError("fixture"))
        with mock.patch.dict(CALL.__globals__,{"start_runner":start}):
            self.assertEqual(self.verify()["state"],"unavailable")
            self.assertEqual(self.verify()["state"],"running")
        start.assert_called_once()

    def test_receipt_requires_three_checks_and_forwards_no_trace(self):
        self.submit()
        path=self.artifact/"candidate-slot"/SLOT["RESULT_FILE"]
        row={"state":"verified","revision":self.rev,"sha256":self.sha,"source_sha256":"b"*64,
             "strict":True,"network_isolated":True,"axioms":["propext"],"elapsed_ms":12000,
             "completed_utc":"2026-12-22T08:00:00Z","reason":"verified"}
        private(path,json.dumps(row).encode())
        self.assertEqual(self.verify(),row)
        for update in ({"axioms":["not_an_approved_axiom"]},{"network_isolated":False},
                       {"revision":"c"*40},{"trace":"unexpected"}):
            path.unlink()
            private(path,json.dumps(dict(row,**update)).encode())
            self.assertEqual(self.verify()["state"],"unavailable")

    def test_exact_fd_generic_launch_only_passes_digest_and_fixed_objects(self):
        fd=SLOT["checked_runner"](str(self.runner),digest(self.runner.read_bytes()))
        os.close(fd)
        with self.assertRaises(ValueError):
            SLOT["checked_runner"](str(self.runner),"e"*64)
        start=SLOT["start_runner"]
        with mock.patch.object(start.__globals__["subprocess"],"Popen") as proc:
            start(self.conf,str(self.repo),self.sha)
        argv=proc.call_args.args[0]
        self.assertTrue(argv[0].startswith("/proc/self/fd/"))
        self.assertTrue(proc.call_args.kwargs["pass_fds"])
        self.assertEqual(argv[-2:],["--candidate-sha256",self.sha])
        self.assertNotIn(PROOF," ".join(argv))

class PrivateCliArgsTest(unittest.TestCase):
    def setUp(self):
        self.cli=runpy.run_path(str(ROOT/"scripts"/"workbench_mcp.py"))
        self.cmd=["--endpoint","https://host.invalid/mcp","--allowed-origin",
                  "https://host.invalid","call","submit_lean_candidate",
                  "--allow-tool","submit_lean_candidate","--arguments-stdin"]

    def test_private_payload_stdin_without_network_fixture(self):
        client=mock.Mock()
        client.return_value.run.return_value={"state":"fixture"}
        payload={"name":"test-theorem","proof":PROOF}
        stdin=io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))
        with mock.patch.dict(self.cli["main"].__globals__,{"Client":client}), \
             mock.patch("sys.stdin",stdin),mock.patch("sys.stdout",io.StringIO()):
            self.assertEqual(self.cli["main"](self.cmd),0)
        self.assertEqual(client.return_value.run.call_args.args[2],payload)

    def test_payload_size_checked_before_transport(self):
        client=mock.Mock()
        stdin=io.TextIOWrapper(io.BytesIO(b"x"*16385))
        with mock.patch.dict(self.cli["main"].__globals__,{"Client":client}), \
             mock.patch("sys.stdin",stdin),mock.patch("sys.stderr",io.StringIO()):
            self.assertEqual(self.cli["main"](self.cmd),1)
        client.assert_not_called()
