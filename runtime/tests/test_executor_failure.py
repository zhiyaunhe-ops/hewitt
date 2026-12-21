"""Synthetic Codex JSONL fixtures, not claims of a live provisioning outage."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dsh"))

import executor_failure
from executor_failure import classify_executor_failure


MARKER = "app runtime provisioning service is unavailable"


def command(output=MARKER, *, status="failed", exit_code=-1, **extra):
    return {"type": "item.completed", "item": {"id": "item-command", "type": "command_execution",
            "command": "do not expose the command", "status": status, "exit_code": exit_code,
            "aggregated_output": output, **extra}}


def mcp(message=MARKER, *, status="failed", **extra):
    return {"type": "item.completed", "item": {"id": "item-mcp", "type": "mcp_tool_call",
            "server": "server", "tool": "tool", "arguments": {"token": "SECRET"},
            "status": status, "error": {"message": message}, **extra}}


class ExecutorFailureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.run = {"provider": "codex-installed", "provider_type": "codex", "request_id": "request-1",
                    "status": "finished", "process_id": 123, "returncode": 0,
                    "provider_session_id": "thread-1", "artifact_dir": str(self.directory)}

    def write(self, events, **run_updates):
        self.run.update(run_updates)
        (self.directory / "run.json").write_text(json.dumps(self.run), encoding="utf-8")
        all_events = [{"type": "thread.started", "thread_id": "thread-1"}, *events,
                      {"type": "turn.completed", "usage": {}}]
        (self.directory / "stdout.log").write_text("\n".join(json.dumps(event) for event in all_events), encoding="utf-8")

    def classify(self, **kwargs):
        return classify_executor_failure(self.directory, request_id="request-1", provider="codex-installed", **kwargs)

    def test_native_failed_command_provisioning_evidence_is_eligible(self):
        self.write([command()])
        result = self.classify()
        self.assertEqual("provisioning_unavailable", result["kind"])
        self.assertTrue(result["eligible_for_fallback"])
        self.assertTrue(result["terminal_confirmed"])
        self.assertEqual(["command_execution"], result["affected_categories"])
        proof = result["evidence"]["observations"][0]
        self.assertEqual(2, proof["line"])
        self.assertEqual(64, len(proof["line_sha256"]))

    def test_failed_command_without_exit_code_can_report_native_launch_error(self):
        self.write([command(exit_code=None)])
        self.assertEqual("provisioning_unavailable", self.classify()["kind"])

    def test_mcp_native_error_and_error_result_are_supported(self):
        for event in (mcp(), mcp(error=None, status="completed", result={"isError": True,
                      "content": [{"type": "text", "text": MARKER}]})):
            with self.subTest(event=event):
                self.write([event])
                result = self.classify()
                self.assertEqual("provisioning_unavailable", result["kind"])
                self.assertEqual(["mcp_tool_call"], result["affected_categories"])

    def test_assistant_claim_final_text_and_command_arguments_do_not_prove_failure(self):
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": MARKER}},
                  {"type": "item.completed", "item": {"type": "reasoning", "text": MARKER}},
                  command("no such file", exit_code=2, status="completed", command=MARKER)]
        self.write(events)
        self.run["note"] = MARKER
        (self.directory / "run.json").write_text(json.dumps(self.run), encoding="utf-8")
        (self.directory / "stderr.log").write_text(MARKER, encoding="utf-8")
        result = self.classify()
        self.assertEqual("none", result["kind"])
        self.assertFalse(result["eligible_for_fallback"])

    def test_command_printing_marker_or_mcp_successful_result_is_not_service_outage(self):
        for event in (command(status="completed", exit_code=0),
                      command(status="completed", exit_code=1),
                      command(status="failed", exit_code=1),
                      mcp(status="completed", error=None, result={"content": [{"type": "text", "text": MARKER}]})):
            with self.subTest(event=event):
                self.write([event])
                self.assertFalse(self.classify()["eligible_for_fallback"])

    def test_general_business_errors_and_filesystem_permission_errors_are_not_outage(self):
        for event in (command("Permission denied: /data/private", exit_code=1),
                      command("Database constraint failed", exit_code=2),
                      mcp("Invoice validation failed"), mcp("Invoice approval denied"),
                      mcp(status="completed", error=None, result={"isError": True,
                           "content": [{"type": "text", "text": "Invoice approval denied by manager"}]})):
            with self.subTest(event=event):
                self.write([event])
                self.assertEqual("none", self.classify()["kind"])

    def test_actual_approval_and_host_policy_refusals_are_not_fallback_reasons(self):
        for event in (command("Approval denied by user"), command("Command rejected by host policy"),
                      mcp(error={"code": "approval_required", "message": "Need user decision"}),
                      mcp("Tool approval required before execution")):
            with self.subTest(event=event):
                self.write([event])
                result = self.classify()
                self.assertEqual("approval_required", result["kind"])
                self.assertFalse(result["eligible_for_fallback"])

    def test_noninteractive_mcp_denial_is_not_repaired_by_listing_resources(self):
        refusal = "MCP tool call requires approval, but approval policy is never"
        listing = mcp(status="completed", error=None, tool="list_mcp_resources")
        for events in ([mcp(refusal), command(), listing], [mcp(refusal), listing]):
            self.write(events)
            result = self.classify()
            self.assertEqual("approval_required", result["kind"])
            self.assertFalse(result["eligible_for_fallback"])

    def test_approval_boundary_overrides_provisioning_failure_in_any_order(self):
        denial = command("Approval denied by user")
        for events in ([mcp(), denial], [denial, mcp()]):
            self.write(events)
            result = self.classify()
            self.assertEqual("approval_required", result["kind"])
            self.assertFalse(result["eligible_for_fallback"])

    def test_later_same_category_success_suppresses_provisioning_failure(self):
        for events, category in (([command(), command("ok", status="completed", exit_code=0)], "command_execution"),
                                 ([mcp(), mcp(status="completed", error=None, server="different-server", result={})], "mcp_tool_call")):
            self.write(events)
            result = self.classify()
            self.assertEqual("none", result["kind"])
            self.assertEqual([category], result["recovered_categories"])
            self.assertFalse(result["eligible_for_fallback"])

    def test_success_before_failure_does_not_hide_new_failure(self):
        self.write([command("ok", status="completed", exit_code=0), command()])
        self.assertTrue(self.classify()["eligible_for_fallback"])

    def test_success_of_other_category_does_not_overclaim_affected_category_recovery(self):
        self.write([command(), mcp(status="completed", error=None, result={})])
        result = self.classify()
        self.assertEqual(["command_execution"], result["affected_categories"])
        self.assertTrue(result["eligible_for_fallback"])

    def test_exact_request_and_provider_and_session_must_match(self):
        for updates, reason in (({"request_id": "another-request"}, "request_mismatch"),
                                ({"provider": "another-provider"}, "provider_mismatch"),
                                ({"provider_session_id": "another-thread"}, "session_mismatch")):
            original = dict(self.run)
            self.write([command()], **updates)
            result = self.classify()
            self.assertEqual("inconclusive", result["kind"])
            self.assertEqual(reason, result["reason"])
            self.assertFalse(result["eligible_for_fallback"])
            self.run = original

    def test_explicit_foreign_request_event_invalidates_log(self):
        event = command()
        event["request_id"] = "another-request"
        self.write([event])
        self.assertEqual("mixed_request_log", self.classify()["reason"])

    def test_running_unknown_or_unproven_process_is_never_eligible(self):
        for updates in ({"status": "running"}, {"status": "unknown"}, {"returncode": None},
                        {"process_id": None}, {"process_id": 0}, {"returncode": False}, {"process_exited": False}):
            original = dict(self.run)
            self.write([command()], **updates)
            result = self.classify()
            self.assertFalse(result["terminal_confirmed"])
            self.assertFalse(result["eligible_for_fallback"])
            self.run = original

    def test_wrong_artifact_directory_is_rejected(self):
        self.write([command()], artifact_dir=str(self.directory / "another"))
        self.assertEqual("artifact_directory_mismatch", self.classify()["reason"])

    def test_generic_command_provider_is_not_native_codex_jsonl(self):
        self.write([command()], provider_type="command")
        result = self.classify()
        self.assertEqual("none", result["kind"])
        self.assertFalse(result["eligible_for_fallback"])

    def test_only_completed_native_event_can_classify_failure(self):
        event = command()
        event["type"] = "item.started"
        self.write([event])
        self.assertEqual("none", self.classify()["kind"])

    def test_oversized_or_malformed_logs_do_not_hide_later_recovery(self):
        self.write([command(), command("ok", status="completed", exit_code=0)])
        result = self.classify(max_log_bytes=100)
        self.assertEqual("inconclusive", result["kind"])
        self.assertFalse(result["eligible_for_fallback"])
        with (self.directory / "stdout.log").open("a", encoding="utf-8") as stream:
            stream.write("\n{broken JSON")
        self.assertEqual("malformed_jsonl", self.classify()["reason"])

    def test_missing_and_oversized_run_files_are_inconclusive(self):
        self.assertEqual("inconclusive", self.classify()["kind"])
        self.write([command()])
        self.assertEqual("inconclusive", self.classify(max_run_bytes=10)["kind"])

    def test_artifact_change_during_scan_prevents_positive_decision(self):
        self.write([command()])
        original = executor_failure._native_observation

        def mutate(item):
            with (self.directory / "stdout.log").open("a", encoding="utf-8") as stream:
                stream.write("\n" + json.dumps(command("ok", status="completed", exit_code=0)))
            return original(item)

        with patch.object(executor_failure, "_native_observation", side_effect=mutate):
            result = self.classify()
        self.assertEqual("artifact_changed_during_scan", result["reason"])
        self.assertFalse(result["eligible_for_fallback"])

    def test_evidence_is_bounded_and_never_echoes_secrets_or_commands(self):
        self.write([mcp(MARKER + " password=SECRET-OUT Bearer SECRET-BEARER",
                        arguments={"api_key": "SECRET-IN"}) for _ in range(50)])
        result = self.classify()
        encoded = json.dumps(result)
        self.assertEqual("provisioning_unavailable", result["kind"])
        self.assertNotIn("SECRET", encoded)
        self.assertNotIn("arguments", encoded)
        self.assertNotIn("Bearer", encoded)
        self.assertLessEqual(len(result["evidence"]["observations"]), 8)
        self.assertLess(len(encoded), 3000)


if __name__ == "__main__":
    unittest.main()
