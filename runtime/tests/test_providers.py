"""Provider transport contract, bounded to deterministic local fixtures."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import providers


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "provider_stub.py"


class ProviderContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.cwd = base / "cwd"
        self.cwd.mkdir()
        self.artifacts = base / "artifacts"

    def tearDown(self):
        self.temp.cleanup()

    def provider(self, mode="done"):
        return providers.CommandProvider({
            "name": "fixture",
            "command": [sys.executable, str(FIXTURE)],
            "cwd": str(self.cwd),
            "artifact_dir": str(self.artifacts),
            "env": {"YONCLAW_PROVIDER_MODE": mode},
        })

    @staticmethod
    def context():
        return {"task": {"id": "task-1", "goal": "verify fixture"},
                "item": {"id": "item-1", "checkpoint": {"cursor": 4}}}

    def test_command_provider_returns_normalized_result_and_durable_artifacts(self):
        provider = self.provider()
        events = []
        result = provider.run(self.context(), "request-1", timeout=2, on_event=events.append)
        self.assertEqual("done", result["decision"])
        self.assertEqual({"records": 3}, result["evidence"]["observed"])
        self.assertEqual({"input_tokens": 9, "output_tokens": 4, "cost": None}, result["usage"])
        self.assertTrue(any(event["type"] == "provider.started" for event in events))
        artifact = self.artifacts / next(self.artifacts.iterdir()).name
        self.assertEqual(self.context(), json.loads((artifact / "context.json").read_text(encoding="utf-8")))
        self.assertEqual("finished", json.loads((artifact / "run.json").read_text(encoding="utf-8"))["status"])
        self.assertEqual("done", json.loads((artifact / "result.json").read_text(encoding="utf-8"))["decision"])

    def test_provider_refuses_duplicate_request_id_instead_of_reexecuting(self):
        provider = self.provider()
        provider.run(self.context(), "same-request", timeout=2)
        with self.assertRaisesRegex(providers.ProviderError, "inspect before any new attempt"):
            provider.run(self.context(), "same-request", timeout=2)
        self.assertEqual(1, len(list(self.artifacts.iterdir())))

    def test_fixture_continue_and_wait_shapes_are_preserved(self):
        continued = self.provider("continue").run(self.context(), "continue-1", timeout=2)
        self.assertEqual("continue", continued["decision"])
        self.assertEqual({"step": "middle"}, continued["checkpoint"])
        waited = self.provider("wait").run(self.context(), "wait-1", timeout=2)
        self.assertEqual("wait", waited["decision"])
        self.assertEqual("fixture.ready", waited["wait_for"])

    def test_nonzero_exit_invalid_json_and_timeout_keep_failure_artifact(self):
        for mode, request, phrase, timeout in (
            ("fail", "failure-1", "exited 3", 2),
            ("bad-json", "bad-json-1", "one JSON object", 2),
            ("timeout", "timeout-1", "timed out", 0.2),
        ):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(providers.ProviderError, phrase) as captured:
                    self.provider(mode).run(self.context(), request, timeout=timeout)
                self.assertTrue(captured.exception.artifact_dir)
                record = json.loads((Path(captured.exception.artifact_dir) / "run.json").read_text(encoding="utf-8"))
                self.assertEqual("failed", record["status"])
                self.assertTrue(record.get("error"))

    def test_normalizer_rejects_ambiguous_or_unbounded_results(self):
        context = self.context()
        with self.assertRaisesRegex(providers.ProviderError, "decision must be"):
            providers.normalize_result({"decision": "unknown"}, context)
        with self.assertRaisesRegex(providers.ProviderError, "wait requires"):
            providers.normalize_result({"decision": "wait"}, context)
        with self.assertRaisesRegex(providers.ProviderError, "evidence"):
            providers.normalize_result({"decision": "done"}, context)
        with self.assertRaisesRegex(providers.ProviderError, "supplied together"):
            providers.normalize_result({"decision": "done", "bridge_url": "http://localhost", "evidence": {}}, context)
        with self.assertRaisesRegex(providers.ProviderError, "usage"):
            providers.normalize_result({"decision": "done", "evidence": {}, "usage": {"input_tokens": -1}}, context)


if __name__ == "__main__":
    unittest.main()
