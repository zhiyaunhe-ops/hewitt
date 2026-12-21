"""Atomic, idempotent shared ticket contracts for the pilot store."""
import base64
import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
from urllib.request import urlopen
import unittest
from contextlib import closing

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from shared_tickets import SharedStore  # noqa: E402
from shared_hub import handler  # noqa: E402
from shared_dsh_worker import read_events, reconcile  # noqa: E402
from runtime import Store, TaskError  # noqa: E402


class SharedTicketTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "pilot.sqlite3"
        self.store = SharedStore(self.db)
        self.content = b"verified shared artifact\n"
        self.digest = hashlib.sha256(self.content).hexdigest()
        self.created = self._mutate("create-1", "create", {
            "title": "Shared pilot", "goal": "exercise atomic tickets",
            "filename": "result.txt", "expected_sha256": self.digest,
            "host_id": "host-a", "required_host": "host-a",
        })
        self.task_id, self.item_id = self.created["task_id"], self.created["item_id"]

    def tearDown(self):
        self.temp.cleanup()

    def _mutate(self, operation_id, action, args):
        return self.store.mutate(operation_id, action, args)

    def _claim(self, worker="worker-a", host="host-a", **extra):
        return self._mutate("claim-" + worker, "claim", {
            "task_id": self.task_id, "worker": worker, "host_id": host,
            "harness": "codex", **extra,
        })

    def test_create_replay_is_idempotent_and_conflicting_reuse_fails(self):
        replay = self._mutate("create-1", "create", {
            "title": "Shared pilot", "goal": "exercise atomic tickets",
            "filename": "result.txt", "expected_sha256": self.digest,
            "host_id": "host-a", "required_host": "host-a",
        })
        self.assertEqual(self.created, replay)
        with self.assertRaises(TaskError):
            self._mutate("create-1", "create", {
                "title": "different", "goal": "exercise atomic tickets",
                "filename": "result.txt", "expected_sha256": self.digest,
                "host_id": "host-a",
            })

    def test_only_one_concurrent_worker_claims_item(self):
        barrier = threading.Barrier(3)
        results, errors = [], []

        def claim(worker):
            try:
                barrier.wait()
                results.append(SharedStore(self.db).mutate(
                    "claim-" + worker, "claim", {
                        "task_id": self.task_id, "worker": worker,
                        "host_id": "host-a", "harness": "codex",
                    }))
            except Exception as exc:  # surfaced in the test thread
                errors.append(exc)

        threads = [threading.Thread(target=claim, args=(name,))
                   for name in ("worker-a", "worker-b")]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(errors, errors)
        claimed = [result for result in results if result is not None]
        self.assertEqual(1, len(claimed))
        view = self.store.view(self.task_id)
        self.assertEqual("running", view["state"])
        self.assertEqual(1, len(view["attempts"]))

    def test_checkpoints_require_current_claim_and_strictly_increasing_sequence(self):
        claim = self._claim()
        token = claim["claim_token"]
        self._mutate("checkpoint-1", "checkpoint", {
            "item_id": self.item_id, "claim_token": token, "sequence": 1,
            "checkpoint": {"phase": "started"},
        })
        with self.assertRaises(TaskError):
            self._mutate("checkpoint-out-of-order", "checkpoint", {
                "item_id": self.item_id, "claim_token": token, "sequence": 3,
                "checkpoint": {"phase": "rewound"},
            })
        with self.assertRaises(TaskError):
            self._mutate("checkpoint-stale", "checkpoint", {
                "item_id": self.item_id, "claim_token": "stale-token", "sequence": 2,
                "checkpoint": {"phase": "stale"},
            })

    def test_wrong_host_and_unapproved_artifact_cannot_credit_completion(self):
        denied = self._mutate("claim-wrong-host", "claim", {
            "task_id": self.task_id, "worker": "remote-worker", "host_id": "host-b",
            "harness": "codex",
        })
        self.assertIsNone(denied)
        claim = self._claim()
        wrong = b"tampered artifact"
        with self.assertRaises(TaskError):
            self._mutate("deliver-wrong-bytes", "deliver", {
                "item_id": self.item_id, "claim_token": claim["claim_token"],
                "content_b64": base64.b64encode(wrong).decode(),
                "session_id": "session-1", "usage": {"input_tokens": 10},
            })
        view = self.store.view(self.task_id)
        self.assertEqual("running", view["state"])
        self.assertIsNone(view["artifact"])
        self.assertFalse(any(attempt.get("usage") for attempt in view["attempts"]))

    def test_expired_claim_cannot_checkpoint_or_deliver(self):
        claim = self._claim()
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=0 WHERE id=?", (self.item_id,))
        with self.assertRaises(TaskError):
            self._mutate("expired-checkpoint", "checkpoint", {
                "item_id": self.item_id, "claim_token": claim["claim_token"],
                "sequence": 1, "checkpoint": {"late": True},
            })
        with self.assertRaises(TaskError):
            self._mutate("expired-delivery", "deliver", {
                "item_id": self.item_id, "claim_token": claim["claim_token"],
                "content_b64": base64.b64encode(self.content).decode(),
            })
        view = self.store.view(self.task_id)
        self.assertEqual("needs_verification", view["state"])
        self.assertIsNone(view["artifact"])

    def test_valid_delivery_credits_verified_bytes_and_native_attempt_attribution(self):
        claim = self._claim()
        deliver_args = {
            "item_id": self.item_id, "claim_token": claim["claim_token"],
            "content_b64": base64.b64encode(self.content).decode(),
            "session_id": "native-session-42",
            "usage": {"input_tokens": 120, "output_tokens": 17},
        }
        result = self._mutate("deliver-valid", "deliver", deliver_args)
        self.assertEqual(result, self._mutate("deliver-valid", "deliver", deliver_args))
        self.assertEqual("completed", result["state"])
        self.assertEqual(self.digest, result["sha256"])
        view = self.store.view(self.task_id)
        self.assertEqual("completed", view["state"])
        self.assertEqual(self.digest, view["artifact"]["sha256"])
        self.assertEqual("result.txt", view["artifact"]["name"])
        self.assertEqual(1, len(view["attempts"]))
        attempt = view["attempts"][0]
        self.assertEqual("native-session-42", attempt["provider_session_id"])
        self.assertEqual("codex", attempt["provider"])
        self.assertEqual(120, attempt["usage"]["input_tokens"])
        self.assertEqual(17, attempt["usage"]["output_tokens"])
        self.assertIsNone(attempt["usage"]["cost"])
        self.assertEqual("host-a", attempt["host_id"])

    def test_ephemeral_public_hub_reads_back_artifact_and_accepted_eval(self):
        claim = self._claim()
        self._mutate("deliver-http", "deliver", {
            "item_id": self.item_id, "claim_token": claim["claim_token"],
            "content_b64": base64.b64encode(self.content).decode(),
            "session_id": "native-http-session", "usage": {"input_tokens": 5, "output_tokens": 2},
        })
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler(self.store))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%s" % server.server_address[1]
        try:
            artifact = urlopen(base + "/tickets/" + self.task_id + "/artifact", timeout=5).read()
            self.assertEqual(self.content, artifact)
            evaluation = json.loads(urlopen(base + "/tickets/" + self.task_id + "/eval", timeout=5).read())
            self.assertEqual(self.task_id, evaluation["task_id"])
            self.assertEqual(self.item_id, evaluation["item"]["item_id"])
            self.assertTrue(evaluation["item"]["accepted"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_existing_task_database_is_rejected_without_schema_changes(self):
        existing_path = Path(self.temp.name) / "existing.sqlite3"
        Store(existing_path)
        before = sqlite3_tables(existing_path)
        with self.assertRaises(TaskError):
            SharedStore(existing_path)
        self.assertEqual(before, sqlite3_tables(existing_path))


class DshNativeEventTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "dsh-reconcile.sqlite3"
        self.store = SharedStore(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def _read(self, events):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dsh.ndjson"
            path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
            return read_events(path)

    def test_split_oracle_envelope_sums_every_native_step_and_cache(self):
        events = [
            {"type": "session", "sessionId": "oracle-session-7"},
            {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
            {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
             "usage": {"inputTokens": 100, "outputTokens": 20, "totalTokens": 155,
                       "cacheReadTokens": 30, "cacheWriteTokens": 5}},
            {"type": "status", "phase": "step_start", "turn": 1, "step": 2},
            {"type": "status", "phase": "step_end", "turn": 1, "step": 2,
             "usage": {"inputTokens": 50, "outputTokens": 10, "totalTokens": 70,
                       "cacheReadTokens": 10, "cacheWriteTokens": 0}},
            {"type": "status", "phase": "turn_end", "reason": "completed"},
            {"type": "final", "text": "Delivered"},
        ]
        final, usage = self._read(events)
        self.assertEqual("oracle-session-7", final["sessionId"])
        self.assertEqual("completed", final["reason"])
        self.assertEqual("Delivered", final["text"])
        self.assertEqual("per_attempt", usage["aggregation"])
        self.assertEqual("includes_cache", usage["input_tokens_semantics"])
        self.assertEqual(195, usage["input_tokens"])
        self.assertEqual(30, usage["output_tokens"])
        self.assertEqual(225, usage["total_tokens"])

    def test_legacy_final_envelope_remains_supported(self):
        final, usage = self._read([
            {"type": "status", "phase": "step_start", "turn": 2, "step": 1},
            {"type": "status", "phase": "step_end", "turn": 2, "step": 1,
             "usage": {"inputTokens": 8, "outputTokens": 3, "totalTokens": 11}},
            {"type": "final", "sessionId": "legacy-session", "reason": "completed", "text": "Done"},
        ])
        self.assertEqual("legacy-session", final["sessionId"])
        self.assertEqual("completed", final["reason"])
        self.assertEqual("Done", final["text"])
        self.assertEqual("per_attempt", usage["aggregation"])
        self.assertEqual(8, usage["input_tokens"])
        self.assertEqual(3, usage["output_tokens"])

    def test_missing_native_step_produces_partial_usage(self):
        final, usage = self._read([
            {"type": "session", "sessionId": "partial-session"},
            {"type": "status", "phase": "step_start", "turn": 3, "step": 1},
            {"type": "status", "phase": "step_end", "turn": 3, "step": 1,
             "usage": {"inputTokens": 12, "outputTokens": 4, "totalTokens": 16}},
            {"type": "status", "phase": "step_start", "turn": 3, "step": 2},
            {"type": "status", "phase": "turn_end", "reason": "completed"},
            {"type": "final", "text": "Partial"},
        ])
        self.assertEqual("partial-session", final["sessionId"])
        self.assertEqual("completed", final["reason"])
        self.assertEqual("last_observed_step", usage["aggregation"])
        self.assertEqual(12, usage["input_tokens"])
        self.assertEqual(4, usage["output_tokens"])
        self.assertNotIn("total_tokens", usage)

    def _uncertain_saved_run(self, directory, *, terminal=True):
        content = b"recovered DSH output\n"
        created = self.store.mutate("reconcile-create", "create", {
            "title": "Interrupted DSH run", "goal": "verify saved native evidence",
            "filename": "result.txt", "expected_sha256": hashlib.sha256(content).hexdigest(),
            "host_id": "host-a", "required_host": "host-a",
        })
        claim = self.store.mutate("reconcile-claim", "claim", {
            "task_id": created["task_id"], "worker": "host-a/dsh", "host_id": "host-a",
            "harness": "dsh-headless",
        })
        self.store.mutate("reconcile-uncertain", "uncertain", {
            "item_id": claim["item_id"], "claim_token": claim["claim_token"],
            "note": "Hub response was interrupted after provider completion.",
            "session_id": "oracle-reconcile-42",
            "usage": {"source": "dsh-headless", "aggregation": "per_attempt",
                      "input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
        })
        folder = directory / "actual-claim-run"
        work = folder / "work"
        work.mkdir(parents=True)
        (work / "result.txt").write_bytes(content)
        (folder / "claim.receipt.json").write_text(json.dumps(claim), encoding="utf-8")
        events = [
            {"type": "session", "sessionId": "oracle-reconcile-42", "cwd": str(work.resolve())},
            {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
            {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
             "usage": {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10,
                       "cacheReadTokens": 0, "cacheWriteTokens": 0}},
            {"type": "final", "text": "result.txt was written"},
        ]
        if terminal:
            events.insert(-1, {"type": "status", "phase": "turn_end",
                               "reason": {"kind": "completed"}})
        (folder / "dsh.ndjson").write_text(
            "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return created, claim, folder, content

    def test_reconcile_rejects_native_session_without_completed_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            created, claim, folder, _ = self._uncertain_saved_run(Path(directory), terminal=False)
            with self.assertRaisesRegex(ValueError, "no observed completed turn"):
                reconcile(self.db, folder)
            view = self.store.view(created["task_id"])
            self.assertEqual("needs_verification", view["state"])
            self.assertIsNone(view["artifact"])
            self.assertEqual("unknown", view["attempts"][0]["status"])

    def test_reconcile_accepts_matching_saved_attempt_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            created, claim, folder, content = self._uncertain_saved_run(Path(directory))
            result = reconcile(self.db, folder)
            replay = reconcile(self.db, folder)
            digest = hashlib.sha256(content).hexdigest()
            self.assertEqual({"state": "completed", "sha256": digest,
                              "attempt_id": claim["attempt_id"],
                              "session_id": "oracle-reconcile-42"}, result)
            self.assertEqual({"state": "completed", "sha256": digest}, replay)
            view = self.store.view(created["task_id"])
            self.assertEqual("completed", view["state"])
            self.assertEqual(digest, view["artifact"]["sha256"])
            self.assertEqual(1, len(view["attempts"]))
            self.assertEqual("done", view["attempts"][0]["status"])
            self.assertEqual("oracle-reconcile-42", view["attempts"][0]["provider_session_id"])


def sqlite3_tables(path):
    import sqlite3
    with closing(sqlite3.connect(path)) as con, con:
        return {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}


if __name__ == "__main__":
    unittest.main()
