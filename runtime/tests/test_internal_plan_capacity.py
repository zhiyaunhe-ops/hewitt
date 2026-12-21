"""Internal plan work shares its parent executor, never an extra provider slot.

These regressions exercise real Store transactions and SQLite admission triggers;
no provider process, live ledger, or business endpoint is used.
"""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dsh"))
import provider_capacity as capacity
from runtime import Store, TaskError
import planning


class InternalPlanCapacityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "ledger.sqlite3")
        self.next_pid = 7000

    @staticmethod
    def evidence():
        return {"source": "isolated plan fixture", "summary": "Independent fixture readback",
                "expected": {"checked": True}, "observed": {"checked": True}}

    def item(self, label):
        task = self.store.create_task(label, "Isolated capacity regression")["id"]
        return self.store.add_item(task, label, label)

    def current(self, item_id):
        with self.store.tx() as con:
            return dict(con.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone())

    def slots(self, item_id=None):
        with self.store.tx() as con:
            if item_id is None:
                return [dict(row) for row in con.execute("SELECT * FROM provider_slots")]
            return [dict(row) for row in con.execute(
                "SELECT * FROM provider_slots WHERE item_id=?", (item_id,))]

    def occupied(self):
        with self.store.tx() as con:
            return capacity.status(con)["occupied"]

    def start_executor(self, label, item=None):
        item = item or self.item(label)
        claim = self.store.claim(item["task_id"], "DSH / YonCode", item_key=item["key"])
        self.assertIsNotNone(claim)
        attempt = self.store.attempt_start(item["id"], claim["claim_token"], "yoncode")
        self.next_pid += 1
        self.store.attempt_event(attempt["id"], {
            "status": "running", "request_id": attempt["id"], "item_id": item["id"],
            "generation": claim["attempt"], "process_id": self.next_pid,
            "provider_session_id": "session-" + attempt["id"],
        })
        return item, claim, attempt

    def plan(self, parent, keys=("inspect",), *, legacy=False):
        task_id = self.store.create_task("Internal delivery plan", "Inspect inside parent")["id"]
        if not legacy:
            self.link_plan(parent, task_id)
        return [self.store.add_item(task_id, key, key) for key in keys]

    def link_plan(self, parent, task_id):
        # Reconstruct historical independent claims before the plan link is visible.
        with self.store.tx() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS dsh_item_plans (
                item_id TEXT PRIMARY KEY REFERENCES items(id),
                plan_id TEXT UNIQUE REFERENCES tasks(id))""")
            con.execute("INSERT INTO dsh_item_plans VALUES(?,?)", (parent["id"], task_id))

    def claim_step(self, parent, step, worker="YonCode"):
        return self.store.claim_plan_step(parent["id"], step["task_id"], worker,
                                          item_key=step["key"])

    def test_generic_plan_claim_recognizes_live_session_and_request_only(self):
        parent, _, attempt = self.start_executor("parent")
        steps = self.plan(parent, ("by-session", "by-request", "stale"))
        with self.store.tx() as con:
            capacity.set_limit(con, 1)
        for step, session in zip(steps, ("session-" + attempt["id"], attempt["id"])):
            claim = self.store.claim(step["task_id"], "yoncode", session_id=session, item_key=step["key"])
            self.assertEqual(1, self.occupied())
            self.assertEqual([], self.slots(step["id"]))
            self.assertIsNotNone(claim)
        self.assertIsNone(self.store.claim(steps[2]["task_id"], "yoncode",
                                           session_id="other", item_key="stale"))
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=0 WHERE id=?", (parent["id"],))
        with self.assertRaises(TaskError):
            self.store.claim(steps[2]["task_id"], "yoncode", session_id=attempt["id"], item_key="stale")

    def finish_executor(self, attempt):
        return self.store.attempt_finish(attempt["id"], "done", {
            "status": "finished", "returncode": 0, "request_id": attempt["id"],
            "item_id": attempt["item_id"], "generation": attempt["generation"],
        })

    def assert_rejected(self, call):
        with self.assertRaises((TaskError, sqlite3.IntegrityError)):
            call()

    def test_full_ten_executors_can_progress_an_internal_step_without_eleventh_slot(self):
        parent, parent_claim, request = self.start_executor("parent")
        for number in range(9):
            self.start_executor("peer-" + str(number))
        step, = self.plan(parent)
        self.store.set_resources(step["id"], ["fixture:field:room-nights"])
        claimed = self.claim_step(parent, step)
        self.assertIsNotNone(claimed)
        self.assertEqual("YonCode", claimed["worker"])
        self.assertEqual(10, self.occupied())
        self.assertEqual([], self.slots(step["id"]))
        self.store.checkpoint(step["id"], claimed["claim_token"], {"inspected": True})
        done = self.store.complete(step["id"], claimed["claim_token"], self.evidence())
        self.assertEqual("completed", done["state"])
        self.assertEqual(10, self.occupied())
        with self.store.tx() as con:
            receipt = json.loads(con.execute(
                "SELECT data FROM events WHERE item_id=? AND action='claimed' ORDER BY seq DESC LIMIT 1",
                (step["id"],)).fetchone()[0])
            self.assertEqual("YonCode", receipt["worker"])
            self.assertIn(request["id"], json.dumps(receipt["execution_owner"]))
            self.assertNotIn(parent_claim["claim_token"], json.dumps(receipt))
            self.assertEqual(1, con.execute(
                "SELECT COUNT(*) FROM item_resources WHERE item_id=?", (step["id"],)).fetchone()[0])

    def test_dsh_step_entry_point_uses_parent_executor_at_full_capacity(self):
        parent, _, _ = self.start_executor("parent")
        with self.store.tx() as con:
            capacity.set_limit(con, 1)
        scope = {"queue": parent["task_id"]}
        planning.action(self.store, scope, "plan", {
            "item_id": parent["id"], "operation": "set", "change_id": "create-plan",
            "expected_revision": 0, "steps": [{"key": "inspect", "title": "Inspect original"}],
        })
        claim = planning.action(self.store, scope, "step", {
            "item_id": parent["id"], "operation": "claim", "key": "inspect", "worker": "YonCode",
        })["claim"]
        self.assertIsNotNone(claim)
        self.assertEqual("YonCode", claim["worker"])
        self.assertEqual([], self.slots(claim["id"]))
        done = planning.action(self.store, scope, "step", {
            "item_id": parent["id"], "operation": "complete", "key": "inspect",
            "claim_token": claim["claim_token"], "evidence": self.evidence(),
        })
        self.assertEqual("completed", done["state"])
        self.assertEqual(1, self.occupied())

    def test_manual_supervisor_plan_claim_remains_available_without_provider_parent(self):
        parent = self.item("manual-delivery")
        step, = self.plan(parent)
        claimed = self.claim_step(parent, step, worker="independent reviewer")
        self.assertIsNotNone(claimed)
        self.assertEqual("independent reviewer", claimed["worker"])
        self.store.complete(step["id"], claimed["claim_token"], self.evidence())
        self.assertEqual(0, self.occupied())

    def test_yoncode_plan_claim_without_a_provider_parent_is_not_a_new_reservation(self):
        parent = self.item("unstarted-parent")
        step, = self.plan(parent)
        self.assert_rejected(lambda: self.claim_step(parent, step))
        self.assertEqual("pending", self.current(step["id"])["state"])
        self.assertEqual([], self.slots(step["id"]))
        self.assertEqual(0, self.occupied())

    def test_eleventh_independent_launch_is_still_rejected_for_any_worker_name(self):
        parent, _, _ = self.start_executor("parent")
        for number in range(9):
            self.start_executor("peer-" + str(number))
        step, = self.plan(parent)
        self.assertIsNotNone(self.claim_step(parent, step))
        extra = self.item("eleventh")
        try:
            claim = self.store.claim(extra["task_id"], "DSH / YonCode", item_key=extra["key"])
        except sqlite3.IntegrityError as error:
            self.assertTrue(capacity.is_capacity_error(error))
        else:
            self.assertIsNone(claim)
        generic = self.store.claim(extra["task_id"], "ordinary launcher", item_key=extra["key"])
        self.assertIsNotNone(generic)
        self.assert_rejected(lambda: self.store.attempt_start(
            extra["id"], generic["claim_token"], "yoncode"))
        self.assertEqual(10, self.occupied())

    def test_bound_internal_step_cannot_launch_any_provider_even_with_spare_capacity(self):
        parent, _, _ = self.start_executor("parent")
        step, = self.plan(parent)
        claimed = self.claim_step(parent, step)
        for provider in ("yoncode", "codex", "fixture"):
            with self.subTest(provider=provider):
                self.assert_rejected(lambda: self.store.attempt_start(
                    step["id"], claimed["claim_token"], provider))
        with self.store.tx() as con:
            self.assertEqual(0, con.execute(
                "SELECT COUNT(*) FROM attempts WHERE item_id=?", (step["id"],)).fetchone()[0])
        self.assertEqual([], self.slots(step["id"]))
        self.assertEqual(1, self.occupied())

    def test_direct_sql_provider_insert_cannot_bypass_internal_step_binding(self):
        parent, _, _ = self.start_executor("parent")
        step, = self.plan(parent)
        claimed = self.claim_step(parent, step)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.tx() as con:
                con.execute("""INSERT INTO attempts
                    (id,task_id,item_id,claim_token,generation,provider,status,started)
                    VALUES(?,?,?,?,?,'yoncode','running',?)""",
                    (str(uuid.uuid4()), step["task_id"], step["id"], claimed["claim_token"],
                     claimed["attempt"], time.time()))
        self.assertEqual(1, self.occupied())

    def test_nonlive_parent_cannot_supply_an_internal_step_claim(self):
        for scenario in ("lease_expired", "claim_abandoned", "executor_ended",
                         "attempt_claim_mismatch", "generation_changed"):
            with self.subTest(scenario=scenario):
                parent, claimed, request = self.start_executor(scenario)
                step, = self.plan(parent)
                if scenario == "lease_expired":
                    with self.store.tx() as con:
                        con.execute("UPDATE items SET lease_until=? WHERE id=?",
                                    (time.time() - 1, parent["id"]))
                elif scenario == "claim_abandoned":
                    self.store.abandon(parent["id"], claimed["claim_token"], "Fixture parent stopped")
                elif scenario == "executor_ended":
                    self.finish_executor(request)
                elif scenario == "attempt_claim_mismatch":
                    with self.store.tx() as con:
                        con.execute("UPDATE attempts SET claim_token=? WHERE id=?",
                                    ("different-claim", request["id"]))
                else:
                    with self.store.tx() as con:
                        con.execute("UPDATE items SET attempt=attempt+1 WHERE id=?", (parent["id"],))
                before = self.occupied()
                self.assert_rejected(lambda: self.claim_step(parent, step))
                self.assertEqual("pending", self.current(step["id"])["state"])
                self.assertEqual([], self.slots(step["id"]))
                self.assertEqual(before, self.occupied())

    def test_unrelated_parent_cannot_claim_another_delivery_plan(self):
        parent, _, _ = self.start_executor("parent")
        other, _, _ = self.start_executor("other-parent")
        step, = self.plan(parent)
        self.assert_rejected(lambda: self.claim_step(other, step))
        self.assertEqual("pending", self.current(step["id"])["state"])
        self.assertEqual([], self.slots(step["id"]))

    def test_parent_exit_fences_existing_child_checkpoint_completion_and_launch(self):
        parent, _, request = self.start_executor("parent")
        step, = self.plan(parent)
        claimed = self.claim_step(parent, step)
        self.finish_executor(request)
        self.assert_rejected(lambda: self.store.checkpoint(
            step["id"], claimed["claim_token"], {"late": True}))
        self.assert_rejected(lambda: self.store.complete(
            step["id"], claimed["claim_token"], self.evidence()))
        self.assert_rejected(lambda: self.store.attempt_start(
            step["id"], claimed["claim_token"], "yoncode"))
        self.assertEqual(0, self.occupied())
        self.assertEqual([], self.slots(step["id"]))

    def test_repeated_completion_failed_step_and_retry_do_not_leak_capacity(self):
        parent, _, _ = self.start_executor("parent")
        done_step, deferred_step, uncertain_step = self.plan(parent, ("done", "deferred", "uncertain"))
        done = self.claim_step(parent, done_step)
        self.store.complete(done_step["id"], done["claim_token"], self.evidence())
        self.assert_rejected(lambda: self.store.complete(done_step["id"], done["claim_token"], self.evidence()))
        first = self.claim_step(parent, deferred_step)
        self.store.defer(deferred_step["id"], first["claim_token"], {"observed": "retryable"},
                         "An internal check will be retried")
        second = self.claim_step(parent, deferred_step)
        self.assertEqual(first["attempt"] + 1, second["attempt"])
        self.store.complete(deferred_step["id"], second["claim_token"], self.evidence())
        uncertain = self.claim_step(parent, uncertain_step)
        self.store.abandon(uncertain_step["id"], uncertain["claim_token"], "Internal read result was lost")
        self.assertEqual("needs_verification", self.current(uncertain_step["id"])["state"])
        for step in (done_step, deferred_step, uncertain_step):
            self.assertEqual([], self.slots(step["id"]))
        self.assertEqual(1, self.occupied())

    def test_business_completion_does_not_release_a_real_independent_child_executor(self):
        parent, _, _ = self.start_executor("parent")
        child, = self.plan(parent, legacy=True)
        _, claimed, request = self.start_executor("independent-child", item=child)
        self.link_plan(parent, child["task_id"])
        self.assertEqual(2, self.occupied())
        self.store.complete(child["id"], claimed["claim_token"], self.evidence())
        with self.store.tx() as con:
            self.assertFalse(capacity.cancel_unstarted(
                con, child["id"], claimed["attempt"], claimed["claim_token"],
                "Business completion cannot prove this real executor ended"))
        self.assertEqual(2, self.occupied())
        self.assertEqual("running", self.slots(child["id"])[0]["state"])
        self.finish_executor(request)
        self.assertEqual(1, self.occupied())

    def test_failed_claim_transaction_rolls_back_internal_binding_and_child_state(self):
        parent, _, _ = self.start_executor("parent")
        step, = self.plan(parent)
        with self.store.tx() as con:
            capacity.set_limit(con, 1)
        original_event = self.store.event
        for failure_stage in ("capture_inputs", "claimed_event"):
            with self.subTest(failure_stage=failure_stage):
                reached = []

                def fail_after_transition(con, item_id, token):
                    reached.append(True)
                    self.assertEqual("running", con.execute(
                        "SELECT state FROM items WHERE id=?", (item_id,)).fetchone()[0])
                    self.assertEqual(1, con.execute(
                        "SELECT COUNT(*) FROM provider_internal_steps WHERE item_id=? AND claim_token=?",
                        (item_id, token)).fetchone()[0])
                    raise RuntimeError("fixture claim transaction failure")

                def fail_after_receipt(con, task_id, item_id, action, data):
                    result = original_event(con, task_id, item_id, action, data)
                    if item_id == step["id"] and action == "claimed":
                        reached.append(True)
                        self.assertIn("execution_owner", data)
                        self.assertEqual(1, con.execute(
                            "SELECT COUNT(*) FROM events WHERE item_id=? AND action='claimed'",
                            (item_id,)).fetchone()[0])
                        raise RuntimeError("fixture claim transaction failure")
                    return result

                method = "_capture_inputs" if failure_stage == "capture_inputs" else "event"
                fail = fail_after_transition if failure_stage == "capture_inputs" else fail_after_receipt
                with patch.object(self.store, method, side_effect=fail):
                    with self.assertRaisesRegex(RuntimeError, "fixture claim transaction failure"):
                        self.claim_step(parent, step)
                self.assertEqual([True], reached)
                current = self.current(step["id"])
                self.assertEqual("pending", current["state"])
                self.assertEqual(0, current["attempt"])
                self.assertIsNone(current["claim_token"])
                with self.store.tx() as con:
                    self.assertEqual(0, con.execute(
                        "SELECT COUNT(*) FROM provider_internal_steps WHERE item_id=?", (step["id"],)).fetchone()[0])
                    self.assertEqual(0, con.execute(
                        "SELECT COUNT(*) FROM events WHERE item_id=? AND action='claimed'", (step["id"],)).fetchone()[0])
                self.assertEqual([], self.slots(step["id"]))
                self.assertEqual(1, self.occupied())
        self.assertIsNotNone(self.claim_step(parent, step))
        self.assertEqual(1, self.occupied())

    def test_reopen_upgrades_v1_claim_triggers_without_releasing_historical_ghost(self):
        parent, _, _ = self.start_executor("parent")
        for number in range(8):
            self.start_executor("peer-" + str(number))
        ghost, step = self.plan(parent, ("legacy-ghost", "new-internal"), legacy=True)
        old_claim = self.store.claim(ghost["task_id"], "YonCode", item_key=ghost["key"])
        self.store.complete(ghost["id"], old_claim["claim_token"], self.evidence())
        self.link_plan(parent, ghost["task_id"])
        ghost_before = self.slots(ghost["id"])[0]
        self.assertEqual("reserved", ghost_before["state"])
        self.assertIsNone(ghost_before["request_id"])
        self.assertEqual(10, self.occupied())

        # Exact v1 claim predicates: they reserve for every YonCode-labelled claim,
        # with no knowledge of the new parent-executor binding table.
        claim = """NEW.state='running' AND instr(lower(COALESCE(NEW.worker,'')),'yoncode')>0
            AND (OLD.state<>'running' OR OLD.attempt<>NEW.attempt
                 OR OLD.claim_token IS NOT NEW.claim_token)"""
        exact = """provider='yoncode' AND item_id=NEW.id AND generation=NEW.attempt
            AND claim_token=NEW.claim_token AND state<>'released'"""
        with self.store.tx() as con:
            con.execute("DELETE FROM provider_capacity_migrations WHERE version='internal-plan-steps-v1'")
            for name in ("yoncode_capacity_claim_guard", "yoncode_capacity_claim_reserve"):
                con.execute("DROP TRIGGER " + name)
            con.execute(f"""CREATE TRIGGER yoncode_capacity_claim_guard
                BEFORE UPDATE OF state,attempt,worker,claim_token ON items WHEN {claim}
                BEGIN
                  SELECT CASE WHEN NEW.claim_token IS NULL OR NEW.attempt<1
                    THEN RAISE(ABORT,'YonCode capacity requires a current generation and claim token') END;
                  SELECT CASE WHEN EXISTS(SELECT 1 FROM provider_slots
                    WHERE provider='yoncode' AND item_id=NEW.id AND generation=NEW.attempt)
                    AND NOT EXISTS(SELECT 1 FROM provider_slots WHERE {exact})
                    THEN RAISE(ABORT,'YonCode capacity claim identity changed') END;
                  SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM provider_slots WHERE {exact})
                    AND (SELECT COUNT(*) FROM provider_slots WHERE provider='yoncode' AND state<>'released')
                        >= (SELECT max_active FROM provider_limits WHERE provider='yoncode')
                    THEN RAISE(ABORT,'YonCode capacity is full') END;
                END""")
            con.execute(f"""CREATE TRIGGER yoncode_capacity_claim_reserve
                AFTER UPDATE OF state,attempt,worker,claim_token ON items WHEN {claim}
                BEGIN
                  INSERT OR IGNORE INTO provider_slots
                    (provider,item_id,generation,claim_token,state,reserved_at)
                  VALUES('yoncode',NEW.id,NEW.attempt,NEW.claim_token,'reserved',
                    (julianday('now')-2440587.5)*86400.0);
                END""")
            self.assertEqual(0, con.execute(
                "SELECT COUNT(*) FROM attempts WHERE item_id=?", (ghost["id"],)).fetchone()[0])
            con.execute('PRAGMA user_version=0')

        self.store = Store.bootstrap(self.store.db)
        with self.store.tx() as con:
            self.assertEqual(1, con.execute(
                "SELECT COUNT(*) FROM provider_capacity_migrations WHERE version='internal-plan-steps-v1'").fetchone()[0])
            for name in ("yoncode_capacity_claim_guard", "yoncode_capacity_claim_reserve"):
                self.assertIn("provider_internal_steps", con.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()[0])
        self.assertEqual(ghost_before, self.slots(ghost["id"])[0])
        self.assertEqual(10, self.occupied())
        self.assertIsNotNone(self.claim_step(parent, step))
        self.assertEqual([], self.slots(step["id"]))
        self.assertEqual(ghost_before, self.slots(ghost["id"])[0])
        self.assertEqual(10, self.occupied())

    def test_parent_host_renewals_keep_a_live_internal_step_usable(self):
        for renewal in ("heartbeat", "checkpoint"):
            with self.subTest(renewal=renewal):
                parent, owner, _ = self.start_executor("parent-" + renewal)
                step, = self.plan(parent)
                child = self.claim_step(parent, step)
                before = time.time()
                with self.store.tx() as con:
                    con.execute("UPDATE items SET lease_until=? WHERE id=?", (before + 20, parent["id"]))
                    con.execute("UPDATE items SET lease_until=? WHERE id=?", (before + 10, step["id"]))
                if renewal == "heartbeat":
                    self.store.heartbeat(parent["id"], owner["claim_token"], lease_seconds=240)
                else:
                    self.store.checkpoint(parent["id"], owner["claim_token"], {"host_progress": True},
                                          lease_seconds=240)
                self.assertEqual(self.current(parent["id"])["lease_until"],
                                 self.current(step["id"])["lease_until"])
                # The host has renewed beyond the old child expiry; no model
                # checkpoint was necessary to keep the internal work usable.
                with patch("runtime.time.time", return_value=before + 11):
                    result = self.store.checkpoint(step["id"], child["claim_token"],
                                                   {"continued_after_old_expiry": True}, lease_seconds=60)
                self.assertEqual("running", result["state"])

    def test_parent_renewal_does_not_revive_completed_expired_or_new_generation_steps(self):
        parent, owner, _ = self.start_executor("parent")
        live, completed, expired, replaced = self.plan(parent, ("live", "completed", "expired", "replaced"))
        claims = {step["id"]: self.claim_step(parent, step) for step in (live, completed, expired, replaced)}
        self.store.complete(completed["id"], claims[completed["id"]]["claim_token"], self.evidence())
        self.store.defer(replaced["id"], claims[replaced["id"]]["claim_token"], {}, "Fixture new owner")
        # Pre-upgrade detached reviewer: its lease must not follow today's executor.
        with self.store.tx() as con:
            replacement = self.store._claim_locked(con, replaced["task_id"], "independent reviewer",
                                                   300, item_key=replaced["key"], checklist=True)
        self.assertEqual(claims[replaced["id"]]["attempt"] + 1, replacement["attempt"])
        before = time.time()
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (before + 20, live["id"]))
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (before - 1, expired["id"]))
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (before + 30, replaced["id"]))
        expired_before = self.current(expired["id"])["lease_until"]
        replaced_before = self.current(replaced["id"])["lease_until"]
        self.store.heartbeat(parent["id"], owner["claim_token"], lease_seconds=240)
        self.assertEqual(self.current(parent["id"])["lease_until"], self.current(live["id"])["lease_until"])
        self.assertEqual("completed", self.current(completed["id"])["state"])
        self.assertIsNone(self.current(completed["id"])["lease_until"])
        self.assertEqual(expired_before, self.current(expired["id"])["lease_until"])
        self.assertEqual(replaced_before, self.current(replaced["id"])["lease_until"])
        self.assertEqual(replacement["claim_token"], self.current(replaced["id"])["claim_token"])

    def test_child_heartbeat_and_checkpoint_cannot_outlive_the_parent_lease(self):
        parent, _, _ = self.start_executor("parent")
        step, = self.plan(parent)
        child = self.claim_step(parent, step)
        parent_deadline = time.time() + 45
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (parent_deadline, parent["id"]))
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (parent_deadline - 10, step["id"]))
        self.store.heartbeat(step["id"], child["claim_token"], lease_seconds=3600)
        self.assertEqual(parent_deadline, self.current(step["id"])["lease_until"])
        self.store.checkpoint(step["id"], child["claim_token"], {"progress": True}, lease_seconds=3600)
        self.assertEqual(parent_deadline, self.current(step["id"])["lease_until"])
        self.assertEqual(parent_deadline, self.current(parent["id"])["lease_until"])

    def test_old_host_sql_parent_lease_update_renews_only_live_internal_steps(self):
        parent, _, _ = self.start_executor("parent")
        live, expired, completed = self.plan(parent, ("live", "expired", "completed"))
        claims = {step["id"]: self.claim_step(parent, step) for step in (live, expired, completed)}
        self.store.complete(completed["id"], claims[completed["id"]]["claim_token"], self.evidence())
        before = time.time()
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (before + 20, parent["id"]))
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (before + 10, live["id"]))
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (before - 1, expired["id"]))
        deadline = before + 240
        with self.store.tx() as con:
            # A resident old dispatcher performs only its existing UPDATE;
            # it has not imported the new Python heartbeat implementation.
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (deadline, parent["id"]))
        self.assertEqual(deadline, self.current(parent["id"])["lease_until"])
        self.assertEqual(deadline, self.current(live["id"])["lease_until"])
        self.assertEqual(before - 1, self.current(expired["id"])["lease_until"])
        self.assertEqual("completed", self.current(completed["id"])["state"])
        self.assertIsNone(self.current(completed["id"])["lease_until"])
        self.assertEqual(1, self.occupied())


if __name__ == "__main__":
    unittest.main()
