import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from start_gate import StartGate, TurnHealth


class StartGateTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.gate = StartGate(None, lambda: self.now)

    def test_spacing_from_native_spawn_not_claim(self):
        first, second = object(), object()
        self.gate.starting(first)
        self.now = 45
        self.assertTrue(self.gate.blocked())
        self.gate.spawned(first)
        self.now = 54.99
        self.assertTrue(self.gate.blocked())
        self.now = 55
        self.assertIsNone(self.gate.blocked())
        self.gate.starting(second)
        self.gate.finished(first)
        self.assertTrue(self.gate.blocked())
        self.gate.finished(second)
        self.now += 10
        self.assertIsNone(self.gate.blocked())

    def test_auth_denial_persists_until_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.gate.marker = Path(tmp) / "pause"
            self.gate.alert = Mock()
            for _ in range(3):
                self.gate.error("YongGPT 需要有效登录身份，请重新扫码登录")
            self.gate.alert.assert_called_once()
            self.assertEqual(self.gate.blocked(), "yoncode_login_required")
            self.gate.marker.unlink()
            self.assertIsNone(self.gate.blocked())

    def test_failed_turns_not_individual_retries(self):
        failed = TurnHealth()
        for _ in range(20):
            failed.observe(dict(sessionUpdate="error", message="310071"))
        for _ in range(3):
            self.assertIsNone(self.gate.blocked())
            self.gate.outcome(object(), failed, False)
        self.assertTrue(self.gate.blocked())
        self.now += 300
        self.assertIsNone(self.gate.blocked())
        probe = object()
        self.gate.starting(probe)
        self.gate.spawned(probe)
        self.now += 20
        self.assertTrue(self.gate.blocked())
        self.gate.outcome(probe, TurnHealth(), True)
        self.gate.finished(probe)
        self.assertIsNone(self.gate.blocked())

    def test_sustained_cpu_saturation_holds_until_fresh_window(self):
        from start_gate import CpuPressure
        samples = iter([(0, 0), (3, 100), (22, 200)])
        pressure = CpuPressure(lambda: self.now, lambda: next(samples))
        self.now = 10
        self.assertTrue(pressure.saturated())
        self.now = 19
        self.assertTrue(pressure.saturated())
        self.now = 20
        self.assertFalse(pressure.saturated())

    def test_sse_exception_backoff_and_business_isolation(self):
        failed = TurnHealth()
        failed.error("Streaming response contained no server-sent events")
        self.gate.error("UAT 重新扫码登录")
        self.assertIsNone(self.gate.blocked())
        for _ in range(3):
            self.gate.outcome(object(), failed, False)
        self.assertEqual(self.gate.blocked(), "yoncode_provider_backoff")

    def test_late_stream_failure_and_recovery(self):
        health = TurnHealth()
        for _ in range(310):
            health.observe(dict(sessionUpdate="tool_call"))
        health.observe(dict(type="error", message="upstream stream truncated"))
        self.gate.outcome(object(), health, False)
        self.assertEqual(self.gate.failures, 1)
        health.observe(dict(sessionUpdate="agent_message_chunk", content={"text":"ok"}))
        self.assertFalse(health.upstream)
        health.error("OpenAI streaming error: java.io.IOException: Tunnel failed, got: 502")
        self.gate.outcome(object(), health, False)
        self.assertEqual(self.gate.failures, 2)
        self.gate.outcome(object(), health, True)
        self.assertEqual(self.gate.failures, 0)

    def test_pause_blocks_all_claims_and_survives_restart(self):
        import bridge
        from threading import Event
        with tempfile.TemporaryDirectory() as tmp:
            binding = Path(tmp) / "worker.json"
            self.gate.marker = binding.with_suffix(".login-required")
            self.gate.alert = Mock()
            self.gate.error("YongGPT 需要有效登录身份，请重新扫码登录")
            called = Event()
            gate = StartGate(binding, notify=lambda: called.set())
            self.assertTrue(called.wait(2))
            scope = bridge.inherited_execution_scope({"_start_gate": gate, "_conductor_direct_items": {"one"}}, {})
            store = Mock()
            for result in (bridge.dispatch_one_shot(scope, store), bridge.dispatch_next(store, scope)):
                self.assertEqual(result.reason, "yoncode_login_required")
            self.assertFalse(store.mock_calls)

    def test_rate_feedback_ages_out_and_does_not_cancel_turn(self):
        turn = object()
        self.gate.starting(turn)
        self.gate.spawned(turn)
        for _ in range(20):
            self.gate.rates.record(300, 10)
        self.now = 12
        self.assertEqual(self.gate.blocked(), "yoncode_throughput_pacing")
        self.now = 60
        self.assertIsNone(self.gate.blocked())
        for _ in range(24):
            self.gate.rates.record(600, 10)
        self.now = 75
        self.assertEqual(self.gate.rates.interval(), 50)
        self.now = 380
        self.assertEqual(self.gate.rates.interval(), 10)
        self.gate.finished(turn)

    def test_partial_transcript_and_duplicate_reads(self):
        from throughput import SessionRates
        import json, time
        from datetime import datetime, timezone
        from uuid import uuid4
        rates = SessionRates(str(uuid4()), self.gate.rates)
        rates.started = time.time() - 30
        row = dict(type="inference_ended", sessionId=rates.session,
                   timestamp=datetime.now(timezone.utc).isoformat(),
                   metadata=dict(durationMs=10000, usage=dict(outputTokens=310)))
        with tempfile.TemporaryDirectory() as tmp:
            rates.path = Path(tmp) / "input.jsonl"
            rates.path.write_text(json.dumps(row))
            rates.collect()
            self.assertFalse(self.gate.rates.samples)
            with rates.path.open("a") as stream:
                stream.write("\n")
            rates.collect()
            rates.collect()
            self.assertEqual(len(self.gate.rates.samples), 1)
            self.assertEqual(self.gate.rates.samples[0][1:], (31, None))
