"""Expired handoffs: lost notification, no launch, and ambiguous ownership."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "runtime"), str(ROOT / "dsh")]

from runtime import Store, TaskError
from providers import CommandProvider, ProviderError
from supervisor_dispatch import Coordinator


class LeaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "sandbox.sqlite")
        self.task = self.store.create_task("Review fixture", "Inspect, not execute")["id"]
        self.item = self.store.add_item(self.task, "source", "Original")["id"]
        self.store.scan_supervision([self.task])
        self.claim = self.store.claim_supervision("review-owner", [self.task])
        self.job = self.claim["handoff_id"]
        self.key = self.claim["claim_token"]
        self.receipt = dict(provider="codex", request_id="req-123", artifact_dir=str(self.root))

    def expire(self, state="claimed"):
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET state=?,lease_until=? WHERE id=?",
                        (state, time.time() - 1, self.job))

    def read(self):
        return self.store.get_supervisor_handoff(self.job)

    def prepared(self, **changes):
        self.store.observe_supervision(self.job, self.key, {**self.receipt, "type": "provider_prepared", **changes})

    def artifact(self, **changes):
        run = {**self.receipt, "status": "not_started", "finished_at": time.time(),
               "error": "fixture: no child created", **changes}
        (self.root / "run.json").write_text(json.dumps(run), encoding="utf8")

    def test_unobserved_claim_has_durable_host_check_not_a_retry(self):
        self.expire()
        self.assertTrue(self.store.recheck_supervision_leases())
        old = self.read()
        self.assertEqual("unknown", old["state"])
        self.assertIsNone(old["retry_at"])
        watch = old["details"]["_host_lease_check"]
        self.assertEqual("claim_without_provider_receipt", watch["reason"])
        self.assertEqual("supervisor_host", watch["owner"])
        self.assertEqual("review-owner", watch["worker"])
        self.assertEqual(60, watch["next_check_at"] - watch["checked_at"])
        self.assertNotIn(self.key, json.dumps(old))
        self.store = Store(self.store.db)
        self.assertEqual(watch, self.store.get_supervision(self.item)["supervisor_lease_check"])
        self.assertFalse(self.store.recheck_supervision_leases())
        self.assertIsNone(self.store.claim_supervision("unrelated", [self.task]))
        self.assertEqual(old, self.read())
        with self.store.read_snapshot() as con:
            seq = con.execute("select max(seq) from events").fetchone()[0]
        with patch("supervisor_state.time.time", return_value=watch["next_check_at"] + 1):
            self.assertTrue(self.store.recheck_supervision_leases())
            self.assertFalse(self.store.recheck_supervision_leases())
            again = self.read()
            self.assertIsNone(self.store.claim_supervision("no replay", [self.task]))
        self.assertEqual(2, again["details"]["_host_lease_check"]["checks"])
        self.assertEqual("unknown", again["state"])
        with self.store.read_snapshot() as con:
            self.assertEqual(seq, con.execute("select max(seq) from events").fetchone()[0])
            self.assertEqual(0, con.execute("SELECT count(*) FROM attempts").fetchone()[0])

    def test_legacy_unknown_gets_owner_even_if_new_admission_deferred(self):
        self.expire(state="unknown")
        coordinator = Coordinator({"supervisor": {"enabled": True, "task_ids": [self.task]}}, self.store)
        with patch.object(self.store, "supervision_capacity", return_value="defer"), \
                patch.object(self.store, "claim_supervision", side_effect=AssertionError):
            self.assertFalse(coordinator.tick())
        self.assertEqual("unknown", self.read()["state"])
        self.assertEqual("supervisor_host", self.read()["details"]["_host_lease_check"]["owner"])

    def test_invocation_is_persisted_once_and_cannot_launch_after_expiry(self):
        event = dict(type="provider_invoking", provider="codex", request_id="req-123")
        self.store.observe_supervision(self.job, self.key, event)
        with self.assertRaises(TaskError):
            self.store.observe_supervision(self.job, self.key, event)
        self.expire()
        self.store = Store(self.store.db)
        self.store.recheck_supervision_leases()
        job = self.read()
        self.assertEqual("unknown", job["state"])
        self.assertEqual("launch_unconfirmed", job["details"]["_host_lease_check"]["reason"])
        self.assertEqual("req-123", job["provider_receipt"]["request_id"])
        self.assertFalse(job["provider_started"])
        self.assertFalse(job["provider_terminal"])
        with self.assertRaises(TaskError):
            self.store.observe_supervision(self.job, self.key, event)

    def test_exact_saved_no_launch_recovers_only_this_handoff(self):
        self.store.observe_supervision(self.job, self.key, dict(
            type="provider_invoking", provider="codex", request_id="req-123"))
        provider = CommandProvider({"name": "codex", "command": ["no-real-transport"],
                                    "artifact_dir": "fixture-runs"}, base=self.root)

        def prepared(event):
            self.assertEqual("provider.prepared", event["type"])
            self.store.observe_supervision(self.job, self.key, {**event, "type": "provider_prepared"})

        # Use the real transport failure writer, never invoke an external child,
        # and intentionally skip the host's final observation before restart.
        with patch("providers.subprocess.Popen", side_effect=OSError(12, "fixture")), \
                self.assertRaises(ProviderError) as failure:
            provider.run({}, "req-123", on_event=prepared)
        location = self.read()["provider_receipt"]["artifact_dir"]
        self.assertEqual(failure.exception.artifact_dir, location)
        run = json.loads((Path(location) / "run.json").read_text(encoding="utf8"))
        self.assertEqual("not_started", run["status"])
        self.assertIsNone(run.get("process_id"))
        self.assertFalse(self.read()["provider_terminal"])
        self.expire()
        self.store = Store(self.store.db)
        self.assertTrue(self.store.recheck_supervision_leases())
        recovered = self.read()
        self.assertEqual("waiting", recovered["state"])
        self.assertEqual(0, recovered["provider_started"])
        self.assertEqual(1, recovered["provider_terminal"])
        self.assertEqual("not_started", recovered["provider_receipt"]["last_event"])
        self.assertNotIn("process_exited", recovered["provider_receipt"])
        with self.assertRaises(TaskError):
            self.store.heartbeat_supervision(self.job, self.key)
        self.assertIsNone(self.store.claim_supervision("too early", [self.task]))
        with patch("supervisor_state.time.time", return_value=recovered["retry_at"] + 1):
            new = self.store.claim_supervision("host", [self.task])
        self.assertEqual(self.job, new["handoff_id"])
        self.assertNotEqual(self.key, new["claim_token"])
        self.assertEqual("req-123", new["prior_provider_receipt"]["request_id"])
        self.assertEqual(0, new["generation"])
        self.assertEqual(0, self.store.get_task(self.task)["items"][0]["attempt"])

    def test_missing_mismatched_or_contradictory_proof_never_releases(self):
        self.prepared()
        self.expire()
        for bad in (None, {"provider": "another"}, {"request_id": "another"},
                    {"artifact_dir": str(self.root / "another")}, {"artifact_dir": None},
                    {"process_id": 0}, {"process_id": 25}, {"provider_session_id": "live"},
                    {"returncode": 1}, {"process_exited": False}, {"finished_at": None},
                    {"error": ""}, {"launch_attempted": True}, {"status": "starting"}):
            with self.subTest(bad=bad):
                if bad is not None:
                    self.artifact(**bad)
                self.store.scan_supervision([self.task])
                self.assertEqual("unknown", self.read()["state"])
                self.assertFalse(self.read()["provider_terminal"])
                self.assertIsNone(self.store.claim_supervision("other", [self.task]))

    def test_started_or_pid_seen_cannot_be_reclassified_as_no_launch(self):
        self.prepared(type="provider_start")
        self.expire()
        self.artifact()
        self.store.recheck_supervision_leases()
        self.assertEqual("exit_unconfirmed", self.read()["details"]["_host_lease_check"]["reason"])
        with self.assertRaises(TaskError):
            self.store.observe_supervision(self.job, self.key, dict(type="not_started", launch_attempted=False,
                                                                    reason="no child"))
        self.assertFalse(self.read()["provider_terminal"])

    def test_late_observation_requires_current_claim_and_exact_request(self):
        self.prepared()
        self.expire()
        self.store.recheck_supervision_leases()
        self.assertEqual("launch_unconfirmed", self.read()["details"]["_host_lease_check"]["reason"])
        ack = dict(type="provider_terminal", request_id="req-123", process_id=654,
                   returncode=0, process_exited=True)
        with self.assertRaises(TaskError):
            self.store.observe_supervision(self.job, "other", ack)
        with self.assertRaises(TaskError):
            self.store.observe_supervision(self.job, self.key, dict(ack, request_id="not-it"))
        self.store.observe_supervision(self.job, self.key, ack)
        self.assertTrue(self.store.recheck_supervision_leases())
        self.assertNotIn("_host_lease_check", self.read()["details"])
        self.assertEqual("waiting", self.read()["state"])
        self.assertGreater(self.read()["retry_at"], time.time())

    def test_changed_generation_with_exact_no_launch_stales_old_review(self):
        self.prepared()
        self.expire()
        self.artifact()
        with self.store.tx() as con:
            con.execute("UPDATE items SET attempt=attempt+1 WHERE id=?", (self.item,))
        self.store.recheck_supervision_leases()
        self.assertEqual("stale", self.read()["state"])
        self.assertIsNone(self.store.claim_supervision("other", [self.task]))

    def test_pause_and_same_claim_protection_survive_late_host_no_launch(self):
        self.expire()
        self.store.recheck_supervision_leases()
        self.store.pause_task(self.task)
        self.store.observe_supervision(self.job, self.key, dict(type="not_started", launch_attempted=False,
                                                                reason="host abandoned before dispatch"))
        self.store.recheck_supervision_leases()
        with patch("supervisor_state.time.time", return_value=self.read()["retry_at"] + 1):
            self.assertIsNone(self.store.claim_supervision("other", [self.task]))
        self.assertEqual("waiting", self.read()["state"])
