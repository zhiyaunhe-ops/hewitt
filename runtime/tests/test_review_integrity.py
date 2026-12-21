"""Regression cases from native supervisor returns. Everything runs in a disposable ledger."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "runtime"), str(ROOT / "dsh")]
from business_acceptance import check_bill, check_config, config_target
from hud_service import HudService
from ledger_commands import LedgerCommand
from ledger_scheduler_maintenance import build_scheduler_maintenance_handler, due_scheduler_tasks
from original_flow import answer_order, decide
from readback_evidence import resolve
from review_repair import reconcile
from runtime import Store, TaskError, packed
from supervisor_flow import originals


def evidence(value, **identity):
    return dict(identity, expected=value, observed=value, source="independent readback",
                summary="Compared persisted fields")


class Integrity(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store(self.root / "ledger.db")
        self.tag = "SAMPLE-Private"
        self.task = self.store.create_task("Queue", "Real result", project_tag=self.tag)["id"]
        self.cfg = dict(workspace=str(self.root), db=self.store.db, queue=self.task,
                        sample_return_wake={"external_item_ids": []})
        self.plan = dict(task_id=self.task, project_tag=self.tag, workspace=str(self.root), claims=[], reopen=[])
        self.item = self.store.add_item(self.task, "bill", "Bill", payload={"criteria":"Check bill", "module":"expense"})
        self.key = self.item["id"]

    def returned(self, outcome="partial", *, value=None, metadata=None):
        claim = self.store.claim(self.task, "fixture", item_key=self.item["key"])
        request = self.store.attempt_start(self.key, claim["claim_token"], "yoncode")["id"]
        if value is None:
            value = dict(total=107)
        result = dict(key="bill", outcome=outcome, evidence=evidence(value))
        self.store.checkpoint(self.key, claim["claim_token"],
                              dict(request_id=request, generation=1, receipt=dict(assignment_id=self.key,
                                   format="toolkit.return.v1", results=[result])))
        self.store.attempt_finish(request, "unknown", metadata or {})
        self.store.abandon(self.key, claim["claim_token"], "Verify execution")
        with self.store.tx() as con:
            con.execute("UPDATE provider_slots SET state='released' WHERE request_id=?", (request,))
        return evidence(value, generation=1, request_id=request, item_id=self.key)

    def test_matches_do_not_mean_success(self):
        positive = self.returned()
        for value in [dict(acceptance_met=False), dict(execution_terminal=True, business_writes=0),
                      dict(outcome="partial", process_exited=True, bill_persisted=False)]:
            self.store.validate_evidence(evidence(value))  # useful corroboration for a continuation
            with self.assertRaisesRegex(TaskError, "Business acceptance"):
                self.store.resolve(self.key, "verified", "no writes", evidence(value))
        with self.assertRaisesRegex(TaskError, "partial"):
            self.store.resolve(self.key, "verified", "partial proof", positive)
        with self.store.read_snapshot() as con:
            self.assertEqual("needs_verification", self.store.row(con, "items", self.key)["state"])
            self.assertFalse(con.execute("SELECT 1 FROM events WHERE action='completed'").fetchone())

    def test_observed_exact_original_and_only_this_generation(self):
        positive = self.returned("observed")
        for bad in [dict(positive, generation=True), dict(positive, request_id="stale"),
                    dict(positive, expected=1, observed=1), dict(positive, item_id="other")]:
            with self.assertRaises(TaskError):
                self.store.resolve(self.key, "verified", "wrong binding", bad)
        self.assertEqual("completed", self.store.resolve(self.key, "verified", "real amount", positive)["state"])

    def test_renamed_partial_is_not_a_business_observation(self):
        partial = self.returned("observed", value=dict(receipt_outcome="Partial", execution_terminal=True,
                                                     tool_call_count=7, return_validation="valid"))
        with self.assertRaisesRegex(TaskError, "unfinished"):
            self.store.resolve(self.key, "verified", "receipt only", partial)

    def test_review_respects_the_same_remaining_packet_as_dispatch(self):
        from planning import schema
        from work_handoff import remaining
        source = self.store.create_task("Delivery", "Member review", project_tag=self.tag)["id"]
        self.store.add_item(source, "bill", "Bill")
        other = self.store.add_item(source, "prev", "Already signed")
        payload = dict(source_task=source, covers=["bill", "prev"], batch="packet")
        self.item = self.store.add_item(self.task, "packet", "Batch", payload=payload)
        self.key = self.item["id"]
        plan = dict(task=source, batch="packet", packets=[dict(reference="packet", covers=payload["covers"])])
        cfg = dict(self.cfg, dispatch_plan="packet")
        positive = self.returned("observed", metadata=dict(terminal_receipt_scope=["bill"]))
        with self.assertRaisesRegex(TaskError, "delivery keys"):
            self.store.resolve(self.key, "verified", "missing other", positive)
        with self.store.tx() as con:
            schema(con)
            con.execute("INSERT INTO dsh_member_reviews VALUES(?,?,1,'accept','','member',0,1)",
                        ("signed", other["id"]))
            due = remaining(con, self.store, cfg, self.item, prepared_plan=plan)[2]
            self.assertEqual(["bill"], [r["key"] for r in due])
        self.assertEqual("completed", self.store.resolve(self.key, "verified", "remaining bill", positive)["state"])

    def test_host_recorded_receipt_scope_is_not_chosen_by_reviewer(self):
        bad = self.returned("observed", metadata=dict(terminal_receipt_scope=["other"]))
        with self.assertRaisesRegex(TaskError, "delivery keys"):
            self.store.resolve(self.key, "verified", "changed key", bad)

    def test_external_ownership_preempts_a_historical_capacity_wait(self):
        from supervisor_flow import dashboard
        self.returned()
        with self.store.tx() as con:
            row = next(originals(con, self.cfg))
            self.store.event(con, self.task, self.key, "supervisor_flow", dict(
                basis=row["basis"], route="review", phase="queued", next="review pending"))
        wake = self.cfg["sample_return_wake"]
        wake["cursor"] = str(self.root/"cursor")
        low = dict(reason="low_physical_memory", available_mib=2048, min_available_mib=3072, can_start=False)
        with self.store.read_snapshot() as con, patch("managed_workers.owned", return_value=True), \
                patch.object(sys, "platform", "win32"), patch("provider_capacity.status", return_value=low):
            local = dashboard(con, self.cfg, time.time())[0][self.key]
            self.assertIn("3072 MiB", local["next"])
            wake["external_item_ids"] = [self.key]
            offsite = dashboard(con, self.cfg, time.time())[0][self.key]
            self.assertEqual("external", offsite["code"])
            self.assertNotIn("内存", offsite["next"])

    def test_negative_control_can_pass_but_not_a_failed_acceptance(self):
        token = self.store.claim(self.task, "fixture")["claim_token"]
        with self.assertRaises(TaskError):
            self.store.complete(self.key, token, evidence(dict(acceptance_met=False)))
        result = self.store.complete(self.key, token, evidence(dict(illegal_save_succeeded=False)))
        self.assertEqual("completed", result["state"])

    def test_config_is_bound_before_execution_not_chosen_by_reviewer(self):
        target = dict(template_id="A", version=11, fields={"amount.required":True})
        self.store.add_item(self.task, "config", "Template", payload=dict(config_target=target))
        claim = self.store.claim(self.task, "fixture", item_key="config")
        with self.assertRaisesRegex(TaskError, "version"):
            self.store.complete(claim["id"], claim["claim_token"],
                                evidence(dict(config_readback=dict(target, version=10))))
        result = self.store.complete(claim["id"], claim["claim_token"],
                                     evidence(dict(config_readback=target)))
        self.assertEqual("completed", result["state"])

    def test_reopen_is_bound_no_replay_preserves_evidence_and_refuses_stale_repeat(self):
        self.returned()
        old = evidence(dict(acceptance_met=False))
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='completed',evidence=? WHERE id=?", (packed(old), self.key))
            self.store.event(con, self.task, self.key, "completed", old)
            self.store.event(con, self.task, self.key, "resolved", dict(decision="verified", note="exit only"))
            seq = con.execute("SELECT max(seq) FROM events").fetchone()[0]
        self.plan["reopen"] = [dict(item_id=self.key, completed=seq-1, resolved=seq, generation=1, gap="No save")]
        with patch("original_flow.scope_ok", return_value=True):
            self.assertIsNone(reconcile(self.store, self.cfg, self.plan)[0]["event"])
            self.assertEqual(seq+1, reconcile(self.store, self.cfg, self.plan, apply=True)[0]["event"])
            with self.assertRaises(TaskError):
                reconcile(self.store, self.cfg, self.plan, apply=True)
        with self.store.read_snapshot() as con:
            row = next(originals(con, self.cfg))
            self.assertFalse(row["accepted_at"])
            self.assertEqual("verify", decide(row, {}, time.time())["route"])
            self.assertEqual(1, row["attempt"])
            self.assertEqual(1, con.execute("SELECT count(*) FROM attempts").fetchone()[0])
            self.assertEqual(old, json.loads(con.execute("SELECT data FROM events WHERE seq=?", (seq-1,)).fetchone()[0]))
        self.assertEqual("pending_verification", self.store.recover_item(self.key)["outcome"])
        with self.assertRaisesRegex(TaskError, "do not retry"):
            self.store.resolve(self.key, "retry", "do not replay")

    def test_expired_foreign_review_recovery_requires_exact_proof(self):
        self.store.scan_supervision([self.task])
        other = self.store.add_item(self.task, "other", "Other")
        with self.store.tx() as con:
            self.store.event(con, self.task, other["id"], "supervisor_flow", dict(
                phase="active", route="review", session=str(uuid4()), basis={"id":other["id"]}))
            seq = con.execute("SELECT max(seq) FROM events").fetchone()[0]
        claim = self.store.claim_supervision("other-review", [self.task])
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET lease_until=1 WHERE id=?", (claim["id"],))
        self.store.recheck_supervision_leases()
        self.plan["claims"] = [dict(item_id=claim["item_id"], review=seq, claim=seq+1)]
        call = dict(server_name="yonclaw_tasks", tool_name="task_call", arguments=dict(
            action="claim_supervision", arguments=dict(worker=claim["worker"], task_ids=[self.task])))
        with self.store.tx() as con:
            con.execute("INSERT INTO provider_external_processes VALUES(?,?,?,?,?,?)", (
                "test-identity", 100, "YonCode original readback: " + other["id"], 1, time.time(),
                packed(dict(status="local_process_exited", observation={"state":"exited"}))))
        with patch("original_flow.scope_ok", return_value=True), patch("review_repair.native_turn") as turn, \
                patch("review_repair.observe_process"), patch("review_repair.identity_exited", return_value=True):
            for bad in [dict(claim, claim_token="stale"), dict(claim, provider_started=1)]:
                turn.return_value = "end", [("tool", call, packed(bad))]
                with self.assertRaises(TaskError):
                    reconcile(self.store, self.cfg, self.plan, apply=True)
            turn.return_value = "end", [("tool", call, packed(claim))]
            reconcile(self.store, self.cfg, self.plan, apply=True)
        self.assertEqual("waiting", self.store.get_supervisor_handoff(claim["id"])["state"])
        self.assertFalse(self.store.list_attempts(self.task))

    def test_hud_feedback_persists_by_decision_without_state_change(self):
        self.store.complete(self.key, self.store.claim(self.task, "fixture")["claim_token"], evidence(1))
        binding = self.root / "test.json"
        binding.write_text("{}", encoding="utf8")
        hud = HudService(self.store, binding_path=binding, journal_db=self.root / "wake.db")
        detail = hud.item_detail(self.key)
        seq = detail["judgments"][0]["seq"]
        args = dict(item_id=self.key, decision_seq=seq, vote="down", reason="Check reopen", scope="module")
        with self.assertRaises(ValueError):
            hud.judgment_feedback(**dict(args, decision_seq=seq-1))
        hud.judgment_feedback(**args)
        self.assertEqual("down", hud.item_detail(self.key)["judgments"][0]["feedback"]["vote"])
        self.assertEqual(1, len(hud.journal().judgment_hints("other", self.tag, "expense")))
        self.assertEqual([], hud.journal().judgment_hints("other", "SAMPLE", "expense"))
        hud.judgment_feedback(**dict(args, scope="item", vote="up"))
        self.assertEqual([], hud.journal().judgment_hints("other", self.tag, "expense"))
        self.assertEqual("completed", hud.item_detail(self.key)["state"])
        with self.store.read_snapshot() as con:
            self.assertEqual(seq, con.execute("SELECT max(seq) FROM events").fetchone()[0])

    def test_active_reviewer_cannot_convert_a_return_into_a_manual_lease(self):
        from business_acceptance import manual_recovery_held
        from supervisor_flow import PROBE
        self.returned()
        with self.store.tx() as con:
            con.execute("INSERT INTO provider_external_processes VALUES(?,?,?,?,NULL,NULL)",
                        ("review", 101, PROBE+self.key, time.time()))
            self.assertTrue(manual_recovery_held(con, self.item))
        with self.assertRaisesRegex(TaskError, "toolkit.review"):
            self.store.resolve(self.key, "retry", "do not start a new claim")
        with self.store.tx() as con:
            con.execute("UPDATE provider_external_processes SET released_at=?", (time.time(),))
            self.assertFalse(manual_recovery_held(con, self.item))

    def test_order_budget_survives_review_probe_bounce_and_rewording(self):
        row = dict(basis={"attempt":7}, advice={}, order=dict(route="review", seq=1, next="Check"))
        def answer(route, tool=True):
            order = answer_order(row, {}, dict(route=route, finding="no change", next=str(row["order"]["seq"])),
                                 dict(tool="query") if tool else {}, 100)
            row["order"] = dict(order, seq=row["order"]["seq"]+1)
            return order
        self.assertEqual("verify", answer("verify")["route"])
        self.assertEqual("review", answer("continue")["route"])
        self.assertGreater(answer("verify")["due"], 100)
        self.assertEqual(2, answer("escalate")["failures"])
        self.assertEqual(21700, answer("verify", False)["due"])
        row["idle_observation"] = dict(seq=100)
        self.assertEqual("review", decide(row, {}, 101)["route"])

    def test_hosted_maintenance_only_retires_obsolete_reservations(self):
        claim = self.store.claim(self.task, "DSH / YonCode")
        self.store.abandon(self.key, claim["claim_token"], "inspect")
        self.assertFalse(due_scheduler_tasks(self.store, [self.task]))
        self.store.resolve(self.key, "retry", "fixture no effect")
        self.store.claim(self.task, "DSH / YonCode")
        self.assertEqual((self.task,), due_scheduler_tasks(self.store, [self.task]))
        handler = build_scheduler_maintenance_handler(self.store, authorize=lambda *args: True)
        cmd = LedgerCommand("task_scheduler_maintenance", str(uuid4()), self.task, params={"limit":32})
        with self.store.tx() as con:
            handler.apply(con, None, cmd)
            self.assertEqual(["released", "reserved"], [r[0] for r in con.execute(
                "SELECT state FROM provider_slots ORDER BY generation")])

    def test_matching_exit_is_only_an_inspection_fact(self):
        row = dict(id="one", attempt=7, request="request")
        fields = dict(certainty="unknown", local_exit_confirmed=True, remote_polling=False)
        answer = dict(route="escalate", finding="unknown", next="read", fields=fields)
        call = dict(server_name="yonclaw_tasks", tool_name="task_call",
                    arguments=dict(action="inspect_attempt", arguments=dict(request_id="request")))
        result = dict(fields, request_id="request", item_id="one", generation=7)
        self.assertTrue(resolve(row, packed(answer), [("q",call,packed(result))])[0])
        self.assertFalse(resolve(row, packed(answer), [("q",call,packed(dict(result, generation=6)))])[0])
        self.assertFalse(resolve(row, packed(answer), [("q",call,packed(dict(result, local_exit_confirmed=1)))])[0])

    def test_decimal_save_reopen_and_configuration(self):
        bill = dict(code="B", currency="THB", nmny="0.30", nuntaxmny=0.1, ntaxmny=0.2, attachmentCount=2)
        save = dict(bill, billSaved=True)
        reopened = dict(bill, draft=False)
        check_bill(dict(save=save, reopened=reopened), vat_required=True)
        for diff in (dict(draft=0), dict(code="C"), dict(attachmentCount=1), dict(nmny="0.301")):
            with self.assertRaises(TaskError):
                check_bill(dict(save=save, reopened=dict(reopened, **diff)))
        for total in ("NaN", "4.00", True):
            with self.assertRaises(TaskError):
                check_bill(dict(save=dict(save, nmny=total), reopened=dict(reopened, nmny=total)))
        free = dict(save=dict(save, ntaxmny=0, nmny="0.10"),
                    reopened=dict(reopened, ntaxmny=0, nmny="0.10"), vat_applicable=False)
        with self.assertRaisesRegex(TaskError, "business and page"):
            check_bill(free, vat_required=True)
        check_bill(dict(free, business_basis="tax-exempt service", page_evidence="non-taxable row"),
                   vat_required=True)
        target = config_target(dict(template_id="T", version=4, fields=dict(required=True)))
        check_config(target, target)
        for diff in (dict(version=3), dict(template_id="other"), dict(fields=dict(required=1))):
            with self.assertRaises(TaskError):
                check_config(target, dict(target, **diff))
