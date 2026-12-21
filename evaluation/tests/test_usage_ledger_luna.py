"""Focused token-ledger tests for deduplication, interval coverage and cache semantics."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from usage import UsageLedger, build_token_usage, markdown_usage, metrics  # noqa: E402


HKT = timezone(timedelta(hours=8))
START = datetime(2026, 11, 16, tzinfo=HKT).timestamp()
END = START + 86400


class UsageLedgerTests(unittest.TestCase):
    def _ledger(self, file="fixture.jsonl"):
        return UsageLedger(file, START, END)

    def _started(self, ledger, *, turn="turn-1", at=None, session="session-1"):
        at = START + 10 if at is None else at
        ledger.observe({"type": "session_meta", "payload": {"id": session}}, 1)
        ledger.observe({"type": "event_msg", "timestamp": at, "payload": {
            "type": "task_started", "turn_id": turn, "started_at": at}}, 2)

    def test_modern_response_usage_is_interval_bound_and_cache_is_input_subset(self):
        ledger = self._ledger()
        self._started(ledger)
        ledger.observe({"type": "token_usage_record", "timestamp": START + 15,
                        "payload": {"response_id": "resp-1", "turn_id": "turn-1",
                                    "session_id": "session-1", "usage": {
                                        "input_tokens": 100, "output_tokens": 20,
                                        "cached_input_tokens": 25,
                                        "reasoning_output_tokens": 8}}}, 3)
        result = ledger.finish()
        self.assertEqual("response", result["family"])
        record = result["records"][0]
        self.assertTrue(record["counted"])
        self.assertEqual("contained", record["window_status"])
        self.assertEqual(100, record["metrics"]["input_tokens"])
        self.assertEqual(25, record["metrics"]["cached_input_tokens"])
        self.assertEqual(8, record["metrics"]["reasoning_output_tokens"])
        self.assertEqual(120, record["metrics"]["total_tokens"])

    def test_modern_records_take_precedence_over_mirrored_cumulative_snapshots(self):
        ledger = self._ledger()
        self._started(ledger)
        ledger.observe({"type": "event_msg", "timestamp": START + 12, "payload": {
            "type": "token_count", "info": {"total_token_usage": {
                "input_tokens": 500, "output_tokens": 80}}}}, 3)
        payload = {"response_id": "resp-1", "turn_id": "turn-1", "usage": {
            "input_tokens": 100, "output_tokens": 20}}
        ledger.observe({"type": "token_usage_record", "timestamp": START + 15,
                        "payload": payload}, 4)
        # A duplicate response record merges component maxima, not a sum.
        ledger.observe({"type": "token_usage_record", "timestamp": START + 16,
                        "payload": {**payload, "usage": {"input_tokens": 90, "output_tokens": 21}}}, 5)
        result = ledger.finish()
        self.assertEqual(1, len(result["records"]))
        self.assertEqual("response", result["family"])
        self.assertEqual(100, result["records"][0]["metrics"]["input_tokens"])
        self.assertEqual(21, result["records"][0]["metrics"]["output_tokens"])
        self.assertGreaterEqual(result["duplicates"], 1)

    def test_missing_turn_start_and_cross_day_interval_are_not_counted(self):
        ledger = self._ledger()
        ledger.observe({"type": "token_usage_record", "timestamp": START + 15,
                        "payload": {"response_id": "no-start", "usage": {
                            "input_tokens": 12, "output_tokens": 4}}}, 1)
        record = ledger.finish()["records"][0]
        self.assertFalse(record["counted"])
        self.assertEqual("unknown_start", record["window_status"])
        self.assertEqual("partial", record["coverage_status"])

        overlap = self._ledger("overlap.jsonl")
        self._started(overlap, at=START - 10)
        overlap.observe({"type": "token_usage_record", "timestamp": START + 5,
                         "payload": {"response_id": "overlap", "turn_id": "turn-1", "usage": {
                             "input_tokens": 12, "output_tokens": 4}}}, 3)
        row = overlap.finish()["records"][0]
        self.assertFalse(row["counted"])
        self.assertEqual("overlap", row["window_status"])

    def test_midnight_end_is_exclusive_and_future_records_are_not_in_daily_report(self):
        ledger = self._ledger()
        self._started(ledger, turn="before-end", at=END - 10)
        ledger.observe({"type": "token_usage_record", "timestamp": END,
                        "payload": {"response_id": "ends-at-midnight", "turn_id": "before-end",
                                    "usage": {"input_tokens": 10, "output_tokens": 2}}}, 3)
        ledger.observe({"type": "event_msg", "timestamp": END + 20, "payload": {
            "type": "task_started", "turn_id": "future", "started_at": END + 20}}, 4)
        ledger.observe({"type": "token_usage_record", "timestamp": END + 25,
                        "payload": {"response_id": "future-response", "turn_id": "future",
                                    "usage": {"input_tokens": 40, "output_tokens": 7}}}, 5)
        result = ledger.finish()
        # Exact midnight is end-exclusive. Its preceding-turn bound remains visible
        # as an overlap, but contributes to neither complete nor observed totals.
        self.assertEqual(1, len(result["records"]))
        self.assertEqual("overlap", result["records"][0]["window_status"])
        self.assertFalse(result["records"][0]["counted"])
        self.assertFalse(result["records"][0]["observed_in_window"])
        self.assertEqual(0, result["duplicates"])

    def test_reported_session_identity_and_anonymous_response_are_required_for_counting(self):
        ledger = self._ledger("identity.jsonl")
        ledger.observe({"type": "token_usage_record", "timestamp": START + 15,
                        "payload": {"response_id": "response-only", "usage": {
                            "input_tokens": 10, "output_tokens": 2}}}, 1)
        result = ledger.finish(session_id="fallback-should-not-bind")
        row = result["records"][0]
        self.assertFalse(result["session_identity_known"])
        self.assertFalse(row["counted"])
        self.assertEqual("partial", row["coverage_status"])

    def test_legacy_cumulative_reset_stays_unknown_instead_of_negative_delta(self):
        ledger = self._ledger()
        def snapshot(at, input_tokens, output_tokens):
            ledger.observe({"type": "event_msg", "timestamp": at, "payload": {
                "type": "token_count", "info": {"total_token_usage": {
                    "input_tokens": input_tokens, "output_tokens": output_tokens}}}}, 1)
        snapshot(START - 10, 100, 20)
        snapshot(START + 5, 130, 25)
        snapshot(START + 10, 4, 1)
        result = ledger.finish()
        reset_rows = [r for r in result["records"] if r["basis"] == "cumulative_reset_unknown"]
        self.assertEqual(1, len(reset_rows))
        self.assertIsNone(reset_rows[0]["metrics"]["input_tokens"])
        self.assertEqual(1, result["resets"])

    def test_claude_cache_components_are_included_in_input_not_added_twice(self):
        value = metrics({"input_tokens": 20, "cache_read_input_tokens": 5,
                         "cache_creation_input_tokens": 2, "output_tokens": 6,
                         "output_tokens_details": {"thinking_tokens": 3}}, "claude")
        self.assertEqual(27, value["input_tokens"])
        self.assertEqual(20, value["uncached_input_tokens"])
        self.assertEqual(5, value["cached_input_tokens"])
        self.assertEqual(2, value["cache_creation_input_tokens"])
        self.assertEqual(3, value["reasoning_output_tokens"])
        self.assertEqual(33, value["total_tokens"])

    def test_explicit_excludes_cache_adds_only_when_read_and_creation_counts_are_known(self):
        complete = metrics({"input_tokens": 100, "input_tokens_semantics": "excludes_cache",
                            "cached_input_tokens": 20, "cache_creation_input_tokens": 10,
                            "output_tokens": 5})
        self.assertEqual(130, complete["input_tokens"])
        self.assertEqual(100, complete["uncached_input_tokens"])
        missing_cache_create = metrics({"input_tokens": 100, "input_tokens_semantics": "excludes_cache",
                                        "cached_input_tokens": 20, "output_tokens": 5})
        self.assertIsNone(missing_cache_create["input_tokens"])

    def test_explicit_unknown_input_semantics_remain_partial(self):
        ledger = self._ledger("unknown-semantics.jsonl")
        self._started(ledger)
        ledger.observe({"type": "token_usage_record", "timestamp": START + 15,
                        "payload": {"response_id": "unknown-semantics", "turn_id": "turn-1",
                                    "usage": {"input_tokens": 100, "output_tokens": 20,
                                              "input_tokens_semantics": "provider_reported_unspecified"}}}, 3)
        row = ledger.finish()["records"][0]
        self.assertEqual("partial", row["coverage_status"])
        self.assertFalse(row["counted"])
        self.assertIsNone(row["metrics"]["input_tokens"])
        self.assertEqual("provider_reported_unspecified", row["reported_input_tokens_semantics"])

    def test_explicit_includes_cache_uses_reported_input_without_adding_cache_again(self):
        value = metrics({"input_tokens": 100, "input_tokens_semantics": "includes_cache",
                         "cached_input_tokens": 20, "cache_creation_input_tokens": 10,
                         "output_tokens": 5})
        self.assertEqual(100, value["input_tokens"])
        self.assertEqual(70, value["uncached_input_tokens"])

    def test_live_archive_copies_deduplicate_by_harness_session_and_response(self):
        ledger = self._ledger()
        self._started(ledger)
        ledger.observe({"type": "token_usage_record", "timestamp": START + 15,
                        "payload": {"response_id": "resp-1", "turn_id": "turn-1", "usage": {
                            "input_tokens": 100, "output_tokens": 20}}}, 3)
        token_usage = ledger.finish()
        file_results = [
            {"source_id": "yonbuddy", "role": "primary", "active": True, "token_usage": token_usage},
            {"source_id": "yonbuddy-archived", "role": "primary", "active": True, "token_usage": token_usage},
        ]
        result = build_token_usage(file_results)
        self.assertEqual(1, result["coverage"]["session_count"])
        self.assertEqual(1, len(result["records"]))
        self.assertEqual(2, result["sessions"][0]["file_copies"])
        self.assertEqual(100, result["by_harness"][0]["input_tokens"])
        self.assertEqual(20, result["by_harness"][0]["output_tokens"])

    def test_combined_report_retains_explicit_window_and_markdown_unknowns(self):
        ledger = self._ledger()
        self._started(ledger)
        ledger.observe({"type": "token_usage_record", "timestamp": START + 15,
                        "payload": {"response_id": "resp-1", "turn_id": "turn-1", "usage": {
                            "input_tokens": 100, "output_tokens": 20}}}, 3)
        token_usage = build_token_usage([{"source_id": "yonbuddy", "role": "primary",
            "active": True, "token_usage": ledger.finish()}],
            window={"start": START, "end": END})
        self.assertEqual({"start": START, "end": END}, token_usage["window"])
        md = "\n".join(markdown_usage(token_usage))
        self.assertIn("Reported token usage", md)
        self.assertIn("Contained totals include only entire known accounting intervals", md)
        self.assertIn("yonbuddy", md)
        self.assertIn("100 / 20", md)


if __name__ == "__main__":
    unittest.main()
