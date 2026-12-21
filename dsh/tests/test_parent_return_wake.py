"""Completed child receipts wake the bound reviewer, not the business executor."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "dsh"), str(ROOT / "runtime")]

import sample_return_wake
from hud_wake import WakeJournal
from runtime import Store


class ParentReturnWakeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "ledger.sqlite3")
        self.task = self.store.create_task("SAMPLE originals", "Verify", project_tag="SAMPLE")["id"]
        self.cursor = self.root / "cursor"
        self.cursor.write_text("0", encoding="ascii")
        self.journal = WakeJournal(self.root / "wake.sqlite3")
        self.thread = "20000000-0000-4000-8000-000000000001"
        self.target = f"workspace:{self.root}"
        self.binding = self.root / "binding.json"
        self.bind()

    def bind(self, **settings):
        self.binding.write_text(json.dumps({"sample_return_wake": {
            "target_id": self.target, "review_thread_id": self.thread,
            "review_policy": {"model": "gpt", "reasoning_effort": "medium"},
            **settings,
        }}), encoding="utf-8")

    def add(self, key, task=None):
        return self.store.add_item(task or self.task, key, key)

    def claim(self, item):
        return self.store.claim(item["task_id"], "test", item_key=item["key"])["claim_token"]

    def wait_for_child(self, parent, child, **settings):
        return self.store.defer(parent["id"], self.claim(parent), {}, "Review the returned evidence",
                                wait_for=f"yoncode-followup:{child['id']}", **settings)

    def complete(self, child):
        self.store.complete(child["id"], self.claim(child),
                            {"source": "verified-diagnosis", "summary": "Diagnosis recorded",
                             "expected": {"diagnosis": True}, "observed": {"diagnosis": True}})
        with self.store.read_snapshot() as con:
            return con.execute("SELECT max(seq) FROM events WHERE item_id=? AND action='completed'",
                               (child["id"],)).fetchone()[0]

    def deliver(self, **settings):
        return sample_return_wake.deliver(self.store.db, self.cursor, "codex", self.target,
                                       journal_db=self.journal.db_path, binding=self.binding, **settings)

    def waits(self):
        with self.store.read_snapshot() as con:
            return con.execute("""SELECT i.id, i.state, i.attempt, i.checkpoint, i.evidence,
                                  i.claim_token, w.wait_for FROM items i JOIN item_waits w ON w.item_id=i.id
                                  ORDER BY i.id""").fetchall()

    def expire_behind_cursor(self):
        self.bind(pending_review=True)
        item = self.add("interrupted")
        request = self.store.attempt_start(item["id"], self.claim(item), "yoncode")["id"]
        with self.store.tx() as con:
            scope = dict(queue=self.task, project_tag="SAMPLE", workspace=str(self.root))
            con.execute("INSERT INTO dsh_provider_routes VALUES(?,?,?)", (self.task, json.dumps(scope), 0))
            con.execute("UPDATE items SET lease_until=0, checkpoint=? WHERE id=?",
                        (json.dumps(dict(generation=1, request_id=request)), item["id"]))
        self.store.recover()
        with self.store.read_snapshot() as con:
            seq = con.execute("SELECT seq FROM events WHERE action='lease_expired'").fetchone()[0]
            end = con.execute("SELECT max(seq) FROM events").fetchone()[0]
        self.cursor.write_text(str(end))
        return item, request, seq, end

    def test_expired_attempt_behind_cursor_wakes_only_reviewer_once(self):
        item, request, seq, end = self.expire_behind_cursor()
        for root, excluded in ((self.root / "elsewhere", []), (self.root, [item["id"]])):
            self.assertEqual([], sample_return_wake.expired_reviews(Path(self.store.db), str(root), None, excluded))
        with patch("codex_workspace.review_chat_busy", return_value=False), patch(
                "codex_workspace.start_supervisor", return_value={"stdout": "queued"}) as send:
            self.assertEqual([seq], self.deliver()["seqs"])
            self.assertIn(f"request_id={request}", send.call_args.args[2])
            self.assertFalse(self.deliver()["delivered"])
            send.assert_called_once()
        self.assertEqual(str(end), self.cursor.read_text())
        self.assertEqual("needs_verification", self.store.get_task(self.task)["items"][0]["state"])

    def test_late_return_uses_exact_expiry_and_never_wakes_twice(self):
        item, request, seq, end = self.expire_behind_cursor()
        def late(request_id):
            with self.store.tx() as con:
                self.store.event(con, self.task, item["id"], "terminal_return_review_required",
                                 dict(request_id=request_id, generation=1, reason="no_current_claim"))
        late("another-request")
        self.assertEqual([], sample_return_wake.expired_reviews(Path(self.store.db), str(self.root), None, []))
        late(request)
        with patch("codex_workspace.review_chat_busy", return_value=False), patch(
                "codex_workspace.start_supervisor", return_value={"stdout": "queued"}) as send:
            self.assertEqual([seq], self.deliver()["seqs"])
            late(request)
            self.assertFalse(self.deliver()["delivered"])
            send.assert_called_once()

    def test_background_memory_replaces_count_but_not_original_fence(self):
        from ephemeral_review import BackgroundReviews
        from provider_capacity import set_policy
        self.bind(review_policy={"transport": "ephemeral", "executable": str(self.root / "codex")})
        route = json.loads(self.binding.read_text(encoding="utf-8"))["sample_return_wake"]
        bg = BackgroundReviews(self.journal, self.cursor, route, self.store.db)
        bg.jobs = {"first": {"a"}, "second": {"b"}}
        self.assertTrue(bg.busy(route, {"item_id": "c"}))
        with self.store.tx() as con:
            set_policy(con, "memory", 10)
        with patch("scheduler_pool.probe_memory", return_value={"available_mb": 3072}):
            self.assertFalse(bg.busy(route, {"item_id": "c"}))
            self.assertTrue(bg.busy(route, {"item_id": "b"}))
        with patch("scheduler_pool.probe_memory", return_value={"available_mb": 3071}):
            self.assertTrue(bg.busy(route, {"item_id": "c"}))

    def test_background_parent_never_goes_to_desktop_or_another_busy_original(self):
        from ephemeral_review import BackgroundReviews
        self.bind(review_policy={"transport": "ephemeral", "executable": str(self.root / "codex")})
        route = json.loads(self.binding.read_text(encoding="utf-8"))["sample_return_wake"]
        bg = BackgroundReviews(self.journal, self.cursor, route, self.store.db)
        parent, child = self.add("parent"), self.add("child")
        self.wait_for_child(parent, child)
        self.complete(child)
        with patch("codex_workspace.start_supervisor", side_effect=AssertionError("desktop")), patch(
                "codex_workspace.review_chat_busy", side_effect=AssertionError("history")):
            self.assertTrue(self.deliver()["deferred_to_watcher"])
            bg.jobs["active"] = {parent["id"]}
            self.assertTrue(self.deliver(background=bg)["busy"])
            bg.jobs.clear()
            with patch.object(bg, "submit", return_value={"stdout":"accepted"}) as submit:
                self.assertTrue(self.deliver(background=bg)["delivered"])
                self.assertIn(parent["id"], submit.call_args.args[2])
                self.assertFalse(self.deliver(background=bg)["delivered"])

    def test_fan_out_to_fixed_reviewer_once_without_altering_waits(self):
        child, first, second = (self.add(key) for key in ("child", "parent-one", "parent-two"))
        self.wait_for_child(first, child)
        self.wait_for_child(second, child, blocked=True)
        seq = self.complete(child)
        before = self.waits()
        with patch("codex_workspace.review_chat_busy", return_value=False), patch(
                "codex_workspace.start_supervisor", return_value={"stdout": "queued"}) as send:
            sent = self.deliver()
            self.assertEqual([seq], sent["seqs"])
            self.cursor.write_text("0", encoding="ascii")  # Journal still protects a restored cursor.
            self.assertFalse(self.deliver()["delivered"])
        send.assert_called_once()
        executable, workspace, message = send.call_args.args
        self.assertEqual(("codex", str(self.root)), (executable, workspace))
        self.assertEqual({"thread_id": self.thread, "output_schema": None}, send.call_args.kwargs)
        for token in (first["id"], second["id"], child["id"], f"Hewitt #{seq}", "不要据此"):
            self.assertIn(token, message)
        self.assertEqual(before, self.waits())
        self.assertEqual({seq}, set(self.journal.covered_events("codex", self.target, [seq])))
        self.assertFalse(self.journal.active_return_reviews(self.target))

    def test_busy_then_a_concurrent_return_preserves_both_receipts(self):
        child, parent, ordinary = (self.add(key) for key in ("child", "parent", "ordinary"))
        self.wait_for_child(parent, child)
        seq = self.complete(child)
        with patch("codex_workspace.review_chat_busy", return_value=True), patch(
                "codex_workspace.start_supervisor") as send:
            self.assertTrue(self.deliver()["busy"])
            send.assert_not_called()
        self.assertEqual("0", self.cursor.read_text(encoding="ascii"))

        def queue_first(*_args, **_kwargs):
            with self.store.tx() as con:
                checkpoint = {"yoncode_session": "test-session", "generation": 1,
                              "request_id": "test-request", "returned": 1.0, "error": "test"}
                con.execute("UPDATE items SET state='needs_verification',attempt=1,checkpoint=? WHERE id=?",
                            (json.dumps(checkpoint), ordinary["id"]))
                self.store.event(con, self.task, ordinary["id"], "outcome_unknown", {})
            return {"stdout": "queued"}

        with patch("codex_workspace.review_chat_busy", return_value=False), patch(
                "codex_workspace.start_supervisor", side_effect=queue_first) as send:
            self.assertEqual([seq], self.deliver()["seqs"])
            self.assertEqual(1, send.call_count)
        self.assertEqual(str(seq), self.cursor.read_text(encoding="ascii"))
        with patch("codex_workspace.review_chat_busy", return_value=False), patch(
                "codex_workspace.start_supervisor", return_value={"stdout": "queued"}) as send:
            self.assertTrue(self.deliver()["delivered"])
        self.assertIn(ordinary["id"], send.call_args.args[2])
        self.assertNotIn(parent["id"], send.call_args.args[2])

    def test_pause_during_route_preflight_prevents_stale_delivery(self):
        child, parent = (self.add(key) for key in ("child", "parent"))
        self.wait_for_child(parent, child)
        seq = self.complete(child)

        def preflight(*_args, **_kwargs):
            self.store.pause_task(self.task)
            return False

        with patch("codex_workspace.review_chat_busy", side_effect=preflight), patch(
                "codex_workspace.start_supervisor") as send:
            self.assertFalse(self.deliver()["delivered"])
            send.assert_not_called()
        self.assertEqual(str(seq), self.cursor.read_text(encoding="ascii"))

    def test_exact_cross_queue_wait_requires_both_sample_routes_in_this_workspace(self):
        private = self.store.create_task("Private", "Verify", project_tag="SAMPLE-Private")["id"]
        foreign = self.store.create_task("Foreign", "Verify", project_tag="SAMPLE")["id"]
        child = self.add("private-child", private)
        parent = self.add("sample-parent")
        self.wait_for_child(parent, child)
        foreign_parent = self.add("foreign-parent", foreign)
        self.wait_for_child(foreign_parent, child)
        seq = self.complete(child)
        with self.store.tx() as con:
            for task, tag, workspace in ((self.task, "SAMPLE", self.root), (private, "SAMPLE-Private", self.root),
                                         (foreign, "SAMPLE", self.root / "other")):
                scope = {"queue": task, "project_tag": tag, "workspace": str(workspace)}
                con.execute("INSERT INTO dsh_provider_routes VALUES(?,?,?)", (task, json.dumps(scope), 0))
        with patch("codex_workspace.review_chat_busy", return_value=False), patch(
                "codex_workspace.start_supervisor", return_value={"stdout": "queued"}) as send:
            self.assertEqual([seq], self.deliver()["seqs"])
        self.assertIn(parent["id"], send.call_args.args[2])
        self.assertNotIn(foreign_parent["id"], send.call_args.args[2])

    def test_stale_generic_and_out_of_scope_waits_do_not_wake(self):
        child, previous, generic, external = (
            self.add(key) for key in ("child", "previous", "generic", "external"))
        self.store.defer(generic["id"], self.claim(generic), {}, "Wait for approval",
                         wait_for=f"sample-supervisor-unlock:{generic['key']}")
        self.wait_for_child(external, child)
        self.bind(external_item_ids=[external["id"]])
        different = self.store.create_task("Other queue", "Verify", project_tag="SAMPLE")["id"]
        self.wait_for_child(self.add("cross-queue", different), child)
        self.complete(child)
        self.wait_for_child(previous, child)  # The old completion predates this wait.
        paused = self.store.create_task("Paused queue", "Verify", project_tag="SAMPLE-Private")["id"]
        paused_child = self.add("paused-child", paused)
        self.wait_for_child(self.add("paused-parent", paused), paused_child)
        self.complete(paused_child)
        self.store.pause_task(paused)
        with patch("codex_workspace.review_chat_busy") as busy, patch(
                "codex_workspace.start_supervisor") as send:
            self.assertFalse(self.deliver()["delivered"])
            busy.assert_not_called()
            send.assert_not_called()

    def exact_scope(self, parents, **settings):
        self.bind(review_policy={"transport":"ephemeral"},
                  dependency_catchup=dict(enabled=True, allowed_parents=[
                      {"task_id": p["task_id"], "item_id": p["id"], "generation": p["attempt"]}
                      for p in parents]),
                  **settings)

    def fake_watcher(self, *, busy=lambda *args: False):
        from unittest.mock import Mock
        return SimpleNamespace(target=self.target, busy=busy,
            submit=Mock(return_value=dict(stdout="synthetic advisory transport, no execution")))

    def watermark(self):
        with self.store.read_snapshot() as con:
            end = con.execute("SELECT max(seq) FROM events").fetchone()[0]
        self.cursor.write_text(str(end), encoding="ascii")
        return end

    def test_existing_watcher_catches_three_old_completed_waits_without_business_change(self):
        tasks = [("late-2590",3,2),("late-2217",2,1),("late-2511",2,1)]
        parents, completions = [],set()
        for label, pg, cg in tasks:
            parent, child = self.add(label), self.add(label+"-child")
            for item, generation in ((parent,pg),(child,cg)):
                for _ in range(generation-1):
                    self.store.defer(item["id"], self.claim(item), {}, "Earlier isolated generation")
            parents.append(self.wait_for_child(parent, child))
            completions.add(self.complete(child))
        waiting = self.wait_for_child(self.add("still-waiting"),self.add("uncompleted"))
        self.exact_scope([*parents, waiting])
        end = self.watermark()
        before = self.waits()
        bg = self.fake_watcher()
        seen = set()
        for tick in range(7):
            with patch("hud_wake.time.time",return_value=10000000000+31*tick):
                result = self.deliver(background=bg,reconcile_dependencies=True)
            if result["delivered"]:
                seen.add(result["seqs"][0])
                self.assertEqual(end, result["through"])
        self.assertEqual(completions, seen)
        self.assertEqual(3, bg.submit.call_count)
        self.assertTrue(all(c.args[1]["dependency_catchup"] for c in bg.submit.call_args_list))
        self.assertEqual(before,self.waits())
        self.assertEqual(str(end),self.cursor.read_text())
        self.assertFalse(self.journal.active_return_reviews(self.target))

    def test_old_completion_can_satisfy_later_wait_but_not_without_exact_opt_in(self):
        parent, child = self.add("wait-late"),self.add("already-done")
        completed = self.complete(child)
        parent_account = self.wait_for_child(parent,child)
        end = self.watermark()
        bg = self.fake_watcher()
        self.exact_scope([dict(parent_account,attempt=parent_account["attempt"]+1)])
        self.assertFalse(self.deliver(background=bg,reconcile_dependencies=True)["delivered"])
        self.exact_scope([parent_account])
        self.assertFalse(self.deliver(background=bg)["delivered"])
        with patch("hud_wake.time.time",return_value=10000000000):
            self.assertEqual([completed],self.deliver(background=bg,reconcile_dependencies=True)["seqs"])
        self.assertEqual(str(end),self.cursor.read_text())
        self.assertIn("只读",bg.submit.call_args.args[2])

    def test_an_exact_legacy_followup_never_enters_yoncode_resume_route(self):
        owner, parent, child = (self.add(key) for key in ("delivery","legacy-leaf","legacy-child"))
        tracked = self.wait_for_child(parent,child)
        with self.store.tx() as con:
            con.execute("UPDATE items SET payload=? WHERE id=?", (
                json.dumps(dict(parent_item_id=owner["id"], non_delivery_followup=True)), parent["id"]))
        seq = self.complete(child)
        self.exact_scope([tracked])
        bg = self.fake_watcher()
        before = self.waits()
        with patch("yoncode_verdict.wake_dependency") as resume:
            # Preserve the existing fast-flow exclusion for these non-delivery leaves.
            self.assertFalse(self.deliver(background=bg)["delivered"])
            bg.submit.assert_not_called()
            with patch("hud_wake.time.time",return_value=10000000000):
                self.assertEqual([seq],self.deliver(background=bg,reconcile_dependencies=True)["seqs"])
            resume.assert_not_called()
        self.assertTrue(bg.submit.call_args.args[1]["dependency_catchup"])
        self.assertEqual(before,self.waits())

    def test_fresh_then_restart_and_duplicate_child_completion_do_not_repeat(self):
        parent, child = self.add("fresh-parent"),self.add("fresh-child")
        parent_account=self.wait_for_child(parent,child)
        first=self.complete(child)
        self.exact_scope([parent_account])
        bg=self.fake_watcher()
        self.assertEqual([first],self.deliver(background=bg)["seqs"])
        self.store = Store(self.store.db)
        self.journal = WakeJournal(self.journal.db_path)
        with self.store.tx() as con:
            item=self.store.row(con,"items",child["id"])
            self.store.event(con,self.task,child["id"],"completed",json.loads(item["evidence"]))
        with patch("hud_wake.time.time",return_value=10000000000):
            self.assertFalse(self.deliver(background=bg,reconcile_dependencies=True)["delivered"])
        self.assertEqual(1,bg.submit.call_count)

    def test_slow_and_fast_overlap_without_suppressing_another_parent(self):
        old, fresh, child = self.add("slow"),self.add("fast"),self.add("shared-receipt")
        old = self.wait_for_child(old,child)
        self.wait_for_child(fresh,child)
        completed = self.complete(child)
        self.exact_scope([old])
        bg = self.fake_watcher()
        self.assertEqual([completed],self.deliver(background=bg,reconcile_dependencies=True)["seqs"])
        self.assertEqual("0",self.cursor.read_text())
        self.assertEqual(old["id"],bg.submit.call_args.args[1]["waiting_parents"][0]["item_id"])
        self.journal = WakeJournal(self.journal.db_path)
        self.assertEqual([completed],self.deliver(background=bg)["seqs"])
        self.assertEqual([fresh["id"]],[w["item_id"] for w in bg.submit.call_args.args[1]["waiting_parents"]])
        self.assertFalse(self.deliver(background=bg,reconcile_dependencies=True)["delivered"])
        self.assertEqual(2,bg.submit.call_count)

    def test_legacy_receipt_covers_only_waits_that_existed_when_sent(self):
        from hud_wake import send_journaled_wake
        old, late, child = self.add("old-wait"),self.add("late-wait"),self.add("done")
        old = self.wait_for_child(old,child)
        seq = self.complete(child)
        send_journaled_wake(self.journal,target_harness="codex",target_id=self.target,mode="dependency_review",
            item_id=old["id"],seqs=[seq],message="legacy delivery",deliver_fn=lambda *_a,**_k: {})
        late = self.wait_for_child(late,child)
        with self.store.tx() as con:
            item = self.store.row(con,"items",child["id"])
            self.store.event(con,self.task,child["id"],"completed",json.loads(item["evidence"]))
        self.exact_scope([old,late])
        self.watermark()
        bg = self.fake_watcher()
        self.assertTrue(self.deliver(background=bg,reconcile_dependencies=True)["delivered"])
        self.assertEqual(late["id"],bg.submit.call_args.args[1]["waiting_parents"][0]["item_id"])

    def test_busy_historical_original_does_not_starve_next_page(self):
        a, b = sorted([self.add("A"),self.add("B")],key=lambda p:p["id"])
        child = self.add("same-child")
        first=self.wait_for_child(a,child)
        second=self.wait_for_child(b,child)
        self.complete(child)
        self.exact_scope([first,second])
        self.watermark()
        bg=self.fake_watcher(busy=lambda route,item:item["waiting_parents"][0]["item_id"]==first["id"])
        with patch("hud_wake.time.time",return_value=10000000000):
            self.assertTrue(self.deliver(background=bg,reconcile_dependencies=True)["busy"])
            self.assertFalse(self.deliver(background=bg,reconcile_dependencies=True)["delivered"])
        self.journal = WakeJournal(self.journal.db_path)
        with patch("hud_wake.time.time",return_value=10000000031):
            self.assertTrue(self.deliver(background=bg,reconcile_dependencies=True)["delivered"])
        self.assertEqual(second["id"],bg.submit.call_args.args[1]["waiting_parents"][0]["item_id"])

    def test_history_revalidates_pause_withdrawal_generation_and_evidence_before_wake(self):
        for key in ("pause","withdrawn","generation","old-proof"):
            with self.subTest(key=key):
                task=self.store.create_task(key,"read",project_tag="SAMPLE")["id"]
                parent,child=self.add(key+"-parent",task),self.add(key+"-child",task)
                grant=self.wait_for_child(parent,child)
                self.complete(child)
                self.exact_scope([grant])
                self.watermark()
                def changed(*args):
                    if key=="withdrawn":
                        self.exact_scope([grant],external_item_ids=[parent["id"]])
                    elif key=="pause":
                        self.store.pause_task(task)
                    else:
                        with self.store.tx() as con:
                            if key=="generation":
                                con.execute("UPDATE items SET attempt=attempt+1 WHERE id=?",(parent["id"],))
                            else:
                                con.execute("UPDATE items SET attempt=attempt+1 WHERE id=?",(child["id"],))
                    return False
                self.thread = str(uuid4())
                self.exact_scope([grant])
                bg=self.fake_watcher(busy=changed)
                self.assertFalse(self.deliver(background=bg,reconcile_dependencies=True)["delivered"])
                bg.submit.assert_not_called()

    def test_historical_turn_requires_confirmed_read_only_catalog_before_start(self):
        from ephemeral_review import BackgroundReviews
        from unittest.mock import Mock
        self.bind(review_policy={"transport":"ephemeral","executable":str(self.root/"codex"),
                                 "model":"test-model","reasoning_effort":"low"})
        route=json.loads(self.binding.read_text(encoding="utf8"))["sample_return_wake"]
        observer=BackgroundReviews(self.journal,self.cursor,route,self.store.db)
        tid = str(uuid4())
        scope = {"thread":{"id":tid,"cwd":str(self.root),"ephemeral":True,"path":None},
                 "model":"test-model","reasoningEffort":"low","approvalPolicy":"never",
                 "sandbox":{"type":"readOnly","networkAccess":False}}
        writable = {"data":[{"name":"yonclaw_tasks","serverCapabilities":{},"tools":{"toolkit":{}}}]}
        insufficient = {"data":[{"name":"yonclaw_tasks","serverCapabilities":{},
                                 "tools":{"task_get_task":{}}}]}
        for settings, inventory in ((dict(scope,approvalPolicy="on-request"), {"data":[]}),
                                    (scope, writable), (scope, insufficient), (scope, {"data":[]}),
                                    (scope, {"data":[],"nextCursor":"partial"}),
                                    (scope, {"data":[{"name":"unproven","tools":{}}]})):
            with self.subTest(reason=settings["approvalPolicy"],catalog=inventory):
                def call(method, params):
                    self.assertNotEqual("turn/start",method)
                    return {"thread/start":settings,
                            "mcpServerStatus/list":inventory,"thread/unsubscribe":{}}[method]
                server=SimpleNamespace(call=Mock(side_effect=call))
                with patch.object(observer,"open",return_value=server), self.assertRaisesRegex(RuntimeError,"Dependency review"):
                    observer.submit("simulated",{"dependency_catchup":True},"no business actions")
                self.assertIn("thread/unsubscribe",[p.args[0] for p in server.call.call_args_list])

    def test_scope_revoked_after_native_preflight_prevents_turn(self):
        from ephemeral_review import BackgroundReviews
        from unittest.mock import Mock
        self.bind(review_policy={"transport":"ephemeral","executable":str(self.root/"codex"),
                                 "model":"test-model","reasoning_effort":"low"})
        route=json.loads(self.binding.read_text(encoding="utf8"))["sample_return_wake"]
        observer=BackgroundReviews(self.journal,self.cursor,route,self.store.db)
        response={"thread":{"id":str(uuid4()),"cwd":str(self.root),"ephemeral":True,"path":None},
                  "model":"test-model","reasoningEffort":"low","approvalPolicy":"never",
                  "sandbox":{"type":"readOnly","networkAccess":False}}
        revised=Mock(return_value=False)
        inventory={"data":[{"name":"yonclaw_tasks","serverCapabilities":{},
                            "tools":{"task_get_task":{},"task_get_attempt_evidence":{}}}]}
        server=SimpleNamespace(call=Mock(side_effect=lambda method,args:{
            "thread/start":response,"mcpServerStatus/list":inventory,"thread/unsubscribe":{}
        }[method]))
        with patch.object(observer,"open",return_value=server), self.assertRaisesRegex(RuntimeError,"changed"):
            observer.submit("simulated",{"dependency_catchup":True},"read",verify_current=revised)
        revised.assert_called_once_with()
        self.assertEqual(["thread/start","mcpServerStatus/list","thread/unsubscribe"],
                         [p.args[0] for p in server.call.call_args_list])

    def test_host_confirmed_no_turn_can_retry_but_transport_ambiguity_cannot(self):
        from hud_wake import DependencyWakeNotStarted
        from subprocess import TimeoutExpired
        for case in ("proof-changed","unknown-transport"):
            with self.subTest(case=case):
                parent,child = self.add(f"{case}-parent"),self.add(f"{case}-child")
                parent = self.wait_for_child(parent,child)
                self.complete(child)
                self.exact_scope([parent])
                self.watermark()
                bg=self.fake_watcher()
                error=(DependencyWakeNotStarted("stale before turn/start") if case=="proof-changed"
                       else TimeoutExpired("turn/start",60))
                bg.submit.side_effect=[error,{"stdout":"test observation"}]
                with patch("hud_wake.time.time",return_value=10000000100):
                    if case=="proof-changed":
                        self.assertIn("dependency_no_turn",self.deliver(background=bg,reconcile_dependencies=True))
                    else:
                        with self.assertRaisesRegex(RuntimeError,"left uncertain"):
                            self.deliver(background=bg,reconcile_dependencies=True)
                for tick in (131,162,193):
                    with patch("hud_wake.time.time",return_value=10000000000+tick):
                        self.deliver(background=bg,reconcile_dependencies=True)
                self.assertEqual(2 if case=="proof-changed" else 1,bg.submit.call_count)

    def test_historical_policy_uses_thread_scoped_read_inventory(self):
        from ephemeral_review import verify_dependency_review_scope
        from unittest.mock import Mock
        tid=str(uuid4())
        server=SimpleNamespace(call=Mock(return_value={"data":[{
            "name":"yonclaw_tasks","serverCapabilities":{},
            "tools":{"task_get_task":{},"task_get_attempt_evidence":{}}}],"nextCursor":None}))
        verify_dependency_review_scope(server,tid,
            {"approvalPolicy":"never","sandbox":{"type":"readOnly","networkAccess":False}})
        server.call.assert_called_once_with("mcpServerStatus/list",
            {"threadId":tid,"limit":100,"detail":"toolsAndAuthOnly"})

if __name__ == "__main__":
    unittest.main()
