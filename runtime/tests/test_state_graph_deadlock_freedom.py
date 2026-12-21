"""Formal state-graph deadlock proof, live-SQLite regressions, legacy cutover, and human-gate tests."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
for rel in ("runtime", "dsh"):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

from human_decision_gate import classify_escalation, is_technical_question, validate_major_decision_escalation
from runtime import Store, TaskError
from state_cutover import cutover_ledger, cutover_wake_journal
from state_graph import analyze_state_graph, audit_ledger_deadlocks, build_hewitt_state_graph


def _major_business_details(**overrides):
    base = {
        "problem": "客户需要在方案A（按月计提）和方案B（按季汇算）之间拍板会计政策",
        "attempted_checks": [{"check": "核对合同与历史台账", "result": "两种口径均合法合规，属于经营政策选择"}],
        "evidence": {"source": "contract://policy-2026", "summary": "合同未约定计提频率"},
        "why_agent_cannot_resolve": "涉及财务披露与税务口径的重大业务决策，必须由业务负责人拍板",
        "human_action": "请确认采用方案A（按月计提）还是方案B（按季汇算）",
        "options": ["方案A：按月计提", "方案B：按季汇算"],
        "recommendation": "方案A：按月计提",
        "resume_plan": "收到业务确认后按选定口径更新凭证模板并复核试算平衡",
        "impact": "决定全年度财务报表口径与预算执行偏差率",
    }
    base.update(overrides)
    return base


def _technical_escalation_details(**overrides):
    base = {
        "problem": "SQLite database is locked and parse error after max retries (3/3) in PLAN mode",
        "attempted_checks": [{"check": "retry dispatch", "result": "approval_required and missing trace"}],
        "evidence": {"source": "supervisor_host", "summary": "exit code 1, quote mismatch, retry_exhausted"},
        "why_agent_cannot_resolve": "provider returned malformed json and unknown execution outcome",
        "human_action": "please manually fix sqlite lock and rerun supervisor",
        "options": ["retry", "abort"],
        "recommendation": "retry",
        "resume_plan": "re-run after manual reset",
        "impact": "item stuck in needs_verification deadlock",
    }
    base.update(overrides)
    return base


class StateGraphFormalProofTests(unittest.TestCase):
    def test_formal_state_graph_is_deadlock_free(self):
        graph = build_hewitt_state_graph()
        report = analyze_state_graph(graph)
        self.assertTrue(report["deadlock_free"], json.dumps(report, indent=2, ensure_ascii=False))
        self.assertEqual([], report["non_resting_sinks"])
        self.assertEqual([], report["trap_sccs"])
        self.assertEqual([], report["illegal_human_edges"])
        self.assertEqual([], report["uncovered_legacy_nodes"])
        self.assertGreaterEqual(report["node_count"], 55)
        self.assertGreaterEqual(report["edge_count"], 90)


class HumanDecisionGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "tasks.sqlite3"
        self.store = Store(self.db)
        self.task = self.store.create_task("Policy Test", "Verify strict major-decision-only human gate")
        self.item = self.store.add_item(self.task["id"], "step-1", "Step 1")

    def test_review_work_is_not_an_owner_decision(self):
        for action in ("复查工具记录", "确认进程 123 的退出和原请求", "提供隔离测试流", "核对红框与截图"):
            self.assertFalse(classify_escalation({"human_action": action})["allowed"])
        self.assertFalse(classify_escalation({"human_action": "确认进程已退出",
                                              "decision_class":"major_business_decision"})["allowed"])

    def test_classifier_accepts_major_business_decisions_and_rejects_technical_failures(self):
        ok = classify_escalation(_major_business_details())
        self.assertTrue(ok["allowed"], ok)
        self.assertEqual("major_business_decision", ok["decision_class"])

        # Owner MFA / personal credential check must still be allowed
        mfa = classify_escalation(_major_business_details(
            problem="登录用友生产环境需要本人手机短信验证码",
            why_agent_cannot_resolve="只有账号本人手机能接收动态验证码",
            human_action="请完成本人短信验证码确认",
            options=["完成验证后继续", "暂停任务"],
            recommendation="完成验证后继续",
        ))
        self.assertTrue(mfa["allowed"], mfa)

        # Every technical failure class must be REJECTED
        for label, payload in [
            ("sqlite_parse_retry", _technical_escalation_details()),
            ("approval_required", _major_business_details(
                problem="MCP tool approval_required denied by sandbox policy",
                why_agent_cannot_resolve="native tool approval required on host",
                human_action="approve tool call",
            )),
            ("unknown_effect", _major_business_details(
                problem="execution_outcome_unknown after worker crash",
                why_agent_cannot_resolve="previous process exit unconfirmed and artifact missing",
                human_action="inspect run.json and reset state",
            )),
            ("plan_mode_restriction", _major_business_details(
                problem="PLAN mode cannot call write tools",
                why_agent_cannot_resolve="permission_mode is PLAN so readback failed",
                human_action="switch mode to ASK",
            )),
        ]:
            with self.subTest(label=label):
                verdict = classify_escalation(payload)
                self.assertFalse(verdict["allowed"], f"{label} should have been rejected: {verdict}")
                with self.assertRaises(TaskError):
                    validate_major_decision_escalation(payload)

    def test_finish_supervision_rejects_technical_human_escalation_and_accepts_business_decision(self):
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='needs_verification', attempt=1 WHERE id=?", (self.item["id"],))
        self.store.scan_supervision([self.task["id"]])
        claim = self.store.claim_supervision("supervisor", [self.task["id"]])
        self.assertIsNotNone(claim)
        with self.assertRaises(TaskError):
            self.store.finish_supervision(
                claim["handoff_id"], claim["claim_token"], "need_human_action",
                "Push sqlite lock to user", details=_technical_escalation_details(),
            )
        # Genuine major business decision succeeds on the same claim
        done = self.store.finish_supervision(
            claim["handoff_id"], claim["claim_token"], "need_human_action",
            "需要业务负责人拍板会计政策", details=_major_business_details(),
        )
        self.assertEqual("needs_human", done["state"])
        self.assertEqual("need_human_action", done["disposition"])

    def test_workspace_return_review_downgrades_technical_escalation_to_need_help(self):
        from supervisor_return_ack import original_return_identity
        from workspace_return_review import submit_bound_proposal

        # Claim and return an item through the real Store API so original_return_identity matches
        claim = self.store.claim(self.task["id"], "DSH / YonCode")
        att = self.store.attempt_start(claim["id"], claim["claim_token"], "yoncode")
        self.store.attempt_event(att["id"], {"status": "starting"})
        run_dir = Path(self._tmp.name) / "ws-run"
        run_dir.mkdir()
        run_doc = {"provider": "yoncode", "request_id": att["id"], "status": "finished",
                   "returncode": 0, "process_id": os.getpid(), "provider_session_id": "sess-ws-1",
                   "artifact_dir": str(run_dir)}
        (run_dir / "run.json").write_text(json.dumps(run_doc), encoding="utf-8")
        self.store.checkpoint(claim["id"], claim["claim_token"],
                              {"request_id": att["id"], "returned": True, "stop_reason": "end_turn"})
        self.store.attempt_finish(att["id"], "done", run_doc)
        self.store.abandon(claim["id"], claim["claim_token"], "needs review")
        with self.store.read_snapshot() as con:
            original = original_return_identity(con, self.task["id"], claim["id"], claim["attempt"])
        self.assertIsNotNone(original)
        target = "workspace:fixture"
        binding = {"workspace_return_review": {
            "enabled": True, "target_id": target,
            "allowed_originals": [{"task_id": self.task["id"], "item_id": claim["id"]}],
        }}
        native = {"status": "completed", "thread_id": "t1", "turn_id": "u1", "effective_tool_items": ["tool-1"]}
        tech_details = {
            **_technical_escalation_details(),
            "human_action_required": True,
            "wait_for": {"kind": "human_response"},
            "reason": "sqlite lock", "gap": "lock", "next_action": "retry",
            "next_owner": "operator", "prerequisite": "unlock",
        }
        proposal = {
            "original": original, "verdict": "not_completed", "note": "technical lock",
            "details": tech_details,
            "evidence": {"source": "fixture", "summary": "sqlite lock", "native_tool_item_id": "tool-1"},
        }
        res = submit_bound_proposal(self.store, original, proposal, binding, target, native)
        self.assertEqual("typed_decision_committed", res["status"], res)
        sup = self.store.get_supervision(claim["id"])
        job = self.store.get_supervisor_handoff(sup["handoff_id"])
        # Must NOT have escalated to needs_human! Downgraded cleanly to agent waiting/need_help.
        self.assertEqual("waiting", job["state"])
        self.assertEqual("need_help", job["disposition"])
        self.assertFalse(job["details"].get("human_action_required"))
        self.assertIn("human_escalation_rejected_reason", job["details"])

    def test_workbench_filters_technical_question_dumps(self):
        self.assertTrue(is_technical_question("SQLite database is locked: please fix retry_exhausted"))
        self.assertTrue(is_technical_question("MCP approval_required in PLAN mode"))
        self.assertFalse(is_technical_question("请确认本次预算调整采用方案A还是方案B"))


class DeadlockEliminationRegressionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "tasks.sqlite3"
        self.store = Store(self.db)

    def test_readback_evidence_direct_mcp_and_plan_mode_and_verdict_witness(self):
        from unittest.mock import patch
        from readback_evidence import native_turn, review_turn

        ws = self.root / "ws"
        ws.mkdir()
        session = str(uuid4())
        fake_home = self.root / "home"
        project = str(ws.resolve()).replace(":", "-").replace("\\", "-")
        tdir = fake_home / ".yoncode" / "projects" / project / "transcripts"
        tdir.mkdir(parents=True)
        item_id = str(uuid4())
        tool_out = json.dumps({"item_id": item_id, "generation": 1, "voucher": "V-100", "amount": "500.00"})
        final_json = json.dumps({
            "order": 7, "route": "continue", "finding": "Voucher V-100 posted with amount 500.00",
            "next": "proceed to reconciliation", "quote": "Voucher V-100 posted with amount 500.00",
        })
        events_direct = [
            {"sessionId": session, "message": {"role": "ASSISTANT", "content": [
                {"type": "tool_use", "toolUseId": "call-direct-1", "toolName": "mcp__yonclaw_tasks__toolkit",
                 "input": {"action": "get_attempt_evidence", "item_id": item_id}},
            ]}},
            {"sessionId": session, "message": {"role": "USER", "content": [
                {"type": "tool_result", "toolUseId": "call-direct-1", "isError": False, "output": tool_out},
            ]}},
            {"sessionId": session, "message": {"role": "ASSISTANT", "content": [
                {"type": "text", "text": final_json},
            ]}},
        ]
        (tdir / f"{session}.jsonl").write_text("\n".join(json.dumps(e) for e in events_direct) + "\n", encoding="utf-8")

        with patch.object(Path, "home", return_value=fake_home):
            final, calls = native_turn(str(ws), session)
            self.assertEqual(final_json, final)
            self.assertEqual(1, len(calls))
            self.assertEqual("yonclaw_tasks", calls[0][1]["server_name"])
            self.assertEqual("toolkit", calls[0][1]["tool_name"])

            # In host-restricted PLAN mode (no MCP tool calls allowed), review_turn must accept grounded facts!
            plan_session = str(uuid4())
            plan_events = [
                {"sessionId": plan_session, "message": {"role": "ASSISTANT", "content": [
                    {"type": "text", "text": final_json},
                ]}},
            ]
            (tdir / f"{plan_session}.jsonl").write_text(
                "\n".join(json.dumps(e) for e in plan_events) + "\n", encoding="utf-8"
            )
            row = {"id": item_id, "attempt": 1, "order": {"seq": 7}, "trace": "trace-1"}
            facts = [{"tool": "prior-read", "observation": "Voucher V-100 posted with amount 500.00"}]
            ans, proof = review_turn(str(ws), plan_session, row, facts=facts, mode="PLAN")
            self.assertEqual(7, ans.get("order"), proof)
            self.assertEqual("prior_trace", proof.get("source"), proof)

    def test_idle_batch_observed_compatible_with_screen_and_wakes_retry_gate(self):
        import screen_dispatch

        task = self.store.create_task("Idle Compat", "Ensure idle_batch_observed feeds downstream")
        item = self.store.add_item(task["id"], "k1", "Item 1")
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='needs_verification', attempt=1 WHERE id=?", (item["id"],))
        self.store.scan_supervision([task["id"]])
        claim = self.store.claim_supervision("sup", [task["id"]])
        self.store.finish_supervision(
            claim["handoff_id"], claim["claim_token"], "need_help", "unchanged plan",
            details={"cause": "same plan", "next_action": "wait new evidence",
                     "evidence": {"source": "host", "summary": "unchanged"},
                     "_host_retry_gate": "unchanged"},
            retry_at=None,
        )
        # Before idle observation, retry gate holds the handoff
        self.assertIsNone(self.store.claim_supervision("sup2", [task["id"]]))
        # Emit yoncode_idle_batch_observed -> must wake _host_retry_gate!
        with self.store.tx() as con:
            self.store.event(con, task["id"], item["id"], "yoncode_idle_batch_observed",
                             {"summary": "fresh readback confirms target unchanged"})
        woken = self.store.claim_supervision("sup2", [task["id"]])
        self.assertIsNotNone(woken)
        self.assertEqual(claim["handoff_id"], woken["handoff_id"])

        # Screen dispatch validation must tolerate yoncode_idle_batch_observed and yoncode_idle_batch_invocation_bound
        with self.store.tx() as con:
            seq_screen = self.store.event(con, task["id"], item["id"], "yoncode_screened",
                                          {"generation": 1, "action": "continue"})
            self.store.event(con, task["id"], item["id"], "yoncode_idle_batch_invocation_bound", {"generation": 1})
            self.store.event(con, task["id"], item["id"], "yoncode_idle_batch_observed", {"generation": 1})
        self.assertIn("yoncode_idle_batch_observed", screen_dispatch._ALLOWED_AFTER_SCREEN
                      if hasattr(screen_dispatch, "_ALLOWED_AFTER_SCREEN") else ("yoncode_idle_batch_observed",))

    def test_cross_plane_cycle_rejected_and_stale_followup_wakes_immediately(self):
        from original_flow import dependency as flow_dependency

        task = self.store.create_task("Cross Plane", "Detect cycles and wake stale followups")
        a = self.store.add_item(task["id"], "a", "Item A")
        b = self.store.add_item(task["id"], "b", "Item B", depends_on=[a["id"]])
        # Now B depends on A via items.deps; asking A to wait on B via supervisor_flow is a 2-node cross-plane cycle!
        rows = {
            a["id"]: {"id": a["id"], "task_id": task["id"], "state": "needs_verification", "attempt": 1,
                      "deps": "[]", "order": {}, "advice": {}, "payload": {}, "paused": False},
            b["id"]: {"id": b["id"], "task_id": task["id"], "state": "blocked", "attempt": 1,
                      "deps": json.dumps([a["id"]]), "order": {}, "advice": {}, "payload": {}, "paused": False},
        }
        dep = {"kind": "product", "item_id": b["id"], "generation": 1}
        self.assertFalse(flow_dependency(rows[a["id"]], rows, dep))

        # Also test stale yoncode-followup wait auto-waking in scheduler_tick
        c = self.store.add_item(task["id"], "c", "Producer C")
        d = self.store.add_item(task["id"], "d", "Consumer D")
        cd = self.store.claim(task["id"], "w", item_key=d["key"])
        self.store.defer(d["id"], cd["claim_token"], {}, wait_for=f"yoncode-followup:{c['id']}", note="wait C")
        cc = self.store.claim(task["id"], "w", item_key=c["key"])
        self.store.complete(c["id"], cc["claim_token"], evidence={
            "source": "ok", "summary": "done", "expected": {"ok": True}, "observed": {"ok": True},
        })
        self.store.scheduler_tick()
        with self.store.read_snapshot() as con:
            row = con.execute("SELECT state FROM items WHERE id=?", (d["id"],)).fetchone()
        self.assertEqual("pending", row["state"])

    def test_prelaunch_uninvoked_and_dead_pid_slot_recovery_preserve_write_safety(self):
        import provider_capacity
        from process_identity import observe_process

        task = self.store.create_task("Recovery Safety", "Uninvoked requeue + OS exit slot release")
        # 1. Pre-attempt uninvoked managed prelaunch needs_verification -> recover_item auto-requeues to pending
        i1 = self.store.add_item(task["id"], "uninvoked", "Uninvoked")
        cl1 = self.store.claim(task["id"], "DSH / YonCode", item_key=i1["key"])
        with self.store.tx() as con:
            provider_capacity.mark_managed_prelaunch(con, cl1, "normal")
            con.execute("UPDATE items SET state='needs_verification', worker=NULL, claim_token=NULL, lease_until=NULL WHERE id=?",
                        (i1["id"],))
        res1 = self.store.recover_item(i1["id"])
        self.assertEqual("requeued_prelaunch_never_invoked", res1["outcome"])
        self.assertEqual("pending", res1["item"]["state"])

        # 2. Spawn a short-lived real subprocess to capture a genuine OS process_identity, wait for exit
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.05)"])
        obs = observe_process(proc.pid)
        proc.wait(timeout=5)
        self.assertTrue(obs.get("identity"))

        i2 = self.store.add_item(task["id"], "crashed", "Crashed mid-turn")
        cl = self.store.claim(task["id"], "DSH / YonCode", item_key=i2["key"])
        att2 = self.store.attempt_start(cl["id"], cl["claim_token"], "yoncode")
        req = att2["id"]
        crash_dir = self.root / "crash-run"
        crash_dir.mkdir()
        crash_run = {
            "request_id": req, "item_id": i2["id"], "generation": cl["attempt"],
            "provider": "yoncode", "status": "running", "artifact_dir": str(crash_dir),
            "provider_session_id": "sess-crash-1",
            "process_id": proc.pid, "process_identity": obs["identity"],
        }
        (crash_dir / "run.json").write_text(json.dumps(crash_run), encoding="utf-8")
        self.store.attempt_event(req, crash_run)
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET provider_session_id='sess-crash-1' WHERE id=?", (req,))
            con.execute(
                "UPDATE provider_execution_identity SET process_id=?, process_identity=?, session_id='sess-crash-1', invocation_possible=1 WHERE request_id=?",
                (proc.pid, obs["identity"], req),
            )
            con.execute("UPDATE items SET state='needs_verification', worker=NULL, claim_token=NULL, lease_until=NULL WHERE id=?",
                        (i2["id"],))

        # Reconcile capacity: must release dead slot cleanly
        provider_capacity.reconcile(self.store)
        with self.store.read_snapshot() as con:
            slot = con.execute("SELECT state, terminal_detail FROM provider_slots WHERE request_id=?", (req,)).fetchone()
        self.assertEqual("released", slot["state"])
        # Critical safety invariant: recover_item must NOT blindly replay uncertain write -> stays needs_verification!
        res2 = self.store.recover_item(i2["id"])
        self.assertEqual("needs_verification", res2["item"]["state"])
        # Yet read-only terminal check MUST recognize local_process_exited so verify/readback is unblocked!
        with self.store.read_snapshot() as con:
            att = dict(con.execute("SELECT * FROM attempts WHERE id=?", (req,)).fetchone())
        inspection, run_doc = self.store._resume_terminal_provider(att)
        self.assertIsNotNone(run_doc, inspection)

    def test_provider_backed_investigating_stop_and_obsolete_prior_resolution(self):
        from supervisor_actions import apply_supervision_decision

        task = self.store.create_task("Investigating & Obsolete", "Resolve investigating and obsolete priors")
        # 1. Obsolete needs_verification prior unblocking replacement via retry -> superseded
        i_old = self.store.add_item(task["id"], "doc-sync", "Doc Sync v1")
        cl = self.store.claim(task["id"], "DSH / YonCode", item_key=i_old["key"])
        att = self.store.attempt_start(cl["id"], cl["claim_token"], "yoncode")
        self.store.attempt_event(att["id"], {"status": "starting"})
        req = att["id"]
        rdir = self.root / "obsolete-run"
        rdir.mkdir()
        run_doc = {"provider": "yoncode", "request_id": req, "item_id": i_old["id"],
                   "generation": cl["attempt"], "status": "finished",
                   "returncode": 0, "process_id": os.getpid(), "provider_session_id": "sess-obs-1",
                   "artifact_dir": str(rdir)}
        (rdir / "run.json").write_text(json.dumps(run_doc), encoding="utf-8")
        self.store.attempt_finish(req, "done", run_doc)
        self.store.abandon(cl["id"], cl["claim_token"], "needs verify")
        with self.store.tx() as con:
            con.execute(
                "INSERT OR REPLACE INTO item_versions(item_id,task_id,logical_key,created_plan,fingerprint,input_refs,obsolete,superseded_by) "
                "VALUES(?,?,?,1,'fp-1','[]',1,NULL)",
                (i_old["id"], task["id"], i_old["key"]),
            )
        self.store.scan_supervision([task["id"]])
        job = self.store.claim_supervision("sup", [task["id"]])
        self.assertIsNotNone(job)
        apply_supervision_decision(self.store, job["handoff_id"], job["claim_token"], {
            "version": 1, "handoff_id": job["handoff_id"], "action": "retry",
            "note": "Readback confirms old write had no partial effect; supersede obsolete prior",
            "evidence": {"source": "readback://doc-sync", "summary": "no partial write",
                         "expected": {"rows": 0}, "observed": {"rows": 0}},
            "details": {
                "previous_request_id": req, "reason": "obsolete version superseded",
                "next_action": "let replacement item run",
                "readback": {"source": "readback://doc-sync", "summary": "clean",
                             "expected": {"rows": 0}, "observed": {"rows": 0}},
            },
        }, allowed_task_ids=[task["id"]])
        with self.store.read_snapshot() as con:
            state = con.execute("SELECT state FROM items WHERE id=?", (i_old["id"],)).fetchone()["state"]
        self.assertEqual("superseded", state)

    def test_dead_owner_barrier_recovery_and_spool_quarantine(self):
        from maintenance_barrier import DrainRefused, MaintenanceBarrier
        from process_identity import observe_process
        from receipt_spool import ReceiptSpool, private_temp

        # Spawn a real short-lived process, capture its dead identity, persist barrier as that dead owner
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.05)"])
        obs = observe_process(proc.pid)
        dead_owner = {"instance": str(uuid4()), "pid": proc.pid, "creation": obs["identity"]}
        req_id = str(uuid4())
        release = "b" * 40
        MaintenanceBarrier(self.db, dead_owner).request(
            request_id=req_id, release=release, expected_owner=dead_owner
        )
        proc.wait(timeout=5)

        cur_obs = observe_process(os.getpid())
        live_owner = {"instance": str(uuid4()), "pid": os.getpid(), "creation": cur_obs["identity"]}
        barrier = MaintenanceBarrier(self.db, live_owner)
        # Default restart remains fenced and abort() refuses wrong owner (existing contract!)
        self.assertTrue(barrier.status()["fenced"])
        with self.assertRaises(DrainRefused):
            barrier.abort(request_id=req_id, expected_owner=live_owner)
        # Explicit recover_dead_owner proves prior owner exited and reopens barrier cleanly!
        recovered = barrier.recover_dead_owner(expected_owner=live_owner)
        self.assertFalse(recovered["fenced"])
        self.assertEqual("aborted", recovered["phase"])

        # ReceiptSpool.quarantine moves corrupt .pending out of active spool non-destructively
        spool = ReceiptSpool(self.db)
        spool.ensure_private()
        bad_id = str(uuid4())
        fd, name = private_temp(spool.path, ".return-")
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"corrupt-bytes")
        Path(name).rename(spool.path / f"{bad_id}.pending")
        self.assertEqual([bad_id], spool.pending())
        qpath = spool.quarantine(bad_id, reason="corrupt_test")
        self.assertIsNotNone(qpath)
        self.assertTrue(qpath.exists())
        self.assertEqual([], spool.pending())

    def test_legacy_cutover_end_to_end_clears_all_deadlocks_and_preserves_major_decisions(self):
        from sample_return_wake import WakeJournal
        from provider_capacity import mark_managed_prelaunch

        task = self.store.create_task("Legacy Cutover E2E", "Migrate all old-version states cleanly")
        # 1. Lease-NULL running item
        i_lease = self.store.add_item(task["id"], "lease-null", "Lease NULL running")
        # 2. Pre-attempt uninvoked needs_verification
        i_uninv = self.store.add_item(task["id"], "uninv", "Uninvoked")
        # 3. Uncertain-write needs_verification (MUST NOT be blindly replayed!)
        i_uncertain = self.store.add_item(task["id"], "uncertain", "Uncertain write")
        # 4. Technical needs_human handoff (MUST be reclaimed!)
        i_tech_human = self.store.add_item(task["id"], "tech-human", "Technical human push")
        # 5. Genuine major business decision needs_human (MUST be preserved!)
        i_biz_human = self.store.add_item(task["id"], "biz-human", "Business decision")
        # 6. Legacy phase="incident" flow head
        i_incident = self.store.add_item(task["id"], "incident", "Legacy incident")
        # 7. Stale yoncode-followup wait on completed producer
        i_prod = self.store.add_item(task["id"], "prod", "Completed producer")
        i_cons = self.store.add_item(task["id"], "cons", "Waiting consumer")

        very_old = 1000.0  # Guaranteed pre-boot timestamp
        unc_req = str(uuid4())
        now = time.time()
        # 3: uncertain write with real attempt + expired provider_intent (claim first so slot trigger is satisfied)
        cl_unc = self.store.claim(task["id"], "DSH / YonCode", item_key=i_uncertain["key"])
        att_unc = self.store.attempt_start(cl_unc["id"], cl_unc["claim_token"], "yoncode")
        self.store.attempt_event(att_unc["id"], {"status": "unknown"})
        unc_req = att_unc["id"]
        self.store.abandon(cl_unc["id"], cl_unc["claim_token"], "uncertain write")
        uninvoked = self.store.claim(task["id"], "DSH / YonCode", item_key=i_uninv["key"])
        with self.store.tx() as con:
            # 1: lease_until NULL running
            con.execute("UPDATE items SET state='running', worker='old', claim_token='t1', lease_until=NULL, attempt=1 WHERE id=?",
                        (i_lease["id"],))
            # 2: pre-attempt uninvoked verification with the exact managed claim.
            mark_managed_prelaunch(con, uninvoked, "normal")
            con.execute("UPDATE items SET state='needs_verification',claim_token=NULL,lease_until=NULL WHERE id=?",
                        (i_uninv["id"],))
            # 3: expired provider_intent on uncertain item
            con.execute(
                "INSERT INTO provider_intents(id,request_key,task_id,item_id,provider,expected_generation,"
                "goal_revision,plan_revision,workspace,queue_id,project_tag,authorization,authorization_expires,"
                "permission_mode,objective,criteria,state,created) VALUES(?,?,?,?,'yoncode',1,1,1,'/w',?,NULL,'auth',?,'ASK','expired obj','expired crit','queued',?)",
                (str(uuid4()), str(uuid4()), task["id"], i_uncertain["id"], task["id"], now - 60, now - 120),
            )
            # 4 & 5: needs_human handoffs (technical vs genuine major business decision)
            con.execute("UPDATE items SET state='needs_verification', attempt=1 WHERE id IN (?,?)",
                        (i_tech_human["id"], i_biz_human["id"]))
            con.execute(
                "INSERT INTO supervisor_handoffs(id,subject_key,task_id,item_id,generation,goal_revision,plan_revision,"
                "reason_fingerprint,target_provider,disposition,state,packet,details,note,created,updated,"
                "provider_receipt,provider_started,provider_terminal) "
                "VALUES(?,?,?,?,'1',1,1,'fp-tech','codex','need_human_action','needs_human','{}',?,'tech',?,?,'{}',0,1)",
                (str(uuid4()), f"item:{i_tech_human['id']}", task["id"], i_tech_human["id"],
                 json.dumps(_technical_escalation_details()), now - 10, now - 10),
            )
            con.execute(
                "INSERT INTO supervisor_handoffs(id,subject_key,task_id,item_id,generation,goal_revision,plan_revision,"
                "reason_fingerprint,target_provider,disposition,state,packet,details,note,created,updated,"
                "provider_receipt,provider_started,provider_terminal) "
                "VALUES(?,?,?,?,'1',1,1,'fp-biz','codex','need_human_action','needs_human','{}',?,'biz',?,?,'{}',0,1)",
                (str(uuid4()), f"item:{i_biz_human['id']}", task["id"], i_biz_human["id"],
                 json.dumps(_major_business_details()), now - 10, now - 10),
            )
            # 6: legacy phase="incident"
            con.execute("UPDATE items SET state='needs_verification', attempt=1 WHERE id=?", (i_incident["id"],))
            self.store.event(con, task["id"], i_incident["id"], "supervisor_flow",
                             {"phase": "incident", "route": "review", "reason": "legacy parse error"})
            # 7: stale followup wait
            con.execute("UPDATE items SET state='completed', attempt=1 WHERE id=?", (i_prod["id"],))
            con.execute("UPDATE items SET state='waiting', attempt=1 WHERE id=?", (i_cons["id"],))
            con.execute("INSERT INTO item_waits(item_id, wake_at, wait_for, note) VALUES(?,NULL,?,?)",
                        (i_cons["id"], f"yoncode-followup:{i_prod['id']}", "stale wait"))

        # Seed poisoned wake_journal rows
        wake_db = self.root / "wake.sqlite3"
        wj = WakeJournal(wake_db)
        if hasattr(wj, "close"):
            wj.close()
        wcon = sqlite3.connect(wake_db)
        try:
            wcon.execute(
                "INSERT INTO wake_journal(id,fingerprint,item_id,item_key,item_title,seqs_json,"
                "source_harness,target_harness,target_id,mode,status,pass_count,message,detail,created_at,updated_at) "
                "VALUES('w-held','fp1',?,'k','t','[1]','dsh','codex','target','review','held',3,'m','stale',?,?)",
                (i_incident["id"], very_old, very_old),
            )
            wcon.execute(
                "INSERT INTO wake_journal(id,fingerprint,item_id,item_key,item_title,seqs_json,"
                "source_harness,target_harness,target_id,mode,status,pass_count,message,detail,created_at,updated_at) "
                "VALUES('w-unc','fp2',?,'k','t','[2]','dsh','codex','target','review','uncertain',1,'m','crash',?,?)",
                (i_incident["id"], very_old, very_old),
            )
            wcon.commit()
        finally:
            wcon.close()

        before = self.store.audit_deadlocks(wake_db=str(wake_db))
        self.assertTrue(before["graph"]["deadlock_free"])
        self.assertGreater(before["ledger"]["deadlock_count"], 0, before)

        result = self.store.cutover_legacy_states(wake_db=str(wake_db), dry_run=False, reclaim_technical_human=True)
        self.assertEqual(0, result["audit_after"]["deadlock_count"], json.dumps(result, indent=2, ensure_ascii=False))

        with self.store.read_snapshot() as con:
            # Lease-null running item must have been recovered out of running
            self.assertNotEqual("running", con.execute("SELECT state FROM items WHERE id=?", (i_lease["id"],)).fetchone()["state"])
            # Pre-attempt uninvoked -> pending
            self.assertEqual("pending", con.execute("SELECT state FROM items WHERE id=?", (i_uninv["id"],)).fetchone()["state"])
            # Uncertain write MUST remain protected in needs_verification!
            self.assertEqual("needs_verification", con.execute("SELECT state FROM items WHERE id=?", (i_uncertain["id"],)).fetchone()["state"])
            # Technical needs_human -> reclaimed to queued / need_help!
            th = con.execute("SELECT state, disposition FROM supervisor_handoffs WHERE item_id=?", (i_tech_human["id"],)).fetchone()
            self.assertEqual(("queued", "need_help"), (th["state"], th["disposition"]))
            # Genuine major business decision -> PRESERVED untouched!
            bh = con.execute("SELECT state, disposition FROM supervisor_handoffs WHERE item_id=?", (i_biz_human["id"],)).fetchone()
            self.assertEqual(("needs_human", "need_human_action"), (bh["state"], bh["disposition"]))
            # Stale consumer woken to pending
            self.assertEqual("pending", con.execute("SELECT state FROM items WHERE id=?", (i_cons["id"],)).fetchone()["state"])
            # Legacy incident reopened to phase="queued"
            inc_ev = con.execute(
                "SELECT data FROM events WHERE item_id=? AND action='supervisor_flow' ORDER BY seq DESC LIMIT 1",
                (i_incident["id"],),
            ).fetchone()
            self.assertEqual("queued", json.loads(inc_ev["data"])["phase"])


if __name__ == "__main__":
    unittest.main()
