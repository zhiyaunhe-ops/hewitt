"""Host-only provider state and prelaunch rebinding on real temporary ledgers."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime import ACTIONS, Store, TaskError


class SupervisorProviderStateTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="supervisor provider state ")
        self.addCleanup(self.temporary.cleanup)
        self.db = Path(self.temporary.name) / "state.sqlite"
        self.store = Store(self.db)
        self.task = self.store.create_task("Original", "Complete the authorized original goal")["id"]
        self.other = self.store.create_task("Independent", "Continue independent work")["id"]

    def claim(self):
        item = self.store.add_item(self.task, "original", "Original item",
                                   payload={"criteria": "Actual original evidence"})
        with self.store.tx() as con:
            con.execute("INSERT INTO item_resources(item_id,resource) VALUES(?,?)",
                        (item["id"], "uat:template:field-a"))
            con.execute("UPDATE items SET state='needs_verification',attempt=4 WHERE id=?", (item["id"],))
        self.store.scan_supervision([self.task], target_provider="original-provider")
        claim = self.store.claim_supervision("host fixture", [self.task])
        self.assertIsNotNone(claim)
        return item, claim

    def business(self):
        with self.store.tx() as con:
            return {table: [dict(row) for row in con.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                    for table in ("tasks", "items", "item_resources", "attempts", "provider_slots")}

    def test_canonical_clear_does_not_resurrect_historical_handoff_state(self):
        _, claim = self.claim()
        historic = {"version": 1, "health": {}, "denials": {"old": {"reason": "historical gate"}}}
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET details=? WHERE id=?",
                        (json.dumps({"_host_provider_selection": historic}), claim["handoff_id"]))
        self.assertIsNone(self.store.get_supervisor_provider_state([self.task]),
                          "historical details must not be an implicit authority")
        self.store.set_supervisor_provider_state([self.task], historic)
        cleared = {"version": 1, "health": {}, "denials": {}, "unsettled": {}}
        self.store.set_supervisor_provider_state([self.task], cleared)
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET updated=? WHERE id=?",
                        (time.time() + 10000, claim["handoff_id"]))
        restarted = Store(self.db)
        self.assertEqual(cleared, restarted.get_supervisor_provider_state([self.task]))
        with restarted.tx() as con:
            self.assertEqual(1, con.execute("SELECT COUNT(*) FROM supervisor_provider_states").fetchone()[0])

    def test_scope_is_exact_canonical_and_order_independent(self):
        first = {"version": 1, "health": {}, "note": "first only"}
        second = {"version": 1, "health": {}, "note": "second only"}
        combined = {"version": 1, "health": {}, "note": "combined"}
        self.store.set_supervisor_provider_state([self.task], first)
        self.store.set_supervisor_provider_state([self.other], second)
        self.store.set_supervisor_provider_state([self.other, self.task, self.other], combined)
        self.assertEqual(first, self.store.get_supervisor_provider_state([self.task]))
        self.assertEqual(second, self.store.get_supervisor_provider_state([self.other]))
        self.assertEqual(combined, self.store.get_supervisor_provider_state([self.task, self.other]))
        with self.store.tx() as con:
            rows = con.execute("SELECT scope_key,task_ids FROM supervisor_provider_states").fetchall()
        self.assertEqual(3, len(rows))
        for row in rows:
            self.assertEqual(sorted(set(json.loads(row["task_ids"]))), json.loads(row["task_ids"]))
            self.assertEqual(64, len(row["scope_key"]))

    def test_state_is_finite_bounded_redacted_and_copied(self):
        state = {"version": 1, "health": {}, "password": "do-not-store-password",
                 "nested": {"claim_token": "do-not-store-capability"},
                 "note": "Bearer do-not-store-bearer"}
        saved = self.store.set_supervisor_provider_state([self.task], state)
        state["health"]["mutated-after-save"] = True
        restored = self.store.get_supervisor_provider_state([self.task])
        self.assertEqual(saved, restored)
        raw = json.dumps(restored)
        for value in ("do-not-store-password", "do-not-store-capability", "do-not-store-bearer"):
            self.assertNotIn(value, raw)
        for invalid in (None, [], {}, {"version": True}, {"version": 2},
                        {"version": 1, "bad": float("nan")},
                        {"version": 1, "bad": object()},
                        {"version": 1, "oversized": "x" * (128 * 1024)}):
            with self.subTest(invalid_type=type(invalid).__name__):
                with self.assertRaises(TaskError):
                    self.store.set_supervisor_provider_state([self.task], invalid)
        self.assertEqual(saved, self.store.get_supervisor_provider_state([self.task]))
        for invalid_scope in (None, [], [" "], "not-an-array", [123], ["absent-task"]):
            with self.subTest(scope=invalid_scope):
                with self.assertRaises(TaskError):
                    self.store.set_supervisor_provider_state(invalid_scope, {"version": 1})
        self.assertIsNone(self.store.get_supervisor_provider_state([]))

    def test_fresh_claim_can_bind_without_mutating_original_or_resources(self):
        item, claim = self.claim()
        before = self.business()
        result = self.store.bind_supervisor_provider(claim["handoff_id"], claim["claim_token"], "registered-fallback")
        self.assertEqual("registered-fallback", result["target_provider"])
        self.assertEqual("original-provider", result["previous_provider"])
        self.assertTrue(result["changed"])
        self.assertEqual(4, result["generation"])
        self.assertEqual(item["id"], result["item_id"])
        self.assertEqual(before, self.business())
        public = self.store.get_supervisor_handoff(claim["handoff_id"])
        self.assertEqual("registered-fallback", public["target_provider"])
        self.assertEqual("claimed", public["state"])
        self.assertFalse(self.store.bind_supervisor_provider(claim["handoff_id"], claim["claim_token"],
                                                            "registered-fallback")["changed"])
        with self.store.tx() as con:
            events = [json.loads(row[0]) for row in con.execute(
                "SELECT data FROM events WHERE action='supervision_provider_bound'")]
        self.assertEqual(1, len(events))
        self.assertNotIn(claim["claim_token"], json.dumps(events))
        self.store.observe_supervision(claim["handoff_id"], claim["claim_token"], {
            "type": "provider_start", "provider": "registered-fallback", "request_id": "new-request",
            "process_id": 123})

    def test_prepared_transport_cannot_be_rebound(self):
        _, claim = self.claim()
        self.store.observe_supervision(claim["handoff_id"], claim["claim_token"], {
            "type": "provider_prepared", "provider": "original-provider", "request_id": "prepared-request",
            "artifact_dir": str(Path(self.temporary.name) / "prepared")})
        with self.assertRaisesRegex(TaskError, "before transport preparation"):
            self.store.bind_supervisor_provider(claim["handoff_id"], claim["claim_token"], "fallback")
        self.assertEqual("original-provider", self.store.get_supervisor_handoff(claim["handoff_id"])["target_provider"])

    def test_started_transport_cannot_be_rebound(self):
        _, claim = self.claim()
        self.store.observe_supervision(claim["handoff_id"], claim["claim_token"], {
            "type": "provider_start", "provider": "original-provider", "request_id": "live-request",
            "process_id": 123})
        with self.assertRaises(TaskError):
            self.store.bind_supervisor_provider(claim["handoff_id"], claim["claim_token"], "fallback")

    def test_unknown_or_expired_claim_cannot_be_rebound(self):
        _, claim = self.claim()
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET lease_until=? WHERE id=?",
                        (time.time() - 1, claim["handoff_id"]))
        with self.assertRaises(TaskError):
            self.store.bind_supervisor_provider(claim["handoff_id"], claim["claim_token"], "fallback")
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET state='unknown',lease_until=? WHERE id=?",
                        (time.time() + 300, claim["handoff_id"]))
        with self.assertRaises(TaskError):
            self.store.bind_supervisor_provider(claim["handoff_id"], claim["claim_token"], "fallback")

    def test_stale_owner_and_changed_original_cannot_rebind(self):
        item, claim = self.claim()
        with self.assertRaises(TaskError):
            self.store.bind_supervisor_provider(claim["handoff_id"], "wrong-token", "fallback")
        with self.store.tx() as con:
            con.execute("UPDATE items SET attempt=attempt+1 WHERE id=?", (item["id"],))
        with self.assertRaisesRegex(TaskError, "generation"):
            self.store.bind_supervisor_provider(claim["handoff_id"], claim["claim_token"], "fallback")

    def test_prior_receipt_is_preserved_on_next_claim_before_fresh_rebind(self):
        _, claim = self.claim()
        args = claim["handoff_id"], claim["claim_token"]
        self.store.observe_supervision(*args, {"type": "provider_start", "provider": "original-provider",
                                               "request_id": "prior-request", "process_id": 321})
        self.store.observe_supervision(*args, {"type": "provider_terminal", "provider": "original-provider",
                                               "request_id": "prior-request", "process_id": 321,
                                               "status": "failed", "process_exited": True, "returncode": 1})
        self.store.finish_supervision(*args, "need_help", "Inspect a different registered transport",
                                       details={"next_action": "Read the exact failed request"})
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET retry_at=? WHERE id=?", (time.time() - 1, args[0]))
        again = self.store.claim_supervision("next host", [self.task])
        self.assertEqual(claim["handoff_id"], again["handoff_id"])
        self.assertTrue(again["prior_provider_terminal"])
        self.assertEqual("prior-request", again["prior_provider_receipt"]["request_id"])
        self.assertEqual(1, again["prior_provider_receipt"]["returncode"])
        self.assertEqual({}, again["provider_receipt"])
        self.store.bind_supervisor_provider(again["handoff_id"], again["claim_token"], "registered-fallback")
        self.assertEqual("prior-request", again["prior_provider_receipt"]["request_id"])

    def test_host_helpers_are_not_model_actions(self):
        for action in ("get_supervisor_provider_state", "set_supervisor_provider_state", "bind_supervisor_provider"):
            self.assertNotIn(action, ACTIONS)


if __name__ == "__main__":
    unittest.main()
