"""Coordinator recovery with durable host state and real fixture subprocesses.

These tests exercise orchestration, not a real advanced model. Native executor
classification has its own exact JSONL fixtures; the third test mocks only that
classification seam to prove that a normal model return can still fail over.
"""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime"))
sys.path.insert(0, str(ROOT / "dsh"))

from providers import load_provider
from runtime import Store
from supervisor_dispatch import Coordinator
from supervisor_providers import ProviderSelector, provider_identity


FIXTURE_PREFIX = "supervisor recovery integration "
FIXTURE_PROCESS_TIMEOUT = 15
# The coordinator still has to persist/reconcile several receipts after the
# subprocess finishes. This is an outer test bound, not a provider timeout.
FIXTURE_TURN_TIMEOUT = 30
FIXTURE_CLEANUP_TIMEOUT = 15

HARNESS = r'''
import json,sys
from pathlib import Path
context=json.load(sys.stdin)
label=sys.argv[1]
action=json.loads(Path(sys.argv[2]).read_text())[label]
handoff_id=context['supervision']['handoff_id']
decision={'version':1,'handoff_id':handoff_id,'action':action,
          'note':'A real fixture transport inspected the original handoff.','details':{}}
if action=='need_help':
 decision['details']={'cause':'Fixture dependency requires another check',
                     'next_action':'Read the current dependency and continue the original',
                     'evidence':{'source':'fixture original context','summary':'The original remains unaccepted'}}
print(json.dumps({'decision':'continue','checkpoint':{'supervision':decision},
                  'note':'Fixture model-shaped return'}))
'''


