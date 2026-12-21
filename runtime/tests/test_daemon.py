"""Scheduler dispatch integration tests using deterministic provider doubles."""
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import daemon
import runtime
from providers import ProviderError


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "provider_stub.py"


class ScriptedProvider:
    name = "scripted"
    capabilities = {"structured_result": True}

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []

    def run(self, context, request_id, timeout=1800, on_tick=None, on_event=None):
        self.calls.append((context, request_id))
        if on_tick:
            on_tick()
        if on_event:
            on_event({"type": "provider.session", "provider_session_id": "session-1"})
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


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


class DaemonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.db = self.base / "state.sqlite3"
        self.store = runtime.Store(self.db)
        self.task = self.store.create_task("local test", "read and verify a local input")
        self.task_id = self.task["id"]
        self.store.configure_task(self.task_id, max_turns=4, max_seconds=60, context_chars=4000)

    def tearDown(self):
        self.temp.cleanup()

    def add(self, key="work", kind="manual"):
        return self.store.add_item(self.task_id, key, key, kind=kind)

    @staticmethod
    def done(checkpoint=None):
        return {"decision": "done", "checkpoint": checkpoint or {"read": True},
                "evidence": {"summary": "observed fixture value", "source": "local fixture",
                             "expected": {"n": 3}, "observed": {"n": 3}},
                "usage": {"input_tokens": 12, "output_tokens": 5}, "note": "verified"}

    def test_idle_tick_makes_no_provider_call_or_state_event(self):
        provider = ScriptedProvider(self.done())
        before = len(self.store.get_task(self.task_id)["events"])
        self.assertIsNone(daemon.run_once(self.store, provider))
        after = len(self.store.get_task(self.task_id)["events"])
        self.assertEqual([], provider.calls)
        self.assertEqual(before, after)
        self.assertEqual(0, self.store.automation_status()["provider_calls"])

    def test_continue_then_done_uses_persisted_resume_packet_and_attempts(self):
        item = self.add()
        provider = ScriptedProvider(
            {"decision": "continue", "checkpoint": {"phase": "first"}, "note": "more work"},
            self.done({"phase": "verified"}),
        )
        first = daemon.run_once(self.store, provider)
        self.assertEqual("continue", first["decision"])
        self.assertEqual("pending", first["state"])
        second = daemon.run_once(self.store, provider)
        self.assertEqual("done", second["decision"])
        self.assertEqual("completed", second["state"])
        self.assertEqual(2, len(provider.calls))
        self.assertEqual({}, provider.calls[0][0]["item"]["checkpoint"])
        self.assertEqual({"phase": "first"}, provider.calls[1][0]["item"]["checkpoint"])
        self.assertEqual(item["id"], provider.calls[1][0]["item"]["id"])
        attempts = self.store.list_attempts(self.task_id)
        self.assertEqual({"continue", "done"}, {attempt["status"] for attempt in attempts})
        self.assertEqual({"input_tokens": 12, "output_tokens": 5},
                         next(a["usage"] for a in attempts if a["status"] == "done"))
        final = self.store.get_task(self.task_id)["items"][0]
        self.assertEqual({"phase": "verified"}, final["checkpoint"])
        self.assertEqual("completed", final["state"])

    def test_wait_then_event_retrieval_continues_without_duplicate_waiter(self):
        self.add()
        provider = ScriptedProvider(
            {"decision": "wait", "checkpoint": {"step": 1}, "wait_for": "input.ready"},
            self.done({"step": 2}),
        )
        waited = daemon.run_once(self.store, provider)
        self.assertEqual("waiting", waited["state"])
        self.assertIsNone(daemon.run_once(self.store, provider))
        self.assertEqual(1, len(provider.calls))
        self.store.ingest_event(self.task_id, "event-1", "input.ready", {"revision": 8})
        self.assertEqual("completed", daemon.run_once(self.store, provider)["state"])
        self.assertEqual({"revision": 8}, provider.calls[1][0]["relevant_input"][0]["payload"])

    def test_provider_failure_marks_unknown_and_never_replays_without_resolution(self):
        item = self.add()
        provider = ScriptedProvider(ProviderError("lost provider response", "session-unknown", self.base / "run"), self.done())
        result = daemon.run_once(self.store, provider)
        self.assertEqual("needs_verification", result["state"])
        self.assertEqual("unknown", self.store.list_attempts(self.task_id)[0]["status"])
        self.assertIsNone(daemon.run_once(self.store, provider))
        self.assertEqual(1, len(provider.calls))
        self.assertEqual("needs_verification", self.store.get_task(self.task_id)["items"][0]["state"])
        self.store.resolve(item["id"], "retry", "inspected external status")
        self.assertEqual("completed", daemon.run_once(self.store, provider)["state"])

    def test_incomplete_failure_preserves_original_without_blocking_sibling(self):
        item = self.add()
        self.store.set_resources(item['id'], ['template:fixture:field:A'])
        provider = ScriptedProvider({'decision': 'blocked', 'note': 'Save response timed out',
            'checkpoint': {'observed_before': 1, 'next': 'Read back the field'},
            'evidence': {'source': 'fixture log', 'observed': 1}}, self.done())
        result = daemon.run_once(self.store, provider)
        self.assertEqual('needs_verification', result['state'])
        self.assertTrue(result['receipt_issue'])
        saved = self.store.get_task(self.task_id)['items'][0]
        self.assertEqual(1, saved['checkpoint']['observed_before'])
        self.assertEqual('Save response timed out', saved['checkpoint']['provider_return_review']['note'])
        self.assertIsNone(saved['evidence'])
        attempt = self.store.list_attempts(self.task_id)[0]
        self.assertEqual('unknown', attempt['status'])
        self.assertFalse(self.store._valid_result({'decision': 'done', 'checkpoint': {},
            'receipt_issue': 'unverified return', 'evidence': self.done()['evidence']}))
        conflict = self.add('conflict')
        self.store.set_resources(conflict['id'], ['template:fixture'])
        self.assertEqual('completed', daemon.run_once(self.store, provider)['state'])
        self.assertEqual(2, len(provider.calls))
        self.assertEqual('needs_verification', self.store.get_task(self.task_id)['items'][0]['state'])

    def test_context_oversize_blocks_without_attempt_or_provider_call(self):
        self.store.configure_task(self.task_id, context_chars=1000)
        item = self.add()
        claim = self.store.claim_any("seed")
        self.store.checkpoint(item["id"], claim["claim_token"], {"large": "x" * 1500})
        self.store.defer(item["id"], claim["claim_token"], {"large": "x" * 1500}, "requeue")
        provider = ScriptedProvider(self.done())
        result = daemon.run_once(self.store, provider)
        self.assertEqual("blocked", result["state"])
        self.assertFalse(result["provider_called"])
        self.assertEqual([], provider.calls)
        self.assertEqual([], self.store.list_attempts(self.task_id))

    def test_browser_done_is_credited_only_after_actual_bridge_fetch(self):
        item = self.add(kind="browser")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        run_id = str(uuid.uuid4())
        BridgeHandler.run = {
            "memoryRunId": run_id, "status": "completed", "pendingCommands": [], "feedbackRequired": False,
            "feedback": {"outcome": "succeeded", "decision": "confirmed", "verification": {
                "commandId": "observe-1", "path": "progress", "equals": "done"},
                "evidenceCommandIds": ["observe-1"]},
        }
        provider = ScriptedProvider({"decision": "done", "checkpoint": {"phase": "verified"},
                                     "bridge_url": f"http://127.0.0.1:{self.server.server_port}",
                                     "memory_run_id": run_id})
        try:
            result = daemon.run_once(self.store, provider)
            self.assertEqual("completed", result["state"])
            final = self.store.get_task(self.task_id)["items"][0]
            self.assertEqual(run_id, final["checkpoint"]["memory_run_id"])
            self.assertEqual(run_id, final["evidence"]["memory_run"]["memoryRunId"])
        finally:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=3)

    def test_browser_import_also_requires_configured_local_validator(self):
        item = self.add(kind="browser")
        target = self.base / "local-receipt.json"
        expected_bytes = b'{"status":"verified"}'
        target.write_bytes(b'{"status":"pending"}')
        expected_hash = __import__("hashlib").sha256(expected_bytes).hexdigest()
        self.store.set_validator(item["id"], {"type": "file_sha256", "path": str(target),
                                                "expected": expected_hash})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        run_id = str(uuid.uuid4())
        BridgeHandler.run = {
            "memoryRunId": run_id, "status": "completed", "pendingCommands": [], "feedbackRequired": False,
            "feedback": {"outcome": "succeeded", "decision": "confirmed", "verification": {
                "commandId": "observe-2", "path": "progress", "equals": "done"},
                "evidenceCommandIds": ["observe-2"]},
        }
        claim = self.store.claim(self.task_id, "browser-worker")
        self.store.checkpoint(item["id"], claim["claim_token"], {"memory_run_id": run_id})
        bridge = f"http://127.0.0.1:{self.server.server_port}"
        try:
            with self.assertRaisesRegex(runtime.TaskError, "Independent business verification failed"):
                self.store.import_run(item["id"], claim["claim_token"], bridge, run_id)
            self.assertEqual("running", self.store.get_task(self.task_id)["items"][0]["state"])
            target.write_bytes(expected_bytes)
            completed = self.store.import_run(item["id"], claim["claim_token"], bridge, run_id)
            self.assertEqual("completed", completed["state"])
            self.assertEqual(expected_hash, completed["evidence"]["checks"][0]["observed"])
        finally:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=3)

    def test_two_daemon_processes_resume_after_continue_without_human_command(self):
        self.add()
        cwd = self.base / "cwd"
        cwd.mkdir()
        artifacts = self.base / "provider-artifacts"
        config_path = self.base / "provider.json"
        config_path.write_text(json.dumps({
            "type": "command", "name": "fixture", "command": [sys.executable, str(FIXTURE)],
            "cwd": str(cwd), "artifact_dir": str(artifacts), "env": {"YONCLAW_PROVIDER_MODE": "auto"},
        }), encoding="utf-8")
        for expected_decision in ("continue", "done"):
            completed = subprocess.run([sys.executable, str(ROOT / "daemon.py"), "--db", str(self.db),
                                        "--provider", str(config_path), "--once"], cwd=ROOT,
                                       text=True, encoding="utf-8", capture_output=True, timeout=10)
            self.assertEqual(0, completed.returncode, completed.stderr)
            outputs = [json.loads(line) for line in completed.stdout.splitlines() if line.startswith("{")]
            result = next(row for row in outputs if "provider_called" in row)
            self.assertEqual(expected_decision, result["decision"])
        task = self.store.get_task(self.task_id)
        self.assertEqual("completed", task["items"][0]["state"])
        self.assertEqual({"turn": 2}, task["items"][0]["checkpoint"])
        attempts = self.store.list_attempts(self.task_id)
        self.assertEqual(2, len(attempts))
        self.assertEqual({"continue", "done"}, {attempt["status"] for attempt in attempts})
        for attempt in attempts:
            self.assertTrue(attempt["detail"].get("artifact_dir"),
                            "durable attempt detail must retain provider artifact locator")
        # The process restart automatically consumed the durable checkpoint; no human resume input is sent.
        contexts = [json.loads(path.read_text(encoding="utf-8"))
                    for path in artifacts.glob("*/context.json")]
        self.assertEqual(2, len(contexts))
        second = next(c for c in contexts if c["item"]["checkpoint"].get("turn") == 1)
        self.assertEqual(self.task_id, second["task"]["id"])


if __name__ == "__main__":
    unittest.main()
