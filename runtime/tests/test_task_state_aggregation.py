"""Task summaries must distinguish current work from empty and retired plans."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime import Store


class TaskStateAggregationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "ledger.sqlite3")
        self.task = self.store.create_task("Delivery plan", "Verify the current scope")
        self.task_id = self.task["id"]

    def add_record(self, key, state="pending"):
        item = self.store.add_item(self.task_id, key, key)
        if state != "pending":
            # Imported ledger records can contain retired/investigation states
            # without a version row or an active executor claim.
            with self.store.tx() as con:
                con.execute("UPDATE items SET state=? WHERE id=?", (state, item["id"]))
        return item

    def complete(self, item):
        claim = self.store.claim(self.task_id, "fixture-worker", item_key=item["key"])
        return self.store.complete(item["id"], claim["claim_token"], {
            "summary": "The local fixture matches its acceptance check", "source": "fixture",
            "expected": {"saved": True}, "observed": {"saved": True},
        })

    def assert_summary(self, state, done, total):
        task = self.store.get_task(self.task_id)
        self.assertEqual((state, done, total), (task["state"], task["done"], task["total"]))
        listed = next(row for row in self.store.list_tasks() if row["id"] == self.task_id)
        self.assertEqual((state, done, total), (listed["state"], listed["done"], listed["total"]))
        return task

    def test_empty_plan_is_idle_without_claiming_it_was_never_assigned(self):
        self.store.ingest_event(self.task_id, "existing-handoff", "handoff", {"note": "Prior review retained"})
        self.store.set_plan(self.task_id, "empty-plan", [], 0)
        task = self.assert_summary("idle", 0, 0)
        self.assertEqual([], task["items"])
        self.assertTrue(any(event["action"] == "event_received" for event in task["events"]))
        self.assertIsNone(self.store.claim(self.task_id, "dispatcher"))

    def test_bounded_digest_keeps_global_counts_and_older_actionable_work(self):
        accepted = self.add_record("accepted")
        self.complete(accepted)
        self.store.add_item(self.task_id, "next", "Next", depends_on=[accepted["id"]])
        for n in range(6):
            task = self.store.create_task(f"Paused {n}", "Newer task")
            self.store.add_item(task["id"], "hold", "Hold")
            self.store.pause_task(task["id"])
        full = self.store.state(limit=20)
        brief = self.store.state(limit=1)
        self.assertEqual(brief["open_tasks"], 7)
        for field in ("ready", "verify", "provider_ready", "provider_gated", "next"):
            self.assertEqual(brief[field], full[field])
        self.assertEqual(brief["tasks"][0]["id"], self.task_id)
        self.assertEqual(brief["tasks"][0]["ready"], ["next"])
        self.assertEqual(brief["tasks"][0]["done"], 1)
        self.assertEqual(self.store.get_task(self.task_id)["items"][0]["evidence"]["source"], "fixture")

    def test_completed_and_retired_records_are_terminal_without_losing_history(self):
        done = self.complete(self.add_record("accepted"))
        retired = self.add_record("old-plan-record", "superseded")
        task = self.assert_summary("completed", 1, 1)
        self.assertEqual({done["id"], retired["id"]}, {item["id"] for item in task["items"]})
        current = next(item for item in task["items"] if item["id"] == done["id"])
        self.assertEqual(done["evidence"], current["evidence"])
        self.assertIsNone(self.store.claim(self.task_id, "dispatcher"))

    def test_only_retired_records_are_superseded_not_a_completed_delivery(self):
        retired = self.add_record("retired", "superseded")
        task = self.assert_summary("superseded", 0, 0)
        self.assertEqual(retired["id"], task["items"][0]["id"])
        self.assertIsNone(task["items"][0]["evidence"])
        self.assertIsNone(self.store.claim(self.task_id, "dispatcher"))

    def test_removing_all_unstarted_plan_steps_keeps_the_retired_history(self):
        self.store.set_plan(self.task_id, "first-plan", [{"key": "old", "title": "Old scope"}], 0)
        old = self.store.get_task(self.task_id)["items"][0]
        self.store.set_plan(self.task_id, "remove-plan", [], 1)
        task = self.assert_summary("superseded", 0, 0)
        self.assertEqual([], task["items"])
        self.assertEqual([(old["id"], "superseded")],
                         [(item["id"], item["state"]) for item in task["historical_items"]])

    def test_empty_current_scope_does_not_inherit_old_completion_credit(self):
        self.store.set_plan(self.task_id, "first-plan", [{"key": "old", "title": "Old scope"}], 0)
        old = self.complete(self.store.get_task(self.task_id)["items"][0])
        self.store.set_plan(self.task_id, "remove-plan", [], 1)
        task = self.assert_summary("idle", 0, 0)
        self.assertEqual(old["evidence"], task["historical_items"][0]["evidence"])
        self.assertEqual("completed", task["historical_items"][0]["state"])

    def test_investigation_is_visible_without_inventing_a_running_owner(self):
        investigation = self.add_record("inspect-original", "investigating")
        self.add_record("retired", "superseded")
        task = self.assert_summary("investigating", 0, 1)
        self.assertTrue(all(item["claim_token"] is None and item["lease_until"] is None
                            for item in task["items"]))
        self.assertIsNone(self.store.claim(self.task_id, "dispatcher"))
        ready = self.add_record("independent-ready")
        self.assert_summary("investigating", 0, 2)
        claimed = self.store.claim(self.task_id, "dispatcher")
        self.assertEqual(ready["id"], claimed["id"])
        self.assertNotEqual(investigation["id"], claimed["id"])
        self.assert_summary("running", 0, 2)

    def test_unresolved_history_and_pause_still_override_an_empty_current_plan(self):
        self.store.set_plan(self.task_id, "first-plan", [{"key": "write", "title": "Uncertain effect"}], 0)
        claim = self.store.claim(self.task_id, "old-worker")
        self.store.set_plan(self.task_id, "remove-plan", [], 1)
        task = self.assert_summary("needs_verification", 0, 0)
        self.assertEqual([claim["id"]], task["unresolved_history"])
        self.store.abandon(claim["id"], claim["claim_token"], "Verify the original effect")
        self.assert_summary("needs_verification", 0, 0)
        self.store.pause_task(self.task_id)
        self.assert_summary("paused", 0, 0)

    def test_spent_budget_does_not_turn_terminal_records_back_into_pending_work(self):
        self.store.configure_task(self.task_id, max_turns=1)
        self.complete(self.add_record("accepted"))
        later = self.add_record("later")
        self.assert_summary("budget_exhausted", 1, 2)
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='superseded' WHERE id=?", (later["id"],))
        self.assert_summary("completed", 1, 1)


if __name__ == "__main__":
    unittest.main()
