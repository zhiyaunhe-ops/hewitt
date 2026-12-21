"""Fault scenarios for host-side progress observation; no live provider needed."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dsh"))

from progress_watch import ProgressWatch


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def tool(ident="call-1", status="in_progress", kind="tool_call", **data):
    return {"sessionUpdate": kind, "toolCallId": ident, "status": status, **data}


class ProgressWatchTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.watch = ProgressWatch(idle_timeout_seconds=10, tool_timeout_seconds=30,
                                   stale_connection_limit=3, clock=self.clock)

    def test_repeated_or_different_prose_and_heartbeats_cannot_extend_progress(self):
        for text in ("Working on it", "Still working", "A new plan", "Working on it"):
            self.clock.advance(3)
            self.assertFalse(self.watch.observe({"sessionUpdate": "agent_message_chunk", "content": {"text": text}}))
            self.assertFalse(self.watch.observe({"sessionUpdate": "heartbeat"}))
        state = self.watch.snapshot()
        self.assertEqual("no_execution_progress", state["reason"])
        self.assertEqual(0, state["communication_idle_seconds"])
        self.assertEqual(12, state["progress_idle_seconds"])
        self.assertEqual(0, state["progress_events"])

    def test_identified_call_and_new_result_advance_execution_without_acceptance(self):
        self.clock.advance(8)
        self.assertTrue(self.watch.observe(tool()))
        self.clock.advance(20)
        self.assertTrue(self.watch.observe(tool(status="completed", kind="tool_call_update", rawOutput={"rows": 2})))
        state = self.watch.snapshot()
        self.assertFalse(state["needs_diagnosis"])
        self.assertEqual(0, state["active_tool_count"])
        self.assertEqual(0, state["progress_idle_seconds"])
        self.assertEqual("unverified", state["execution_outcome"])
        self.assertTrue(state["replay_requires_readback"])

    def test_compare_distinct_terminal_calls_only_and_preserve_stall_detection(self):
        for i in range(4):
            self.watch.observe(tool(str(i), title="lookup", rawInput={"key": "private"}))
            done = tool(str(i), "completed", "tool_call_update", result="private value")
            self.watch.observe(done)
            self.watch.observe(done)
            state = self.watch.snapshot()
            self.assertEqual(i+1, state["same_result_streak"])
            self.assertEqual(int(i >= 2), state["repeat_episodes"])
            self.assertNotIn("private", json.dumps(state))
        self.assertEqual("repeated_tool_result", state["reason"])
        self.assertIsNone(state["cancellation_advice"])
        self.clock.advance(11)
        self.assertEqual("no_execution_progress", self.watch.snapshot()["reason"])
        self.watch.observe(tool("5", "completed", title="lookup", result="new"))
        self.assertIsNone(self.watch.snapshot()["reason"])
        self.assertEqual(1, self.watch.snapshot()["repeat_episodes"])

    def test_short_generic_outputs_or_different_arguments_do_not_imply_a_loop(self):
        for i in range(6):
            args = {} if i < 3 else {"row": i}
            self.watch.observe(tool(str(i), "completed", name="read", arguments=args, content="ok"))
        self.assertEqual(0, self.watch.snapshot()["repeat_episodes"])

    def test_long_running_tool_gets_its_own_allowance_without_text(self):
        self.watch.observe(tool())
        self.clock.advance(15)
        state = self.watch.snapshot()
        self.assertEqual("tool_running", state["state"])
        self.assertFalse(state["needs_diagnosis"])
        self.assertIsNone(state["cancellation_advice"])
        self.clock.advance(15)
        state = self.watch.snapshot()
        self.assertTrue(state["needs_diagnosis"])
        self.assertEqual("tool_progress_unobserved", state["reason"])
        self.assertEqual(["call-1"], state["overdue_tool_ids"])
        # A diagnostic must not invent process termination or consume the call.
        self.assertEqual(1, state["active_tool_count"])
        self.assertEqual("in_progress", state["active_tools"][0]["status"])
        self.assertEqual("inspect_executor_and_readback", state["next_action"])

    def test_duplicate_tool_events_and_metadata_changes_do_not_hide_stall(self):
        self.watch.observe(tool())
        for i in range(4):
            self.clock.advance(8)
            self.assertFalse(self.watch.observe(tool(kind="tool_call_update", title=f"tick {i}",
                                                     timestamp=self.clock(), rawInput={"arg": i})))
        state = self.watch.snapshot()
        self.assertEqual("tool_progress_unobserved", state["reason"])
        self.assertEqual(1, state["progress_events"])

    def test_novel_streamed_tool_output_extends_tool_allowance(self):
        self.watch.observe(tool())
        for count in range(3):
            self.clock.advance(25)
            self.assertTrue(self.watch.observe(tool(kind="tool_call_update", rawOutput={"processed": count})))
            self.assertFalse(self.watch.snapshot()["needs_diagnosis"])
        self.clock.advance(31)
        self.assertTrue(self.watch.snapshot()["needs_diagnosis"])

    def test_alternating_old_output_does_not_keep_a_tool_alive(self):
        self.watch.observe(tool(rawOutput={"part": 1}))
        self.clock.advance(1)
        self.assertTrue(self.watch.observe(tool(kind="tool_call_update", rawOutput={"part": 2})))
        for i in range(6):
            self.clock.advance(6)
            self.assertFalse(self.watch.observe(tool(kind="tool_call_update", rawOutput={"part": 1 + i % 2})))
        self.assertTrue(self.watch.snapshot()["needs_diagnosis"])

    def test_pending_tool_uses_idle_allowance_then_running_gets_longer_allowance(self):
        self.watch.observe(tool(status="pending"))
        self.assertEqual("tool_pending", self.watch.snapshot()["state"])
        self.clock.advance(10)
        self.assertTrue(self.watch.snapshot()["needs_diagnosis"])
        self.assertTrue(self.watch.observe(tool(status="in_progress", kind="tool_call_update")))
        self.clock.advance(11)
        self.assertFalse(self.watch.snapshot()["needs_diagnosis"])

    def test_one_active_tool_cannot_hide_another_stalled_tool(self):
        self.watch.observe(tool("slow"))
        self.clock.advance(20)
        self.watch.observe(tool("fast"))
        self.clock.advance(11)
        self.watch.observe(tool("fast", "completed", "tool_call_update", rawOutput="done"))
        state = self.watch.snapshot()
        self.assertEqual(0, state["progress_idle_seconds"])
        self.assertEqual(["slow"], state["overdue_tool_ids"])
        self.assertTrue(state["needs_diagnosis"])

    def test_out_of_order_status_cannot_reopen_a_completed_call(self):
        self.watch.observe(tool())
        self.watch.observe(tool(status="completed", kind="tool_call_update", rawOutput="done"))
        self.clock.advance(8)
        self.assertFalse(self.watch.observe(tool(status="pending")))
        self.assertFalse(self.watch.observe(tool(status="in_progress", kind="tool_call_update")))
        self.assertFalse(self.watch.observe(tool(status="completed", kind="tool_call_update", rawOutput="done")))
        self.clock.advance(3)
        state = self.watch.snapshot()
        self.assertEqual(0, state["active_tool_count"])
        self.assertEqual("no_execution_progress", state["reason"])

    def test_anonymous_activity_is_uncertain_and_not_cleared_by_unbound_completion(self):
        self.assertTrue(self.watch.observe({"sessionUpdate": "tool_call", "status": "in_progress"}))
        self.clock.advance(11)
        self.assertFalse(self.watch.observe({"sessionUpdate": "tool_call", "status": "in_progress"}))
        self.assertFalse(self.watch.observe({"sessionUpdate": "tool_call_update", "status": "completed"}))
        state = self.watch.snapshot()
        self.assertTrue(state["tool_identity_uncertain"])
        self.assertEqual("tool_activity_unknown", state["state"])
        self.assertFalse(state["needs_diagnosis"])
        self.clock.advance(20)
        state = self.watch.snapshot()
        self.assertEqual(1, state["active_tool_count"])
        self.assertTrue(state["needs_diagnosis"])

    def test_summary_text_is_not_an_execution_receipt(self):
        self.watch.observe(tool())
        self.clock.advance(31)
        self.assertFalse(self.watch.observe({"sessionUpdate": "tool_summary", "toolCallId": "call-1",
                                             "content": {"text": "Tool completed successfully"}}))
        self.assertTrue(self.watch.snapshot()["needs_diagnosis"])
        self.assertTrue(self.watch.observe(tool(status="completed", kind="tool_summary")))
        self.assertFalse(self.watch.snapshot()["needs_diagnosis"])

    def test_stale_connection_errors_survive_status_chat_and_trigger_diagnosis(self):
        self.watch.observe(tool())
        for _ in range(3):
            self.watch.observe({"sessionUpdate": "error", "message": "stale_connection retry"})
            self.watch.observe({"sessionUpdate": "agent_message_chunk", "content": {"text": "Reconnecting"}})
        state = self.watch.snapshot()
        self.assertEqual("stale_connection_loop", state["reason"])
        self.assertEqual(1, state["active_tool_count"])
        self.assertTrue(self.watch.observe(tool(kind="tool_call_update", rawOutput={"connected": True})))
        self.assertEqual(0, self.watch.snapshot()["consecutive_stale_errors"])
        self.assertFalse(self.watch.snapshot()["needs_diagnosis"])

    def test_plain_text_mention_of_stale_connection_is_not_a_transport_error(self):
        for _ in range(5):
            self.watch.observe({"sessionUpdate": "agent_message_chunk", "content": {"text": "Previous stale_connection fixed"}})
        self.assertEqual(0, self.watch.snapshot()["consecutive_stale_errors"])

    def test_failed_call_finishes_observation_but_does_not_authorize_replay(self):
        self.watch.observe(tool())
        self.assertTrue(self.watch.observe(tool(status="failed", kind="tool_call_update", rawOutput="Host denied")))
        state = self.watch.snapshot()
        self.assertEqual(0, state["active_tool_count"])
        self.assertEqual("unverified", state["execution_outcome"])
        self.assertTrue(state["replay_requires_readback"])

    def test_snapshot_is_json_safe_and_omits_raw_inputs_and_outputs(self):
        self.watch.observe(tool(rawInput={"password": "SECRET-IN"}, rawOutput={"token": "SECRET-OUT"}))
        encoded = json.dumps(self.watch.snapshot(), allow_nan=False)
        self.assertNotIn("SECRET", encoded)
        self.assertNotIn("password", encoded)
        self.assertNotIn("rawOutput", encoded)

    def test_malformed_updates_and_empty_results_are_communication_only(self):
        for event in (None, [], {}, {"sessionUpdate": []}, {"sessionUpdate": {"unexpected": True}},
                      {"sessionUpdate": "tool_call_update", "status": {"bad": True}},
                      {"sessionUpdate": "tool_call_update", "toolCallId": "x", "content": []}):
            self.assertFalse(self.watch.observe(event))
        self.assertEqual(0, self.watch.snapshot()["progress_events"])

    def test_zero_and_false_are_real_outputs_and_normalized_id_is_supported(self):
        self.assertTrue(self.watch.observe({"sessionUpdate": "tool_call_update", "tool_call_id": "x", "rawOutput": 0}))
        self.assertTrue(self.watch.observe({"sessionUpdate": "tool_call_update", "tool_call_id": "x", "rawOutput": False}))
        self.assertFalse(self.watch.observe({"sessionUpdate": "tool_call_update", "tool_call_id": "x", "rawOutput": 0}))

    def test_concurrent_updates_and_polling_keep_all_calls_consistent(self):
        def run(index):
            self.watch.observe(tool(str(index)))
            self.watch.snapshot()
            self.watch.observe(tool(str(index), "completed", "tool_call_update", rawOutput=index))
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(run, range(40)))
        state = self.watch.snapshot()
        self.assertEqual(0, state["active_tool_count"])
        self.assertEqual(80, state["progress_events"])
        self.assertFalse(state["needs_diagnosis"])

    def test_threshold_configuration_and_default_long_tool_allowance(self):
        for kwargs in ({"idle_timeout_seconds": 0}, {"tool_timeout_seconds": float("inf")},
                       {"stale_connection_limit": True}, {"stale_connection_limit": 0},
                       {"idle_timeout_seconds": 20, "tool_timeout_seconds": 10}):
            with self.assertRaises(ValueError):
                ProgressWatch(**kwargs)
        watch = ProgressWatch(idle_timeout_seconds=10, clock=self.clock)
        self.assertEqual(1800, watch.tool_timeout_seconds)


if __name__ == "__main__":
    unittest.main()
