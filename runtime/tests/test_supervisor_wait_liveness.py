"""Review lost dependency wakes without replaying the original business work.

All fixtures use isolated SQLite ledgers and a controlled clock. A timer grants
only supervisor ownership; original claims, resources and human decisions are
unchanged. No provider or business endpoint is started by these tests.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime import Store, TaskError


class SupervisorWaitLivenessTests(unittest.TestCase):
    def setUp(self):
        self.start = time.time()
        clock_patch = patch("supervisor_state.time.time", return_value=self.start)
        self.clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "isolated.sqlite3"
        self.store = Store(self.db)
        self.task_id = self.store.create_task("Original delivery", "Read back the requested saved result")["id"]

    def at(self, seconds):
        self.clock.return_value = self.start + seconds

    def add(self, key):
        return self.store.add_item(self.task_id, key, key,
                                   payload={"criteria": "Exact saved readback"})

    def request(self, key="original", held=False):
        item = self.add(key)
        if held:
            self.store.set_resources(item["id"], ["template:fixture"])
            execution = self.store.claim(self.task_id, "original fixture worker", item_key=key)
            self.store.checkpoint(item["id"], execution["claim_token"],
                                  {"document_pk": "fixture-original", "phase": "save_response_unknown"})
            self.store.abandon(item["id"], execution["claim_token"], "Inspect the original before any repeat write")
        self.store.scan_supervision([self.task_id])
        claim = self.store.claim_supervision("first reviewer", [self.task_id])
        self.assertIsNotNone(claim)
        self.assertEqual(item["id"], claim["item_id"])
        return item, claim

    def wait(self, claim, due=60, wait_for="repair_owner_acknowledged"):
        return self.store.finish_supervision(
            claim["handoff_id"], claim["claim_token"], "need_help", "The dependency is still unresolved",
            details={"cause": "No repair owner has acknowledged the request",
                     "next_action": "Inspect the dependency and arrange an actual repair owner",
                     "evidence": {"source": "fixture handoff", "summary": "No acknowledgment observed"},
                     "wait_for": wait_for}, retry_at=self.start + due)

    def business_snapshot(self):
        with self.store.tx() as con:
            return {name: [tuple(row) for row in con.execute("SELECT * FROM " + name + " ORDER BY rowid")]
                    for name in ("tasks", "items", "attempts", "provider_slots", "item_resources",
                                 "item_recovery", "task_versions", "item_waits")}

    def test_ordinary_event_wait_reaches_review_without_waking_original(self):
        import json
        item = self.add("event-wait")
        with self.store.tx() as con:
            con.execute("INSERT INTO dsh_provider_routes VALUES(?,?,?)",
                        (self.task_id, json.dumps({"queue": self.task_id,
                            "workspace": str(self.root), "project_tag": None}), self.start))
        original = self.store.claim(self.task_id, "fixture")
        self.store.defer(item["id"], original["claim_token"], {}, "wait for genuine condition",
                         wait_for="fixture.event")
        self.at(299)
        self.assertEqual(0, self.store.scan_supervision([self.task_id])["enqueued"])
        self.at(301)
        before = self.business_snapshot()
        self.assertEqual(1, self.store.scan_supervision([self.task_id])["enqueued"])
        reviewer = self.store.claim_supervision("reviewer", [self.task_id])
        self.assertEqual(item["id"], reviewer["item_id"])
        codes = [r["code"] for r in reviewer["packet"]["blockers"]]
        self.assertIn("automatic_wait_reassessment", codes)
        self.assertEqual(before, self.business_snapshot())
        self.assertIsNone(self.store.claim(self.task_id, "must-not-run"))

    def test_missing_event_due_check_preserves_original_and_held_resource(self):
        item, claim = self.request(held=True)
        self.wait(claim, due=60)
        rival = self.add("competing writer")
        self.store.set_resources(rival["id"], ["template:fixture"])
        before = self.business_snapshot()
        self.at(59)
        self.assertIsNone(self.store.claim_supervision("next reviewer", [self.task_id]))
        self.at(65)
        again = self.store.claim_supervision("next reviewer", [self.task_id])
        self.assertEqual(claim["handoff_id"], again["handoff_id"])
        wake = again["packet"]["supervision_wake"]
        self.assertEqual("reassessment_due", wake["reason"])
        self.assertFalse(wake["dependency_satisfied"])
        self.assertEqual("repair_owner_acknowledged", wake["wait_for"])
        self.assertEqual(self.start + 60, wake["check_due_at"])
        self.assertEqual(5, wake["overdue_seconds"])
        self.assertTrue(wake["original_execution_unchanged"])
        self.assertEqual(before, self.business_snapshot())
        self.assertEqual(rival["id"], self.store.claim(self.task_id, "rival", item_key=rival["key"])["id"])
        with self.store.tx() as con:
            current = self.store.row(con, "items", item["id"])
            self.assertEqual("needs_verification", current["state"])
            self.assertEqual(1, current["attempt"])

    def test_real_event_wakes_review_before_timer(self):
        _, claim = self.request()
        self.wait(claim, due=600)
        self.at(5)
        self.store.ingest_event(self.task_id, "owner-ack-1", "repair_owner_acknowledged",
                                {"owner": "fixture repair", "request_id": "actual-fixture-request"})
        before = self.business_snapshot()
        again = self.store.claim_supervision("next reviewer", [self.task_id])
        wake = again["packet"]["supervision_wake"]
        self.assertEqual("dependency_satisfied", wake["reason"])
        self.assertTrue(wake["dependency_satisfied"])
        self.assertEqual(self.start + 600, wake["check_due_at"])
        self.assertEqual(0, wake["overdue_seconds"])
        self.assertEqual(before, self.business_snapshot())

    def test_legacy_wait_has_finite_default_check_across_restart(self):
        _, claim = self.request()
        self.wait(claim, due=600)
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET retry_at=NULL WHERE id=?", (claim["handoff_id"],))
        self.at(299)
        restarted = Store(self.db)
        self.assertIsNone(restarted.claim_supervision("restarted reviewer", [self.task_id]))
        self.at(300)
        again = restarted.claim_supervision("restarted reviewer", [self.task_id])
        self.assertEqual(claim["handoff_id"], again["handoff_id"])
        self.assertEqual(self.start + 300, again["packet"]["supervision_wake"]["check_due_at"])
        self.assertFalse(again["packet"]["supervision_wake"]["dependency_satisfied"])

    def test_legacy_check_interval_is_explicit_and_validated(self):
        _, claim = self.request()
        self.wait(claim, due=600)
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET retry_at=NULL WHERE id=?", (claim["handoff_id"],))
        for invalid in (0, -1, True, float("nan"), "30"):
            with self.subTest(invalid=invalid), self.assertRaises(TaskError):
                self.store.claim_supervision("reviewer", [self.task_id], recheck_seconds=invalid)
        self.at(29)
        self.assertIsNone(self.store.claim_supervision("reviewer", [self.task_id], recheck_seconds=30))
        self.at(30)
        again = self.store.claim_supervision("reviewer", [self.task_id], recheck_seconds=30)
        self.assertEqual(self.start + 30, again["packet"]["supervision_wake"]["check_due_at"])

    def test_repeated_unchanged_waits_do_not_hot_poll_or_reuse_old_event(self):
        _, claim = self.request()
        self.wait(claim, due=600)
        self.at(1)
        self.store.ingest_event(self.task_id, "one-ack", "repair_owner_acknowledged", {"owner": "fixture"})
        again = self.store.claim_supervision("reviewer", [self.task_id])
        self.at(2)
        self.wait(again, due=62)
        with self.store.tx() as con:
            count = con.execute("SELECT COUNT(*) FROM events WHERE action='supervision_claimed'").fetchone()[0]
        for second in (3, 4, 10, 30, 60, 61):
            self.at(second)
            self.assertIsNone(self.store.claim_supervision("reviewer", [self.task_id]))
        with self.store.tx() as con:
            self.assertEqual(count, con.execute(
                "SELECT COUNT(*) FROM events WHERE action='supervision_claimed'").fetchone()[0])
        self.at(62)
        recheck = self.store.claim_supervision("reviewer", [self.task_id])
        self.assertEqual("reassessment_due", recheck["packet"]["supervision_wake"]["reason"])
        self.assertEqual(claim["handoff_id"], recheck["handoff_id"])

    def test_old_wait_returns_behind_already_queued_independent_work(self):
        _, old = self.request()
        self.wait(old, due=10)
        self.at(1)
        independent = self.add("independent queued review")
        self.store.scan_supervision([self.task_id])
        self.at(10)
        first = self.store.claim_supervision("reviewer", [self.task_id])
        self.assertEqual(old["handoff_id"], first["handoff_id"])
        self.wait(first, due=11)
        self.at(11)
        second = self.store.claim_supervision("reviewer", [self.task_id])
        self.assertEqual(independent["id"], second["item_id"])
        self.assertNotEqual(first["handoff_id"], second["handoff_id"])

    def test_missing_item_dependency_is_preserved_as_unmet_on_due_review(self):
        _, claim = self.request()
        dependency = self.add("dependency")
        wait_for = {"item_id": dependency["id"], "state": "completed", "generation": 1}
        self.wait(claim, due=10, wait_for=wait_for)
        before = self.business_snapshot()
        self.at(10)
        again = self.store.claim_supervision("reviewer", [self.task_id])
        self.assertEqual(wait_for, again["packet"]["supervision_wake"]["wait_for"])
        self.assertFalse(again["packet"]["supervision_wake"]["dependency_satisfied"])
        self.assertEqual(before, self.business_snapshot())

    def test_real_human_action_does_not_expire_into_automatic_execution(self):
        _, claim = self.request()
        details = {
            "problem": "Account owner authentication is required.",
            "attempted_checks": [{"check": "Read signed-in state", "result": "Owner authenticator required"}],
            "evidence": {"source": "fixture login", "observed": "Owner challenge"},
            "why_agent_cannot_resolve": "The owner must supply their authenticator.",
            "human_action": "Complete the existing sign-in challenge.",
            "options": ["Complete the challenge", "Leave this account-dependent work waiting"],
            "recommendation": "Complete authentication.",
            "resume_plan": "Read back the authenticated state before continuing the original.",
            "impact": "Only this account-dependent readback waits.",
            "wait_for": "authentication_finished",
        }
        self.store.finish_supervision(claim["handoff_id"], claim["claim_token"], "need_human_action",
                                      "Owner action required", details=details)
        before = self.business_snapshot()
        self.at(86400)
        self.store.ingest_event(self.task_id, "not-an-answer", "authentication_finished", {})
        self.assertIsNone(Store(self.db).claim_supervision("reviewer", [self.task_id]))
        self.assertEqual("needs_human", self.store.get_supervisor_handoff(claim["handoff_id"])["state"])
        self.assertEqual(before, self.business_snapshot())
        self.store.answer_supervision(claim["handoff_id"], "I completed the challenge.")
        answered = self.store.claim_supervision("reviewer", [self.task_id])
        self.assertEqual(claim["handoff_id"], answered["handoff_id"])
        self.assertIn("human_answer", answered["packet"])
        self.assertEqual("human_answer_received", answered["packet"]["supervision_wake"]["reason"])

    def test_due_review_has_one_owner_across_concurrent_claims_and_restart(self):
        _, claim = self.request()
        self.wait(claim, due=10)
        self.at(10)
        stores = [Store(self.db), Store(self.db)]
        barrier = threading.Barrier(2)

        def compete(number):
            barrier.wait(timeout=5)
            return stores[number].claim_supervision("reviewer-" + str(number), [self.task_id])

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(compete, range(2)))
        winners = [value for value in claims if value is not None]
        self.assertEqual(1, len(winners))
        self.assertEqual(claim["handoff_id"], winners[0]["handoff_id"])
        self.assertEqual(2, winners[0]["execution_count"])
        self.assertIsNone(Store(self.db).claim_supervision("restarted", [self.task_id]))

    def test_unknown_provider_only_fences_its_original_and_occupies_its_slot(self):
        _, claim = self.request()
        self.store.observe_supervision(claim["handoff_id"], claim["claim_token"], {
            "type": "provider_start", "provider": "codex", "request_id": "unknown-fixture-request",
            "process_id": 12345})
        independent = self.add("independent review")
        self.store.scan_supervision([self.task_id])
        self.at(301)
        self.assertIsNone(Store(self.db).claim_supervision("single-slot", [self.task_id], max_parallel=1))
        other = Store(self.db).claim_supervision("restarted", [self.task_id], max_parallel=2)
        self.assertEqual(independent["id"], other["item_id"])
        self.assertEqual("unknown", self.store.get_supervisor_handoff(claim["handoff_id"])["state"])
        self.at(86400)
        self.assertIsNone(self.store.claim_supervision("reviewer", [self.task_id]))


if __name__ == "__main__":
    unittest.main()
