import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "worker.py"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "adapter_stub.py"


class WorkerCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "worker.sqlite"
        self.command_file = Path(self.temp.name) / "command.json"
        self.create = self.call("create_task", {"title": "Worker task", "goal": "Verify adapter flow"})
        self.task_id = self.create["id"]

    def tearDown(self):
        self.temp.cleanup()

    def call(self, action, arguments):
        result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "app.py"), "--db", str(self.db),
                                 "call", action], input=json.dumps(arguments), text=True, encoding="utf-8",
                                capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)["data"]

    def add_item(self, key="one", kind="manual"):
        return self.call("add_item", {"task_id": self.task_id, "key": key, "title": key, "kind": kind})

    def worker(self, mode, timeout=3):
        self.command_file.write_text(json.dumps([sys.executable, "-X", "utf8", str(FIXTURE), mode]),
                                     encoding="utf-8")
        return subprocess.run([sys.executable, "-X", "utf8", str(WORKER), "--db", str(self.db),
                               "--task", self.task_id, "--command-file", str(self.command_file), "--once",
                               "--timeout", str(timeout)], text=True, encoding="utf-8", capture_output=True,
                              timeout=12)

    def item(self, item_id):
        return next(i for i in self.call("get_task", {"task_id": self.task_id})["items"] if i["id"] == item_id)

    def test_worker_runs_model_neutral_adapter_and_completes_with_evidence(self):
        item = self.add_item()
        result = self.worker("success")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(item["id"], json.loads(result.stdout)["completed"])
        current = self.item(item["id"])
        self.assertEqual("completed", current["state"])
        self.assertEqual({"phase": "observed"}, current["checkpoint"])
        self.assertEqual("adapter fixture", current["evidence"]["source"])
        self.assertEqual({"status": "ready"}, current["evidence"]["observed"])

    def test_harness_failure_preserves_checkpoint_and_requires_verification(self):
        item = self.add_item()
        result = self.worker("fail-after-checkpoint")
        self.assertEqual(1, result.returncode)
        self.assertIn("Harness exited 9", result.stderr)
        current = self.item(item["id"])
        self.assertEqual("needs_verification", current["state"])
        self.assertEqual({"phase": "saved-before-failure", "cursor": 12}, current["checkpoint"])
        actions = [event["action"] for event in self.call("get_task", {"task_id": self.task_id})["events"]]
        self.assertIn("outcome_unknown", actions)

    def test_timeout_releases_no_retry_and_transitions_to_inspection_state(self):
        item = self.add_item()
        result = self.worker("hang", timeout=0.25)
        self.assertEqual(1, result.returncode)
        self.assertIn("timed out", result.stderr.lower())
        current = self.item(item["id"])
        self.assertEqual("needs_verification", current["state"])
        self.assertEqual(1, current["attempt"])
        self.assertIsNone(self.call("claim", {"task_id": self.task_id, "worker": "second"}))


if __name__ == "__main__":
    unittest.main()
