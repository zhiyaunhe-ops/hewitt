"""End-to-end acceptance tests for Toolkit autonomous supervision (TODO 1 through TODO 8)."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

DSH = Path(__file__).resolve().parents[1]
RUNTIME = DSH.parent / "runtime"
sys.path.insert(0, str(DSH))
sys.path.insert(0, str(RUNTIME))

import sample_return_wake  # noqa: E402
import bridge  # noqa: E402
from work_handoff import claim_work, instructions  # noqa: E402


HEALTHY_MEM = lambda: {"total_mb": 32768.0, "available_mb": 12000.0, "used_percent": 63.0, "source": "mock"}
LOW_MEM = lambda: {"total_mb": 32768.0, "available_mb": 512.0, "used_percent": 96.0, "source": "mock"}


class AutonomousSupervisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.workspace = root / "ws"
        self.workspace.mkdir()
        self.db = root / "ledger.sqlite3"
        self.store = bridge.Store(self.db)
        self.queue = self.store.create_task("SAMPLE Queue", "Deliver ERP configs", project_tag="SAMPLE")["id"]
        self.cfg = {
            "workspace": str(self.workspace),
            "db": str(self.db),
            "python": sys.executable,
            "launcher": str(root),
            "queue": self.queue,
            "board_project_tag": "SAMPLE",
        }
        self.file = root / "config.json"
        self.file.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.enterContext(patch.object(bridge, "launch", autospec=True))

    def call(self, action, args):
        return bridge.call(str(self.file), action, args)

    def test_todo3_and_todo8_lightweight_templates_and_multi_role_staging(self):
        # Simple standard_config task: lightweight prompt, no research tasks created
        simple = self.call("assign", {
            "key": "rename-field",
            "title": "Rename department label",
            "brief": "Rename field label on Expense Bill form.",
            "criteria": "New label visible in profile2 runtime form.",
            "execution_mode": "standard_config",
            "roles": {
                "config_profile": "profile1",
                "verify_profile": "profile2",
                "verify_role": "employee",
                "additional_roles": [{"profile": "profile3", "role": "approver"}],
            },
        })
        item = self.store.get_task(self.queue)["items"][0]
        prompt, _ = instructions(self.store, self.cfg, item)
        self.assertIn("standard_config (lightweight default)", prompt)
        self.assertIn("seek tools or sources whenever uncertainty makes it useful", prompt)
        self.assertIn("Relevant knowledge entrypoints", prompt)
        self.assertNotIn("stay strictly inside this Space/profile/role", prompt)
        from scheduler_pool import item_space_binding
        self.assertIsNone(item_space_binding(item)["space_id"])
        self.assertIn("native task Space by default", bridge.EXECUTION_GUIDANCE)
        self.assertIn("shared live login/session state", bridge.EXECUTION_GUIDANCE)
        self.assertIn("profile1", prompt)
        self.assertIn("profile2", prompt)
        self.assertIn("profile3 (approver)", prompt)
        self.assertIn("close only your own idle browser-ai runs with run_finish", prompt)
        self.assertIn("Preserve in-flight or uncertain executions and other owners", prompt)
        self.assertIn("keep scratch or throwaway probes out of final deliverables", prompt.lower())
        self.assertEqual(self.store.list_followups(simple["id"]), [])

        # Standard capability check enforces checking standard product capabilities before custom dev
        self.call("assign", {
            "key": "cap-check",
            "title": "Check auto FX sync support",
            "brief": "Check whether YonBIP R6 supports automatic daily FX sync.",
            "criteria": "Document verified standard support or workaround.",
            "execution_mode": "standard_capability_check",
        })
        cap_item = [i for i in self.store.get_task(self.queue)["items"] if i["key"] == "cap-check"][0]
        cap_prompt, _ = instructions(self.store, self.cfg, cap_item)
        self.assertIn("standard_capability_check", cap_prompt)
        self.assertIn("BEFORE considering low-code or custom development", cap_prompt)
        self.assertNotIn("Handbook -> historical cases", cap_prompt)
        from supervision import execution_template_guidance
        diagnostic = execution_template_guidance("diagnosis")
        self.assertIn("Explore independent paths as useful", diagnostic)
        self.assertNotIn("ONE focused hypothesis", diagnostic)

    def test_todo4_knowledge_index_verified_paths_and_targeted_error_lookup(self):
        # Reject unverified guesses
        with self.assertRaisesRegex(ValueError, "verified evidence_source"):
            self.call("knowledge", {
                "operation": "record_verified_path",
                "key": "bad-guess",
                "module": "ui_template",
                "product_version": "Flagship",
                "environment": "SAMPLE-UAT",
                "feature": "currency display",
                "config_path": "entity metadata",
                "steps_summary": "maybe change refRetAttrCode",
                "evidence_source": "guess",
                "verified_by": "codex",
                "applicability": "SAMPLE UAT",
            })

        # Record a real verified reusable path
        saved = self.call("knowledge", {
            "operation": "record_verified_path",
            "key": "currency-code-display",
            "module": "ui_template",
            "product_version": "Flagship",
            "environment": "SAMPLE-UAT",
            "feature": "Currency code display on Expense Bill",
            "config_path": "CommonExpenseBillVO.vcurrency.refRetAttrCode=code",
            "steps_summary": "Update refRetAttrCode from name to code on VO entity metadata and verify in profile2.",
            "evidence_source": "evidence/r24_currency_code_verified.png",
            "verified_by": "codex-sol",
            "applicability": "YonBIP Flagship SAMPLE-UAT Expense Bill",
        })
        self.assertEqual(saved["key"], "currency-code-display")

        # Assigning a related task automatically injects the verified reusable path
        self.call("assign", {
            "key": "fx-code-2",
            "title": "Display currency code on Travel Bill",
            "brief": "Configure currency display code on Travel Bill.",
            "criteria": "USD shown instead of localized currency name.",
            "module": "ui_template",
            "product_version": "Flagship",
            "environment": "SAMPLE-UAT",
        })
        item = self.store.get_task(self.queue)["items"][0]
        prompt, _ = instructions(self.store, self.cfg, item)
        self.assertIn("CommonExpenseBillVO.vcurrency.refRetAttrCode=code", prompt)
        self.assertIn("evidence/r24_currency_code_verified.png", prompt)

        # Lookup with an unknown raw error returns bounded pointers + targeted error reminder
        lookup = self.call("knowledge", {
            "operation": "lookup",
            "module": "rule",
            "product_version": "R6_2505_1",
            "error_text": "ERR_RULE_4012 invalid field alias",
            "limit": 3,
        })
        self.assertLessEqual(len(lookup["sources"]), 3)
        self.assertIn("ERR_RULE_4012", lookup["targeted_query_reminder"])
        self.assertIn("unverified leads", lookup["targeted_query_reminder"])

    def test_sample_unknown_failure_stays_on_one_original(self):
        parent_id = self.unknown_failure()
        self.assertEqual([],self.store.list_followups(parent_id))
        for mode in ("diagnose","execute"):
            with self.assertRaisesRegex(ValueError,"plan.note"):
                self.call("followup",dict(key="rule-save-fail",operation="spawn",mode=mode,
                    title="Old diagnostic",hypothesis="Check the field",evidence_needed="Value",brief="Inspect"))
        self.assertEqual([],self.call("followup",dict(key="rule-save-fail",operation="list"))["followups"])
        self.assertEqual("needs_verification",self.call("status",dict(key="rule-save-fail"))["state"])

    def unknown_failure(self):
        created = self.call("assign", {
            "key": "rule-save-fail",
            "title": "Add budget check rule",
            "brief": "Configure monthly accumulation check rule.",
            "criteria": "Rule saves and triggers warning in profile2.",
            "auto_followup": True,
        })
        parent_id = created["id"]

        # Turn 1: parent item hits "保存规则失败，错误原因不明" + YonCode emits tool_call / tool_call_update / error with secrets
        parent_failure_reply = json.dumps({
            "format": "toolkit.return.v1",
            "assignment_id": parent_id,
            "results": [{
                "key": "rule-save-fail",
                "outcome": "failed",
                "failure_receipt": {
                    "format": "toolkit.failure.v1",
                    "failure_level": "path_failure",
                    "category": "unexplored_path",
                    "summary": "保存规则失败，错误原因不明",
                    "raw_error": "HTTP 500 RULE_SAVE_UNKNOWN_901 on /rule/save",
                    "tried": [{
                        "hypothesis": "Save standard rule expression via designer",
                        "action": "Click Save on rule designer",
                        "observed": "Save returned HTTP 500 RULE_SAVE_UNKNOWN_901",
                        "raw_error": "HTTP 500 RULE_SAVE_UNKNOWN_901 on /rule/save",
                        "evidence": "work/rule_save_500.png",
                        "ruled_out": True,
                    }],
                    "root_cause_hypotheses": [{
                        "hypothesis": "原因未知",
                        "supporting_evidence": "work/rule_save_500.png",
                        "status": "unknown",
                    }],
                    "consulted_sources": [],
                    "remaining_hypotheses": [{
                        "hypothesis": "Inspect rule payload schema and server trace for RULE_SAVE_UNKNOWN_901",
                        "next_action": "Capture exact request payload and backend validation error for RULE_SAVE_UNKNOWN_901",
                        "requires": "none",
                    }],
                    "unblock_condition": None,
                    "continuable": True,
                },
            }],
        })

        class ParentSession:
            id = "sess-parent-1"
            agent = SimpleNamespace(process=SimpleNamespace(pid=123, poll=lambda: 0))
            def __enter__(self): return self
            def __exit__(self, *exc): return False
            def turn(self, prompt, on_update):
                on_update({
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-1",
                    "kind": "bash",
                    "title": "ego-browser save rule",
                    "arguments": {"Cookie": "JSESSIONID=topsecret999", "header": "Authorization: Bearer supersecret12345"},
                })
                on_update({
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-1",
                    "status": "failed",
                    "error": "HTTP 500 RULE_SAVE_UNKNOWN_901; Cookie=JSESSIONID=topsecret999",
                    "output": "Saved screenshot at work/rule_save_500.png",
                })
                on_update({"sessionUpdate": "agent_message_chunk", "content": {"text": parent_failure_reply}})
                return {"stopReason": "end_turn"}

        with patch.dict(sys.modules, yoncode=SimpleNamespace(open_workspace=lambda *a, **k: ParentSession())):
            claim1 = claim_work(self.store, self.cfg, memory_probe=HEALTHY_MEM)
            bridge.run_item(self.store, self.cfg, claim1)

        # 1) Unknown business effects retain the original claim lock; wake sees the returned original.
        st_parent = self.call("status", {"key": "rule-save-fail"})
        self.assertEqual(st_parent["state"], "needs_verification")
        _, wake_seqs = sample_return_wake.read_batch(self.db, 0)
        self.assertEqual(bool(wake_seqs), self.cfg["board_project_tag"]=="SAMPLE")

        # 2) Attempt evidence captured, redacted, and queryable on demand via toolkit({evidence})
        self.assertEqual(len(st_parent["checkpoint"]["attempt_traces"]), 1)
        ev = self.call("evidence", {"key": "rule-save-fail", "attempt": 1})
        self.assertTrue(ev["available"])
        self.assertEqual(ev["attempts"][0]["trace_status"], "captured")
        self.assertEqual(ev["attempts"][0]["tool_call_count"], 1)
        self.assertEqual(ev["attempts"][0]["error_count"], 1)
        self.assertIn("work/rule_save_500.png", ev["attempts"][0]["artifact_refs"])
        dumped_events = json.dumps(ev["attempts"][0]["events"])
        self.assertNotIn("topsecret999", dumped_events)
        self.assertNotIn("supersecret12345", dumped_events)
        self.assertIn("[REDACTED]", dumped_events)

        return parent_id

    def test_non_sample_explicit_diagnosis_flows_evidence_back(self):
        self.store.task_classify(self.queue,project_tag="Other")
        self.cfg["board_project_tag"] = "Other"
        self.file.write_text(json.dumps(self.cfg), encoding="utf-8")
        parent_id = self.unknown_failure()
        self.assertEqual([], self.store.list_followups(parent_id))
        latest = self.store.list_failure_receipts(parent_id)[0]
        self.store.spawn_followup(parent_id, mode="diagnose", title="Inspect diagnostic metadata",
            hypothesis="Inspect schema for RULE_SAVE_UNKNOWN_901", evidence_needed="Read the exact required fields",
            brief="Read metadata only; do not repeat the original save", failure_receipt_id=latest['id'])
        fups = self.call("followup", {"key": "rule-save-fail", "operation": "list"})["followups"]
        self.assertEqual(len(fups), 1)
        fup_key = fups[0]["followup_key"]
        fup_id = fups[0]["followup_item_id"]
        board_keys = {r["key"] for r in self.call("board", {})["rows"]}
        self.assertIn("rule-save-fail", board_keys)
        self.assertNotIn(fup_key, board_keys)

        # Re-delivering the exact same failure event does NOT create a duplicate follow-up item
        dup = self.store.spawn_followup(
            parent_id,
            mode="diagnose",
            title="Duplicate diag",
            hypothesis=fups[0]["hypothesis"],
            evidence_needed=fups[0]["evidence_needed"],
            brief="Repeat delivery",
            failure_receipt_id=fups[0]["failure_receipt_id"],
        )
        self.assertTrue(dup["deduplicated"])
        self.assertEqual(dup["item"]["id"], fup_id)
        self.assertEqual(len(self.store.list_followups(parent_id)), 1)

        # 4) Follow-up runs (with silent adapter -> marks unavailable_from_adapter) and flows evidence back to parent!
        followup_reply = json.dumps({
            "format": "toolkit.return.v1",
            "assignment_id": fup_id,
            "results": [{
                "key": fup_key,
                "outcome": "observed",
                "evidence": {
                    "source": "work/diag_payload.json",
                    "summary": "Found missing required field scopeCode in rule save payload",
                    "expected": "diagnosed",
                    "observed": "diagnosed",
                },
            }],
        })

        class SilentFollowupSession:
            id = "sess-fup-1"
            agent = SimpleNamespace(process=SimpleNamespace(pid=123, poll=lambda: 0))
            def __enter__(self): return self
            def __exit__(self, *exc): return False
            def turn(self, prompt, on_update):
                on_update({"sessionUpdate": "agent_message_chunk", "content": {"text": followup_reply}})
                return {"stopReason": "end_turn"}

        with patch.dict(sys.modules, yoncode=SimpleNamespace(open_workspace=lambda *a, **k: SilentFollowupSession())):
            claim_fup = claim_work(self.store, self.cfg, memory_probe=HEALTHY_MEM)
            self.assertEqual(claim_fup["id"], fup_id)
            bridge.run_item(self.store, self.cfg, claim_fup)

        # Adapter emitted no tool events -> explicitly marked unavailable_from_adapter (never fabricated)
        fup_ev = self.call("evidence", {"key": fup_key})
        self.assertEqual(fup_ev["attempts"][0]["trace_status"], "unavailable_from_adapter")
        self.assertIsNotNone(fup_ev["attempts"][0]["summary"]["gap_note"])

        # Diagnostic evidence automatically flowed back into parent checkpoint and open reflection_packet!
        st_parent_after = self.call("status", {"key": "rule-save-fail"})
        self.assertEqual(len(st_parent_after["checkpoint"]["followup_results"]), 1)
        self.assertIn("scopeCode", st_parent_after["checkpoint"]["followup_results"][0]["summary"])
        open_pkt = st_parent_after["investigation"]["open"]["reflection_packet"]
        self.assertEqual(len(open_pkt["followup_results"]), 1)

    def test_shared_ten_slots_and_memory_is_telemetry_only(self):
        from scheduler_pool import evaluate_admission, pool_status
        self.cfg['scheduler'] = {'max_browser_spaces':1, 'max_non_browser_workers':1,
                                 'min_available_mb':999999, 'max_memory_percent':1}
        self.file.write_text(json.dumps(self.cfg), encoding='utf-8')
        for index in range(17):
            self.call('assign', {'key':f'space-job-{index:02d}', 'title':f'Browser {index}',
                'brief':'Inspect independent fixture', 'criteria':'Return fixture evidence',
                'space_id':f'fixture-space-{index}', 'profile':'profile1',
                'role':'admin', 'environment':'SAMPLE-UAT'})
        claims = []
        for _ in range(17):
            claim = claim_work(self.store, self.cfg, memory_probe=LOW_MEM)
            if claim is None:
                break
            claims.append(claim)
        self.assertEqual(10, len(claims))
        snapshot = self.call('pool', {})
        self.assertEqual(10, snapshot['provider_capacity']['occupied'])
        self.assertEqual(10, snapshot['limits']['max_yoncode_executions'])
        self.assertEqual(10, snapshot['active_browser_spaces'])
        self.assertEqual(7, snapshot['queued_browser'])
        self.call('assign', {'key':'nonbrowser', 'title':'Knowledge query',
            'brief':'Read fixture metadata', 'criteria':'Return evidence',
            'pool':'non_browser', 'browser_required':False})
        self.assertIsNone(self.store.claim(self.queue, 'DSH / YonCode', item_key='nonbrowser'))
        self.assertFalse(evaluate_admission(self.store, self.cfg, pool='non_browser', memory_probe=HEALTHY_MEM)['admitted'])

        def finish(claim):
            attempt = self.store.attempt_start(claim['id'], claim['claim_token'], 'yoncode')
            self.store.attempt_finish(attempt['id'], 'unknown', {'status':'finished','returncode':0,'process_id':123})
            evidence = dict(source='fixture', summary='Read fixture metadata', expected=1, observed=1)
            scope = dict(request_id=attempt['id'], generation=claim['attempt'])
            receipt = dict(format='toolkit.return.v1', assignment_id=claim['id'],
                           results=[dict(key=claim['key'], outcome='observed', evidence=evidence)])
            self.store.checkpoint(claim['id'], claim['claim_token'], dict(scope, receipt=receipt))
            self.store.complete(claim['id'], claim['claim_token'],
                                dict(evidence, item_id=claim['id'], **scope))

        finish(claims[0])
        nonbrowser = self.store.claim(self.queue, 'DSH / YonCode', item_key='nonbrowser')
        self.assertIsNotNone(nonbrowser)
        snapshot = pool_status(self.store, self.cfg, memory_probe=LOW_MEM)
        self.assertEqual((9,1), (snapshot['active_browser_spaces'],snapshot['active_non_browser_workers']))
        self.assertEqual('telemetry_only', snapshot['memory_policy'])
        self.assertTrue(snapshot['memory_pressure'])
        for claim in claims[1:]+[nonbrowser]:
            finish(claim)
        for _ in range(7):
            finish(claim_work(self.store, self.cfg, memory_probe=LOW_MEM))
        self.assertEqual(0, self.call('pool', {})['provider_capacity']['occupied'])

        for key in ('same-form-a','same-form-b'):
            self.call('assign', {'key':key,'title':key,'brief':'Edit fixture field',
                'criteria':'Read fixture back','business_objects':['fixture:shared-form']})
        first = claim_work(self.store, self.cfg, memory_probe=LOW_MEM)
        self.assertEqual('same-form-a', first['key'])
        self.assertEqual('same-form-b', claim_work(self.store, self.cfg, memory_probe=LOW_MEM)['key'])
        self.call('assign', {'key':'independent','title':'Independent under memory pressure',
            'brief':'Inspect independent fixture','criteria':'Return evidence'})
        independent = claim_work(self.store, self.cfg, memory_probe=LOW_MEM)
        self.assertEqual('independent', independent['key'])
        admission = evaluate_admission(self.store, self.cfg, memory_probe=LOW_MEM)
        self.assertTrue(admission['admitted'])
        self.assertEqual('ok', admission['reason'])
        self.assertEqual(0, self.call('pool', {})['metrics'].get('memory_throttles',0))
        def unavailable_memory():
            raise OSError('fixture probe unavailable')
        self.assertTrue(evaluate_admission(self.store, self.cfg, memory_probe=unavailable_memory)['admitted'])


if __name__ == "__main__":
    unittest.main()
