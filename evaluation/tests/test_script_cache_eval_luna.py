from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dsh_sync  # noqa: E402


DAY_START = 1_795_507_200_000  # 2026-11-24 00:00 UTC
DAY_END = DAY_START + 86_400_000


def fact(event_id, visit_id, kind, offset, **fields):
    return {
        "eventId": event_id,
        "observedAt": DAY_START + offset,
        "runId": f"run-{visit_id}",
        "visitId": visit_id,
        "kind": kind,
        "edition": "premium",
        "node": "Script Node",
        "scriptId": "script-1",
        "version": "v1",
        **fields,
    }


def group_for(result, *, version="v1"):
    matches = [group for group in result["groups"]
               if group.get("version") == version and group.get("script_id") == "script-1"]
    if len(matches) != 1:
        raise AssertionError(f"expected one script-1/{version} group; got {matches!r}")
    return matches[0]


class ScriptCacheEvalTests(unittest.TestCase):
    def test_browser_event_retains_structured_cache_facts_from_result(self):
        calls = {}
        dsh_sync.browser_event({"type": "tool/call", "seq": 1, "time": DAY_START,
            "data": {"name": "mcp__browser-ai__run_begin", "callId": "call-1",
                     "arguments": '{"goal":"inspect"}'}}, "session-1", calls)
        cache_fact = fact("lookup", "visit-1", "lookup", 100, matched=True)
        result = dsh_sync.browser_event({"type": "tool/result", "seq": 2, "time": DAY_START + 1,
            "data": {"message": {"toolCallId": "call-1", "isError": False,
                     "content": [{"type": "text", "text": '{"data":{"scriptCacheEval":['
                                + __import__("json").dumps(cache_fact) + "]}}"}]}}},
            "session-1", calls)
        self.assertEqual(result["script_cache_eval"], [cache_fact])

    def test_same_visit_guidance_and_exact_version_execution_are_counted_once(self):
        rows = [
            fact("lookup", "visit-1", "lookup", 100, matched=True),
            fact("guidance", "visit-1", "guidance", 200, guidanceId="guide-1"),
            fact("execute", "visit-1", "execution", 300, guidanceId="guide-1", executionId="exec-1"),
            fact("verify", "visit-1", "verification", 400, executionId="exec-1",
                 observationId="obs-1", outcome="succeeded"),
            # Replayed native facts must not inflate any metric.
            fact("execute", "visit-1", "execution", 300, executionId="exec-1"),
        ]

        result = dsh_sync.script_cache_eval(rows, DAY_START, DAY_END)

        self.assertEqual(result["coverage"], "observed")
        group = group_for(result)
        self.assertEqual(group["opportunities"], 1)
        self.assertEqual(group["matched"], 1)
        self.assertEqual(group["guided"], 1)
        self.assertEqual(group["used"], 1)
        self.assertEqual(group["verified"], 1)
        self.assertEqual(group["explored"], 0)
        self.assertEqual(group["attempts"], 1)
        self.assertEqual(group["verification_unknown"], 0)

    def test_matching_requires_guidance_before_execution_and_same_version(self):
        rows = [
            fact("lookup-v1", "visit-1", "lookup", 100, matched=True),
            fact("early-exec", "visit-1", "execution", 150,
                 guidanceId="guide-1", executionId="exec-early"),
            fact("guide-v1", "visit-1", "guidance", 200, guidanceId="guide-1"),
            fact("after-guide", "visit-1", "execution", 300,
                 guidanceId="guide-1", executionId="exec-late"),
            fact("lookup-v2", "visit-2", "lookup", 400, matched=True, version="v2"),
            fact("guide-v2", "visit-2", "guidance", 500, version="v2", guidanceId="guide-2"),
            fact("exec-v2", "visit-2", "execution", 600, version="v2",
                 guidanceId="guide-1", executionId="exec-v2"),
        ]

        result = dsh_sync.script_cache_eval(rows, DAY_START, DAY_END)

        self.assertEqual(group_for(result, version="v1")["guided"], 1)
        self.assertEqual(group_for(result, version="v1")["used"], 1)
        self.assertEqual(group_for(result, version="v1")["attempts"], 1)
        self.assertEqual(group_for(result, version="v2")["guided"], 1)
        self.assertEqual(group_for(result, version="v2")["used"], 0)

    def test_receipt_before_midnight_includes_later_verification_and_excludes_prior_visit(self):
        rows = [
            # This prior visit is outside the requested window and cannot satisfy current usage.
            fact("prior-guide", "prior", "guidance", -86_400_000, guidanceId="old-guide"),
            fact("prior-exec", "prior", "execution", -86_399_000, executionId="old-exec"),
            fact("lookup", "visit-1", "lookup", DAY_END - DAY_START - 30_000, matched=True),
            fact("guide", "visit-1", "guidance", DAY_END - DAY_START - 20_000, guidanceId="guide-1"),
            fact("exec", "visit-1", "execution", DAY_END - DAY_START - 10_000,
                 guidanceId="guide-1", executionId="exec-1"),
            # Outcome arrives after midnight but belongs to the in-window execution receipt.
            {**fact("verify", "visit-1", "verification", 86_410_000,
                    executionId="exec-1", observationId="obs-1", outcome="succeeded")},
        ]

        result = dsh_sync.script_cache_eval(rows, DAY_START, DAY_END)

        group = group_for(result)
        self.assertEqual(group["opportunities"], 1)
        self.assertEqual(group["used"], 1)
        self.assertEqual(group["verified"], 1)
        self.assertEqual(group["attempts"], 1)
        self.assertEqual(len(result["visits"]), 1)

    def test_exploration_fallback_and_unknown_verification_are_reported(self):
        rows = [
            fact("lookup", "visit-1", "lookup", 100, matched=True),
            fact("guide", "visit-1", "guidance", 200, guidanceId="guide-1"),
            fact("exec", "visit-1", "execution", 300, guidanceId="guide-1", executionId="exec-1"),
            fact("fallback", "visit-1", "execution", 350, guidanceId="guide-1",
                 executionId="exec-1", fallbackReason="retry_after_error"),
            fact("verify", "visit-1", "verification", 400, executionId="exec-1",
                 observationId="obs-1", outcome="unknown"),
            fact("lookup-2", "visit-2", "lookup", 500, matched=True),
            fact("explore", "visit-2", "exploration", 600, fallbackReason="manual_search"),
        ]

        result = dsh_sync.script_cache_eval(rows, DAY_START, DAY_END)

        group = group_for(result)
        self.assertEqual(group["opportunities"], 2)
        self.assertEqual(group["matched"], 2)
        self.assertEqual(group["explored"], 1)
        self.assertEqual(group["attempts"], 1)
        self.assertEqual(group["verified"], 0)
        self.assertEqual(group["verification_unknown"], 1)
        self.assertIn("manual_search", group["fallback_reasons"])
        self.assertIn("retry_after_error", group["fallback_reasons"])

    def test_empty_and_legacy_only_input_have_unknown_coverage(self):
        for rows in ([], [{"eventId": "legacy", "observedAt": DAY_START + 100,
                           "kind": "lookup", "matched": True} ]):
            with self.subTest(rows=rows):
                result = dsh_sync.script_cache_eval(rows, DAY_START, DAY_END)
                self.assertEqual(result["coverage"], "unknown")

    def test_window_is_start_inclusive_and_end_exclusive(self):
        rows = [
            fact("at-start", "visit-1", "lookup", 0, matched=True),
            fact("at-end", "visit-2", "lookup", DAY_END - DAY_START, matched=True),
        ]
        result = dsh_sync.script_cache_eval(rows, DAY_START, DAY_END)
        self.assertEqual(sum(g["opportunities"] for g in result["groups"]), 1)
        self.assertEqual(len(result["visits"]), 1)


if __name__ == "__main__":
    unittest.main()
