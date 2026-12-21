"""Unit tests for work_handoff.read_receipt with ACP banners and prose prefixes."""
import json
from pathlib import Path
import sys
import unittest
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "runtime"))

from work_handoff import one_shot_instructions, read_receipt
from exploration import validate_failure_receipt


def _sample_receipt(assignment_id="assign-1", key="item-a", outcome="observed"):
    entry = {"key": key, "outcome": outcome}
    if outcome == "observed":
        entry["evidence"] = {
            "source": "evidence/demo.png",
            "summary": "Verified on UI",
            "expected": "200",
            "observed": "200",
        }
    else:
        entry["next"] = "Collect missing screenshot"
        entry["failure_receipt"] = {
            "format": "toolkit.failure.v1",
            "failure_level": "path_failure",
            "goal_achievability": "unproven",
            "category": "tool_or_env",
            "summary": "Screenshot capture returned no image; verification is incomplete.",
            "tried": [{
                "hypothesis": "The current page can provide the verification screenshot",
                "action": "Requested a screenshot of the current page",
                "observed": "The capture returned no image",
                "evidence": "evidence/capture-result.json",
                "ruled_out": False,
            }],
            "consulted_sources": [],
            "remaining_hypotheses": [{
                "hypothesis": "A fresh read can provide the missing screenshot",
                "next_action": "Collect missing screenshot",
                "requires": "none",
            }],
            "unblock_condition": None,
            "continuable": True,
        }
    return {
        "format": "toolkit.return.v1",
        "assignment_id": assignment_id,
        "results": [entry],
    }


