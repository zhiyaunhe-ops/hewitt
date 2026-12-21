"""File-driven replanning and stale-provider outcome integration tests."""
import hashlib
import json
import threading
import tempfile
import unittest
from pathlib import Path

import daemon
import runtime


class FileReadingProvider:
    name = "file-reader-fixture"
    capabilities = {"structured_result": True}

    def __init__(self, source, started=None, release=None):
        self.source = Path(source)
        self.started = started
        self.release = release
        self.calls = []

    def run(self, context, request_id, timeout=30, on_tick=None, on_event=None):
        observed = self.source.read_bytes()
        observed_hash = hashlib.sha256(observed).hexdigest()
        self.calls.append({"request_id": request_id, "bytes": observed, "hash": observed_hash,
                           "item_id": context["item"]["id"]})
        if on_tick:
            on_tick()
        if on_event:
            on_event({"type": "provider.session", "provider_session_id": f"fixture-{len(self.calls)}"})
        if self.started:
            self.started.set()
            if not self.release.wait(timeout=5):
                raise TimeoutError("test provider release timed out")
        return {"decision": "done", "checkpoint": {"observed_sha256": observed_hash},
                "evidence": {"summary": "Fixture read actual local input bytes", "source": str(self.source),
                             "expected": {"sha256": observed_hash}, "observed": {"sha256": observed_hash}}}


