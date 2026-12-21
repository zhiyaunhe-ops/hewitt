"""Input, goal, and dependency-aware plan revision invariants."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime


class VersioningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = runtime.Store(Path(self.temp.name) / "state.sqlite3")
        self.task = self.store.create_task("Versioned goal", "verify input revisions")
        self.task_id = self.task["id"]

    def tearDown(self):
        self.temp.cleanup()

    def input(self, source, change, value, expected=0):
        return self.store.update_input(self.task_id, source, change, value, expected)

    def plan(self, steps, change="plan-v1", expected=0):
        return self.store.set_plan(self.task_id, change, steps, expected)

    @staticmethod
    def evidence():
        return {"summary": "independent test observation", "source": "test fixture",
                "expected": {"ok": True}, "observed": {"ok": True}}

    def complete_current_plan(self):
        while True:
            item = self.store.claim(self.task_id, "version-test")
            if item is None:
                return
            self.store.complete(item["id"], item["claim_token"], self.evidence())

    def test_change_ids_are_idempotent_but_content_and_cas_conflicts_reject(self):
        first = self.input("source", "change-1", {"value": 1})
        self.assertEqual(first, self.input("source", "change-1", {"value": 1}))
        with self.assertRaisesRegex(runtime.TaskError, "different content"):
            self.input("source", "change-1", {"value": 2})
        with self.assertRaisesRegex(runtime.TaskError, "revision conflict"):
            self.input("source", "change-2", {"value": 2}, expected=0)
        self.assertEqual(1, self.store.get_input(self.task_id, "source")["revision"])

    def test_plan_change_ids_dag_validation_rollback_and_cas(self):
        steps = [{"key": "one", "title": "One", "input_keys": []}]
        first = self.plan(steps)
        self.assertEqual(first, self.plan(steps))
        with self.assertRaisesRegex(runtime.TaskError, "different content"):
            self.plan([{**steps[0], "title": "Changed"}])
        with self.assertRaisesRegex(runtime.TaskError, "revision conflict"):
            self.plan([{**steps[0], "title": "Changed"}], "plan-v2", expected=0)
        before = self.store.get_plan(self.task_id)
        bad_steps = [
            {"key": "a", "title": "A", "depends_on": ["b"]},
            {"key": "b", "title": "B", "depends_on": ["a"]},
        ]
        with self.assertRaisesRegex(runtime.TaskError, "cycle"):
            self.plan(bad_steps, "cyclic", expected=1)
        after = self.store.get_plan(self.task_id)
        self.assertEqual(before["revision"], after["revision"])
        self.assertEqual(before["members"], after["members"])
        self.assertEqual(1, len(self.store.list_revisions(self.task_id)["plans"]))

    def test_input_change_replans_only_affected_and_downstream_steps(self):
        self.input("a", "a-v1", {"path": "a.txt", "value": 1})
        self.input("b", "b-v1", {"path": "b.txt", "value": 8})
        steps = [
            {"key": "prepare-a", "title": "Prepare A", "input_keys": ["a"]},
            {"key": "dependent-a", "title": "Dependent A", "depends_on": ["prepare-a"], "input_keys": []},
            {"key": "independent-b", "title": "Independent B", "input_keys": ["b"]},
        ]
        initial = self.plan(steps)
        initial_members = {m["logical_key"]: m["item_id"] for m in self.store.get_plan(self.task_id)["members"]}
        self.complete_current_plan()
        old_task = self.store.get_task(self.task_id)
        old_evidence = {i["id"]: i["evidence"] for i in old_task["items"] if i["state"] == "completed"}
        self.assertEqual(3, old_task["done"])

        update = self.input("a", "a-v2", {"path": "a.txt", "value": 2}, expected=1)
        self.assertTrue(update["changed"])
        new_members = {m["logical_key"]: m["item_id"] for m in self.store.get_plan(self.task_id)["members"]}
        self.assertNotEqual(initial_members["prepare-a"], new_members["prepare-a"])
        self.assertNotEqual(initial_members["dependent-a"], new_members["dependent-a"])
        self.assertEqual(initial_members["independent-b"], new_members["independent-b"])

        task = self.store.get_task(self.task_id)
        self.assertEqual(3, task["total"])
        self.assertEqual(1, task["done"], "only the reused completed branch counts toward current progress")
        historical = {i["id"]: i for i in task["historical_items"]}
        self.assertEqual("completed", historical[initial_members["prepare-a"]]["state"])
        self.assertEqual(old_evidence[initial_members["prepare-a"]], historical[initial_members["prepare-a"]]["evidence"])
        self.assertEqual("completed", historical[initial_members["dependent-a"]]["state"])
        self.assertEqual(old_evidence[initial_members["dependent-a"]], historical[initial_members["dependent-a"]]["evidence"])
        self.assertEqual(2, task["versions"]["plan_revision"])

    def test_plan_members_are_stable_across_semantically_identical_replan(self):
        self.input("source", "input-1", {"v": 3})
        steps = [{"key": "stable", "title": "Stable", "input_keys": ["source"]}]
        self.plan(steps)
        first_id = self.store.get_plan(self.task_id)["members"][0]["item_id"]
        self.plan(steps, "plan-v2", expected=1)
        plan = self.store.get_plan(self.task_id)
        self.assertEqual(first_id, plan["members"][0]["item_id"])

    def test_additive_p0_schema_migration_preserves_existing_state(self):
        item = self.store.add_item(self.task_id, "legacy-key", "Legacy item", payload={"old": True})
        claim = self.store.claim(self.task_id, "legacy-worker")
        self.store.checkpoint(item["id"], claim["claim_token"], {"cursor": 19})
        evidence = {"summary": "completed before P1 upgrade", "source": "legacy evidence",
                    "expected": {"rows": 2}, "observed": {"rows": 2}}
        self.store.complete(item["id"], claim["claim_token"], evidence)
        old_event_count = len(self.store.get_task(self.task_id)["events"])

        # Simulate the real P0 database: task, item, event, orchestration and
        # attempt tables exist, while version/recovery tables have not shipped.
        p1_tables = ("recovery_receipts", "item_recovery", "item_resources", "item_validators",
                     "item_versions", "plan_members", "plans", "plan_templates", "input_revisions",
                     "goal_revisions", "task_versions", "revision_changes")
        with self.store.tx() as con:
            for table in p1_tables:
                con.execute(f'DROP TABLE IF EXISTS "{table}"')
            # P0 predates the centralized schema version. Exercise the
            # explicit bootstrap rather than ask a read to repair a
            # damaged database that falsely claims the current version.
            con.execute('PRAGMA user_version=0')

        self.store = runtime.Store.bootstrap(self.store.db)
        task = self.store.get_task(self.task_id)
        self.assertEqual(item["id"], task["items"][0]["id"])
        self.assertEqual({"old": True}, task["items"][0]["payload"])
        self.assertEqual({"cursor": 19}, task["items"][0]["checkpoint"])
        self.assertEqual("completed", task["items"][0]["state"])
        self.assertEqual(evidence, task["items"][0]["evidence"])
        self.assertEqual(old_event_count, len(task["events"]))
        self.assertEqual(1, task["versions"]["goal_revision"])
        self.assertEqual(0, task["versions"]["plan_revision"])
        self.assertEqual([], task["historical_items"])

    def test_goal_revision_is_cas_guarded_and_rebuilds_goal_dependent_steps(self):
        self.input("source", "source-1", {"v": 1})
        self.plan([{"key": "work", "title": "Work", "input_keys": []}])
        first_id = self.store.get_plan(self.task_id)["members"][0]["item_id"]
        result = self.store.revise_goal(self.task_id, "goal-2", goal="new target", expected_revision=1)
        self.assertTrue(result["changed"])
        self.assertEqual(2, result["goal_revision"])
        self.assertNotEqual(first_id, self.store.get_plan(self.task_id)["members"][0]["item_id"])
        with self.assertRaisesRegex(runtime.TaskError, "revision conflict"):
            self.store.revise_goal(self.task_id, "goal-3", goal="stale", expected_revision=1)
        self.assertEqual("new target", self.store.get_task(self.task_id)["goal"])


if __name__ == "__main__":
    unittest.main()
