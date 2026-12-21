"""Workspace routing against real Toolkit SQLite, without launching external agents."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from queue import Queue
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

DSH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DSH))
import bridge
from configure import bind
from dispatch import authorized_browser_scope
from routing import resolve_scope, worker_scope
from planning import apply_receipt, decorate
from work_handoff import claim_work, instructions, read_receipt


class WorkspaceRouting(unittest.TestCase):
    def test_board_revision_batch_matches_receipt_checks(self):
        from planning import board_revisions, revision
        with closing(sqlite3.connect(":memory:")) as con:
            con.execute("CREATE TABLE events(seq INTEGER PRIMARY KEY, item_id, task_id, action)")
            con.executemany("INSERT INTO events(item_id,task_id,action) VALUES(?,?,?)", [
                ("a", "queue", "completed"), ("a", "queue", "member_review"),
                ("child", "plan", "issue_status_changed"), (None, "plan", "plan_revised"),
                (None, "plan", "heartbeat"), ("b", "queue", "issue_details_updated"),
                ("a", "another", "completed")])
            for technical in (True, False):
                items, plans = board_revisions(con, technical_only=technical)
                for ident in ("a", "b", "absent"):
                    for plan in (None, "plan", "missing"):
                        self.assertEqual(max(items.get(ident, 0), plans.get(plan, 0)),
                                         revision(con, ident, plan, technical_only=technical))

    def test_return_receipt_requires_the_assigned_keys_and_typed_evidence(self):
        evidence = {"source":"readback#1","summary":"Compared count","expected":1,"observed":1}
        gated_failure = {
            "format": "toolkit.failure.v1",
            "failure_level": "execution_stop",
            "goal_achievability": "unproven",
            "category": "external_blocker",
            "summary": "Reviewer credentials unavailable",
            "tried": [{"hypothesis": "Open portal as member", "action": "GET /delivery", "observed": "403", "evidence": "log#1", "ruled_out": True}],
            "consulted_sources": [{"source": "live_system", "reference": "GET /delivery", "finding": "Requires reviewer role"}],
            "remaining_hypotheses": [{"hypothesis": "Grant reviewer access", "next_action": "Ask admin to grant reviewer role", "requires": "external_access"}],
            "unblock_condition": "Reviewer role granted for test account",
            "continuable": False,
        }
        receipt = {"format":"toolkit.return.v1","assignment_id":"a","results":[
            {"key":"one","outcome":"observed","evidence":evidence},
            {"key":"two","outcome":"blocked","failure_receipt":gated_failure,"next":"Ask admin to grant reviewer role"}]}
        self.assertEqual(read_receipt(json.dumps(receipt),"a",["one","two"]),receipt)
        # A short/incomplete failure return remains unfinished, not a confirmed blocker.
        hollow = {"format":"toolkit.return.v1","assignment_id":"a","results":[
            {"key":"one","outcome":"observed","evidence":evidence},{"key":"two","outcome":"blocked","next":"Reviewer access"}]}
        retained = read_receipt(json.dumps(hollow),"a",["one","two"])
        self.assertEqual("observed", retained["results"][0]["outcome"])
        self.assertEqual("partial", retained["results"][1]["outcome"])
        self.assertNotIn("failure_receipt", retained["results"][1])
        # Standalone toolkit.failure.v1 receipt is accepted for whole-assignment failure.
        standalone = {**gated_failure, "assignment_id": "a", "delivery_key": "one"}
        self.assertEqual(read_receipt(json.dumps(standalone), "a", ["one"]), standalone)
        keyed = {**receipt, "results":{r["key"]:r for r in receipt["results"]}}
        with self.assertRaises(ValueError):
            read_receipt(json.dumps(keyed),"a",["one","two"])
        with self.assertRaises(ValueError):
            read_receipt(json.dumps(receipt),"other",["one","two"])
        with self.assertRaises(ValueError):
            read_receipt(json.dumps(receipt),"a",["one"])
        evidence["observed"]=True
        retained = read_receipt(json.dumps(receipt),"a",["one","two"])
        self.assertEqual("partial", retained["results"][0]["outcome"])
        self.assertTrue(retained["results"][0]["reported_evidence"]["observed"])
        self.assertEqual("blocked", retained["results"][1]["outcome"])





    def test_packet_browser_scope_uses_bound_plan_without_leaking_to_other_routes(self):
        from dispatch import authorized_browser_scope
        self.call("release", {"batch":"existing-batch"})
        packet, = self.store.get_task(self.queue)["items"]
        self.assertEqual("SAMPLE UAT / Ego Lite", packet["payload"]["browser_scope"])
        # Previously deployed packets omitted this duplicate saved-plan field.
        packet = {**packet, "payload":{k:v for k,v in packet["payload"].items() if k != "browser_scope"}}
        self.assertEqual("SAMPLE UAT / Ego Lite", authorized_browser_scope(self.cfg, packet))
        copied = {**packet, "task_id":self.originals}
        self.assertIsNone(authorized_browser_scope(self.cfg, copied))
        self.assertIn("unmatched dispatch packet", bridge.assignment_access(self.cfg, copied))
        changed = {**packet, "payload":{**packet["payload"],"browser_scope":"Other / Ego Lite"}}
        self.assertIsNone(authorized_browser_scope(self.cfg, changed))
        self.assertIn("unmatched dispatch packet", bridge.assignment_access(self.cfg, changed))


    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.primary, self.secondary = root/"primary", root/"secondary"
        for workspace in (self.primary, self.secondary):
            workspace.mkdir()
        self.store = bridge.Store(root/"ledger.sqlite3")
        self.queue = self.store.create_task("Existing queue", "Deliver SAMPLE work", project_tag="SAMPLE")["id"]
        self.originals = self.store.create_task("Original delivery", "Acceptance", project_tag="SAMPLE")["id"]
        self.original = self.store.add_item(self.originals,"report","Original report",payload={"criteria":"Read back total"})
        plan = {"task":self.originals, "batch":"existing-batch", "supervisor":"Existing supervisor",
                "browser_scope":"SAMPLE UAT / Ego Lite", "brief":"Private instructions",
                "packets":[{"reference":"uat-01", "title":"Authorized checks", "covers":["report"],
                            "instructions":{"report":"Private page check"}}]}
        (root/"plan.json").write_text(json.dumps(plan),encoding="utf-8")
        self.cfg = {"workspace":str(self.primary),"db":str(root/"ledger.sqlite3"),"python":sys.executable,
                    "launcher":str(root),"queue":self.queue,"board_project_tag":"SAMPLE",
                    "dispatch_plan":str(root/"plan.json"),"publisher":{"host":"private-deployment"},
                    "oracle_status":str(root/"oracle.json"),"oracle_receipts":str(root/"private-receipts.json")}
        self.file = root/"config.json"
        self.file.write_text(json.dumps(self.cfg),encoding="utf-8")
        self.launch = self.enterContext(patch.object(bridge,"launch",autospec=True))
        self.brief = {"key":"quarter","title":"Quarterly total","brief":"Internal export","criteria":"Total equals the ledger."}

    def call(self, action, args):
        return bridge.call(str(self.file),action,args)

    def test_concurrent_mcp_assignments_wait_then_share_one_item_per_key(self):
        script = """
