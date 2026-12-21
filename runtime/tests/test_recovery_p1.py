"""Independent verification and no-replay recovery regression tests."""
import hashlib
import json
import sys
import errno
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime
import daemon
from providers import CommandProvider


class RecoveryP1Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = runtime.Store(self.root / "state.sqlite3")
        self.task = self.store.create_task("Recovery test", "verify actual file state")
        self.task_id = self.task["id"]

    def tearDown(self):
        self.temp.cleanup()

    def add(self, key="work"):
        return self.store.add_item(self.task_id, key, key)

    def artifact_attempt(self, item, *, run_status="finished", retryable=False, process_id=123,
                         result=None, error=None, returncode=None):
        claimed = self.store.claim(self.task_id, "test-worker", lease_seconds=60)
        self.assertEqual(item["id"], claimed["id"])
        attempt = self.store.attempt_start(item["id"], claimed["claim_token"], "fixture")
        artifact_dir = self.root / f"artifact-{attempt['id']}"
        artifact_dir.mkdir()
        self.store.attempt_event(attempt["id"], {"artifact_dir": str(artifact_dir)})
        (artifact_dir / "run.json").write_text(json.dumps({
            "request_id": attempt["id"], "status": run_status,
            "process_id": process_id, "retryable": retryable, "error": error, "returncode": returncode,
        }), encoding="utf-8")
        if result is not None:
            (artifact_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        self.store.abandon(item["id"], claimed["claim_token"], "test simulated interrupted provider")
        return attempt, artifact_dir

    @staticmethod
    def done_result():
        return {"decision": "done", "checkpoint": {"phase": "provider-result"},
                "evidence": {"summary": "claim from provider is untrusted", "source": "provider",
                             "expected": {"value": 0}, "observed": {"value": 0}}}

    def test_validator_rejects_self_asserted_equality_when_file_disagrees(self):
        source = self.root / "actual.json"
        source.write_text('{"count": 2, "records": [{"id": 1}, {"id": 2}]}', encoding="utf-8")
        item = self.add()
        self.store.set_validator(item["id"], {"type": "json_file", "path": str(source),
                                                "json_path": "count", "expected": 3})
        claim = self.store.claim(self.task_id, "test-worker")
        with self.assertRaisesRegex(runtime.TaskError, "Independent business verification failed"):
            self.store.complete(item["id"], claim["claim_token"], {
                "summary": "self asserted", "source": "untrusted provider",
                "expected": {"count": 3}, "observed": {"count": 3}})
        verification = self.store.verify_item(item["id"])
        self.assertTrue(verification["configured"])
        self.assertFalse(verification["verified"])
        self.assertEqual(2, verification["evidence"]["checks"][0]["observed"])

    def test_json_file_validator_supports_typed_paths(self):
        source = self.root / "actual.json"
        source.write_text('{"rows": [{"total": 40}, {"total": "40"}]}', encoding="utf-8")
        item = self.add()
        self.store.set_validator(item["id"], {"type": "json_file", "path": str(source),
                                                "json_path": "rows.0.total", "expected": 40})
        verification = self.store.verify_item(item["id"])
        self.assertTrue(verification["verified"])
        self.assertEqual(40, verification["evidence"]["checks"][0]["observed"])
        self.store.set_validator(item["id"], {"type": "json_file", "path": str(source),
                                                "json_path": "rows.1.total", "expected": 40})
        self.assertFalse(self.store.verify_item(item["id"])["verified"], "string must not equal integer")

    def test_recovery_uses_saved_done_artifact_and_local_validation_without_provider(self):
        source = self.root / "output.bin"
        source.write_bytes(b"independently verified final bytes")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        item = self.add()
        self.store.set_validator(item["id"], {"type": "file_sha256", "path": str(source), "expected": digest})
        attempt, artifact_dir = self.artifact_attempt(item, result=self.done_result())

        inspection = self.store.inspect_attempt(attempt["id"])
        self.assertEqual("result", inspection["certainty"])
        self.assertEqual(str(artifact_dir.resolve()), inspection["locator"]["artifact_dir"])
        recovered = self.store.recover_item(item["id"])
        self.assertEqual("verified_done", recovered["outcome"])
        self.assertFalse(recovered["provider_called"])
        self.assertEqual("completed", recovered["item"]["state"])
        self.assertEqual({"phase": "provider-result"}, recovered["item"]["checkpoint"])
        self.assertEqual("independent item validators", recovered["item"]["evidence"]["source"])
        self.assertEqual("done", self.store.list_attempts(self.task_id)[0]["status"])
        self.assertEqual(1, len(self.store.recovery_status(self.task_id)["receipts"]))

    def test_repeat_poll_reuses_only_unchanged_pending_evidence(self):
        item = self.add()
        _, directory = self.artifact_attempt(item)
        first = self.store.recover_item(item["id"])["receipt"]
        repeated = self.store.recover_item(item["id"])["receipt"]
        self.assertEqual(first, repeated)
        (directory / "result.json").write_text(json.dumps(self.done_result()), encoding="utf-8")
        changed = self.store.recover_item(item["id"])
        self.assertNotEqual(first["id"], changed["receipt"]["id"])
        self.assertEqual("needs_verification", changed["item"]["state"])
        with self.store.read_snapshot() as con:
            self.assertEqual(2, con.execute("SELECT COUNT(*) FROM recovery_receipts").fetchone()[0])
            self.assertEqual(2, con.execute("SELECT COUNT(*) FROM events WHERE action='recovery_observed'").fetchone()[0])

    def test_unknown_done_artifact_is_not_credited_without_independent_validator(self):
        item = self.add()
        attempt, _ = self.artifact_attempt(item, result=self.done_result())
        result = self.store.recover_item(item["id"])
        self.assertEqual("pending_verification", result["outcome"])
        self.assertEqual("needs_verification", result["item"]["state"])
        self.assertFalse(result["provider_called"])
        self.assertEqual("result", result["receipt"]["facts"]["inspection"]["certainty"])
        self.assertEqual("unknown", self.store.list_attempts(self.task_id)[0]["status"])

    def test_matching_file_does_not_credit_while_provider_process_may_still_be_running(self):
        source = self.root / "effect.txt"
        source.write_bytes(b"effect is visible")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        item = self.add("uncertain-effect")
        successor = self.store.add_item(self.task_id, "successor", "Await verified original effect", depends_on=[item["id"]])
        self.store.set_validator(item["id"], {"type": "file_sha256", "path": str(source), "expected": digest})
        self.store.set_resources(item["id"], ["exclusive-effect"])
        self.store.set_resources(successor["id"], ["exclusive-effect"])
        attempt, artifact_dir = self.artifact_attempt(item, run_status="running", process_id=9876)
        still_running = self.store.recover_item(item["id"])
        self.assertEqual("pending_verification", still_running["outcome"])
        self.assertEqual("needs_verification", still_running["item"]["state"])
        self.assertFalse(still_running["receipt"]["facts"]["inspection"]["execution_terminal"])
        self.assertIsNone(self.store.claim(self.task_id, "successor-worker"),
                          "an explicit successor dependency requires verified completion, not visible bytes")

        # A terminal process record makes the independent file result safe to adopt.
        run_path = artifact_dir / "run.json"
        terminal = json.loads(run_path.read_text(encoding="utf-8"))
        terminal.update(status="failed", returncode=1, process_id=9876)
        run_path.write_text(json.dumps(terminal), encoding="utf-8")
        recovered = self.store.recover_item(item["id"])
        self.assertEqual("verified_done", recovered["outcome"])
        self.assertTrue(recovered["receipt"]["facts"]["inspection"]["execution_terminal"])
        self.assertEqual("completed", recovered["item"]["state"])
        claimed = self.store.claim(self.task_id, "successor-worker")
        self.assertEqual(successor["id"], claimed["id"])

    def test_nonfinite_validator_and_artifact_json_fail_closed_with_serializable_receipts(self):
        self.store.configure_task(self.task_id, enabled=True, max_turns=3, max_seconds=60)
        malformed_file = self.root / "nonfinite.json"
        malformed_file.write_text('{"value": Infinity}', encoding="utf-8")
        file_item = self.add("nonfinite-validator")
        self.store.set_validator(file_item["id"], {"type": "json_file", "path": str(malformed_file),
                                                    "expected": {"value": 1}})
        self.artifact_attempt(file_item, result=self.done_result())

        artifact_item = self.add("nonfinite-artifact")
        attempt, artifact_dir = self.artifact_attempt(artifact_item, result=self.done_result())
        (artifact_dir / "result.json").write_text(
            '{"decision":"done","checkpoint":{},"evidence":{"expected":NaN}}', encoding="utf-8")

        recovered = self.store.recover_pending(task_id=self.task_id, limit=10)
        self.assertFalse(recovered["provider_called"])
        by_item = {result["item"]["id"]: result for result in recovered["results"]}
        self.assertEqual("pending_verification", by_item[file_item["id"]]["outcome"])
        check = by_item[file_item["id"]]["receipt"]["facts"]["verification"]["evidence"]["checks"][0]
        self.assertFalse(check["passed"])
        self.assertIn("Non-finite JSON", check["error"])
        self.assertEqual("pending_verification", by_item[artifact_item["id"]]["outcome"])
        inspection = by_item[artifact_item["id"]]["receipt"]["facts"]["inspection"]
        self.assertEqual("unknown", inspection["certainty"])
        self.assertTrue(any("Non-finite JSON" in error for error in inspection["errors"]))
        self.assertFalse(inspection["execution_terminal"])
        for result in recovered["results"]:
            json.dumps(result["receipt"], allow_nan=False)
        self.assertEqual(attempt["id"], inspection["request_id"])

        malformed_file.write_text('{"value": 1e999}', encoding="utf-8")
        overflow_check_result = self.store.recover_item(file_item["id"])
        overflow_check = overflow_check_result["receipt"]["facts"]["verification"]["evidence"]["checks"][0]
        self.assertFalse(overflow_check["passed"])
        self.assertRegex(overflow_check["error"], "Non-finite JSON|JSON number overflow")
        artifact_dir.joinpath("result.json").write_text(
            '{"decision":"done","checkpoint":{},"evidence":{"observed":1e999}}', encoding="utf-8")
        overflow_inspection = self.store.inspect_attempt(attempt["id"])
        self.assertEqual("unknown", overflow_inspection["certainty"])
        self.assertTrue(any("Non-finite JSON" in error or "JSON number overflow" in error
                            for error in overflow_inspection["errors"]))
        json.dumps(overflow_check_result["receipt"], allow_nan=False)

    def test_not_started_retry_is_explicit_bounded_and_honors_backoff(self):
        item = self.add()
        self.store.set_recovery_policy(item["id"], max_retries=1, backoff_seconds=60)
        first, _ = self.artifact_attempt(item, run_status="not_started", retryable=True, process_id=None,
                                         error="spawn failed")
        first_recovery = self.store.recover_item(item["id"])
        self.assertEqual("requeued_not_started", first_recovery["outcome"])
        self.assertEqual("pending", first_recovery["item"]["state"])
        self.assertFalse(first_recovery["provider_called"])
        self.assertIsNone(self.store.claim(self.task_id, "should-wait"), "backoff prevents immediate retry")
        with self.store.tx() as con:
            con.execute("UPDATE item_recovery SET next_retry_at=? WHERE item_id=?", (time.time() - 1, item["id"]))
        second, _ = self.artifact_attempt(item, run_status="not_started", retryable=True, process_id=None,
                                          error="spawn failed again")
        second_recovery = self.store.recover_item(item["id"])
        self.assertEqual("blocked_not_started", second_recovery["outcome"])
        self.assertEqual("blocked", second_recovery["item"]["state"])
        self.assertEqual(2, len(self.store.recovery_status(self.task_id)["receipts"]))
        self.assertEqual("not_started", self.store.inspect_attempt(second["id"])["certainty"])

    def test_not_started_without_explicit_retryable_flag_is_blocked(self):
        item = self.add()
        attempt, _ = self.artifact_attempt(item, run_status="not_started", retryable=False, process_id=None)
        result = self.store.recover_item(item["id"])
        self.assertEqual("blocked_not_started", result["outcome"])
        self.assertEqual("blocked", result["item"]["state"])
        self.assertEqual("not_started", self.store.inspect_attempt(attempt["id"])["certainty"])

    def test_real_command_spawn_failure_persists_artifact_and_is_not_retried(self):
        self.store.configure_task(self.task_id, enabled=True, max_turns=3, max_seconds=60)
        item = self.add("spawn-failure")
        provider = CommandProvider({"command": [str(self.root / "missing-program.exe")],
                                   "cwd": str(self.root), "artifact_dir": str(self.root / "runs")})
        first = daemon.run_once(self.store, provider)
        self.assertEqual("needs_verification", first["state"])
        attempts = self.store.list_attempts(self.task_id)
        self.assertEqual(1, len(attempts))
        attempt = attempts[0]
        artifact_dir = attempt["detail"].get("artifact_dir")
        self.assertTrue(artifact_dir, "prepared artifact locator must persist before process spawn")
        inspection = self.store.inspect_attempt(attempt["id"])
        self.assertEqual("not_started", inspection["certainty"])
        self.assertFalse(inspection["retryable"], "unknown executable errors are not classified retryable")
        self.assertEqual(errno.ENOENT, inspection["run"]["errno"])
        recovered = self.store.recover_item(item["id"])
        self.assertEqual("blocked_not_started", recovered["outcome"])
        self.assertEqual("blocked", recovered["item"]["state"])
        self.assertIsNone(daemon.run_once(self.store, provider))
        self.assertEqual(1, len(self.store.list_attempts(self.task_id)), "no silent provider replay")

    def test_matching_field_and_whole_template_are_audit_labels(self):
        template = "SAMPLE:template:123"
        for owner, candidate, available in [
            (":field:amount", ":field:currency", True),
            (":field:amount", ":field:amount", True),
            ("", ":field:amount", True),
            (":field:amount", "", True),
        ]:
            first, second = self.add("owner" + str(available) + owner + candidate), self.add("candidate" + owner + candidate)
            self.store.set_resources(first["id"], [template + owner])
            self.store.set_resources(second["id"], [template + candidate])
            with self.store.tx() as con:
                con.execute("UPDATE items SET state='running' WHERE id=?", (first["id"],))
                self.assertEqual(available, self.store._resources_available(con, second["id"]))
                con.execute("UPDATE items SET state='completed' WHERE id=?", (first["id"],))


    def test_unknown_operation_blocks_only_its_original_item(self):
        first, second = self.add("first"), self.add("second")
        self.store.set_resources(first["id"], ["shared-file"])
        self.store.set_resources(second["id"], ["shared-file"])
        claim = self.store.claim(self.task_id, "worker")
        self.assertEqual(first["id"], claim["id"])
        self.store.abandon(first["id"], claim["claim_token"], "external outcome uncertain")
        # Direct claim uses the same resource check as the global scheduler.
        self.assertEqual(second["id"], self.store.claim(self.task_id, "other-worker")["id"])
        self.assertEqual("needs_verification", self.store.get_task(self.task_id)["items"][0]["state"])


if __name__ == "__main__":
    unittest.main()
