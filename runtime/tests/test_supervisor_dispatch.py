"""Supervisor transport/continuation contracts with real local subprocesses.

The command harness is deterministic test infrastructure, not an advanced model.
Atomic business mutations are covered by test_supervisor_actions; this suite
checks that only validated decisions reach that host boundary.
"""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime"))
sys.path.insert(0, str(ROOT / "dsh"))
from supervisor_dispatch import Coordinator, decision_from_result, supervisor_context


HARNESS = r'''
import json, sys, time
context = json.load(sys.stdin)
time.sleep(float(sys.argv[2]))
mode = sys.argv[1]
ident = context["supervision"]["handoff_id"]
decision = {"version":1,"handoff_id":ident,"action":"route","note":"Use the existing authorized route.","details":{}}
if mode == "human":
    decision.update(action="need_human_action",details={"problem":"provider unavailable"})
elif mode == "help":
    decision.update(action="need_help",details={"cause":"Missing business source", "next_action":"Read the configured source when it arrives", "evidence":{"source":"original handoff","summary":"No source is attached"}, "wait_for":"business_source_added"})
elif mode == "wrong_handoff":
    decision["handoff_id"] = "another-job"
result = {"decision":"continue","checkpoint":{"supervision":decision},"note":"Review completed"}
if mode == "malformed":
    result["checkpoint"] = {}
print(json.dumps(result))
'''


class HandoffStore:
    """In-memory seam for durable API ownership and stale-snapshot tests."""

    def supervision_capacity(self, *, direct):
        return "fixed"

    def __init__(self, count=1):
        self.lock = threading.RLock()
        self.jobs = []
        self.events = []
        self.applied = []
        self.claims = 0
        for index in range(count):
            original = {"task_id": "task-a", "item_id": f"original-{index}", "generation": 1,
                        "goal_revision": 1, "plan_revision": 1, "state": "pending"}
            self.jobs.append({"handoff_id": f"review-{index}", "claim_token": f"token-{index}",
                              "packet": {"task_id": "task-a", "original": original,
                                         "goal": "Complete the already authorized delivery", "acceptance": "Observed result"},
                              "state": "queued", "current": copy.deepcopy(original), "attempts": 0})

    def supervision_cursor(self, task_ids):
        return len(self.events), self.claims

    def scan_supervision(self, task_ids, target_provider="codex"):
        if task_ids != ["task-a"]:
            raise ValueError("outside scope")

    def ingest_event(self, task_id, event_id, event_type, payload=None):
        with self.lock:
            self.events.append((task_id, {"type": event_type, "event_id": event_id, "payload": payload}))

    def claim_supervision(self, worker, task_ids=None, lease_seconds=300, *, max_parallel=1):
        with self.lock:
            if sum(j["state"] in ("running", "unknown") for j in self.jobs) >= max_parallel:
                return None
            job = next((j for j in self.jobs if j["state"] == "queued"), None)
            if job is None:
                return None
            job.update(state="running", attempts=job["attempts"] + 1)
            self.claims += 1
            return copy.deepcopy(job)

    def _job(self, ident, token):
        job = next(j for j in self.jobs if j["handoff_id"] == ident)
        if job["claim_token"] != token:
            raise ValueError("stale claim")
        return job

    def validate_supervision_target(self, ident, token):
        with self.lock:
            job = self._job(ident, token)
            if job["current"] != job["packet"]["original"]:
                raise ValueError("stale generation or revision")
            return copy.deepcopy(job["current"])

    def heartbeat_supervision(self, ident, token, lease_seconds=300):
        with self.lock:
            self._job(ident, token)

    def observe_supervision(self, ident, token, event):
        with self.lock:
            job = self._job(ident, token)
            self.events.append((ident, copy.deepcopy(event)))
            if event["type"] in ("provider_terminal", "not_started"):
                job["terminal"] = True

    def finish_supervision(self, ident, token, disposition, note, details=None, retry_at=None):
        with self.lock:
            self.validate_supervision_target(ident, token)
            job = self._job(ident, token)
            if not job.get("terminal"):
                raise ValueError("no terminal proof")
            job.update(state="finished", disposition=disposition, note=note, details=details, retry_at=retry_at)

    def apply(self, store, ident, token, decision, allowed_task_ids, scope):
        with self.lock:
            self.validate_supervision_target(ident, token)
            self.applied.append(copy.deepcopy(decision))
            self.finish_supervision(ident, token, "executable", decision["note"])


class SupervisorTransportTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="supervisor transport ")
        self.workspace = Path(self.temporary.name)
        self.harness = self.workspace / "transport harness.py"
        self.harness.write_text(HARNESS, encoding="utf-8")
        self.coordinators = []

    def tearDown(self):
        for coordinator in self.coordinators:
            coordinator.close(timeout=5, cancel=True)
        self.temporary.cleanup()

    def coordinator(self, store, mode="route", delay=0):
        cfg = {"workspace": str(self.workspace), "queue": "task-a", "supervisor": {
            "enabled": True, "task_ids": ["task-a"], "scan_interval": 0.1,
            "provider_config": {"type": "command", "name": "supervisor-test-harness",
                                "command": [sys.executable, str(self.harness), mode, str(delay)],
                                "cwd": str(self.workspace), "artifact_dir": str(self.workspace / "artifacts")}}}
        coordinator = Coordinator(cfg, store)
        self.coordinators.append(coordinator)
        return coordinator

    def finish_turn(self, coordinator):
        with coordinator._guard:
            threads = [run[0] for run in coordinator._active.values()]
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "local provider did not stop within test bound")

    def host(self, store):
        return mock.patch.dict(sys.modules, {"supervisor_actions": SimpleNamespace(apply_supervision_decision=store.apply)})

    def test_refills_several_handoffs_and_records_actual_processes(self):
        store = HandoffStore(count=4)
        coordinator = self.coordinator(store)
        with self.host(store):
            deadline = time.monotonic() + 10
            while len(store.applied) < 4 and time.monotonic() < deadline:
                coordinator.tick()
                time.sleep(0.01)
            self.finish_turn(coordinator)
        self.assertEqual(4, len(store.applied))
        self.assertEqual(4, store.claims)
        for job in store.jobs:
            phases = [e for ident, e in store.events if ident == job["handoff_id"]]
            self.assertEqual(["provider_invoking", "provider_prepared", "provider_start"],
                             [e["type"] for e in phases[:3]])
            self.assertEqual(1, len({e["request_id"] for e in phases[:3]}))
        starts = [e for _, e in store.events if e["type"] == "provider_start"]
        terminals = [e for _, e in store.events if e["type"] == "provider_terminal"]
        self.assertEqual(4, len(starts))
        self.assertEqual(4, len(terminals))
        self.assertEqual(4, len({event["request_id"] for event in starts}))
        for event in terminals:
            self.assertGreater(event["process_id"], 0)
            self.assertEqual(0, event["returncode"])
            self.assertTrue(event["process_exited"])
            directory = Path(event["artifact_dir"])
            run = json.loads((directory / "run.json").read_text(encoding="utf-8"))
            context = json.loads((directory / "context.json").read_text(encoding="utf-8"))
            self.assertEqual(event["request_id"], run["request_id"])
            self.assertEqual(event["process_id"], run["process_id"])
            self.assertEqual("finished", run["status"])
            self.assertNotIn("claim_token", json.dumps(context))
            self.assertTrue((directory / "result.json").is_file())
        self.assertFalse(coordinator.tick(), "idle polling must not make DSH spin")

    def test_tick_refills_independent_reviews_to_configured_capacity(self):
        store = HandoffStore(count=6)
        coordinator = self.coordinator(store, delay=2)
        coordinator.cfg["supervisor"]["max_parallel"] = 5
        with self.host(store):
            started = time.monotonic()
            self.assertTrue(coordinator.tick())
            self.assertLess(time.monotonic() - started, 0.15)
            for _ in range(4):
                self.assertTrue(coordinator.tick())
            self.assertEqual(5, store.claims)
            self.assertEqual(5, len(coordinator.status()["active_reviews"]))
            self.assertFalse(coordinator.tick())
            self.finish_turn(coordinator)
            coordinator._next_scan = 0
            self.assertTrue(coordinator.tick())
            self.finish_turn(coordinator)
        self.assertEqual(6, len(store.applied))
        starts = [e for _, e in store.events if e["type"] == "provider_start"]
        terminals = [e for _, e in store.events if e["type"] == "provider_terminal"]
        self.assertEqual(6, len({e["request_id"] for e in starts}))
        self.assertEqual(6, len(terminals))

    def test_malformed_or_wrong_handoff_never_reaches_original_application(self):
        for mode in ("malformed", "wrong_handoff", "human"):
            with self.subTest(mode=mode):
                store = HandoffStore()
                coordinator = self.coordinator(store, mode=mode)
                original = copy.deepcopy(store.jobs[0]["current"])
                with self.host(store):
                    self.assertTrue(coordinator.tick())
                    self.finish_turn(coordinator)
                self.assertEqual([], store.applied)
                self.assertEqual(original, store.jobs[0]["current"])
                self.assertEqual("need_help", store.jobs[0]["disposition"])
                self.assertGreater(store.jobs[0]["retry_at"], time.time())
                self.assertTrue(store.jobs[0]["terminal"])

    def test_original_change_during_execution_rejects_result_but_keeps_terminal_receipt(self):
        store = HandoffStore()
        coordinator = self.coordinator(store, delay=0.2)
        with self.host(store):
            self.assertTrue(coordinator.tick())
            deadline = time.monotonic() + 2
            while not any(e["type"] == "provider_start" for _, e in store.events) and time.monotonic() < deadline:
                time.sleep(0.01)
            with store.lock:
                store.jobs[0]["current"]["generation"] = 2
            self.finish_turn(coordinator)
        self.assertEqual([], store.applied)
        self.assertEqual(2, store.jobs[0]["current"]["generation"])
        self.assertTrue(store.jobs[0]["terminal"])
        self.assertIn("stale", coordinator.status()["message"])

    def test_missing_binding_records_exact_technical_help_once_without_launching(self):
        store = HandoffStore(count=2)
        coordinator = self.coordinator(store)
        del coordinator.cfg["supervisor"]["provider_config"]
        self.assertFalse(coordinator.tick())
        coordinator._next_scan = 0
        self.assertFalse(coordinator.tick())
        self.assertEqual(1, store.claims)
        self.assertEqual("need_help", store.jobs[0]["disposition"])
        self.assertEqual("supervisor_provider_binding_changed", store.jobs[0]["details"]["wait_for"])
        self.assertEqual("unavailable", coordinator.status()["state"])
        self.assertFalse(any(e["type"] == "provider_start" for _, e in store.events))

    def test_registered_windows_desktop_requirement_is_preserved(self):
        store = HandoffStore()
        coordinator = self.coordinator(store)
        coordinator.cfg["supervisor"]["provider_config"]["launch_from_desktop_required"] = True
        with mock.patch.dict(os.environ, {"CODEX_WINDOWS_REGISTERED_CORE": "1"}):
            self.assertFalse(coordinator.tick())
        self.assertIn("Windows desktop", coordinator.status()["message"])
        self.assertFalse(any(e["type"] == "provider_start" for _, e in store.events))

    def test_default_close_does_not_cancel_an_active_real_process(self):
        store = HandoffStore()
        coordinator = self.coordinator(store, delay=0.2)
        with self.host(store):
            self.assertTrue(coordinator.tick())
            self.assertFalse(coordinator.close())
            self.assertFalse(coordinator._cancel.is_set())
            self.finish_turn(coordinator)
        self.assertEqual(1, len(store.applied))
        self.assertFalse(coordinator.tick())

    def test_human_handoff_requires_every_explanation_field(self):
        result = {"checkpoint": {"supervision": {"version": 1, "handoff_id": "review-a",
                  "action": "need_human_action", "note": "Please help", "details": {}}}}
        with self.assertRaisesRegex(ValueError, "detailed rationale"):
            decision_from_result(result, "review-a")

    def test_task_level_context_does_not_invent_an_original_item(self):
        claim = {"handoff_id": "review-a", "claim_token": "secret", "packet": {
            "task_id": "task-a", "goal": "Original business goal", "original": {
                "task_id": "task-a", "item_id": None, "generation": 0, "goal_revision": 1, "plan_revision": 0}}}
        context = supervisor_context(claim)
        self.assertEqual("review-a", context["item"]["id"])
        self.assertIsNone(context["supervision"]["handoff"]["original"]["item_id"])
        self.assertNotIn("secret", json.dumps(context))


if __name__ == "__main__":
    unittest.main()
