"""Real local subprocesses prove recovery scheduling; they are not model tests."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "runtime"), str(ROOT / "dsh")]
from runtime import Store
from supervisor_dispatch import Coordinator, supervisor_context
from autonomy_policy import followup_details


FIXTURE = r'''
import json, pathlib, sys
context=json.load(sys.stdin)
packet=context['supervision']['handoff']
path=pathlib.Path(packet['payload']['fixture_path'])
marker=path.with_suffix('.attempted')
ident=context['supervision']['handoff_id']
decision={'version':1,'handoff_id':ident,'note':'Observed exact local fixture result','details':{}}
value=json.loads(path.read_text())
if path.stem=='repair' and not marker.exists():
    try:
        assert value['ready'] is True
    except (KeyError,AssertionError) as error:
        marker.write_text(type(error).__name__)
        decision.update(action='need_help',details={
            'cause':'The configured local route has no ready value',
            'next_action':'Inspect and repair the existing local fixture dependency',
            'evidence':{'source':str(path),'summary':'Actual file check failed: '+type(error).__name__},
            'wait_for':'fixture-maintainer-acknowledgment'})
else:
    if path.stem=='repair':
        assert packet['supervision_wake']['reason']=='reassessment_due'
        assert packet['supervision_wake']['dependency_satisfied'] is False
        path.write_text(json.dumps({'ready':True}))
    observed=json.loads(path.read_text())
    decision.update(action='verified',evidence={
        'source':str(path),'summary':'Read the actual repaired or independent fixture',
        'expected':{'ready':True},'observed':observed})
print(json.dumps({'decision':'continue','checkpoint':{'supervision':decision}}))
'''


class AutonomousRecoveryTest(unittest.TestCase):
    def test_unanswered_handoff_recovers_after_restart_while_independent_work_finishes(self):
        with tempfile.TemporaryDirectory() as name:
            workspace = Path(name)
            harness = workspace / "fixture_provider.py"
            harness.write_text(FIXTURE, encoding="utf-8")
            store = Store(workspace / "ledger.sqlite3")
            def read_item(item_id):
                with store.tx() as con:
                    return store.decode(store.row(con, "items", item_id))
            originals, task_ids = [], []
            for title, initial in (("repair", {"broken": True}), ("independent", {"ready": True})):
                path = workspace / (title + ".json")
                path.write_text(json.dumps(initial), encoding="utf-8")
                task = store.create_task(title, "Verify the existing local fixture; repair its local route if needed")
                task_ids.append(task["id"])
                item = store.add_item(task["id"], title, title,
                                      payload={"fixture_path": str(path), "criteria": "ready is true"})
                store.set_validator(item["id"], {"type": "json_file", "path": str(path), "expected": {"ready": True}})
                claimed = store.claim(task["id"], "explicit test fixture producer")
                store.abandon(item["id"], claimed["claim_token"], "Independent verification required")
                originals.append((item["id"], claimed["attempt"]))
            independent_hash = hashlib.sha256((workspace / "independent.json").read_bytes()).hexdigest()
            cfg = {"workspace": str(workspace), "queue": task_ids[0], "supervisor": {
                "enabled": True, "task_ids": task_ids, "scan_interval": 0.1,
                "provider_config": {"type": "command", "name": "deterministic-recovery-fixture",
                                    "command": [sys.executable, str(harness)],
                                    "cwd": str(workspace), "artifact_dir": str(workspace / "runs")}}}
            coordinator = Coordinator(cfg, store)
            try:
                self.assertTrue(coordinator.tick())
                coordinator._thread.join(5)
                self.assertFalse(coordinator._thread.is_alive())
                self.assertEqual("needs_verification", read_item(originals[0][0])["state"])
                with store.tx() as con:
                    first = dict(con.execute("SELECT * FROM supervisor_handoffs WHERE item_id=?", (originals[0][0],)).fetchone())
                self.assertEqual("waiting", first["state"])
                # No human/event arrives. The independent original is still processed.
                self.assertTrue(coordinator.tick())
                coordinator._thread.join(5)
                self.assertEqual("completed", read_item(originals[1][0])["state"])
            finally:
                coordinator.close(timeout=5, cancel=True)

            # Advance the test clock, not the task state, and restart the owner.
            # Only normal ticks cause reevaluation, repair and original acceptance.
            future = time.time() + 360
            restarted = Coordinator(cfg, store)
            try:
                with mock.patch("supervisor_state.time.time", return_value=future):
                    self.assertTrue(restarted.tick())
                    restarted._thread.join(5)
                    self.assertFalse(restarted._thread.is_alive())
                for item_id, generation in originals:
                    item = read_item(item_id)
                    self.assertEqual("completed", item["state"])
                    self.assertEqual(generation, item["attempt"])
                runs = [json.loads(p.read_text()) for p in (workspace / "runs").glob("*/run.json")]
                self.assertEqual(3, len(runs))
                self.assertEqual(3, len({r["request_id"] for r in runs}))
                self.assertTrue(all(r["status"] == "finished" and r["returncode"] == 0 and r["process_id"] > 0 for r in runs))
                with store.tx() as con:
                    self.assertEqual(2, con.execute("SELECT COUNT(*) FROM items").fetchone()[0])
                    self.assertEqual(0, con.execute("SELECT COUNT(*) FROM provider_slots WHERE state<>'released'").fetchone()[0])
                self.assertEqual(independent_hash, hashlib.sha256((workspace / "independent.json").read_bytes()).hexdigest())
                self.assertFalse(restarted.tick())
            finally:
                restarted.close(timeout=5, cancel=True)

    def test_unchanged_failure_requires_a_new_strategy_and_backs_off(self):
        details = {"cause": "same missing script", "next_action": "read existing script", "evidence": {"source": "log"}}
        first, due1 = followup_details({}, details, {}, now=1000)
        second, due2 = followup_details({"details": first}, details, {}, now=1000)
        self.assertFalse(first["strategy_change_required"])
        self.assertTrue(second["strategy_change_required"])
        self.assertEqual(2, second["same_failure_count"])
        self.assertGreater(due2, due1)
        changed, _ = followup_details({"details": second}, {**details, "next_action": "repair actual missing import"}, {}, now=1000)
        self.assertEqual(1, changed["same_failure_count"])

    def test_deadline_shortens_reassessment_without_fabricating_completion(self):
        details = {"cause": "dependency", "next_action": "inspect actual status"}
        value, due = followup_details({"packet": {"payload": {"deadline_at": 1120}}}, details,
                                      {"retry_seconds": 900}, now=1000)
        self.assertEqual(1060, due)
        self.assertFalse(value["deadline_exceeded"])
        overdue, next_due = followup_details({"packet": {"payload": {"deadline_at": 900}}}, details,
                                             {"retry_seconds": 900}, now=1000)
        self.assertTrue(overdue["deadline_exceeded"])
        self.assertEqual(1060, next_due)
        self.assertNotIn("completed", overdue)

    def test_volatile_timestamps_and_fastmcp_banners_keep_stable_failure_fingerprint(self):
        banner_1 = (
            "Provider exited 1: DSH supervisor failed (rc=1):\n"
            "┌──────────────────────────────────────┐\n"
            "│            FastMCP 4.0.10            │\n"
            "└──────────────────────────────────────┘\n"
            "[12/15/26 19:42:33] INFO     Starting MCP server 'message-cli' transport.py:242\n"
            "                             with transport 'stdio'\n"
            'dsh: session "session-abc" runs under agent preset "standard", which the one-shot runner does not compose'
        )
        banner_2 = (
            "Provider exited 1: DSH supervisor failed (rc=1):\n"
            "┌──────────────────────────────────────┐\n"
            "│            FastMCP 4.0.10            │\n"
            "└──────────────────────────────────────┘\n"
            "[12/15/26 19:47:39] INFO     Starting MCP server 'message-cli' transport.py:242\n"
            "                             with transport 'stdio'\n"
            'dsh: session "session-abc" runs under agent preset "standard", which the one-shot runner does not compose'
        )
        first, due1 = followup_details(
            {},
            {"cause": banner_1, "next_action": "Inspect supervisor session preset before retry"},
            {},
            now=2000,
        )
        second, due2 = followup_details(
            {"details": first},
            {"cause": banner_2, "next_action": "Inspect supervisor session preset before retry"},
            {},
            now=2000,
        )
        self.assertEqual(first["failure_fingerprint"], second["failure_fingerprint"])
        self.assertTrue(second["repeated_failure"])
        self.assertEqual(2, second["same_failure_count"])
        self.assertTrue(second["strategy_change_required"])
        self.assertEqual("unchanged", second.get("_host_retry_gate"))
        self.assertEqual("supervisor_provider_binding_changed", second.get("wait_for"))
        self.assertGreater(due2, due1)
        # Preserve raw diagnostic cause text verbatim for operators.
        self.assertIn("19:47:39", second["cause"])


if __name__ == "__main__":
    unittest.main()
