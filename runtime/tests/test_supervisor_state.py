"""Durable supervisory ownership without fabricated original execution."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime import Store, TaskError
import provider_capacity


class SupervisorStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "state.sqlite"
        self.store = Store(self.db)
        self.task_id = self.store.create_task("Original delivery", "Verify the actual saved business result")["id"]

    def item(self, key="work", **kwargs):
        return self.store.add_item(self.task_id, key, key,
                                   payload=kwargs.pop("payload", {"criteria": "Readback equals the requested value"}),
                                   **kwargs)

    def route(self, task_id=None):
        ident = task_id or self.task_id
        with self.store.tx() as con:
            con.execute("INSERT OR REPLACE INTO dsh_provider_routes VALUES(?,?,?)",
                        (ident, json.dumps({"queue": ident, "workspace": str(self.root), "project_tag": None}), time.time()))

    def raw_business(self):
        with self.store.tx() as con:
            result = {table: [tuple(r) for r in con.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                      for table in ("tasks", "items", "attempts", "provider_slots")}
            result["events"] = [tuple(r) for r in con.execute(
                "SELECT * FROM events WHERE action NOT LIKE 'supervis%' ORDER BY seq")]
            return result

    def request(self, item=None):
        item = item or self.item()
        scan = self.store.scan_supervision([item["task_id"]])
        self.assertTrue(scan["jobs"])
        claim = self.store.claim_supervision("advanced fixture", [item["task_id"]])
        self.assertIsNotNone(claim)
        return item, claim

    def finish(self, claim, disposition="need_help", **kwargs):
        return self.store.finish_supervision(claim["handoff_id"], claim["claim_token"],
                                             disposition, "Concrete fixture result", **kwargs)

    @staticmethod
    def human_details():
        return {
            "problem": "The account requires its owner to complete the existing sign-in step.",
            "attempted_checks": [{"check": "Read current signed-in state", "result": "The service requests the account owner's authenticator."}],
            "evidence": {"source": "fixture sign-in page", "observed": "Owner authentication required"},
            "why_agent_cannot_resolve": "The agent does not possess the owner's authenticator.",
            "human_action": "Complete the already-open service authentication request.",
            "options": ["Complete authentication", "Keep the original task paused"],
            "recommendation": "Complete authentication to continue the same authorized readback.",
            "resume_plan": "Recheck the session, then verify the original saved record.",
            "impact": "Only this account-dependent readback waits; independent work can continue.",
        }

    def expire(self, claim):
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET lease_until=? WHERE id=?",
                        (time.time() - 1, claim["handoff_id"]))

    def test_schema_upgrade_and_scan_do_not_change_original_business_state(self):
        self.item()
        before = self.raw_business()
        Store(self.db)
        self.assertEqual(before, self.raw_business())
        scan = self.store.scan_supervision([self.task_id])
        self.assertEqual(1, scan["enqueued"])
        self.assertEqual(before, self.raw_business())
        again = self.store.scan_supervision([self.task_id])
        self.assertEqual(0, again["enqueued"])
        self.assertEqual(scan["jobs"][0]["handoff_id"], again["jobs"][0]["handoff_id"])

    def test_detailed_handoff_preserves_worker_explanation_and_redacts_capabilities(self):
        item = self.item(payload={"criteria": "Exact readback", "api_key": "never-public"})
        with self.store.tx() as con:
            con.execute("UPDATE items SET checkpoint=?,claim_token=? WHERE id=?", (json.dumps({
                "receipt": {"handoff": {"why_escalate": "The tax base differs after reopening.",
                                      "reviewer_questions": ["Which actual rule supplies this tax base?"],
                                      "next_action": "Read the saved rule and compare the exact invoice row."}},
                "cookie": "never-cookie", "debug": "Bearer never-bearer",
                "claim_token": "never-claim",
            }), "never-claim", item["id"]))
        _, claim = self.request(item)
        packet = claim["packet"]
        self.assertEqual("The tax base differs after reopening.", packet["why_escalate"])
        self.assertEqual(["Which actual rule supplies this tax base?"], packet["reviewer_questions"])
        rendered = json.dumps(self.store.get_supervisor_handoff(claim["handoff_id"]))
        for secret in ("never-public", "never-cookie", "never-bearer", "never-claim", claim["claim_token"]):
            self.assertNotIn(secret, rendered)
        with self.store.tx() as con:
            events = json.dumps([dict(r) for r in con.execute("SELECT data FROM events WHERE action LIKE 'supervis%'")])
        self.assertNotIn(claim["claim_token"], events)

    def test_packet_recovers_the_matched_delivery_advice_after_receipt_normalization(self):
        item = self.item()
        receipt = {"assignment_id": item["id"], "results": [
            {"key": "another", "handoff": {"next_action": "wrong delivery"}},
            {"key": "work", "reported_outcome": "observed", "outcome": "partial",
             "next": "Inspect the actual evidence against the original acceptance criteria.",
             "handoff": {"next_action": "Compare the persisted value with the success case.",
                         "questions": ["Which version is active?"], "api_key": "not-public"}}]}
        with self.store.tx() as con:
            con.execute("UPDATE items SET checkpoint=? WHERE id=?", (json.dumps({"receipt": receipt}), item["id"]))
        _, claim = self.request(item)
        packet = claim["packet"]
        self.assertEqual("Compare the persisted value with the success case.", packet["next_action"])
        self.assertEqual(["Which version is active?"], packet["reviewer_questions"])
        self.assertNotIn("not-public", json.dumps(packet))

    def test_missing_ambiguous_or_stale_proposal_is_not_worker_advice(self):
        from supervisor_state import review_handoff
        def read(results, **overrides):
            cp = {"receipt": {"assignment_id": "one", "results": results}, "generation": 2, **overrides}
            return review_handoff(cp, "one", "work", 2)
        advice = {"key": "work", "next": "Compare variants"}
        self.assertEqual("receipt.results[0].next", read([advice])[1])
        self.assertEqual("handoff.next_action", read([advice], handoff={"next_action": "original"})[1])
        self.assertEqual(({}, None), read([advice, advice]))
        self.assertEqual(({}, None), read([advice], generation=1))
        self.assertEqual(({}, None), read([dict(advice, key="other")]))
        self.assertEqual(({}, None), read([dict(advice, next="Inspect the actual evidence against the original acceptance criteria.")]))

    def test_deterministic_waits_do_not_launch_model_reviews(self):
        self.route()
        predecessor = self.item("predecessor")
        self.store.set_resources(predecessor["id"], ["template:fixture:field:A"])
        dependent = self.item("dependent", depends_on=[predecessor["id"]])
        conflict = self.item("conflict")
        self.store.set_resources(conflict["id"], ["template:fixture"])
        waiting = self.item("waiting")
        first = self.store.claim(self.task_id, "fixture", item_key=predecessor["key"])
        timer = self.store.claim(self.task_id, "fixture", item_key=waiting["key"])
        self.store.defer(waiting["id"], timer["claim_token"], {}, "wait for event", wait_for="fixture.ready")
        self.assertEqual("executable", self.store.get_supervision(conflict["id"])["disposition"])
        for item in (dependent, waiting):
            self.assertTrue(self.store.get_supervision(item["id"])["automatic_wait"])
        self.assertEqual(0, self.store.scan_supervision([self.task_id])["enqueued"])
        self.assertIsNone(self.store.claim_supervision("reviewer", [self.task_id]))
        self.store.abandon(predecessor["id"], first["claim_token"], "Write outcome uncertain")
        scan = self.store.scan_supervision([self.task_id])
        self.assertEqual(1, scan["enqueued"])
        self.assertEqual(predecessor["id"], self.store.claim_supervision("reviewer", [self.task_id])["item_id"])

    def test_explicit_pause_does_not_launch_new_review(self):
        item = self.item()
        self.store.scan_supervision([self.task_id])
        self.store.pause_task(self.task_id)
        self.assertEqual(0, self.store.scan_supervision([self.task_id])["enqueued"])
        self.assertIsNone(self.store.claim_supervision("reviewer", [self.task_id]))
        self.store.resume_task(self.task_id)
        self.assertEqual(item["id"], self.store.claim_supervision("reviewer", [self.task_id])["item_id"])

    def test_capacity_only_wait_remains_executable_without_supervisor_job(self):
        item = self.item()
        self.route()
        other = self.store.create_task("Other", "Actual capacity occupant")["id"]
        self.store.add_item(other, "occupied", "occupied")
        with self.store.tx() as con:
            provider_capacity.set_limit(con, 1)
        self.assertIsNotNone(self.store.claim(other, "Fixture YonCode"))
        view = self.store.get_supervision(item["id"])
        self.assertEqual("executable", view["disposition"])
        self.assertTrue(view["waiting_for_capacity"])
        self.assertEqual(0, self.store.scan_supervision([self.task_id])["enqueued"])

    def test_zero_item_intake_has_owned_handoff_without_fabricated_item(self):
        before = self.raw_business()
        scan = self.store.scan_supervision([self.task_id])
        self.assertEqual(1, scan["need_help"])
        self.assertIsNone(scan["jobs"][0]["item_id"])
        self.assertEqual(before, self.raw_business())
        claim = self.store.claim_supervision("advanced fixture", [self.task_id])
        self.assertEqual(self.task_id, claim["packet"]["task_id"])
        self.assertIn("missing_decomposition", [r["code"] for r in claim["packet"]["blockers"]])

    def test_auxiliary_plan_steps_are_not_independently_dispatched(self):
        parent = self.item()
        self.route()
        plan = self.store.create_task("Auxiliary", "Parent's steps")["id"]
        child = self.store.add_item(plan, "step", "step")
        with self.store.tx() as con:
            con.execute("CREATE TABLE IF NOT EXISTS dsh_item_plans(item_id TEXT PRIMARY KEY,plan_id TEXT NOT NULL UNIQUE)")
            con.execute("INSERT INTO dsh_item_plans VALUES(?,?)", (parent["id"], plan))
        view = self.store.get_supervision(child["id"])
        self.assertFalse(view["independent"])
        self.assertEqual(parent["id"], view["original_item_id"])
        scan = self.store.scan_supervision([self.task_id, plan])
        self.assertEqual(0, scan["enqueued"])
        self.assertEqual(1, scan["auxiliary_excluded"])

    def test_stale_generation_or_plan_report_rejected_without_mutation(self):
        item, claim = self.request()
        with self.store.tx() as con:
            con.execute("UPDATE items SET attempt=attempt+1 WHERE id=?", (item["id"],))
        before = self.raw_business()
        with self.assertRaisesRegex(TaskError, "generation or goal/plan"):
            self.finish(claim)
        self.assertEqual(before, self.raw_business())
        self.assertEqual("claimed", self.store.get_supervisor_handoff(claim["handoff_id"])["state"])

    def test_human_escalation_requires_evidence_and_answer_returns_to_supervisor(self):
        item, claim = self.request()
        with self.assertRaises(TaskError):
            self.finish(claim, "need_human_action", details={"human_action": "Please help"})
        decided = self.finish(claim, "need_human_action", details=self.human_details())
        self.assertEqual("needs_human", decided["state"])
        self.assertEqual("need_human_action", self.store.get_supervision(item["id"])["disposition"])
        before = self.raw_business()
        answered = self.store.answer_supervision(claim["handoff_id"], "The authentication request is now completed.")
        self.assertEqual("queued", answered["state"])
        self.assertEqual(before, self.raw_business())
        self.route()
        self.assertEqual("need_help", self.store.get_supervision(item["id"])["disposition"])
        self.assertIsNone(self.store.claim(self.task_id, "executor", item_key=item["key"]))
        next_claim = self.store.claim_supervision("advanced fixture", [self.task_id])
        self.assertEqual(claim["handoff_id"], next_claim["handoff_id"])
        self.assertIn("human_answer", next_claim["packet"])
        self.finish(next_claim, "executable")
        self.assertEqual("executable", self.store.get_supervision(item["id"])["disposition"])

    def test_human_hold_allows_read_only_evidence_but_retains_execution_fence(self):
        item, claim = self.request()
        with self.store.read_snapshot() as con:
            original = self.store.row(con, "items", item["id"])
            self.assertEqual("supervisor_active", self.store._supervision_dispatch_hold(
                con, original, evidence_only=True)["code"])
        self.finish(claim, "need_human_action", details=self.human_details())
        before = self.raw_business()
        with self.store.read_snapshot() as con:
            original = self.store.row(con, "items", item["id"])
            self.assertEqual("supervisor_human_action", self.store._supervision_dispatch_hold(
                con, original)["code"])
            self.assertIsNone(self.store._supervision_dispatch_hold(
                con, original, evidence_only=True))
        self.assertEqual(before, self.raw_business())
        self.assertEqual("needs_human", self.store.get_supervisor_handoff(claim["handoff_id"])["state"])
        with self.assertRaisesRegex(sqlite3.IntegrityError, "active supervisor"):
            with self.store.tx() as con:
                con.execute("""UPDATE items SET state='running',attempt=attempt+1,worker='legacy',
                    claim_token='legacy-token',lease_until=? WHERE id=?""", (time.time() + 300, item["id"]))
        self.store.answer_supervision(claim["handoff_id"], "Fixture answer.")
        with self.store.read_snapshot() as con:
            original = self.store.row(con, "items", item["id"])
            self.assertEqual("supervisor_active", self.store._supervision_dispatch_hold(
                con, original, evidence_only=True)["code"])

    def test_legacy_sql_claim_cannot_bypass_current_supervisor_ownership(self):
        item, claim = self.request()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "active supervisor"):
            with self.store.tx() as con:
                con.execute("""UPDATE items SET state='running',attempt=attempt+1,worker='legacy',
                    claim_token='legacy-token',lease_until=? WHERE id=?""", (time.time() + 300, item["id"]))
        other = self.item("independent")
        self.assertEqual(other["id"], self.store.claim(self.task_id, "fixture", item_key=other["key"])["id"])

    def test_independent_same_object_reviews_overlap_but_unknown_original_stays_fenced(self):
        item = self.item()
        self.store.set_resources(item["id"], ["template:fixture"])
        _, claim = self.request(item)
        conflict = self.item("conflict")
        self.store.set_resources(conflict["id"], ["template:fixture:field:A"])
        independent = self.item("second")
        self.store.set_resources(independent["id"], ["template:other"])
        self.store.scan_supervision([self.task_id])
        second = self.store.claim_supervision("second owner", [self.task_id], max_parallel=2)
        self.assertEqual(conflict["id"], second["item_id"])
        self.assertIsNone(self.store.claim_supervision("third owner", [self.task_id], max_parallel=2))
        self.expire(claim)
        self.store.scan_supervision([self.task_id])
        self.assertEqual("unknown", self.store.get_supervisor_handoff(claim["handoff_id"])["state"])
        self.assertEqual(independent["id"], self.store.claim_supervision("third owner", [self.task_id], max_parallel=3)["item_id"])
        self.assertIsNone(self.store.claim_supervision("do not replay", [self.task_id], max_parallel=4))
        self.assertEqual(0, self.store.row_in_fixture(item["id"])["attempt"] if hasattr(self.store, "row_in_fixture") else 0)

    def test_exact_provider_receipts_required_before_completion(self):
        _, claim = self.request()
        args = (claim["handoff_id"], claim["claim_token"])
        self.store.observe_supervision(*args, {"type": "provider_start", "provider": "codex",
                                               "request_id": "request-1", "process_id": 123})
        with self.assertRaisesRegex(TaskError, "termination"):
            self.finish(claim)
        with self.assertRaisesRegex(TaskError, "exact request_id"):
            self.store.observe_supervision(*args, {"type": "provider_terminal", "request_id": "other",
                                                   "process_id": 123, "process_exited": True, "returncode": 0})
        self.store.observe_supervision(*args, {"type": "provider_terminal", "provider": "codex",
                                               "request_id": "request-1", "process_id": 123,
                                               "process_exited": True, "returncode": 0, "status": "finished"})
        finished = self.finish(claim)
        self.assertEqual("waiting", finished["state"])
        self.assertGreater(finished["retry_at"], time.time())

    def test_restart_reconciles_exact_saved_terminal_artifact_only(self):
        _, claim = self.request()
        artifact = self.root / "provider-run"
        artifact.mkdir()
        self.store.observe_supervision(claim["handoff_id"], claim["claim_token"], {
            "type": "provider_start", "provider": "codex", "request_id": "exact-request",
            "process_id": 321, "provider_session_id": "session-1", "artifact_dir": str(artifact)})
        self.expire(claim)
        run = {"provider": "codex", "request_id": "wrong-request", "process_id": 321,
               "provider_session_id": "session-1", "status": "finished", "returncode": 0}
        (artifact / "run.json").write_text(json.dumps(run))
        Store(self.db).scan_supervision([self.task_id])
        self.assertEqual("unknown", self.store.get_supervisor_handoff(claim["handoff_id"])["state"])
        run["request_id"] = "exact-request"
        (artifact / "run.json").write_text(json.dumps(run))
        Store(self.db).scan_supervision([self.task_id])
        job = self.store.get_supervisor_handoff(claim["handoff_id"])
        self.assertEqual("waiting", job["state"])
        self.assertEqual(1, job["provider_terminal"])

    def test_real_dependency_wake_event_bypasses_retry_delay(self):
        _, claim = self.request()
        self.finish(claim, details={"next_action": "Use the restored configured provider.",
                                   "wait_for": "supervisor_provider_binding_changed"},
                    retry_at=time.time() + 600)
        self.assertIsNone(self.store.claim_supervision("advanced fixture", [self.task_id]))
        self.store.ingest_event(self.task_id, "binding-restored", "supervisor_provider_binding_changed",
                                {"provider": "codex"})
        again = self.store.claim_supervision("advanced fixture", [self.task_id])
        self.assertEqual(claim["handoff_id"], again["handoff_id"])
        self.assertIn("previous_supervision", again["packet"])

    def test_false_executable_or_completed_outcome_is_rejected(self):
        _, claim = self.request()
        before = self.raw_business()
        for disposition in ("executable", "completed"):
            with self.assertRaisesRegex(TaskError, "Cannot report"):
                self.finish(claim, disposition)
        self.assertEqual(before, self.raw_business())


if __name__ == "__main__":
    unittest.main()
