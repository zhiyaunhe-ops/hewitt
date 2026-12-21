"""Resume interrupted work without exposing its resources to another writer.

The fixtures use a temporary SQLite ledger and real local provider artifacts.  No
business endpoint or live task is accessed.
"""
import concurrent.futures
from contextlib import closing
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime


class HeldResourceResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = runtime.Store(self.root / "ledger.sqlite3")
        self.task_id = self.store.create_task("Interrupted save", "save and reopen the original document")["id"]

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def evidence():
        return {"summary": "test fixture readback", "source": "isolated fixture",
                "expected": {"saved": True}, "observed": {"saved": True}}

    def add(self, key="c04", **kwargs):
        return self.store.add_item(self.task_id, key, key, **kwargs)

    def current(self, item_id):
        with closing(sqlite3.connect(self.store.db)) as con, con:
            con.row_factory = sqlite3.Row
            return dict(con.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone())

    def resources(self, item_id):
        with closing(sqlite3.connect(self.store.db)) as con, con:
            return con.execute("SELECT resource FROM item_resources WHERE item_id=? ORDER BY resource",
                               (item_id,)).fetchall()

    def uncertain(self, key="c04", *, item=None, run_status="failed", returncode=1,
                  checkpoint=True, abandon=True, attempt_record=True, validator=None):
        item = item or self.add(key)
        self.store.set_resources(item["id"], ["template:" + key])
        if validator:
            self.store.set_validator(item["id"], validator)
        claim = self.store.claim(self.task_id, "old-worker", lease_seconds=60,
                                 session_id="old-session:" + key, item_key=item["key"])
        self.assertIsNotNone(claim)
        if checkpoint:
            self.store.checkpoint(item["id"], claim["claim_token"],
                                  {"document_pk": "isolated-original-42", "template_revision": "v1",
                                   "phase": "save_failed"}, lease_seconds=60)
        attempt = directory = None
        if attempt_record:
            attempt = self.store.attempt_start(item["id"], claim["claim_token"], "fixture")
            directory = self.root / ("attempt-" + attempt["id"])
            directory.mkdir()
            self.store.attempt_event(attempt["id"], {"artifact_dir": str(directory)})
            (directory / "run.json").write_text(json.dumps({
                "request_id": attempt["id"], "status": run_status,
                "process_id": None if run_status == "not_started" else 12345,
                "returncode": returncode, "retryable": run_status == "not_started",
            }), encoding="utf-8")
        if abandon:
            self.store.abandon(item["id"], claim["claim_token"], "save response needs recovery")
        return item, claim, attempt, directory

    def resume(self, item, claim, **overrides):
        args = {"item_id": item["id"], "worker": "recovery-worker",
                "note": "Inspect the original document before continuing its save",
                "expected_attempt": claim["attempt"], "lease_seconds": 90,
                "session_id": "new-session:" + item["key"]}
        args.update(overrides)
        return self.store.resume_item(**args)

    def assert_rejected(self, item, call):
        before, resources = self.current(item["id"]), self.resources(item["id"])
        with self.assertRaises(runtime.TaskError):
            call()
        self.assertEqual(before, self.current(item["id"]), "a rejected recovery must preserve the item")
        self.assertEqual(resources, self.resources(item["id"]), "a rejected recovery must retain its resources")

    def test_original_item_keeps_resources_and_requires_business_acceptance_after_resume(self):
        self.store.configure_task(self.task_id, enabled=True, max_turns=4, max_seconds=60)
        output = self.root / "document.json"
        output.write_text('{"saved": false}', encoding="utf-8")
        item, old, attempt, _ = self.uncertain(validator={
            "type": "json_file", "path": str(output), "json_path": "saved", "expected": True})
        successor = self.add("waiting-writer")
        self.store.set_resources(successor["id"], ["template:c04"])
        before, resources = self.current(item["id"]), self.resources(item["id"])
        competing = self.store.claim(self.task_id, "competitor", item_key=successor["key"])
        self.assertEqual(successor["id"], competing["id"])

        resumed = self.resume(item, old)

        self.assertEqual(item["id"], resumed["id"])
        self.assertEqual("running", resumed["state"])
        self.assertEqual(old["attempt"] + 1, resumed["attempt"])
        self.assertNotEqual(old["claim_token"], resumed["claim_token"])
        self.assertGreater(resumed["lease_until"], time.time())
        self.assertEqual(json.loads(before["checkpoint"]), resumed["checkpoint"])
        self.assertEqual(before["evidence"], resumed["evidence"])
        self.assertEqual(resources, self.resources(item["id"]))
        self.assertEqual(item["id"], resumed["claim_receipt"]["item_id"])
        receipt = resumed["recovery_receipt"]
        self.assertEqual(item["id"], receipt["item_id"])
        self.assertEqual(attempt["id"], receipt["request_id"])
        self.assertIn(receipt["id"], {r["id"] for r in self.store.recovery_status(self.task_id)["receipts"]})
        self.assertEqual(1, len(self.store.list_attempts(self.task_id)), "resume must not invoke a provider")
        with closing(sqlite3.connect(self.store.db)) as con, con:
            self.assertEqual(3, con.execute("SELECT used_turns FROM automation WHERE task_id=?",
                                          (self.task_id,)).fetchone()[0])
            self.assertEqual(resumed["claim_token"], con.execute(
                "SELECT claim_token FROM claim_inputs WHERE item_id=?", (item["id"],)).fetchone()[0])
        self.assertIsNone(self.store.claim(self.task_id, "competitor", item_key=successor["key"]),
                          "the same item cannot be claimed while already owned")
        with self.assertRaisesRegex(runtime.TaskError, "Independent business verification failed"):
            self.store.complete(item["id"], resumed["claim_token"], self.evidence())
        self.assertEqual("running", self.current(item["id"])["state"])
        output.write_text('{"saved": true}', encoding="utf-8")
        self.store.complete(item["id"], resumed["claim_token"], self.evidence())
        self.assertEqual("running", self.current(successor["id"])["state"])

    def test_old_claim_and_request_cannot_write_into_the_new_owner(self):
        item, old, attempt, _ = self.uncertain()
        resumed = self.resume(item, old)
        before = self.current(item["id"])
        for action in (
            lambda: self.store.checkpoint(item["id"], old["claim_token"], {"late": True}),
            lambda: self.store.heartbeat(item["id"], old["claim_token"]),
            lambda: self.store.complete(item["id"], old["claim_token"], self.evidence()),
            lambda: self.store.attempt_event(attempt["id"], {"artifact_dir": "late-writer"}),
        ):
            with self.subTest(action=action):
                with self.assertRaises(runtime.TaskError):
                    action()
                self.assertEqual(before, self.current(item["id"]))
        # Late settlement of old attempt metadata may be a no-op.  It must never
        # alter the new item's lease, state, checkpoint, or evidence.
        try:
            self.store.attempt_finish(attempt["id"], "done", {"late": True})
        except runtime.TaskError:
            pass
        self.assertEqual(before, self.current(item["id"]))
        self.store.checkpoint(item["id"], resumed["claim_token"], {"phase": "inspected_original"})
        self.assertEqual({"phase": "inspected_original"}, json.loads(self.current(item["id"])["checkpoint"]))

    def test_two_recoverers_and_competing_writer_cannot_claim_the_same_resource(self):
        item, old, _, _ = self.uncertain()
        competitor = self.add("competing-writer")
        self.store.set_resources(competitor["id"], ["template:c04"])
        stores = [runtime.Store(self.store.db) for _ in range(3)]
        gate = threading.Barrier(4)

        def recover(index):
            gate.wait(timeout=5)
            try:
                return stores[index].resume_item(item["id"], "recovery-" + str(index), "inspect first",
                                                  old["attempt"], session_id="new-" + str(index))
            except runtime.TaskError as error:
                return error

        def compete():
            gate.wait(timeout=5)
            return stores[2].claim(self.task_id, "competitor", item_key=competitor["key"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(recover, 0), pool.submit(recover, 1), pool.submit(compete)]
            gate.wait(timeout=5)
            first, second, rival = [future.result(timeout=10) for future in futures]
        winners = [result for result in (first, second) if isinstance(result, dict)]
        self.assertEqual(1, len(winners), (first, second))
        self.assertEqual(competitor["id"], rival["id"])
        self.assertEqual(old["attempt"] + 1, self.current(item["id"])["attempt"])
        self.assertEqual(winners[0]["claim_token"], self.current(item["id"])["claim_token"])
        self.assertEqual("running", self.current(competitor["id"])["state"])

    def test_running_owner_with_valid_lease_is_not_taken_over(self):
        item, claim, _, _ = self.uncertain(abandon=False)
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_expired_lease_can_resume_only_after_recorded_provider_exit(self):
        item, claim, _, _ = self.uncertain(abandon=False)
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?", (time.time() - 1, item["id"]))
        resumed = self.resume(item, claim)
        self.assertEqual("running", resumed["state"])
        self.assertNotEqual(claim["claim_token"], resumed["claim_token"])

    def test_paused_task_cannot_be_resumed(self):
        item, claim, _, _ = self.uncertain()
        self.store.pause_task(self.task_id)
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_completed_item_is_not_revived(self):
        item, claim, _, _ = self.uncertain(abandon=False)
        self.store.complete(item["id"], claim["claim_token"], self.evidence())
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_superseded_and_obsolete_items_are_not_revived(self):
        self.store.set_plan(self.task_id, "original", [
            {"key": "c04", "title": "Old approach", "input_keys": []}])
        item = self.store.get_task(self.task_id)["items"][0]
        item, claim, _, _ = self.uncertain(item=item)
        self.store.set_plan(self.task_id, "replacement", [
            {"key": "c04", "title": "Replacement approach", "input_keys": []}], expected_plan_revision=1)
        self.assertEqual("needs_verification", self.current(item["id"])["state"])
        self.assert_rejected(item, lambda: self.resume(item, claim))
        self.store.resolve(item["id"], "retry", "obsolete work has been replaced")
        self.assertEqual("superseded", self.current(item["id"])["state"])
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_stale_expected_attempt_does_not_change_the_held_item(self):
        item, claim, _, _ = self.uncertain()
        self.assert_rejected(item, lambda: self.resume(item, claim, expected_attempt=claim["attempt"] + 1))

    def test_exhausted_budget_does_not_release_the_held_resource(self):
        self.store.configure_task(self.task_id, enabled=True, max_turns=1, max_seconds=60)
        item, claim, _, _ = self.uncertain()
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_missing_checkpoint_does_not_gate_exact_terminal_recovery(self):
        self.store.configure_task(self.task_id, enabled=True, max_turns=3, max_seconds=60, checkpoint_every=1)
        item, claim, _, _ = self.uncertain(checkpoint=False)
        resumed = self.resume(item, claim)
        self.assertEqual(item["id"], resumed["id"])
        self.assertEqual(claim["attempt"] + 1, resumed["attempt"])
        self.assertEqual({}, resumed["checkpoint"])
        self.assertEqual("running", self.current(item["id"])["state"])

    def test_recovery_backoff_is_not_bypassed(self):
        item, claim, _, _ = self.uncertain()
        self.store.set_recovery_policy(item["id"], max_retries=2, backoff_seconds=60)
        with self.store.tx() as con:
            con.execute("UPDATE item_recovery SET next_retry_at=? WHERE item_id=?",
                        (time.time() + 60, item["id"]))
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_failed_claim_admission_rolls_back_the_temporary_transition(self):
        item, claim, _, _ = self.uncertain()
        competitor = self.add("blocked-competitor")
        self.store.set_resources(competitor["id"], ["template:c04"])
        with patch.object(self.store, "_claim_locked", return_value=None):
            self.assert_rejected(item, lambda: self.resume(item, claim))
        self.assertEqual("needs_verification", self.current(item["id"])["state"])
        self.assertEqual(competitor["id"], self.store.claim(self.task_id, "competitor", item_key=competitor["key"])["id"])
        self.assertEqual([], self.store.recovery_status(self.task_id)["receipts"])

    def test_dependency_must_still_be_completed(self):
        prerequisite = self.add("prerequisite")
        prerequisite_claim = self.store.claim(self.task_id, "prepare", item_key=prerequisite["key"])
        self.store.complete(prerequisite["id"], prerequisite_claim["claim_token"], self.evidence())
        item = self.add(depends_on=[prerequisite["id"]])
        item, claim, _, _ = self.uncertain(item=item)
        # Model a previously credited prerequisite that has been withdrawn in
        # the durable ledger; resumption must re-evaluate the current state.
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='needs_verification' WHERE id=?", (prerequisite["id"],))
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_conflicting_uncertain_resource_owner_is_not_ignored(self):
        item, claim, _, _ = self.uncertain()
        other = self.add("other-uncertain-owner")
        self.store.set_resources(other["id"], ["template:c04"])
        # Imported/legacy ledgers may contain more than one unresolved holder.
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='needs_verification' WHERE id=?", (other["id"],))
        self.assertEqual(item["id"], self.resume(item, claim)["id"])
        self.assertEqual("needs_verification", self.current(other["id"])["state"])

    def test_session_cannot_already_own_another_live_item(self):
        item, claim, _, _ = self.uncertain()
        other = self.add("other-session-work")
        self.store.claim(self.task_id, "other-worker", session_id="occupied-session", item_key=other["key"])
        self.assert_rejected(item, lambda: self.resume(item, claim, session_id="occupied-session"))

    def test_old_nonempty_session_identity_cannot_be_reused(self):
        item, claim, _, _ = self.uncertain()
        self.assert_rejected(item, lambda: self.resume(item, claim, session_id=claim["session_id"]))

    def test_missing_attempt_or_unknown_process_exit_keeps_recovery_blocked(self):
        for key, kwargs in (("no-attempt", {"attempt_record": False}),
                            ("still-running", {"run_status": "running", "returncode": None}),
                            ("missing-returncode", {"returncode": None}),
                            ("boolean-returncode", {"returncode": True})):
            with self.subTest(case=key):
                item, claim, _, _ = self.uncertain(key, **kwargs)
                self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_result_file_alone_does_not_prove_the_old_process_exited(self):
        item, claim, attempt, directory = self.uncertain(run_status="running", returncode=None)
        (directory / "result.json").write_text(json.dumps({
            "decision": "done", "checkpoint": {}, "evidence": self.evidence()}), encoding="utf-8")
        # The existing generic inspector considers a saved outcome terminal.
        # Writer handoff requires the stricter run.json process-exit evidence.
        self.assertTrue(self.store.inspect_attempt(attempt["id"])["execution_terminal"])
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_browser_work_cannot_resume_from_local_provider_exit_while_recorder_is_running(self):
        run_id = "00000000-0000-4000-8000-000000000042"
        bridge_url = "http://127.0.0.1:9342"
        item = self.add("browser-save", kind="browser", payload={"bridge_url": bridge_url})
        item, claim, attempt, _ = self.uncertain("browser-save", item=item, abandon=False)
        self.store.checkpoint(item["id"], claim["claim_token"],
                              {"bridge_url": bridge_url, "memory_run_id": run_id,
                               "phase": "remote_save_still_pending"})
        self.store.abandon(item["id"], claim["claim_token"], "local process exited before remote save finished")
        successor = self.add("another-browser-writer")
        self.store.set_resources(successor["id"], ["template:browser-save"])
        self.assertTrue(self.store.inspect_attempt(attempt["id"])["execution_terminal"],
                        "the local subprocess really has terminal artifact evidence")
        recorder = {"type": "recorder", "passed": False, "memory_run_id": run_id,
                    "source": bridge_url + "/memory/runs/" + run_id,
                    "observed": {"memoryRunId": run_id, "status": "running",
                                 "pendingCommands": [{"id": "save-original-document"}],
                                 "feedbackRequired": True}}
        with patch.object(self.store, "_check_recorder", return_value=recorder):
            self.assertFalse(self.store.verify_item(item["id"])["verified"])
            self.assert_rejected(item, lambda: self.resume(item, claim))
        self.assertEqual(successor["id"], self.store.claim(self.task_id, "other-browser", item_key=successor["key"])["id"])

    def test_browser_kind_is_outside_manual_resume_even_without_a_recorder_locator(self):
        item = self.add("browser-without-locator", kind="browser")
        item, claim, attempt, _ = self.uncertain("browser-without-locator", item=item)
        self.assertTrue(self.store.inspect_attempt(attempt["id"])["execution_terminal"])
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_run_artifact_must_belong_to_this_provider_request(self):
        item, claim, _, directory = self.uncertain()
        path = directory / "run.json"
        run = json.loads(path.read_text(encoding="utf-8"))
        run["request_id"] = "a-different-provider-request"
        path.write_text(json.dumps(run), encoding="utf-8")
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_never_started_attempt_uses_existing_recovery_instead(self):
        item, claim, _, _ = self.uncertain(run_status="not_started", returncode=None)
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_saved_nonfinal_outcomes_are_not_overridden_by_resume(self):
        for decision in ("continue", "wait", "blocked"):
            with self.subTest(decision=decision):
                item, claim, _, directory = self.uncertain("saved-" + decision)
                result = {"decision": decision, "checkpoint": {"already": decision}, "note": "persisted decision"}
                if decision == "wait":
                    result["wait_for"] = "dependency-ready"
                (directory / "result.json").write_text(json.dumps(result), encoding="utf-8")
                self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_resume_rejects_a_malformed_persisted_result(self):
        item, claim, _, directory = self.uncertain("malformed-result")
        (directory / "result.json").write_text("{not-json", encoding="utf-8")
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_attempt_locator_changed_during_inspection_rejects_stale_proof(self):
        item, claim, attempt, _ = self.uncertain()
        inspect = self.store._inspect_attempt_row

        def replaced_locator(row):
            observed = inspect(row)
            with self.store.tx() as con:
                con.execute("UPDATE attempts SET detail=? WHERE id=?",
                            (json.dumps({"artifact_dir": str(self.root / "changed-artifact")}), attempt["id"]))
            return observed

        with patch.object(self.store, "_inspect_attempt_row", side_effect=replaced_locator):
            self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_generation_changed_during_inspection_rejects_stale_proof(self):
        item, claim, _, _ = self.uncertain()
        inspect = self.store._inspect_attempt_row

        def changed_generation(row):
            observed = inspect(row)
            with self.store.tx() as con:
                con.execute("UPDATE items SET attempt=attempt+1 WHERE id=?", (item["id"],))
            return observed

        with patch.object(self.store, "_inspect_attempt_row", side_effect=changed_generation):
            with self.assertRaises(runtime.TaskError):
                self.resume(item, claim)
        current = self.current(item["id"])
        self.assertEqual("needs_verification", current["state"])
        self.assertEqual(claim["attempt"] + 1, current["attempt"])
        self.assertIsNone(current["claim_token"])

    def test_inconclusive_workbook_readback_still_holds_recovery(self):
        unreadable = self.root / "not-a-readable-workbook"
        unreadable.mkdir()
        item, claim, _, _ = self.uncertain(validator={
            "type": "xlsx_range", "path": str(unreadable), "sheet": "Summary",
            "range": "A1", "expected": [[1]]})
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_verified_workbook_is_not_reexported_by_resume(self):
        # Reuse the suite's small real OOXML fixture, rather than mocking the
        # validator verdict that is supposed to protect an already-valid export.
        from test_xlsx_range_luna import workbook
        output = self.root / "verified.xlsx"
        workbook(output)
        item, claim, _, _ = self.uncertain(validator={
            "type": "xlsx_range", "path": str(output), "sheet": "Summary",
            "range": "B1", "expected": [[150]]})
        self.assertTrue(self.store.verify_item(item["id"])["verified"])
        self.assert_rejected(item, lambda: self.resume(item, claim))

    def test_action_is_available_through_the_shared_store_dispatcher(self):
        item, claim, _, _ = self.uncertain()
        result = self.store.call("resume_item", {"item_id": item["id"], "worker": "api-worker",
            "note": "continue the interrupted task", "expected_attempt": claim["attempt"],
            "session_id": "new-api-session"})
        self.assertEqual(item["id"], result["id"])
        self.assertEqual("running", result["state"])


if __name__ == "__main__":
    unittest.main()