class DaemonP1Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "state.sqlite3"
        self.store = runtime.Store(self.db)
        self.task = self.store.create_task("Versioned file check", "verify current file content")
        self.task_id = self.task["id"]
        self.store.configure_task(self.task_id, max_turns=10, max_seconds=600, context_chars=8000)
        self.source = self.root / "source.txt"
        self.source.write_bytes(b"version 1: alpha\n")
        self.hash1 = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.store.update_input(self.task_id, "source", "source-v1",
                                {"path": str(self.source), "sha256": self.hash1}, expected_revision=0)
        self.store.set_plan(self.task_id, "plan-v1", [{"key": "verify-source", "title": "Verify source",
                                                        "input_keys": ["source"], "resources": ["source.txt"]}],
                            expected_plan_revision=0)
        self.item1 = self.store.get_plan(self.task_id)["members"][0]["item_id"]
        self.store.set_validator(self.item1, {"type": "file_sha256", "path": str(self.source), "expected": self.hash1})

    def tearDown(self):
        self.temp.cleanup()

    def change_to_v2(self):
        self.source.write_bytes(b"version 2: alpha plus corrected row\n")
        hash2 = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.store.update_input(self.task_id, "source", "source-v2",
                                {"path": str(self.source), "sha256": hash2}, expected_revision=1)
        item2 = self.store.get_plan(self.task_id)["members"][0]["item_id"]
        self.store.set_validator(item2, {"type": "file_sha256", "path": str(self.source), "expected": hash2})
        return item2, hash2

    def test_v1_completion_input_v2_replan_and_independent_file_verification(self):
        provider = FileReadingProvider(self.source)
        first = daemon.run_once(self.store, provider)
        self.assertEqual("completed", first["state"])
        self.assertEqual("completed", self.store.get_task(self.task_id)["items"][0]["state"])

        item2, hash2 = self.change_to_v2()
        task = self.store.get_task(self.task_id)
        self.assertEqual(1, task["total"], "current progress excludes obsolete v1 work")
        self.assertEqual(0, task["done"])
        self.assertEqual("completed", task["historical_items"][0]["state"])
        self.assertNotEqual(self.item1, item2)
        self.store = runtime.Store(self.db)
        second = daemon.run_once(self.store, provider)
        self.assertEqual("completed", second["state"])
        current = self.store.get_task(self.task_id)
        self.assertEqual(1, current["done"])
        self.assertEqual(1, current["total"])
        verified = next(item for item in current["items"] if item["id"] == item2)
        self.assertEqual(hash2, verified["evidence"]["checks"][0]["observed"])
        self.assertEqual(self.item1, current["historical_items"][0]["id"])
        self.assertEqual(2, len(provider.calls))

    def test_input_update_during_provider_turn_fences_old_result_and_resource(self):
        started, release = threading.Event(), threading.Event()
        provider = FileReadingProvider(self.source, started, release)
        result = {}
        errors = []

        def dispatch():
            try:
                result["value"] = daemon.run_once(self.store, provider)
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=dispatch)
        thread.start()
        self.assertTrue(started.wait(timeout=5), "fixture provider should have claimed and read v1")
        item2, _hash2 = self.change_to_v2()
        task = self.store.get_task(self.task_id)
        old = next(item for item in task["historical_items"] if item["id"] == self.item1)
        self.assertEqual("running", old["state"], "old in-flight version remains visible and fenced")
        self.assertEqual("pending", next(item for item in task["items"] if item["id"] == item2)["state"])
        self.assertIsNone(self.store.claim(self.task_id, "parallel"),
                          "same logical resource cannot start while old provider owns it")
        release.set()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(hashlib.sha256(b"version 1: alpha\n").hexdigest(), provider.calls[0]["hash"])
        self.assertEqual("needs_verification", result["value"]["state"],
                         "stale provider evidence must fail the independent current-file validator")
        current = self.store.get_task(self.task_id)
        self.assertEqual("pending", current["items"][0]["state"])
        self.assertEqual("needs_verification", current["historical_items"][0]["state"])
        self.assertIsNone(self.store.claim(self.task_id, "parallel-again"),
                          "uncertain obsolete work continues holding its exclusive resource")
        self.store.resolve(self.item1, "retry", "confirmed obsolete item must not be replayed")
        self.assertEqual("superseded", self.store.get_task(self.task_id)["historical_items"][0]["state"])
        self.assertEqual(item2, self.store.claim(self.task_id, "after-resolution")["id"])

    def test_daemon_recovers_saved_provider_result_before_any_new_call(self):
        claimed = self.store.claim(self.task_id, "crashed-worker")
        self.assertEqual(self.item1, claimed["id"])
        attempt = self.store.attempt_start(self.item1, claimed["claim_token"], "fixture")
        artifact_dir = self.root / "interrupted-provider"
        artifact_dir.mkdir()
        self.store.attempt_event(attempt["id"], {"artifact_dir": str(artifact_dir),
                                                  "provider_session_id": "session-interrupted"})
        run = {"request_id": attempt["id"], "status": "finished", "process_id": 9876,
               "provider_session_id": "session-interrupted"}
        result = {"decision": "done", "checkpoint": {"observed_sha256": self.hash1},
                  "evidence": {"summary": "provider read file", "source": str(self.source),
                               "expected": {"sha256": self.hash1}, "observed": {"sha256": self.hash1}},
                  "provider_session_id": "session-interrupted", "usage": {"input_tokens": 4}}
        (artifact_dir / "run.json").write_text(json.dumps(run), encoding="utf-8")
        (artifact_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        self.store.abandon(self.item1, claimed["claim_token"], "process exited after result persisted")

        class MustNotRun:
            name = "must-not-run"
            capabilities = {}

            def __init__(self):
                self.calls = 0

            def run(self, *_args, **_kwargs):
                self.calls += 1
                raise AssertionError("saved provider result should be recovered before dispatch")

        provider = MustNotRun()
        outcome = daemon.run_once(self.store, provider)
        self.assertIsNone(outcome, "recovery completes item before claim_any has anything to dispatch")
        self.assertEqual(0, provider.calls)
        item = self.store.get_task(self.task_id)["items"][0]
        self.assertEqual("completed", item["state"])
        self.assertEqual({"observed_sha256": self.hash1}, item["checkpoint"])
        attempts = self.store.list_attempts(self.task_id)
        self.assertEqual("done", attempts[0]["status"])
        self.assertEqual(str(artifact_dir.resolve()), attempts[0]["detail"]["artifact_dir"])

    def test_interleaved_new_claim_does_not_corrupt_prior_defer_attempt_finish(self):
        item_id = self.item1
        other_store = runtime.Store(self.db)
        interleaved = {}

        class InterleavingStore(runtime.Store):
            def defer(inner_self, *args, **kwargs):
                deferred = super(InterleavingStore, inner_self).defer(*args, **kwargs)
                if not interleaved:
                    # Match a separate owner claiming in the gap before daemon
                    # writes the completed outcome for its now-reconciled try.
                    interleaved["claim"] = other_store.claim_any("gap-worker")
                return deferred

        provider = type("ContinueProvider", (), {
            "name": "continue-fixture", "capabilities": {},
            "run": lambda _self, context, request_id, **kw: {
                "decision": "continue", "checkpoint": {"phase": 1}, "note": "continue"},
        })()
        result = daemon.run_once(InterleavingStore(self.db), provider)
        self.assertEqual("pending", result["state"])
        self.assertEqual(item_id, interleaved["claim"]["id"])
        attempts = self.store.list_attempts(self.task_id)
        self.assertEqual("continue", attempts[0]["status"],
                         "late metadata should settle the prior attempt without touching the new claim")
        current = self.store.get_task(self.task_id)["items"][0]
        self.assertEqual("running", current["state"])
        self.assertEqual(interleaved["claim"]["claim_token"], current["claim_token"])


if __name__ == "__main__":
    unittest.main()
