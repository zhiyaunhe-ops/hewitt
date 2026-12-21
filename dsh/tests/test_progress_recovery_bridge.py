"""Exercise live recovery diagnostics through the bridge without real time or providers."""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import json
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime"))
sys.path.insert(0, str(ROOT / "dsh"))

import bridge
import progress_watch
from runtime import Store


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ManualThreads:
    """Run the real polling loop with explicit ticks, without scheduling races."""
    def __init__(self):
        self.events = []
        self.threads = []

    def Event(self):
        class Event:
            def __init__(self):
                self.stopped = False
                self.ticks = []

            def set(self):
                self.stopped = True

            def wait(self, timeout=None):
                if self.stopped or not self.ticks:
                    return True
                before_poll = self.ticks.pop(0)
                if before_poll is not None:
                    before_poll()
                return False

        event = Event()
        self.events.append(event)
        return event

    def Thread(self, target, args=(), daemon=False):
        thread = SimpleNamespace(target=lambda: target(*args), daemon=daemon,
                                 start=Mock(), join=Mock())
        self.threads.append(thread)
        return thread

    def poll(self, *before_each_poll):
        if len(self.events) != 2 or len(self.threads) != 2:
            raise AssertionError("The bridge must have started its renewal and progress monitors")
        self.events[1].ticks = list(before_each_poll)
        self.threads[1].target()
        if self.events[1].ticks:
            raise AssertionError("The progress monitor stopped before the next scheduled poll")


def tool(**updates):
    return {"sessionUpdate": "tool_call", "toolCallId": "same-live-tool",
            "status": "in_progress", **updates}


class ProgressRecoveryBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "ledger.sqlite3")
        self.task_id = self.store.create_task("Synthetic delivery", "Read back the original object")["id"]
        self.item = self.store.add_item(self.task_id, "inspect", "Inspect synthetic object", payload={
            "brief": "Read the original fixture", "criteria": "Return exact readback evidence",
            "stall_timeout_seconds": 10, "stale_connection_limit": 3})
        self.resource = "fixture:original-object"
        self.store.set_resources(self.item["id"], [self.resource])
        self.claim = self.store.claim(self.task_id, "DSH / YonCode", 300,
                                      item_key=self.item["key"], session_id="original-runtime-session")
        self.assertIsNotNone(self.claim)
        self.competitor = self.store.create_task("Competing delivery", "Independent original targeting the same synthetic object")["id"]
        competitor = self.store.add_item(self.competitor, "other", "Same synthetic target")
        self.store.set_resources(competitor["id"], [self.resource])
        self.cfg = {"db": str(self.store.db), "queue": self.task_id, "workspace": str(self.root),
                    "tool_progress_timeout_seconds": 30}
        self.clock = Clock()
        self.scheduler = ManualThreads()
        self.process = SimpleNamespace(pid=4242, returncode=None, kill=Mock(), terminate=Mock())
        self.process.poll = lambda: self.process.returncode
        self.diagnostics = []
        self.diagnostic_attempts = []
        self.checkpoints = []
        self.failed_writes = []

    def current(self):
        return next(item for item in self.store.get_task(self.task_id)["items"]
                    if item["id"] == self.item["id"])

    def assert_live_original(self):
        with self.store.tx() as con:
            row = dict(con.execute("SELECT * FROM items WHERE id=?", (self.item["id"],)).fetchone())
            resources = [r[0] for r in con.execute("SELECT resource FROM item_resources WHERE item_id=?",
                                                  (self.item["id"],))]
        self.assertEqual("running", row["state"])
        self.assertEqual(self.claim["claim_token"], row["claim_token"])
        self.assertEqual(self.claim["attempt"], row["attempt"])
        self.assertEqual(self.claim["session_id"], row["session_id"])
        self.assertEqual([self.resource], resources)
        self.assertIsNone(self.store.claim(self.task_id, "no replay", item_key=self.item["key"]))
        peer = self.store.get_task(self.competitor)["items"][0]
        if peer["state"] == "pending":
            self.assertEqual(peer["id"], self.store.claim(self.competitor, "independent fixture")["id"])
        else:
            self.assertEqual("running", peer["state"])
        self.assertIsNone(self.process.poll())
        self.process.kill.assert_not_called()
        self.process.terminate.assert_not_called()
        attempts = self.store.list_attempts(self.task_id)
        self.assertEqual(1, len(attempts))
        self.assertEqual("running", attempts[0]["status"])
        return attempts[0]

    def run_turn(self, scenario, *, fail_write=None, pilot=False):
        real_checkpoint = self.store.checkpoint
        real_event = self.store.attempt_event
        real_watch = progress_watch.ProgressWatch
        scenario_errors = []
        completed = []

        def checkpoint(item_id, token, value, *args, **kwargs):
            self.checkpoints.append(deepcopy(value))
            if fail_write == "checkpoint" and "progress_diagnostic" in value and not self.failed_writes:
                self.failed_writes.append(fail_write)
                raise RuntimeError("injected checkpoint persistence failure")
            return real_checkpoint(item_id, token, value, *args, **kwargs)

        def attempt_event(request_id, value):
            diagnostic = value.get("progress_diagnostic")
            if diagnostic:
                self.diagnostic_attempts.append(deepcopy(diagnostic))
                if fail_write == "attempt_event" and not self.failed_writes:
                    self.failed_writes.append(fail_write)
                    raise RuntimeError("injected attempt_event persistence failure")
            result = real_event(request_id, value)
            if diagnostic:
                self.diagnostics.append(deepcopy(diagnostic))
            return result

        def turn(prompt, on_update):
            try:
                scenario(on_update)
                completed.append(True)
                on_update({"sessionUpdate": "agent_message_chunk", "content": {"text": json.dumps({
                    "format": "toolkit.return.v1", "assignment_id": self.item["id"],
                    "results": [{"key": self.item["key"], "outcome": "partial",
                                 **({"error":"missing label", "self_review":{
                                     "route":"inspect", "effects":"none", "fact":""}} if pilot else {}),
                                 "next": "Read back the original effect before acceptance"}]})}})
                return {"stopReason": "end_turn"}
            except BaseException as exc:
                # run_item records turn exceptions. Re-raise test assertions
                # after it returns so they cannot become false-positive tests.
                scenario_errors.append(exc)
                raise

        @contextmanager
        def open_workspace(*args, **kwargs):
            try:
                yield SimpleNamespace(id="live-provider-session", turn=turn,
                                      agent=SimpleNamespace(process=self.process))
            finally:
                self.process.returncode = 0

        threads = SimpleNamespace(Thread=self.scheduler.Thread, Event=self.scheduler.Event,
                                  Lock=threading.Lock)
        with patch.object(bridge, "threading", threads), \
                patch.object(progress_watch, "ProgressWatch", side_effect=lambda **kw: real_watch(clock=self.clock, **kw)), \
                patch.object(self.store, "checkpoint", side_effect=checkpoint), \
                patch.object(self.store, "attempt_event", side_effect=attempt_event), \
                patch.dict(sys.modules, {"yoncode": SimpleNamespace(open_workspace=open_workspace)}):
            bridge.run_item(self.store, self.cfg, self.claim)
        if scenario_errors:
            raise scenario_errors[0]
        self.assertEqual([True] * (3 if pilot else 1), completed, self.current()["checkpoint"])
        self.assertNotIn("error", self.current()["checkpoint"])
        self.process.kill.assert_not_called()
        self.process.terminate.assert_not_called()

    def test_self_review_keeps_one_claim_and_one_final_receipt(self):
        self.cfg.update(yoncode_first_after_seq=0, project_tag="SAMPLE-Private")
        self.run_turn(lambda update: None, pilot=True)
        item = self.current()
        self.assertEqual(item["attempt"], 1)
        self.assertEqual(item["checkpoint"]["yoncode_first"]["decision"], "stalled")
        self.assertEqual(json.loads(item["checkpoint"]["reply"])["assignment_id"], item["id"])

    def assert_observer_retry(self, failed_write):
        def scenario(update):
            update(tool())
            self.clock.advance(31)

            def after_failed_poll():
                self.assertEqual([], self.diagnostics)
                self.assert_live_original()

            # The second tick happens in the same watcher invocation. A failed
            # write must neither exit the loop nor enter the successful dedupe.
            self.scheduler.poll(None, after_failed_poll)
            self.assertEqual([failed_write], self.failed_writes)
            self.assertEqual(1, len(self.diagnostics))
            self.assertEqual(2 if failed_write == "attempt_event" else 1, len(self.diagnostic_attempts))
            error = self.current()["checkpoint"]["progress_observer_error"]
            self.assertEqual("RuntimeError", error["type"])
            self.assertEqual(1, error["failures"])
            self.assertEqual("retry_progress_checkpoint", error["next_action"])
            self.scheduler.poll(None, None)
            self.assertEqual(1, len(self.diagnostics), "Persisted unchanged diagnoses are deduplicated")
            self.assert_live_original()

        self.run_turn(scenario, fail_write=failed_write)

    def test_checkpoint_failure_is_recorded_and_retried_on_next_poll(self):
        self.assert_observer_retry("checkpoint")

    def test_attempt_event_failure_does_not_commit_dedupe_or_stop_monitor(self):
        self.assert_observer_retry("attempt_event")

    def test_live_progress_coalesces_changes_without_reporting_heartbeats(self):
        def scenario(update):
            update(tool())
            update(tool(sessionUpdate="tool_call_update", rawOutput={"private": "not in the ledger"}))
            self.scheduler.poll(None)
            cp = self.current()["checkpoint"]
            progress = cp["progress_observation"]
            self.assertEqual(2, progress["progress_events"])
            self.assertEqual(cp["request_id"], progress["request_id"])
            self.assertEqual(cp["generation"], progress["generation"])
            self.assertEqual("unverified", progress["execution_outcome"])
            self.assertNotIn("private", json.dumps(progress))
            tick = self.store.get_task(self.task_id)["events"][0]
            self.assertEqual(("progress_observed", progress), (tick["action"], tick["data"]))
            item = self.current()
            compact = progress_watch.live_progress(item)
            self.assertEqual(progress["last_progress_at"], compact["last_progress_at"])
            self.assertNotIn("request_id", compact)
            self.assertIsNone(progress_watch.live_progress(dict(item, attempt=item["attempt"]+1)))
            self.assertIsNone(progress_watch.live_progress(dict(item, state="completed")))
            writes = len(self.checkpoints)
            update(tool(sessionUpdate="tool_call_update", rawOutput={"private": "not in the ledger"}))
            update({"sessionUpdate": "agent_thought_chunk", "content": {"text": "working"}})
            self.scheduler.poll(None, None)
            self.assertEqual(writes, len(self.checkpoints))
            update(tool(sessionUpdate="tool_call_update", status="completed"))
            self.scheduler.poll(None)
            self.assertEqual(writes + 1, len(self.checkpoints))
            self.assertEqual(0, self.current()["checkpoint"]["progress_observation"]["active_tool_count"])
            self.assert_live_original()

        self.run_turn(scenario)

    def test_repetition_is_an_advisory_for_the_current_turn_only(self):
        def scenario(update):
            for ident in ("one", "two", "three"):
                update(tool(toolCallId=ident, status="pending", title="lookup"))
                update(tool(toolCallId=ident, sessionUpdate="tool_call_update",
                            status="completed", content=[{"text": "unchanged" * 20}]))
            self.scheduler.poll(None, None)
            self.assertEqual(1, len(self.diagnostics))
            compact = progress_watch.live_progress(self.current())
            self.assertEqual("repeated_tool_result", compact["reason"])
            self.assertEqual(1, compact["repeat_episodes"])
            self.assert_live_original()
            update(tool(toolCallId="other", title="lookup", status="completed", result="different"))
            self.assertNotIn("progress_diagnostic", self.current()["checkpoint"])
            self.assert_live_original()

        self.run_turn(scenario)

    def test_same_tool_can_stall_again_after_real_progress(self):
        def scenario(update):
            update(tool())
            self.clock.advance(31)
            self.scheduler.poll(None, None)
            self.assertEqual(1, len(self.diagnostics))
            update(tool(sessionUpdate="tool_call_update", rawOutput={"rows_read": 1}))
            self.assertNotIn("progress_diagnostic", self.current()["checkpoint"])
            self.scheduler.poll(None)
            self.assertEqual(1, len(self.diagnostics))
            self.clock.advance(31)
            self.scheduler.poll(None, None)
            self.assertEqual(2, len(self.diagnostics))
            first, second = self.diagnostics
            self.assertEqual(first["reason"], second["reason"])
            self.assertEqual(["same-live-tool"], first["overdue_tool_ids"])
            self.assertEqual(first["overdue_tool_ids"], second["overdue_tool_ids"])
            self.assertGreater(second["progress_events"], first["progress_events"])
            self.assertEqual(first["request_id"], second["request_id"])
            self.assert_live_original()

        self.run_turn(scenario)

    def test_active_tool_diagnosis_preserves_original_and_enqueues_supervision(self):
        def scenario(update):
            update(tool())
            self.clock.advance(11)
            self.scheduler.poll(None)
            self.assertEqual([], self.diagnostics, "Active tools retain their longer progress allowance")
            self.clock.advance(20)
            self.scheduler.poll(None)
            attempt = self.assert_live_original()
            diagnostic, = self.diagnostics
            self.assertEqual("tool_progress_unobserved", diagnostic["reason"])
            self.assertEqual(1, diagnostic["active_tool_count"])
            self.assertEqual(self.claim["attempt"], diagnostic["generation"])
            self.assertEqual(attempt["id"], diagnostic["request_id"])
            self.assertEqual("live-provider-session", diagnostic["provider_session_id"])
            self.assertEqual(4242, diagnostic["process_id"])

            # attempt_event replaces its detail; diagnostics must carry forward
            # the host's locator so live readback can still inspect this run.
            inspection = self.store.inspect_attempt(attempt["id"])
            self.assertIsNotNone(inspection["locator"])
            self.assertEqual(attempt["id"], inspection["run"]["request_id"])
            self.assertEqual(4242, inspection["run"]["process_id"])
            self.assertEqual("running", inspection["run"]["status"])
            self.assertFalse(inspection["execution_terminal"])

            scan = self.store.scan_supervision([self.task_id])
            self.assertEqual(1, scan["need_help"])
            self.assertEqual(1, scan["enqueued"])
            job, = scan["jobs"]
            self.assertEqual(self.item["id"], job["item_id"])
            self.assertEqual(self.claim["attempt"], job["generation"])
            repeated = self.store.scan_supervision([self.task_id])
            self.assertEqual(0, repeated["enqueued"])
            self.assertEqual(job["handoff_id"], repeated["jobs"][0]["handoff_id"])
            self.assert_live_original()

        self.run_turn(scenario)

    def test_callback_diagnostic_write_failure_does_not_end_provider_turn(self):
        def scenario(update):
            update(tool())
            for _ in range(3):
                update({"sessionUpdate": "error", "message": "stale_connection retry"})
            self.assertEqual(["attempt_event"], self.failed_writes)
            self.assertEqual([], self.diagnostics)
            self.assert_live_original()
            self.scheduler.poll(None)
            self.assertEqual("RuntimeError", self.current()["checkpoint"]["progress_observer_error"]["type"])
            diagnostic, = self.diagnostics
            self.assertEqual("stale_connection_loop", diagnostic["reason"])
            self.assertEqual(1, diagnostic["active_tool_count"])
            self.assert_live_original()

        self.run_turn(scenario, fail_write="attempt_event")


if __name__ == "__main__":
    unittest.main()