class SupervisorRecoveryLivenessTest(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(tempfile.mkdtemp(prefix=FIXTURE_PREFIX)).resolve()
        self.script = self.workspace / "transport.py"
        self.script.write_text(HARNESS, encoding="utf-8")
        self.control = self.workspace / "control.json"
        self.modes(primary="need_help", fallback="need_help")
        self.db = self.workspace / "ledger.sqlite"
        self.store = Store(self.db)
        self.task = self.store.create_task("Original delivery", "Continue the existing authorized original")["id"]
        self.item = self.store.add_item(self.task, "original", "Original delivery",
                                        payload={"criteria": "Inspect the actual original result"})
        self.cfg = {"workspace": str(self.workspace), "queue": self.task, "supervisor": {
            "enabled": True, "task_ids": [self.task], "scan_interval": 0.1,
            "timeout": FIXTURE_PROCESS_TIMEOUT,
            "provider_config": self.provider_config("primary"),
            "fallback_provider_configs": [self.provider_config("fallback")],
            "routes": {self.task: {"workspace": str(self.workspace), "project_tag": None}},
        }}
        self.coordinators = []

    def tearDown(self):
        running = []
        for coordinator in self.coordinators:
            if not coordinator.close(timeout=FIXTURE_CLEANUP_TIMEOUT, cancel=True):
                running.append(self.turn_observation(coordinator))
        # Do not remove SQLite and subprocess artifacts from beneath an
        # unfinished coordinator. Fail and leave the exact fixture for diagnosis.
        self.assertFalse(running, f"Fixture failed to settle on cleanup; retained {self.workspace}: {running}")
        self.assertEqual(Path(tempfile.gettempdir()).resolve(), self.workspace.parent)
        self.assertTrue(self.workspace.name.startswith(FIXTURE_PREFIX))
        shutil.rmtree(self.workspace)

    def modes(self, **modes):
        self.control.write_text(json.dumps(modes), encoding="utf-8")

    def provider_config(self, name):
        return {"type": "command", "name": name,
                "command": [sys.executable, str(self.script), name, str(self.control)],
                "cwd": str(self.workspace), "artifact_dir": str(self.workspace / (name + "-runs"))}

    def coordinator(self, store=None):
        coordinator = Coordinator(self.cfg, store or self.store)
        self.coordinators.append(coordinator)
        return coordinator

    def turn_observation(self, coordinator):
        status = coordinator.status()
        request = status.get("request_id")
        observed = {key: status.get(key) for key in ("state", "handoff_id", "request_id")}
        observed["phase"] = "no matching provider artifact yet"
        if not request:
            return observed
        for name in ("primary", "fallback"):
            for path in (self.workspace / (name + "-runs")).glob("*/run.json"):
                try:
                    run = json.loads(path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue
                if not isinstance(run, dict) or run.get("request_id") != request:
                    continue
                observed.update({key: run.get(key) for key in ("provider", "status", "process_id", "returncode")})
                if type(run.get("returncode")) is int:
                    observed["phase"] = "provider exited; coordinator not settled"
                elif run.get("status") == "not_started":
                    observed["phase"] = "provider did not start; coordinator not settled"
                else:
                    observed["phase"] = "provider exit not yet recorded"
                return observed
        return observed

    def turn(self, coordinator):
        coordinator._next_scan = 0
        self.assertTrue(coordinator.tick(), coordinator.status())
        coordinator._thread.join(timeout=FIXTURE_TURN_TIMEOUT)
        if coordinator._thread.is_alive():
            self.fail(f"Fixture coordinator exceeded {FIXTURE_TURN_TIMEOUT}s: {self.turn_observation(coordinator)}")
        status = coordinator.status()
        self.assertEqual("ready", status["state"], status)
        return status

    def ready(self, handoff_id):
        # Accelerate the test's durable next-check timer without modifying the
        # original business state, tool permissions, or recorded execution.
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET retry_at=? WHERE id=?",
                        (time.time() - 1, handoff_id))

    def starts(self):
        with self.store.tx() as con:
            rows = con.execute("SELECT data FROM supervisor_observations ORDER BY seq").fetchall()
        return [value for value in (json.loads(row[0]) for row in rows) if value["type"] == "provider_start"]

    def verify_native_error_when_failure_receipt_is_malformed(self, output, expected_kind):
        # Exercise the actual Codex transport with a fixture executable. Python
        # opens its `exec` argv file as a script in the isolated workspace.
        (self.workspace / "exec").write_text(
            "import json,sys\nfrom pathlib import Path\n"
            "args=sys.argv\n"
            "print(json.dumps({'type':'thread.started','thread_id':'fixture-session'}))\n"
            "print(json.dumps({'type':'item.completed','item':{'type':'command_execution',"
            "'status':'failed','exit_code':-1,'aggregated_output':" + repr(output) + "}}))\n"
            "schema=json.loads(Path(args[args.index('--output-schema')+1]).read_text())\n"
            "wire=dict.fromkeys(schema['required'])\n"
            "wire.update(decision='blocked',note='Fixture diagnostic',failure_receipt_json='{}')\n"
            "Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(wire))\n",
            encoding="utf-8")
        self.cfg["supervisor"]["provider_config"] = {
            "type": "codex", "name": "primary", "executable": sys.executable,
            "cwd": str(self.workspace), "artifact_dir": str(self.workspace / "primary-runs")}
        coordinator = self.coordinator()
        self.assertTrue(coordinator.tick(), coordinator.status())
        coordinator._thread.join(timeout=FIXTURE_TURN_TIMEOUT)
        self.assertFalse(coordinator._thread.is_alive(), self.turn_observation(coordinator))
        state = coordinator.status()
        self.assertEqual("unavailable", state["state"], state)
        self.assertEqual(expected_kind, state["provider_failure"], state)
        self.assertIn("failure_receipt.format", state["message"])
        self.assertTrue(state["artifact_dir"])
        run = json.loads((Path(state["artifact_dir"]) / "run.json").read_text())
        self.assertEqual(state["request_id"], run["request_id"])
        self.assertEqual(0, run["returncode"])
        self.assertEqual(1, len(self.starts()))
        self.assertEqual("approval_required" == expected_kind,
                         bool(coordinator._provider_selector.snapshot()["denials"]))
        self.assertFalse(list((self.workspace / "fallback-runs").glob("*/run.json")))

    def test_malformed_receipt_does_not_mask_exact_native_provisioning_failure(self):
        self.verify_native_error_when_failure_receipt_is_malformed(
            "Failed to create unified exec process: app runtime provisioning service is unavailable; "
            "refusing helper fallback", "provisioning_unavailable")

    def test_malformed_receipt_preserves_original_host_denial(self):
        self.verify_native_error_when_failure_receipt_is_malformed(
            "Tool approval denied", "approval_required")

    def test_unknown_exact_terminal_then_normal_return_and_restart_do_not_revive_old_hold(self):
        provider = load_provider(self.provider_config("primary"))
        self.store.scan_supervision([self.task], target_provider=provider.name)
        old = self.store.claim_supervision("previous host", [self.task])
        request = "prior-exact-request"

        def observe(event):
            kind = {"provider.prepared": "provider_prepared", "provider.started": "provider_start"}.get(event["type"])
            if kind:
                self.store.observe_supervision(old["handoff_id"], old["claim_token"], {**event, "type": kind})

        provider.run({"task": {"id": self.task}, "item": {"id": old["handoff_id"], "checkpoint": {}},
                      "supervision": {"handoff_id": old["handoff_id"]}}, request,
                     timeout=FIXTURE_PROCESS_TIMEOUT, on_event=observe)
        # The actual subprocess ended and wrote run.json, but its old host lost
        # the terminal notification. Persist the accurate unknown observation.
        selector = ProviderSelector()
        selector.record_failure(provider, "Lost terminal notification", handoff_id=old["handoff_id"],
                                 request_id=request)
        stale_snapshot = selector.snapshot()
        self.store.set_supervisor_provider_state([self.task], stale_snapshot)
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET state='unknown',lease_until=?,details=? WHERE id=?",
                        (time.time() - 1, json.dumps({"_host_provider_selection": stale_snapshot}), old["handoff_id"]))
        self.store.scan_supervision([self.task], target_provider=provider.name)
        reconciled = self.store.get_supervisor_handoff(old["handoff_id"])
        self.assertTrue(reconciled["provider_terminal"])
        self.assertEqual(request, reconciled["provider_receipt"]["request_id"])
        self.ready(old["handoff_id"])

        first = self.coordinator()
        status = self.turn(first)
        self.assertEqual(old["handoff_id"], status["handoff_id"])
        canonical = self.store.get_supervisor_provider_state([self.task])
        self.assertNotIn(old["handoff_id"], canonical["unsettled"])
        self.assertEqual("waiting", self.store.get_supervisor_handoff(old["handoff_id"])["state"])
        first.close(timeout=5)

        # Historical handoff details must not supersede the cleared canonical
        # state, even if their row receives a newer unrelated timestamp.
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET details=?,updated=? WHERE id=?",
                        (json.dumps({"_host_provider_selection": stale_snapshot}), time.time() + 1,
                         old["handoff_id"]))
        self.ready(old["handoff_id"])
        self.modes(primary="route", fallback="need_help")
        restarted = self.coordinator(Store(self.db))
        status = self.turn(restarted)
        self.assertEqual(old["handoff_id"], status["handoff_id"])
        self.assertEqual("route", status["last_action"])
        self.assertFalse(Store(self.db).get_supervisor_provider_state([self.task])["unsettled"])
        original = self.store.get_task(self.task)["items"]
        self.assertEqual(1, len(original))
        self.assertEqual(self.item["id"], original[0]["id"])
        self.assertEqual(0, original[0]["attempt"], "supervisor routing is not a business execution")
        self.assertEqual("executable", self.store.get_supervision(self.item["id"])["disposition"])

    def test_exact_handoff_approval_binding_overrides_global_primary_discovery(self):
        self.store.scan_supervision([self.task], target_provider="fallback")
        job = self.store.get_supervision(self.item["id"])
        handoff_id = job["handoff_id"]
        fallback = load_provider(self.provider_config("fallback"))
        selector = ProviderSelector()
        selector.record_failure(fallback, "Tool approval denied by user", terminal_confirmed=True,
                                 handoff_id=handoff_id, request_id="prior-fallback-request")
        self.store.set_supervisor_provider_state([self.task], selector.snapshot())
        coordinator = self.coordinator()
        status = self.turn(coordinator)
        self.assertEqual(handoff_id, status["handoff_id"])
        starts = self.starts()
        self.assertEqual(["fallback"], [event["provider"] for event in starts])
        context = json.loads((Path(starts[0]["artifact_dir"]) / "context.json").read_text())
        self.assertIn("original host", context["supervision"]["host_constraint"])
        self.assertIn("Do not repeat the refused action", context["supervision"]["host_constraint"])
        canonical = self.store.get_supervisor_provider_state([self.task])
        self.assertTrue(canonical["last_selection"]["approval_recovery_only"])
        self.assertEqual(provider_identity(fallback), canonical["denials"][handoff_id]["binding_id"])
        with self.store.tx() as con:
            events = [json.loads(row[0]) for row in con.execute(
                "SELECT data FROM events WHERE action='supervision_provider_bound'")]
        self.assertEqual(1, len(events))
        self.assertEqual("primary", events[0]["previous_provider"])
        self.assertEqual("fallback", events[0]["target_provider"])
        self.assertEqual(self.item["id"], self.store.get_task(self.task)["items"][0]["id"])

    def test_busy_supervisor_poll_yields_to_dispatch_and_recovers(self):
        from dispatch_health import Monitor, State
        coordinator = self.coordinator()
        clock = [0]
        monitor = Monitor(clock=lambda: clock[0])
        with self.store.tx():
            start = time.monotonic()
            result = monitor.invoke("supervisor", coordinator.tick)
            self.assertEqual(State.CONTENDED, result.state)
            self.assertLess(time.monotonic() - start, 1)
            self.assertIsNone(coordinator._thread)
        clock[0] = 1
        self.assertEqual(State.DISPATCHED, monitor.invoke("supervisor", coordinator.tick).state)
        coordinator._thread.join(timeout=FIXTURE_TURN_TIMEOUT)
        self.assertEqual(1, len(self.starts()))

    def test_cooldown_and_restart_do_not_manufacture_a_binding_change_or_claim(self):
        self.cfg["supervisor"]["fallback_provider_configs"] = []
        coordinator = self.coordinator()
        failure = {"kind": "provisioning_unavailable", "eligible_for_fallback": True}
        with mock.patch("executor_failure.classify_executor_failure", return_value=failure):
            first = self.turn(coordinator)
        ident = first["handoff_id"]
        before = self.store.get_supervisor_handoff(ident)
        coordinator._next_scan = 0
        self.assertFalse(coordinator.tick())
        self.assertEqual("unavailable", coordinator.status()["state"])
        self.assertEqual(before, self.store.get_supervisor_handoff(ident))
        coordinator.close()
        restarted = self.coordinator()
        self.assertFalse(restarted.tick())
        # Cooldown expiry makes a transport selectable, not a new dependency event.
        restarted._provider_selector.clock = lambda: time.time() + 1000
        restarted._next_scan = 0
        self.assertFalse(restarted.tick())
        with self.store.read_snapshot() as con:
            self.assertEqual(1, con.execute("SELECT COUNT(*) FROM inbox WHERE "
                                            "event_type='supervisor_provider_binding_changed'").fetchone()[0])
        self.assertEqual(before, self.store.get_supervisor_handoff(ident))
        restarted._next_scan = 0
        with mock.patch.object(self.store, "tx", side_effect=AssertionError("idle writer")) as write:
            self.assertFalse(restarted.tick())
            write.assert_not_called()
        self.ready(ident)
        self.assertEqual(ident, self.turn(restarted)["handoff_id"])
        self.assertEqual(2, len(self.starts()))

    def test_unchanged_retry_requires_new_original_evidence_even_after_restart(self):
        coordinator = self.coordinator()
        ident = self.turn(coordinator)["handoff_id"]
        self.ready(ident)
        self.assertEqual(ident, self.turn(coordinator)["handoff_id"])
        job = self.store.get_supervisor_handoff(ident)
        self.assertIsNone(job["retry_at"])
        self.assertEqual("unchanged", job["details"]["_host_retry_gate"])
        coordinator.close(timeout=5)
        self.ready(ident)
        restarted = self.coordinator()
        self.assertFalse(restarted.tick())
        self.assertEqual(2, len(self.starts()))
        with self.store.tx() as con:
            self.store.event(con, self.task, self.item["id"], "attempt_evidence_recorded", {})
        self.modes(primary="route")
        self.assertEqual("route", self.turn(restarted)["last_action"])

    def test_approval_denial_keeps_original_and_never_retries_by_timer(self):
        coordinator = self.coordinator()
        denial = {"kind": "approval_required", "eligible_for_fallback": False}
        with mock.patch("executor_failure.classify_executor_failure", return_value=denial):
            ident = self.turn(coordinator)["handoff_id"]
        self.ready(ident)
        coordinator._next_scan = 0
        self.assertFalse(coordinator.tick())
        self.assertEqual(1, len(self.starts()))
        self.assertEqual("approval", self.store.get_supervisor_handoff(ident)["details"]["_host_retry_gate"])

    def test_native_provisioning_failure_after_normal_help_return_uses_configured_fallback(self):
        self.modes(primary="need_help", fallback="route")
        coordinator = self.coordinator()

        def classify(artifact_dir, *, request_id, provider):
            return {"kind": "provisioning_unavailable" if provider == "primary" else "none",
                    "eligible_for_fallback": provider == "primary", "terminal_confirmed": True,
                    "request_id": request_id, "evidence": {"fixture": "classification seam only"}}

        with mock.patch("executor_failure.classify_executor_failure", side_effect=classify) as classification:
            first = self.turn(coordinator)
            self.assertEqual("provisioning_unavailable", first["provider_failure"])
            self.assertEqual("need_help", first["last_action"])
            canonical = self.store.get_supervisor_provider_state([self.task])
            primary_id = provider_identity(load_provider(self.provider_config("primary")))
            self.assertGreater(canonical["health"][primary_id]["retry_at"], time.time())
            self.assertEqual("service", canonical["health"][primary_id]["failure_kind"])
            self.ready(first["handoff_id"])
            second = self.turn(coordinator)
            self.assertEqual(first["handoff_id"], second["handoff_id"])
            self.assertEqual("route", second["last_action"])
            self.assertEqual(2, classification.call_count)
        self.assertEqual(["primary", "fallback"], [event["provider"] for event in self.starts()])
        self.assertEqual("executable", self.store.get_supervision(self.item["id"])["disposition"])
        self.assertEqual(1, len(self.store.get_task(self.task)["items"]))


if __name__ == "__main__":
    unittest.main()