import json, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import bridge
with patch.object(bridge, 'launch'):
    print('ready', flush=True)
    print(json.dumps(bridge.call(sys.argv[2], 'toolkit', json.loads(sys.argv[3]))))
"""
        callers = []
        with closing(sqlite3.connect(self.store.db)) as writer:
            writer.execute("PRAGMA journal_mode=DELETE")
            writer.execute("BEGIN EXCLUSIVE")
            try:
                for key in ("one", "one", "two"):
                    args = {"workspace": str(self.secondary), "assign": {
                        **self.brief, "key": key, "business_objects": ["field:amount"]}}
                    proc = subprocess.Popen(
                        [sys.executable, "-X", "utf8", "-c", script, str(DSH),
                         str(self.file), json.dumps(args)], text=True, encoding="utf-8",
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    callers.append(proc)
                for proc in callers:
                    self.assertEqual(proc.stdout.readline().strip(), "ready")
                # Hold beyond the former two-second constructor probe.
                with self.assertRaises(subprocess.TimeoutExpired):
                    callers[0].wait(timeout=2.3)
            finally:
                writer.rollback()
                outputs = [p.communicate(timeout=12) for p in callers]
        for proc, (_, err) in zip(callers, outputs):
            self.assertEqual(proc.returncode, 0, err)
        a, b, c = [json.loads(out)["id"] for out, _ in outputs]
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        with self.store.read_snapshot() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM items WHERE key IN ('one','two')").fetchone()[0], 2)
            for ident in (a, c):
                self.assertEqual(con.execute("SELECT resource FROM item_resources WHERE item_id=?",
                                             (ident,)).fetchone()[0], "field:amount")

    def test_resource_error_rolls_back_new_workspace_and_item(self):
        with self.store.read_snapshot() as con:
            before = con.execute("SELECT count(*) FROM tasks").fetchone()[0]
        with patch.object(bridge.Store, "_set_resources_locked", side_effect=ValueError("bad resource")):
            with self.assertRaisesRegex(ValueError, "bad resource"):
                self.call("assign", {**self.brief, "workspace": str(self.secondary),
                                     "business_objects": ["field:amount"]})
        with self.store.read_snapshot() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM tasks").fetchone()[0], before)
            self.assertIsNone(con.execute("SELECT id FROM items WHERE key='quarter'").fetchone())
        self.launch.assert_not_called()

    def test_isolate_key_workspace_project_and_member_projection(self):
        other = {"workspace":str(self.secondary)}
        scopes = [{},other,{**other,"project_tag":"Release"}, {"workspace":str(self.primary),"project_tag":None}]
        assigned = [self.call("assign",{**self.brief,**s}) for s in scopes]
        self.assertEqual(len({i["id"] for i in assigned}),4)
        self.assertEqual([i["project_tag"] for i in assigned],["SAMPLE",None,"Release",None])
        self.assertEqual(self.call("assign",{**self.brief,**other})["id"],assigned[1]["id"])
        for s,i in zip(scopes,assigned):
            self.assertEqual(self.call("status",{**s,"key":"quarter"})["id"],i["id"])
        with self.assertRaisesRegex(Exception,"different content"):
            self.call("assign",{**self.brief,**other,"brief":"Other instructions"})
        scope = resolve_scope(self.store,self.cfg,other)
        claimed = self.store.claim(scope["queue"],"review test")
        self.store.abandon(claimed["id"],claimed["claim_token"],"Ready for inspection")
        result = self.call("review",{**other,"key":"quarter","decision":"verified","note":"Read back the ledger",
                                    "evidence":{"source":"fixture","summary":"Compared value","expected":42,"observed":42}})
        self.assertEqual(result["state"],"completed")
        self.assertEqual(self.call("status",{"key":"quarter"})["state"],"pending")
        board = self.call("board",{})
        self.assertEqual(board["project"],"SAMPLE")
        self.assertEqual({r["id"] for r in board["rows"]},{assigned[0]["id"],self.original["id"]})
        self.assertNotIn(self.brief["brief"],json.dumps(board))
        self.assertNotIn(str(self.secondary),json.dumps(board))

    def test_read_unbound_workspace_never_creates_a_queue_or_selects_primary(self):
        with self.store.tx() as con:
            before = con.execute("SELECT count(*) FROM tasks").fetchone()[0]
        self.assertEqual(self.call("status",{"workspace":str(self.secondary)})["items"],[])
        with self.store.tx() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM tasks").fetchone()[0],before)
        for path in (str(self.secondary/"missing"),"relative"):
            with self.assertRaisesRegex(ValueError,"existing absolute"):
                self.call("status",{"workspace":path})
        with self.assertRaisesRegex(ValueError,"No delivery batch"):
            self.call("release",{"workspace":str(self.secondary),"project_tag":"SAMPLE","batch":"existing-batch"})
        with self.assertRaisesRegex(ValueError,"No member board"):
            self.call("board",{"workspace":str(self.secondary),"project_tag":"SAMPLE"})

    def test_worker_rejects_a_secondary_queue_reclassified_outside_its_binding(self):
        args = {"workspace":str(self.secondary), "project_tag":"Release"}
        scope = resolve_scope(self.store, self.cfg, args, create=True)
        item = self.store.add_item(scope["queue"], "release-work", "Existing scoped assignment")
        self.store.task_classify(scope["queue"], project_tag="Other")
        with self.assertRaisesRegex(ValueError, "reclassified outside the workspace binding"):
            resolve_scope(self.store, self.cfg, args)
        with self.assertRaisesRegex(ValueError, "reclassified outside the workspace binding"):
            worker_scope(self.store, self.cfg, scope["queue"])
        admission = self.store.get_provider_admission(item["id"])
        self.assertFalse(admission["ready"])
        self.assertIn("project_scope_changed", [reason["code"] for reason in admission["reasons"]])
        current, = self.store.get_task(scope["queue"])["items"]
        self.assertEqual("pending", current["state"])

    def test_dispatch_overlaps_ready_items_in_primary_and_routed_queues(self):
        class Idle(Exception):
            pass

        started = Queue()
        finished = Queue()
        release = threading.Event()
        def turn(store, scope, item):
            started.put((item["id"], scope["workspace"]))
            release.wait()
            store.abandon(item["id"], item["claim_token"], "Turn returned for review")
            finished.put(item["id"])

        cfg = {**self.cfg, "publisher":None}
        other = resolve_scope(self.store,cfg,{"workspace":str(self.secondary)},create=True)
        labelled = resolve_scope(self.store,cfg,{"workspace":str(self.secondary),"project_tag":"Release"},create=True)
        # No SDK spawn callback in this simulated worker. Test overlap after admission;
        # native start spacing and single-trial exclusion are covered in test_start_gate.
        with patch("start_gate.StartGate", return_value=None), patch.object(bridge,"run_item",turn), patch.object(bridge,"worker_lock",lambda _: nullcontext(True)), \
                patch("dispatch_health.WakeLatch.wait",side_effect=Idle), ThreadPoolExecutor(1) as dispatcher:
            for serve,scopes in ((bridge.serve,[cfg,cfg,other,labelled]),(bridge.serve_workspaces,[cfg,cfg,other,labelled])):
                release.clear()
                assigned = [(self.store.add_item(s["queue"], f"{serve.__name__}-{n}", "Ready")["id"],s["workspace"])
                            for n,s in enumerate(scopes)]
                waiting = self.store.add_item(scopes[0]["queue"],"later-"+serve.__name__,"Dependent",depends_on=[assigned[0][0]])
                workers = []
                poller = dispatcher.submit(serve,cfg,self.store)
                try:
                    for _ in assigned:
                        workers.append(started.get(timeout=5))
                    with self.assertRaises(Idle):
                        poller.result(timeout=5)
                    self.assertCountEqual(workers,assigned)
                    with self.store.tx() as con:
                        states = dict(con.execute("SELECT id,state FROM items"))
                    self.assertEqual([states[i] for i,_ in assigned],["running"]*len(assigned))
                    self.assertEqual(states[waiting["id"]],"pending")
                finally:
                    release.set()
                    for _ in workers:
                        finished.get(timeout=5)

    def test_dispatch_does_not_gate_independent_work_on_checkpoint_cadence(self):
        for key in ("a","b"):
            self.store.add_item(self.queue,key,"Independent")
        self.store.configure_task(self.queue, checkpoint_every=1)
        first = claim_work(self.store,self.cfg)
        self.assertEqual(first["key"],"a")
        self.assertTrue(self.store.resume_packet(first["id"], first["claim_token"])["budget"]["checkpoint_due"])
        self.assertEqual(claim_work(self.store,self.cfg)["key"],"b")
        self.store.checkpoint(first["id"],first["claim_token"],{"progress":"saved"})
        self.assertIsNone(claim_work(self.store,self.cfg))

    def test_matching_project_does_not_grant_primary_browser_or_oracle(self):
        (self.secondary / "tools").mkdir()
        (self.secondary / "tools/yonbip-ego-kit.mjs").touch()
        scope = resolve_scope(self.store,self.cfg,{"workspace":str(self.secondary),"project_tag":"SAMPLE"},create=True)
        for private in ("publisher","oracle_status","oracle_receipts","dispatch_plan","member_board"):
            self.assertNotIn(private,scope)
        self.assertEqual(worker_scope(self.store,self.cfg,scope["queue"]),scope)
        # Drive the real worker/checkpoint path with a recording launcher, not live YonCode.
        item = self.store.add_item(scope["queue"],"uat-01","Different job",payload={
            "batch":"existing-batch","source_task":self.originals,"browser_scope":"SAMPLE UAT / Ego Lite",
            "brief":"Internal check","criteria":"Compare the values."})
        calls = []
        class RecordingSession:
            id = "test-session"
            agent = SimpleNamespace()
            def __enter__(self): return self
            def __exit__(self,*exc): return False
            def turn(self,prompt,on_update):
                calls.append(prompt)
                on_update({"sessionUpdate":"agent_message_chunk","content":{"text":"Checked"}})
                return {"stopReason":"end_turn"}
        def open_workspace(path, resume, permission):
            calls.append((path,resume,permission))
            return RecordingSession()
        with patch.dict(sys.modules,yoncode=SimpleNamespace(open_workspace=open_workspace)):
            bridge.run_item(self.store,scope,self.store.claim(scope["queue"],"routing test"))
        self.assertEqual(calls[0],(self.secondary,None,"BYPASS_PERMISSIONS"))
        self.assertIn("Do not use Computer Use or operate a browser",calls[1])
        self.assertNotIn("yonbip-ego-kit", calls[1])
        self.assertNotIn("Ego Lite",calls[1])
        current = self.call("status",{"workspace":str(self.secondary),"project_tag":"SAMPLE","key":item["key"]})
        self.assertEqual((current["state"],current["checkpoint"]["reply"]),("needs_verification","Checked"))
        self.assertEqual(self.call("status",{})["items"],[])

    def test_duplicate_business_key_on_labelled_board_keeps_each_public_title_and_id(self):
        self.cfg["labels"] = {"report":"Original public title"}
        self.file.write_text(json.dumps(self.cfg),encoding="utf-8")
        created = self.call("assign",{**self.brief,"key":"report","workspace":str(self.secondary),"project_tag":"SAMPLE"})
        rows = {r["id"]:r for r in self.call("board",{})["rows"]}
        self.assertEqual(rows[self.original["id"]]["title"],"Original public title")
        self.assertEqual(rows[created["id"]]["title"],self.brief["title"])
        self.assertNotIn("tracking",rows[created["id"]])

    def test_legacy_release_tracking_and_original_review(self):
        first = self.call("release",{"batch":"existing-batch"})
        second = self.call("release",{"batch":"existing-batch","workspace":str(self.primary)})
        self.assertEqual(first,second)
        item = self.store.get_task(self.queue)["items"][0]
        self.assertEqual(item["id"],first["assignments"][0]["id"])
        self.assertEqual(authorized_browser_scope(self.cfg,item),"SAMPLE UAT / Ego Lite")
        board = self.call("board",{})
        self.assertEqual(len(board["rows"]),1)
        row = board["rows"][0]
        self.assertEqual((row["id"],row["key"],row["group"]),(self.original["id"],"report","Delivery"))
        self.assertEqual(row["tracking"],[{"owner":"Local YonCode","reference":"uat-01","status":"Queued"}])
        self.call("review_delivery",{"key":"report","verdict":"accepted","note":"Equal totals","source":"ledger",
                                     "expected":42,"observed":42})
        self.assertEqual(self.call("board",{})["rows"][0]["state"],"Accepted")

    def test_migration_preserves_existing_queue_and_unowned_settings(self):
        (Path(self.cfg["launcher"])/"yoncode.py").touch()
        cfg = dict(self.cfg)
        cfg.pop("board_project_tag")
        cfg.update(history={"directory":"private history"},labels={"x":"Public display"})
        self.file.write_text(json.dumps(cfg),encoding="utf-8")
        bind(self.file,Path(cfg["db"]),self.primary,Path(cfg["launcher"]))
        after = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual({k:after[k] for k in cfg},cfg)
        self.assertEqual(after["workspace_defaults"],{str(self.primary):"SAMPLE"})
        self.assertEqual(after["board_project_tag"],"SAMPLE")
        new_cfg = self.file.with_name("new.json")
        new_queue = bind(new_cfg,Path(cfg["db"]),self.secondary,Path(cfg["launcher"]))
        self.assertIsNone(new_queue["project_tag"])

    def test_rebind_removes_retired_permit_registry_without_changing_execution_policy(self):
        (Path(self.cfg["launcher"]) / "yoncode.py").touch()
        cfg = {**self.cfg, "yoncode_permission_mode": "ASK",
               "operator_one_shot_permits": {"old": {"expires_at": 1}}}
        self.file.write_text(json.dumps(cfg), encoding="utf-8")
        bind(self.file, Path(cfg["db"]), self.primary, Path(cfg["launcher"]))
        after = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertNotIn("operator_one_shot_permits", after)
        for key, value in cfg.items():
            if key != "operator_one_shot_permits":
                self.assertEqual(value, after[key])

    def sign_off(self, ident):
        row = next(r for r in decorate(self.store,bridge.public_board(self.store,self.cfg))["rows"] if r["id"]==ident)
        result = apply_receipt(self.store,{**self.cfg,"member_board":{"reviewers":["reviewer"]}},
                               {"id":str(uuid4()),"itemId":ident,"decision":"accept","actor":"reviewer",
                                "revision":row["reviewRevision"],"note":"","at":100.0})
        self.assertEqual(result,"applied")

    def test_claim_skips_signed_off_item_and_worker_gets_full_checklist(self):
        (self.primary / "guides").mkdir()
        (self.primary / "guides/uat.md").touch()
        signed = self.call("assign",self.brief)
        item = self.call("assign",{**self.brief,"key":"next"})
        self.sign_off(signed["id"])
        self.assertEqual(self.call("assign",self.brief)["id"],signed["id"])
        steps = [{"key":"read","title":"Read current export","payload":{"criteria":"Count every row"}},
                 {"key":"later","title":"Prepare summary","depends_on":["read"]}]
        self.call("plan",{"item_id":item["id"],"operation":"set","change_id":"first","expected_revision":0,"steps":steps})
        claim = claim_work(self.store,self.cfg)
        self.assertEqual(claim["id"],item["id"])
        handoff, keys = instructions(self.store,self.cfg,claim)
        self.assertEqual(keys,["next"])
        self.assertIn("guides/uat.md", handoff)
        self.assertNotIn("guides/sample-review.md", handoff)
        self.assertEqual(json.loads(handoff.splitlines()[-1]), {"format":"toolkit.return.v1",
                         "assignment_id":item["id"], "results":[{"key":"next"}]})
        self.assertIn("Read current export",handoff)
        self.assertIn("Count every row",handoff)
        self.assertIn(json.dumps({"error": 'Service returned "not available"'}), handoff)
        self.assertIn('"ruled_out": true or "ruled_out": false as a JSON boolean', handoff)
        self.assertIn("leaves the hypothesis possible or inconclusive", handoff)
        self.assertIn("Prepare summary",handoff)
        self.assertIn("a checklist, never as separate jobs", handoff)
        self.assertIsNone(claim_work(self.store,self.cfg))
        with self.assertRaisesRegex(ValueError,"member has accepted"):
            self.call("review",{"key":"quarter","decision":"retry","note":"Repeat"})

    def test_partially_signed_packet_only_hands_off_remaining_delivery(self):
        planfile = Path(self.cfg["dispatch_plan"])
        plan = json.loads(planfile.read_text(encoding="utf-8"))
        other = self.store.add_item(self.originals,"other","Other deliverable",payload={"criteria":"Compare outstanding value"})
        plan["packets"][0]["covers"].append("other")
        plan["packets"][0]["instructions"]["other"] = "Perform remaining check"
        planfile.write_text(json.dumps(plan),encoding="utf-8")
        self.call("release",{"batch":"existing-batch"})
        self.sign_off(self.original["id"])
        claim = claim_work(self.store,self.cfg)
        handoff, keys = instructions(self.store,self.cfg,claim)
        self.assertEqual(keys,["other"])
        self.assertIn("Perform remaining check",handoff)
        self.assertNotIn("Private page check",handoff)
        self.assertNotIn("Read back total",handoff)
        self.store.abandon(claim["id"],claim["claim_token"],"Paused for review")
        self.store.resolve(claim["id"],"retry","Recheck outstanding work")
        self.sign_off(other["id"])
        self.assertIsNone(claim_work(self.store,self.cfg))


if __name__ == "__main__":
    unittest.main()
