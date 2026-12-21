import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as app_module  # noqa: E402
from runtime import Store, TaskError  # noqa: E402


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "tasks.sqlite3"
        self.store = Store(self.db)
        task = self.store.create_task("AR 期初迁移", "三个批次全部核验")
        self.task_id = task["id"]
        self.item = self.store.add_item(self.task_id, "batch-001", "batch 1", kind="manual")

    def tearDown(self):
        self.temp.cleanup()

    def claim(self, lease_seconds=300, task_id=None):
        return self.store.claim(task_id or self.task_id, "claude", lease_seconds=lease_seconds)

    def test_reattach_returns_live_token_and_checkpoint_to_a_new_session(self):
        claim = self.claim()
        self.store.checkpoint(claim["id"], claim["claim_token"], {"step": 2, "next": "post batch 2"})

        fresh = Store(self.db).reattach("claude")

        self.assertEqual(1, fresh["live"])
        self.assertEqual(0, fresh["stale"])
        item = fresh["items"][0]
        self.assertEqual(claim["claim_token"], item["claim_token"])
        self.assertIn("post batch 2", item["checkpoint"])
        self.assertEqual("continue", fresh["next"]["action"])
        self.assertGreater(item["seconds_left"], 0)
        actions = [event["action"] for event in self.store.get_task(self.task_id)["events"]]
        self.assertIn("reattached", actions)

    def test_reattach_reports_expiry_as_stale_and_keeps_the_checkpoint_across_retry(self):
        claim = self.claim(lease_seconds=1)
        self.store.checkpoint(claim["id"], claim["claim_token"], {"step": 3}, lease_seconds=1)
        time.sleep(1.2)

        fresh = Store(self.db).reattach("claude")

        self.assertEqual(0, fresh["live"])
        self.assertEqual(1, fresh["stale"])
        item = fresh["items"][0]
        self.assertIsNone(item["claim_token"])
        self.assertEqual("resolve_retry", item["next"])
        self.assertEqual("resolve", fresh["next"]["action"])

        self.store.resolve(item["item_id"], "retry", "expired during compaction")
        again = self.claim()
        self.assertEqual("batch-001", again["key"])
        self.assertEqual({"step": 3}, again["checkpoint"])

    def test_reattach_honours_the_task_filter(self):
        other = self.store.create_task("other", "other goal")
        self.store.add_item(other["id"], "only", "only")
        self.store.claim(other["id"], "codex")

        fresh = self.store.reattach("codex", task_id=other["id"])

        self.assertEqual(["only"], [item["key"] for item in fresh["items"]])
        self.assertEqual(other["id"], fresh["items"][0]["task_id"])

    def test_reattach_output_stays_bounded_for_a_large_checkpoint(self):
        claim = self.claim()
        self.store.checkpoint(claim["id"], claim["claim_token"], {"blob": "x" * 8000})

        fresh = self.store.reattach("claude")

        self.assertLessEqual(len(json.dumps(fresh, ensure_ascii=False)), 6000)
        self.assertLessEqual(len(fresh["items"][0]["checkpoint"]), 900)

    def test_reattach_without_work_points_at_state_instead_of_inventing_a_claim(self):
        fresh = self.store.reattach("claude")
        self.assertEqual([], fresh["items"])
        self.assertEqual({"action": "state"}, fresh["next"])
        self.assertIn("task_state", fresh["hint"])

    def test_session_event_records_reason_without_touching_the_claim(self):
        claim = self.claim()

        result = self.store.session_event("compact", task_id=self.task_id, worker="claude",
                                          tokens={"before": 240000, "limit": 256000})

        self.assertTrue(result["recorded"])
        self.assertEqual(["batch-001"], result["running"])
        still = self.store.get_task(self.task_id)["items"][0]
        self.assertEqual("running", still["state"])
        self.assertEqual(claim["claim_token"], still["claim_token"])
        last = self.store.state()["tasks"][0]["last_session"]
        self.assertEqual("compact", last["reason"])
        self.assertEqual({"before": 240000, "limit": 256000}, last["tokens"])

    def test_session_event_accepts_item_id_and_rejects_ambiguous_targets(self):
        claim = self.claim()
        self.assertTrue(self.store.session_event("quota", item_id=claim["id"])["recorded"])
        with self.assertRaises(TaskError):
            self.store.session_event("quota")
        with self.assertRaises(TaskError):
            self.store.session_event("quota", task_id=self.task_id, item_id=claim["id"])

    def test_session_event_rejects_unknown_reason_and_bad_token_counts(self):
        with self.assertRaises(TaskError):
            self.store.session_event("crashed", task_id=self.task_id)
        with self.assertRaises(TaskError):
            self.store.session_event("compact", task_id=self.task_id, tokens={"before": -1})
        with self.assertRaises(TaskError):
            self.store.session_event("compact", task_id=self.task_id, tokens={"before": True})

    def test_digest_tells_a_fresh_session_why_the_last_one_stopped(self):
        self.store.session_event("quota", task_id=self.task_id, worker="claude", note="account limit reached")
        text = app_module.state_brief(self.store)
        self.assertIn("last quota", text)
        self.assertIn(self.task_id[:8], text)

    def test_tool_surface_exposes_both_actions(self):
        names = {tool["name"] for tool in app_module.tools_list(self.store)}
        self.assertIn("task_reattach", names)
        self.assertIn("task_session_event", names)

    def test_parent_death_leaves_a_record_without_touching_the_claim(self):
        claim = self.claim()

        app_module.record_abrupt_exit(self.store)

        actions = [event["action"] for event in self.store.get_task(self.task_id)["events"]]
        self.assertIn("session_exit", actions)
        still = self.store.get_task(self.task_id)["items"][0]
        self.assertEqual("running", still["state"])
        self.assertEqual(claim["claim_token"], still["claim_token"])
        self.assertEqual("exit", self.store.state()["tasks"][0]["last_session"]["reason"])


if __name__ == "__main__":
    unittest.main()
