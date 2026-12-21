"""Persistence and scheduler invariants for the autonomous-runtime milestone."""
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "state.sqlite3"
        self.store = runtime.Store(self.db)
        self.task = self.store.create_task("goal", "verify a result")
        self.task_id = self.task["id"]

    def tearDown(self):
        self.temp.cleanup()

    def add(self, key, **kwargs):
        return self.store.add_item(self.task_id, key, key, **kwargs)

    def enable(self, **kwargs):
        return self.store.configure_task(self.task_id, **kwargs)

    def claim(self, lease_seconds=300):
        return self.store.claim_any("test-scheduler", lease_seconds)

    def test_legacy_database_migrates_without_losing_task_or_item(self):
        legacy = Path(self.temp.name) / "legacy.sqlite3"
        task_id, item_id = "task-old", "item-old"
        con = sqlite3.connect(legacy)
        con.executescript("""
            CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL,
                paused INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
            CREATE TABLE items (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, key TEXT NOT NULL,
                title TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, deps TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', checkpoint TEXT NOT NULL DEFAULT '{}',
                worker TEXT, claim_token TEXT, lease_until REAL, attempt INTEGER NOT NULL DEFAULT 0,
                evidence TEXT, UNIQUE(task_id,key));
            CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                item_id TEXT, action TEXT NOT NULL, data TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE runs (bridge TEXT NOT NULL, run_id TEXT NOT NULL, item_id TEXT NOT NULL,
                snapshot TEXT NOT NULL, PRIMARY KEY(bridge,run_id));
            INSERT INTO tasks VALUES('task-old','legacy','keep',0,1.0);
            INSERT INTO items(id,task_id,key,title,kind,payload,deps,checkpoint) VALUES
                ('item-old','task-old','stable','legacy item','manual','{}','[]','{"cursor":4}');
        """)
        con.commit()
        con.close()

        migrated = runtime.Store(legacy)
        task = migrated.get_task(task_id)
        self.assertEqual("keep", task["goal"])
        self.assertEqual(item_id, task["items"][0]["id"])
        self.assertEqual({"cursor": 4}, task["items"][0]["checkpoint"])
        self.assertIsNone(task["automation"])

    def test_inbox_event_id_is_idempotent_and_rejects_content_conflict(self):
        first = self.store.ingest_event(self.task_id, "evt-1", "file.changed", {"path": "a.txt"})
        duplicate = self.store.ingest_event(self.task_id, "evt-1", "file.changed", {"path": "a.txt"})
        self.assertFalse(first["duplicate"])
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(first["received"], duplicate["received"])
        with self.assertRaisesRegex(runtime.TaskError, "different content"):
            self.store.ingest_event(self.task_id, "evt-1", "file.changed", {"path": "b.txt"})
        self.assertEqual({"path": "a.txt"}, self.store.get_event("evt-1")["payload"])

    def test_only_matching_event_wakes_waiters_and_is_available_by_reference(self):
        matching, other = self.add("matching"), self.add("other")
        self.enable()
        for item in (matching, other):
            claimed = self.claim()
            self.assertEqual(item["id"], claimed["id"])
            self.store.defer(item["id"], claimed["claim_token"], {"at": "waiting"}, "wait",
                             wait_for="file.ready" if item is matching else "approval")

        event = self.store.ingest_event(self.task_id, "evt-ready", "file.ready", {"path": "x"})
        self.assertFalse(event["duplicate"])
        items = {i["id"]: i for i in self.store.get_task(self.task_id)["items"]}
        self.assertEqual("pending", items[matching["id"]]["state"])
        self.assertEqual("waiting", items[other["id"]]["state"])
        self.assertEqual(matching["id"], self.claim()["id"])
        self.assertEqual({"path": "x"}, self.store.get_event("evt-ready")["payload"])

    def test_schedule_restart_is_idempotent_and_missed_intervals_coalesce(self):
        self.enable()
        run_at = time.time() - 3500
        schedule = self.store.set_schedule(self.task_id, "hourly", run_at, interval_seconds=1000,
                                           event_type="schedule.due", payload={"kind": "check"})
        self.assertEqual(1, self.store.scheduler_tick()["schedule_events"])
        # One event represents the latest missed interval ordinal, not a replay of all ticks.
        event_id = f"schedule:{schedule['id']}:3"
        event = self.store.get_event(event_id)
        self.assertEqual({"kind": "check"}, event["payload"])
        self.store = runtime.Store(self.db)
        self.assertEqual(0, self.store.scheduler_tick()["schedule_events"])
        with self.store.tx() as con:
            count = con.execute("SELECT COUNT(*) FROM inbox WHERE event_id LIKE ?",
                                (f"schedule:{schedule['id']}:%",)).fetchone()[0]
        self.assertEqual(1, count)

    def test_due_one_shot_schedule_survives_restart_without_duplicate_ingest(self):
        schedule = self.store.set_schedule(self.task_id, "once", time.time() - 5,
                                           event_type="timer.due")
        self.assertEqual(1, self.store.scheduler_tick()["schedule_events"])
        self.store = runtime.Store(self.db)
        self.assertEqual(0, self.store.scheduler_tick()["schedule_events"])
        state = self.store.automation_status()
        self.assertEqual(1, state["inbox_events"])
        self.assertEqual(0, self.store.automation_status()["provider_calls"])

    def test_global_claim_is_atomic_and_turn_reservation_is_persistent(self):
        self.enable(max_turns=1)
        self.add("one")
        self.add("two")
        barrier = threading.Barrier(3)
        results, errors = [], []

        def claimant(name):
            try:
                barrier.wait()
                results.append(self.store.claim_any(name))
            except Exception as error:
                errors.append(error)

        workers = [threading.Thread(target=claimant, args=(f"worker-{i}",)) for i in range(2)]
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join(timeout=5)
        self.assertFalse(errors)
        claims = [result for result in results if result is not None]
        self.assertEqual(1, len(claims))
        policy = self.store._policy
        with self.store.tx() as con:
            row = policy(con, self.task_id)
        self.assertEqual(1, row["used_turns"])
        # Reconfiguration changes the limits but never resets already consumed turns.
        self.store.configure_task(self.task_id, max_turns=4)
        with self.store.tx() as con:
            row = policy(con, self.task_id)
        self.assertEqual(1, row["used_turns"])

    def test_claim_any_skips_disabled_paused_and_dependency_blocked_tasks(self):
        self.enable(enabled=False)
        self.add("disabled")
        other = self.store.create_task("paused", "goal")
        self.store.add_item(other["id"], "paused-item", "paused item")
        self.store.configure_task(other["id"])
        self.store.pause_task(other["id"])
        blocked = self.store.create_task("blocked dep", "goal")
        first = self.store.add_item(blocked["id"], "first", "first")
        self.store.add_item(blocked["id"], "second", "second", depends_on=[first["id"]])
        self.store.configure_task(blocked["id"])
        claimed = self.claim()
        self.assertEqual(first["id"], claimed["id"])
        self.assertIsNone(self.claim())

    def test_default_usage_is_telemetry_and_explicit_limits_survive_reconfiguration(self):
        policy = self.enable()
        self.assertEqual((0, 0), (policy["max_turns"], policy["max_seconds"]))
        self.add("after-old-defaults")
        with self.store.tx() as con:
            con.execute("UPDATE automation SET used_turns=51,used_seconds=3601 WHERE task_id=?",
                        (self.task_id,))
        self.assertEqual("pending", self.store.get_task(self.task_id)["state"])
        claim = self.claim()
        self.assertIsNotNone(claim)
        packet = self.store.resume_packet(claim["id"], claim["claim_token"])
        self.assertFalse(packet["budget"]["final_turn"])
        self.store.configure_task(self.task_id, max_turns=52, max_seconds=7200)
        policy = self.store.configure_task(self.task_id, enabled=False)
        self.assertEqual((52, 7200), (policy["max_turns"], policy["max_seconds"]))
        self.assertEqual(52, policy["used_turns"])

    def test_wait_for_timer_is_reopened_by_scheduler_tick(self):
        self.enable()
        item = self.add("timer")
        claimed = self.claim()
        self.assertEqual(item["id"], claimed["id"])
        self.store.defer(item["id"], claimed["claim_token"], {"checkpoint": "retained"}, "sleep",
                         wake_at=time.time() - 1)
        self.assertEqual(0, self.store.scheduler_tick()["schedule_events"])
        current = self.store.get_task(self.task_id)["items"][0]
        self.assertEqual("pending", current["state"])
        self.assertEqual({"checkpoint": "retained"}, current["checkpoint"])

    def test_resume_packet_has_bounded_required_context_and_retrieval_sources(self):
        self.enable(context_chars=4000)
        item = self.add("resume")
        self.store.ingest_event(self.task_id, "evt-context", "input.changed", {"version": 7})
        claimed = self.claim()
        self.store.checkpoint(item["id"], claimed["claim_token"], {"cursor": "row-8"})
        packet = self.store.resume_packet(item["id"], claimed["claim_token"], max_chars=4000)
        serialized = runtime.packed(packet)
        self.assertLessEqual(len(serialized), 4000)
        self.assertEqual("verify a result", packet["task"]["goal"])
        self.assertEqual({"cursor": "row-8"}, packet["item"]["checkpoint"])
        self.assertEqual("get_task", packet["sources"]["task"]["action"])
        self.assertEqual("evt-context", packet["relevant_input"][0]["event_id"])
        self.assertEqual("get_event", packet["relevant_input"][0]["source"]["action"])
        self.assertIn("older_history", packet["omitted"])

    def test_oversized_required_resume_context_fails_instead_of_truncating(self):
        item = self.add("large")
        claimed = self.store.claim(self.task_id, "legacy-claim")
        self.store.checkpoint(item["id"], claimed["claim_token"], {"large": "x" * 3000})
        with self.assertRaisesRegex(runtime.TaskError, "exceeds context budget"):
            self.store.resume_packet(item["id"], claimed["claim_token"], max_chars=1000)

    def test_attempt_records_usage_and_unknown_crash_is_not_auto_claimed(self):
        self.enable()
        item = self.add("uncertain")
        claim = self.claim(lease_seconds=1)
        attempt = self.store.attempt_start(item["id"], claim["claim_token"], "fixture")
        self.store.attempt_event(attempt["id"], {"provider_session_id": "session-fixture", "type": "started"})
        self.store.checkpoint(item["id"], claim["claim_token"], {"step": "external action may have happened"}, lease_seconds=1)
        time.sleep(1.05)
        self.assertEqual(1, self.store.recover()["recovered"])
        attempts = self.store.list_attempts(self.task_id)
        self.assertEqual("unknown", attempts[0]["status"])
        self.assertEqual("session-fixture", attempts[0]["provider_session_id"])
        self.assertIsNone(self.claim())
        current = self.store.get_task(self.task_id)["items"][0]
        self.assertEqual("needs_verification", current["state"])
        self.assertEqual({"step": "external action may have happened"}, current["checkpoint"])

    def test_waiting_and_unknown_states_are_excluded_until_appropriate_resolution(self):
        self.enable()
        item = self.add("item")
        claim = self.claim()
        waiting = self.store.defer(item["id"], claim["claim_token"], {"step": 1}, "external event",
                                  wait_for="external.ready")
        self.assertEqual("waiting", waiting["state"])
        self.assertIsNone(self.claim())
        self.store.ingest_event(self.task_id, "unrelated", "not.it", {})
        self.assertIsNone(self.claim())
        self.store.ingest_event(self.task_id, "matching", "external.ready", {"v": 1})
        self.assertEqual(item["id"], self.claim()["id"])

    def test_event_arriving_during_claim_before_wait_commit_is_not_lost(self):
        self.enable()
        item = self.add("racing-wait")
        claimed = self.claim()
        self.assertEqual(item["id"], claimed["id"])
        # The event arrives after the work was claimed, but before defer records the wait.
        self.store.ingest_event(self.task_id, "race-event", "source.ready", {"revision": 4})
        deferred = self.store.defer(item["id"], claimed["claim_token"], {"checkpoint": 4}, "wait for source",
                                    wait_for="source.ready")
        self.assertEqual("pending", deferred["state"],
                         "an event since the claim cursor must wake the newly committed wait")
        next_claim = self.claim()
        self.assertEqual(item["id"], next_claim["id"])
        self.assertEqual({"checkpoint": 4}, next_claim["checkpoint"])

    def test_checkpoint_cadence_reports_unsaved_progress_without_blocking_independent_claim(self):
        self.enable(max_turns=5, checkpoint_every=1)
        item = self.add("one")
        second = self.add("two")
        claimed = self.claim()
        self.assertEqual(item["id"], claimed["id"])
        self.assertTrue(self.store.resume_packet(item["id"], claimed["claim_token"])["budget"]["checkpoint_due"])
        later = self.store.claim(self.task_id, "test-scheduler")
        self.assertEqual(second["id"], later["id"])
        self.store.checkpoint(item["id"], claimed["claim_token"], {"cursor": 4})
        self.assertIsNone(self.store.claim(self.task_id, "test-scheduler"))
        self.assertEqual({"cursor": 4}, self.store.get_task(self.task_id)["items"][0]["checkpoint"])

    def test_advisory_checkpoint_interval_is_reported_even_beyond_turn_budget(self):
        self.enable(max_turns=2, checkpoint_every=3)
        self.enable(max_turns=4, checkpoint_every=2, context_chars=4000)
        item = self.add("one")
        claimed = self.claim()
        packet = self.store.resume_packet(item["id"], claimed["claim_token"])
        self.assertEqual(2, packet["budget"]["checkpoint_every"])
        self.assertEqual(1, packet["budget"]["turns_since_checkpoint"])
        self.assertFalse(packet["budget"]["checkpoint_due"])
        self.assertFalse(packet["budget"]["final_turn"])

    def test_parent_running_does_not_block_independent_sibling(self):
        self.enable()
        first = self.add("first")
        dependent = self.add("dependent", depends_on=[first["id"]])
        independent = self.add("independent")
        self.assertEqual(first["id"], self.claim()["id"])
        self.assertEqual(independent["id"], self.claim()["id"])
        self.assertIsNone(self.claim())

    def test_resume_uses_observed_pause_event_and_retains_reason(self):
        self.store.pause_task(self.task_id, reason="fixture maintenance", actor="operator")
        with self.store.tx() as con:
            seq = con.execute("SELECT MAX(seq) FROM events WHERE task_id=? AND action='paused'",
                              (self.task_id,)).fetchone()[0]
        self.store.pause_task(self.task_id, reason="new explicit hold", actor="operator")
        with self.assertRaisesRegex(runtime.TaskError, "pause changed"):
            self.store.resume_task(self.task_id, expected_pause_seq=seq)
        self.assertTrue(self.store.get_task(self.task_id)["paused"])
        with self.store.tx() as con:
            seq = con.execute("SELECT MAX(seq) FROM events WHERE task_id=? AND action='paused'",
                              (self.task_id,)).fetchone()[0]
        self.store.resume_task(self.task_id, reason="observed hold cleared", actor="operator",
                               expected_pause_seq=seq)
        self.assertFalse(self.store.get_task(self.task_id)["paused"])
        with self.store.tx() as con:
            data = json.loads(con.execute("SELECT data FROM events WHERE task_id=? AND action='resumed' ORDER BY seq DESC LIMIT 1",
                                          (self.task_id,)).fetchone()[0])
        self.assertEqual(seq, data["previous_pause_event"])
        self.assertEqual("observed hold cleared", data["reason"])

    def test_global_claim_can_continue_independent_work_after_missing_checkpoint(self):
        self.enable(max_turns=5, checkpoint_every=1)
        item = self.add("waiting-for-checkpoint")
        self.store.set_resources(item["id"], ["template:fixture"])
        conflict = self.add("same-resource")
        self.store.set_resources(conflict["id"], ["template:fixture"])
        independent = self.add("independent")
        claimed = self.claim()
        self.store.abandon(item["id"], claimed["claim_token"], "unclear effects")
        next_claim = self.claim()
        self.assertEqual(conflict["id"], next_claim["id"])
        self.assertEqual(independent["id"], self.claim()["id"])
        self.assertEqual("needs_verification", self.store.get_task(self.task_id)["items"][0]["state"])


if __name__ == "__main__":
    unittest.main()
