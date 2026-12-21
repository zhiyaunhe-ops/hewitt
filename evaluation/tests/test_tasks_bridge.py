import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
BRIDGE = HERE / "tasks_bridge.py"
RUNTIME = HERE.parent / "runtime"


def fake_report():
    return {
        "date_hkt": "2026-10-26",
        "skills": [
            {"name": "alpha", "failures": 2, "unknown": 1,
             "error_types": {"tool.is_error": 1, "process.nonzero_or_error": 1}},
            {"name": "clean", "failures": 0, "unknown": 0, "error_types": {}},
        ],
        "tool_calls": [
            {"file": "s.jsonl", "line": 10, "call_id": "c-2", "name": "x", "status": "failed",
             "error_type": "tool.is_error", "skills": ["alpha"]},
            {"file": "s.jsonl", "line": 4, "call_id": "c-1", "name": "x", "status": "failed",
             "error_type": "process.nonzero_or_error", "skills": ["alpha", "clean"]},
            {"file": "s.jsonl", "line": 20, "call_id": "c-3", "name": "y", "status": "ok",
             "error_type": None, "skills": ["alpha"]},
        ],
    }


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "tasks.sqlite3"
        self.report = self.root / "report.json"
        self.report.write_text(json.dumps(fake_report()), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def run_bridge(self, *extra):
        if '--apply' in extra and not self.db.exists():
            # A write test needs an explicitly initialized fixture. Production
            # list/status calls must not create a missing ledger as a side effect.
            init = subprocess.run(
                [sys.executable, str(RUNTIME / "app.py"), "--db", str(self.db), "init"],
                text=True, encoding="utf-8", capture_output=True, timeout=30)
            self.assertEqual(0, init.returncode, init.stderr)
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(BRIDGE), "--date", "2026-10-26",
             "--report", str(self.report), "--db", str(self.db), "--task-title", "eval bridge", *extra],
            text=True, encoding="utf-8", capture_output=True, timeout=120)
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_dry_run_writes_nothing(self):
        out = self.run_bridge()
        self.assertFalse(out["applied"])
        self.assertEqual(1, len(out["planned"]))
        self.assertEqual("triage-alpha-2026-10-26", out["planned"][0]["key"])
        self.assertFalse(self.db.exists())

    def test_apply_creates_one_item_per_failing_skill_and_is_idempotent(self):
        first = self.run_bridge("--apply")
        self.assertEqual(["triage-alpha-2026-10-26"], first["created"])
        self.assertTrue(first["task_created"])
        task = subprocess.run(
            [sys.executable, "-X", "utf8", str(RUNTIME / "app.py"), "--db", str(self.db),
             "call", "get_task"], input=json.dumps({"task_id": first["task_id"]}),
            text=True, encoding="utf-8", capture_output=True, timeout=60)
        self.assertEqual(0, task.returncode, task.stderr)
        item = json.loads(task.stdout)["data"]["items"][0]
        self.assertEqual(["c-1", "c-2"], [c["call_id"] for c in item["payload"]["calls"]])
        self.assertEqual(["s.jsonl:4", "s.jsonl:10"], [c["locator"] for c in item["payload"]["calls"]])
        self.assertEqual(2, item["payload"]["failures"])
        self.assertEqual("pending", item["state"])

        again = self.run_bridge("--apply")
        self.assertEqual([], again["created"])
        self.assertEqual(["triage-alpha-2026-10-26"], again["already_present"])
        self.assertEqual([], again["content_changed_since_first_run"])

    def test_changed_report_is_reported_as_drift_not_silently_overwritten(self):
        self.run_bridge("--apply")
        report = fake_report()
        report["skills"][0]["failures"] = 3
        self.report.write_text(json.dumps(report), encoding="utf-8")
        out = self.run_bridge("--apply")
        self.assertEqual(["triage-alpha-2026-10-26"], out["content_changed_since_first_run"])
        self.assertEqual([], out["created"])


if __name__ == "__main__":
    unittest.main()
