"""Host reconciliation must not turn contradictory or invalid exit receipts into proof."""
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime"))
sys.path.insert(0, str(ROOT / "dsh"))

from runtime import Store
from supervisor_dispatch import Coordinator


class SupervisorTerminalTruthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "ledger.sqlite3")
        self.task_id = self.store.create_task("Terminal receipt fixture", "Inspect the exact original run")["id"]
        self.store.add_item(self.task_id, "original", "Original fixture item")
        self.provider = SimpleNamespace(name="fixture-provider")
        self.request_id = "exact-prior-request"
        self.store.scan_supervision([self.task_id], target_provider=self.provider.name)
        self.claim = self.store.claim_supervision("fixture host", [self.task_id])
        self.assertIsNotNone(self.claim)
        # The host recorded request identity before the PID observation arrived.
        # The saved run must establish a valid PID; equality with a previously
        # observed PID must not be the only guard against zero.
        self.store.observe_supervision(self.claim["handoff_id"], self.claim["claim_token"], {
            "type": "provider_start", "provider": self.provider.name,
            "request_id": self.request_id, "artifact_dir": str(self.root)})
        self.run = {"provider": self.provider.name, "request_id": self.request_id,
                    "artifact_dir": str(self.root), "status": "finished",
                    "process_id": 123, "returncode": 0}

    def write_run(self, **changes):
        (self.root / "run.json").write_text(json.dumps({**self.run, **changes}), encoding="utf-8")

    def handoff(self):
        return self.store.get_supervisor_handoff(self.claim["handoff_id"])

    def reconcile_after_restart(self):
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET state='unknown',lease_until=? WHERE id=?",
                        (time.time() - 1, self.claim["handoff_id"]))
        restarted = Store(self.store.db)
        restarted.scan_supervision([self.task_id], target_provider=self.provider.name)
        return restarted

    def assert_restart_rejects(self, **changes):
        self.write_run(**changes)
        restarted = self.reconcile_after_restart()
        handoff = self.handoff()
        self.assertEqual("unknown", handoff["state"])
        self.assertFalse(handoff["provider_terminal"])
        self.assertIsNot(handoff["provider_receipt"].get("process_exited"), True)
        self.assertIsNone(restarted.claim_supervision("would-be replacement", [self.task_id]))

    def assert_live_settlement_rejects(self, **changes):
        self.write_run(**changes)
        before = self.handoff()["provider_receipt"]
        coordinator = Coordinator({}, self.store)
        settled = coordinator._settle_provider(self.claim, self.provider, self.request_id,
                                               {"artifact_dir": str(self.root)})
        self.assertFalse(settled)
        handoff = self.handoff()
        self.assertEqual("claimed", handoff["state"])
        self.assertFalse(handoff["provider_terminal"])
        self.assertEqual(before, handoff["provider_receipt"])

    def test_restart_reconciliation_rejects_explicit_nonexit(self):
        self.assert_restart_rejects(process_exited=False)

    def test_restart_reconciliation_rejects_zero_pid(self):
        self.assert_restart_rejects(process_id=0)

    def test_live_settlement_rejects_explicit_nonexit(self):
        self.assert_live_settlement_rejects(process_exited=False)

    def test_live_settlement_rejects_zero_pid(self):
        self.assert_live_settlement_rejects(process_id=0)

    def test_restart_accepts_legacy_finished_receipt_without_exit_boolean(self):
        self.write_run()
        self.assertNotIn("process_exited", self.run)
        self.reconcile_after_restart()
        handoff = self.handoff()
        self.assertEqual("waiting", handoff["state"])
        self.assertTrue(handoff["provider_terminal"])
        self.assertIs(handoff["provider_receipt"]["process_exited"], True)
        self.assertEqual(self.request_id, handoff["provider_receipt"]["request_id"])
        self.assertEqual(123, handoff["provider_receipt"]["process_id"])

    def test_live_settlement_accepts_legacy_finished_receipt_without_exit_boolean(self):
        self.write_run()
        self.assertNotIn("process_exited", self.run)
        coordinator = Coordinator({}, self.store)
        self.assertTrue(coordinator._settle_provider(self.claim, self.provider, self.request_id,
                                                     {"artifact_dir": str(self.root)}))
        handoff = self.handoff()
        self.assertTrue(handoff["provider_terminal"])
        self.assertIs(handoff["provider_receipt"]["process_exited"], True)
        self.assertEqual(self.request_id, handoff["provider_receipt"]["request_id"])
        self.assertEqual(123, handoff["provider_receipt"]["process_id"])


if __name__ == "__main__":
    unittest.main()
