"""Deterministic command-provider fixture for orchestration tests."""
import json
import os
import sys
import time

context = json.load(sys.stdin)
mode = os.environ.get("YONCLAW_PROVIDER_MODE", "done")
if mode == "timeout":
    time.sleep(10)
elif mode == "auto":
    if context["item"].get("checkpoint", {}).get("turn") != 1:
        result = {"decision": "continue", "checkpoint": {"turn": 1}, "note": "first segment"}
    else:
        result = {
            "decision": "done", "checkpoint": {"turn": 2},
            "evidence": {"summary": "fixture verified its local test input", "source": "fixture input",
                         "expected": {"records": 3}, "observed": {"records": 3}},
            "note": "second segment",
        }
elif mode == "continue":
    result = {"decision": "continue", "checkpoint": {"step": "middle"}, "note": "continue"}
elif mode == "wait":
    result = {"decision": "wait", "checkpoint": {"step": "wait"}, "wait_for": "fixture.ready", "note": "waiting"}
elif mode == "blocked":
    result = {"decision": "blocked", "checkpoint": {"step": "blocked"}, "note": "blocked"}
elif mode == "blocked-with-receipt":
    result = {"decision": "blocked", "checkpoint": {"step": "blocked"},
              "note": "Reviewer credentials unavailable",
              "failure_receipt": {
                  "format": "toolkit.failure.v1", "failure_level": "execution_stop",
                  "goal_achievability": "unproven", "category": "external_blocker",
                  "summary": "Reviewer credentials unavailable",
                  "tried": [{"hypothesis": "Open portal as reviewer", "action": "GET /delivery",
                             "observed": "403", "evidence": "fixture#1", "ruled_out": True}],
                  "consulted_sources": [{"source": "live_system", "reference": "GET /delivery",
                                         "finding": "Requires reviewer role"}],
                  "remaining_hypotheses": [{"hypothesis": "Grant reviewer access",
                                           "next_action": "Ask admin to grant test role",
                                           "requires": "external_access"}],
                  "unblock_condition": "Reviewer role granted for test account", "continuable": False}}
elif mode == "bad-json":
    print("not json")
    raise SystemExit(0)
elif mode == "fail":
    print("fixture failure", file=sys.stderr)
    raise SystemExit(3)
else:
    result = {
        "decision": "done",
        "checkpoint": {"step": "verified", "context_task": context["task"]["id"]},
        "evidence": {
            "summary": "Fixture read and compared the supplied local file contents",
            "source": "tests/fixtures/provider_stub.py",
            "expected": {"records": 3},
            "observed": {"records": 3},
        },
        "usage": {"input_tokens": 9, "output_tokens": 4},
        "note": "fixture completed",
    }
print(json.dumps(result, ensure_ascii=False))
