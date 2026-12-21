import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'runtime'), str(ROOT/'dsh')]
from yoncode_first import FirstReview, eligible


class Pilot(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.item = dict(id="item", task_id="task", attempt=1, payload={})
        self.review = FirstReview(self.item, ["delivery"], "req", Path(folder.name))

    def step(self, fact="", output=None, **overrides):
        self.review.reset()
        if output is not None:
            self.review.observe(dict(sessionUpdate="tool_call_update", status="completed", result=output))
        entry = dict(key="delivery", outcome="partial", error="missing label",
                     next="compare current field binding with the native form",
                     self_review=dict(route="inspect", effects="none", fact=fact))
        entry.update(overrides)
        reply = json.dumps(dict(format="toolkit.return.v1", assignment_id="item", results=[entry]))
        return self.review.review(reply, "end_turn", 0)

    def test_no_progress_and_reset(self):
        fact = "label is missing"
        self.assertEqual(self.step(fact), "continue")
        self.assertEqual(self.step(fact, fact), "continue")
        self.assertEqual(self.review.stale, 0)
        for decision in ("continue", "continue", "stalled"):
            self.assertEqual(self.step(fact, fact), decision)

    def test_limit(self):
        for index in range(10):
            fact = f"test condition {index} resolved"
            self.assertEqual(self.step(fact, fact), "continue" if index < 9 else "limit")

    def test_special_cases(self):
        for kw in (dict(error="权限不足"), dict(error="写入结果未知"), dict(outcome="blocked"),
                   dict(self_review={}), dict(outcome="observed")):
            self.assertEqual(self.step(**kw), "standard_review")

    def test_cohort(self):
        con = Mock()
        cfg = dict(project_tag="SAMPLE-Private", yoncode_first_after_seq=50)
        con.execute.return_value.fetchone.return_value = None
        self.assertFalse(eligible(con, cfg, self.item, ["a"]))
        con.execute.return_value.fetchone.return_value = (1,)
        self.assertTrue(eligible(con, cfg, self.item, ["a"]))
        for patch in (dict(attempt=2), dict(payload={"non_delivery_followup": True}),
                      dict(_one_shot_intent={"id":"x"})):
            self.assertFalse(eligible(con, cfg, {**self.item, **patch}, ["a"]))