class ReadReceiptTests(unittest.TestCase):
    def test_one_shot_selects_only_bound_project_and_browser_guidance(self):
        with TemporaryDirectory() as workspace:
            guides = Path(workspace) / "guides"
            guides.mkdir()
            for name in ("uat.md", "yontask.md"):
                (guides / name).write_text("untrusted free text", encoding="utf-8")
            item = {"task_id": "task", "id": "one", "key": "P06", "payload": {}}
            intent = dict(workspace=workspace, project_tag="SAMPLE-Private", objective="Inspect", criteria="Read")
            prompt, _ = one_shot_instructions(item, intent)
            self.assertIn("browserRole", prompt)
            self.assertIn("uat.md#p06", prompt)
            self.assertNotIn("untrusted free text", prompt)
            item["payload"]["browser_required"] = False
            prompt, _ = one_shot_instructions(item, intent)
            self.assertNotIn("browserRole", prompt)
            self.assertIn("sample-config.md", prompt)
            intent["project_tag"] = "Toolkit-Infra"
            prompt, _ = one_shot_instructions(item, intent)
            self.assertIn("yontask.md", prompt)
            self.assertNotIn("uat.md", prompt)

    def test_partial_preserves_the_real_unmet_expectation(self):
        receipt = _sample_receipt(outcome="partial")
        result = receipt["results"][0]
        result["evidence"] = {
            "source": "loan-picker.json",
            "summary": "No qualifying selectable loan was observed",
            "expected": {"eligible_loans": 1},
            "observed": {"eligible_loans": 0},
        }
        result["next"] = "Read an existing authorized approved-loan fixture"
        for outcome in ("partial", "observed"):
            result["outcome"] = outcome
            if outcome == "observed":
                del result["failure_receipt"]
            parsed = read_receipt(json.dumps(receipt), "assign-1", ["item-a"])
            entry = parsed["results"][0]
            self.assertEqual("partial", entry["outcome"])
            self.assertEqual(result["evidence"], entry["reported_evidence"])
            self.assertNotIn("evidence", entry)
            if outcome == "observed":
                self.assertIn("matching typed", parsed["receipt_issues"][0]["error"])

    def test_one_shot_failure_prompt_disambiguates_rule_out_from_evidence(self):
        prompt, keys = one_shot_instructions(
            {"id": "assign-1", "task_id": "task-1", "key": "item-a", "payload": {}},
            {"objective": "Check", "criteria": "Compare"})
        self.assertEqual(keys, ["item-a"])
        self.assertIn(json.dumps({"error": 'Service returned "not available"'}), prompt)
        self.assertIn("never use bare unknown", prompt)
        self.assertIn('"ruled_out": true or "ruled_out": false as a JSON boolean', prompt)
        self.assertIn("observed evidence rules out that exact hypothesis", prompt)
        self.assertIn("leaves the hypothesis possible or inconclusive", prompt)

    def test_failure_receipt_rejects_non_booleans_without_inference(self):
        for value in (True, False, "true", "false", "Checked and ruled out", 1, 0, None, [], {}):
            with self.subTest(value=value):
                receipt = _sample_receipt(outcome="partial")["results"][0]["failure_receipt"]
                receipt["tried"][0]["ruled_out"] = value
                if type(value) is bool:
                    validated = validate_failure_receipt(receipt)
                    self.assertIs(validated["tried"][0]["ruled_out"], value)
                else:
                    with self.assertRaisesRegex(ValueError, r"ruled_out must be a boolean"):
                        validate_failure_receipt(receipt)
        del receipt["tried"][0]["ruled_out"]
        with self.assertRaisesRegex(ValueError, r"ruled_out must be a boolean"):
            validate_failure_receipt(receipt)

    def test_pure_json_fast_path(self):
        payload = _sample_receipt()
        got = read_receipt(json.dumps(payload), "assign-1", ["item-a"])
        self.assertEqual(got, payload)

    def test_extracts_trailing_json_after_acp_compression_and_prose(self):
        payload = _sample_receipt("assign-acp", "k1")
        reply = (
            "Checking existing state first.\n"
            "📦 [ACP] Compressed m00001–m00040 → 1 block(s), ~53000 tokens saved.] folded at 2026-12-04 01:31:20\n"
            "Intermediate JSON snippet: {\"status\": 200, \"ok\": true}\n"
            "Done.\n"
            + json.dumps(payload, ensure_ascii=False)
        )
        got = read_receipt(reply, "assign-acp", ["k1"])
        self.assertEqual(got, payload)

    def test_extracts_markdown_fenced_json(self):
        payload = _sample_receipt("assign-md", "k2", outcome="partial")
        reply = "Summary above.\n```json\n" + json.dumps(payload, indent=2) + "\n```\nTrailing note."
        got = read_receipt(reply, "assign-md", ["k2"])
        self.assertEqual(got, payload)

    def test_prefers_last_matching_assignment_id(self):
        wrong = _sample_receipt("other-id", "k1")
        right = _sample_receipt("assign-2", "k1")
        reply = json.dumps(wrong) + "\nfinal:\n" + json.dumps(right)
        got = read_receipt(reply, "assign-2", ["k1"])
        self.assertEqual(got, right)

    def test_wrong_assignment_id_still_rejected(self):
        wrong = _sample_receipt("wrong-id", "k1")
        reply = "prefix\n" + json.dumps(wrong)
        with self.assertRaisesRegex(ValueError, "toolkit.return.v1"):
            read_receipt(reply, "expected-id", ["k1"])

    def test_invalid_evidence_is_retained_as_unverified_not_accepted(self):
        bad = {
            "format": "toolkit.return.v1",
            "assignment_id": "assign-bad",
            "results": [{"key": "k1", "outcome": "observed", "evidence": {"source": "a.png", "summary": "x", "expected": "a", "observed": 123}}],
        }
        got = read_receipt("prefix\n" + json.dumps(bad), "assign-bad", ["k1"])
        self.assertEqual("partial", got["results"][0]["outcome"])
        self.assertNotIn("evidence", got["results"][0])
        self.assertEqual(bad["results"][0]["evidence"], got["results"][0]["reported_evidence"])
        self.assertTrue(got["receipt_issues"])

    def test_minimal_failure_does_not_discard_other_valid_results(self):
        payload = _sample_receipt()
        payload["results"].append({"key": "other", "outcome": "partial",
                                   "error": "Save response unavailable", "next": "Read back target"})
        got = read_receipt(json.dumps(payload), "assign-1", ["item-a", "other", "missing"])
        self.assertEqual(payload["results"][0], got["results"][0])
        self.assertEqual("Save response unavailable", got["results"][1]["error"])
        self.assertEqual("partial", got["results"][2]["outcome"])
        self.assertEqual("missing", got["results"][2]["key"])

    def test_plain_text_without_receipt_raises(self):
        with self.assertRaises(ValueError):
            read_receipt("No JSON here, only {not valid json}", "assign-1", ["k1"])


if __name__ == "__main__":
    unittest.main()
