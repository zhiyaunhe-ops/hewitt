import json
import sys
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime


class BridgeHandler(BaseHTTPRequestHandler):
    run = None

    def do_GET(self):
        if self.path != f"/memory/runs/{BridgeHandler.run['memoryRunId']}":
            self.send_error(404)
            return
        body = json.dumps({"ok": True, "data": BridgeHandler.run}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = runtime.Store(Path(self.temp.name) / "state.sqlite")
        self.task = self.store.call("create_task", {"title": "T", "goal": "G"})
        self.task_id = self.task["id"]

    def tearDown(self):
        self.temp.cleanup()

    def add(self, key="a", **kwargs):
        return self.store.call("add_item", {
            "task_id": self.task_id, "key": key, "title": key, **kwargs
        })

    @staticmethod
    def evidence(expected="record-1", observed="record-1"):
        return {"summary": "Observed the saved business record", "source": "test fixture",
                "expected": expected, "observed": observed}

    def test_add_item_is_idempotent_only_for_same_content(self):
        first = self.add(payload={"x": 1})
        same = self.add(payload={"x": 1})
        self.assertEqual(first["id"], same["id"])
        with self.assertRaisesRegex(runtime.TaskError, "different content"):
            self.add(payload={"x": 2})

    def test_dependencies_gate_claim_and_complete_unlocks_next_item(self):
        first = self.add("first")
        second = self.add("second", depends_on=[first["id"]])
        claim = self.store.call("claim", {"task_id": self.task_id, "worker": "w"})
        self.assertEqual(first["id"], claim["id"])
        self.assertIsNone(self.store.call("claim", {"task_id": self.task_id, "worker": "w2"}))
        self.store.call("complete", {"item_id": claim["id"], "claim_token": claim["claim_token"],
                                      "evidence": self.evidence()})
        next_claim = self.store.call("claim", {"task_id": self.task_id, "worker": "w2"})
        self.assertEqual(second["id"], next_claim["id"])

    def test_dependencies_must_reference_existing_item_in_same_task(self):
        with self.assertRaises(runtime.TaskError):
            self.add(depends_on=[str(uuid.uuid4())])
        other_task = self.store.call("create_task", {"title": "Other", "goal": "Other goal"})
        other_item = self.store.call("add_item", {"task_id": other_task["id"], "key": "x", "title": "x"})
        with self.assertRaisesRegex(runtime.TaskError, "same task"):
            self.add(depends_on=[other_item["id"]])

    def test_concurrent_claims_never_return_the_same_item(self):
        self.add()
        barrier = threading.Barrier(3)
        results = []
        errors = []

        def worker(name):
            try:
                barrier.wait()
                results.append(self.store.call("claim", {"task_id": self.task_id, "worker": name}))
            except Exception as exc:  # surfaced in the main thread for useful failure output
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=5)
        self.assertFalse(errors)
        claimed = [result for result in results if result is not None]
        self.assertEqual(len(claimed), 1)

    def test_pause_blocks_new_claims_and_resume_reopens_them(self):
        self.add()
        self.store.call("pause_task", {"task_id": self.task_id})
        self.assertIsNone(self.store.call("claim", {"task_id": self.task_id, "worker": "w"}))
        self.store.call("resume_task", {"task_id": self.task_id})
        self.assertIsNotNone(self.store.call("claim", {"task_id": self.task_id, "worker": "w"}))

    def test_evidence_requires_nonempty_source_and_matching_typed_values(self):
        item = self.add()
        claim = self.store.call("claim", {"task_id": self.task_id, "worker": "w"})
        token_args = {"item_id": item["id"], "claim_token": claim["claim_token"]}
        with self.assertRaisesRegex(runtime.TaskError, "matching typed"):
            self.store.call("complete", {**token_args, "evidence": self.evidence("1", 1)})
        bad_source = self.evidence()
        bad_source["source"] = "  "
        with self.assertRaisesRegex(runtime.TaskError, "source"):
            self.store.call("complete", {**token_args, "evidence": bad_source})
        completed = self.store.call("complete", {**token_args, "evidence": self.evidence()})
        self.assertEqual("completed", completed["state"])
        self.assertEqual(self.evidence(), completed["evidence"])

    def test_expired_lease_requires_resolution_and_old_token_is_fenced(self):
        item = self.add()
        claim = self.store.call("claim", {"task_id": self.task_id, "worker": "crashed", "lease_seconds": 1})
        self.store.call("checkpoint", {"item_id": item["id"], "claim_token": claim["claim_token"],
                                        "checkpoint": {"cursor": "saved"}, "lease_seconds": 1})
        import time
        time.sleep(1.05)
        recovered = self.store.call("recover")
        self.assertEqual(1, recovered["recovered"])
        current = self.store.call("get_task", {"task_id": self.task_id})["items"][0]
        self.assertEqual("needs_verification", current["state"])
        self.assertEqual({"cursor": "saved"}, current["checkpoint"])
        with self.assertRaisesRegex(runtime.TaskError, "stale"):
            self.store.call("complete", {"item_id": item["id"], "claim_token": claim["claim_token"],
                                          "evidence": self.evidence()})
        retried = self.store.call("resolve", {"item_id": item["id"], "decision": "retry", "note": "inspected"})
        self.assertEqual("pending", retried["state"])
        newer = self.store.call("claim", {"task_id": self.task_id, "worker": "new"})
        self.assertNotEqual(claim["claim_token"], newer["claim_token"])
        self.assertEqual({"cursor": "saved"}, newer["checkpoint"])
        self.assertEqual(2, newer["attempt"])

    def test_browser_item_cannot_be_completed_manually(self):
        item = self.add(kind="browser")
        claim = self.store.call("claim", {"task_id": self.task_id, "worker": "w"})
        with self.assertRaisesRegex(runtime.TaskError, "import_run"):
            self.store.call("complete", {"item_id": item["id"], "claim_token": claim["claim_token"],
                                          "evidence": self.evidence()})
        self.assertEqual("running", self.store.call("get_task", {"task_id": self.task_id})["items"][0]["state"])

    def test_task_event_log_records_state_changes(self):
        item = self.add()
        claim = self.store.call("claim", {"task_id": self.task_id, "worker": "w"})
        self.store.call("checkpoint", {"item_id": item["id"], "claim_token": claim["claim_token"],
                                        "checkpoint": {"step": 2}})
        actions = [event["action"] for event in self.store.call("get_task", {"task_id": self.task_id})["events"]]
        self.assertIn("created", actions)
        self.assertIn("item_added", actions)
        self.assertIn("claimed", actions)
        self.assertIn("checkpoint", actions)


class RecorderImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = runtime.Store(Path(self.temp.name) / "state.sqlite")
        self.task = self.store.call("create_task", {"title": "T", "goal": "G"})
        self.task_id = self.task["id"]
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.bridge = f"http://127.0.0.1:{self.server.server_port}"
        self.run_id = str(uuid.uuid4())
        BridgeHandler.run = {
            "memoryRunId": self.run_id, "status": "completed", "pendingCommands": [],
            "feedbackRequired": False,
            "feedback": {"outcome": "succeeded", "decision": "confirmed", "note": "Saved record verified",
                         "verification": {"commandId": "cmd-7", "path": "status", "equals": "saved"},
                         "evidenceCommandIds": ["cmd-7"]},
        }

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def add(self, key="a", **kwargs):
        return self.store.call("add_item", {
            "task_id": self.task_id, "key": key, "title": key, **kwargs
        })

    def test_import_reads_real_bridge_and_credits_run_once(self):
        item = self.add(kind="browser")
        claim = self.store.call("claim", {"task_id": self.task_id, "worker": "browser"})
        self.store.call("checkpoint", {"item_id": item["id"], "claim_token": claim["claim_token"],
                                        "checkpoint": {"memory_run_id": self.run_id}})
        completed = self.store.call("import_run", {"item_id": item["id"], "claim_token": claim["claim_token"],
                                                    "bridge_url": self.bridge, "memory_run_id": self.run_id})
        self.assertEqual("completed", completed["state"])
        self.assertEqual(self.run_id, completed["evidence"]["memory_run"]["memoryRunId"])
        again = self.store.call("import_run", {"item_id": item["id"], "claim_token": "stale",
                                                "bridge_url": self.bridge, "memory_run_id": self.run_id})
        self.assertEqual(completed["id"], again["id"])
        with self.assertRaisesRegex(runtime.TaskError, "already credited"):
            other = self.add("other", kind="browser")
            other_claim = self.store.call("claim", {"task_id": self.task_id, "worker": "browser2"})
            self.store.call("checkpoint", {"item_id": other["id"], "claim_token": other_claim["claim_token"],
                                            "checkpoint": {"memory_run_id": self.run_id}})
            self.store.call("import_run", {"item_id": other["id"], "claim_token": other_claim["claim_token"],
                                            "bridge_url": self.bridge.replace("127.0.0.1", "localhost"),
                                            "memory_run_id": self.run_id})

    def test_import_rejects_unverified_bridge_run(self):
        item = self.add(kind="browser")
        claim = self.store.call("claim", {"task_id": self.task_id, "worker": "browser"})
        self.store.call("checkpoint", {"item_id": item["id"], "claim_token": claim["claim_token"],
                                        "checkpoint": {"memory_run_id": self.run_id}})
        BridgeHandler.run["feedback"]["outcome"] = "failed"
        with self.assertRaisesRegex(runtime.TaskError, "verified success"):
            self.store.call("import_run", {"item_id": item["id"], "claim_token": claim["claim_token"],
                                            "bridge_url": self.bridge, "memory_run_id": self.run_id})
        current = self.store.call("get_task", {"task_id": self.task_id})["items"][0]
        self.assertEqual("running", current["state"])


if __name__ == "__main__":
    unittest.main()
