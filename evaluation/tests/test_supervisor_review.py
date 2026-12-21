import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import supervisor_review as review


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.start = datetime(2026, 12, 15, tzinfo=timezone(timedelta(hours=8)))
        self.end = self.start + timedelta(days=2)
        self.con.executescript("""
            CREATE TABLE attempts(id,task_id,item_id,generation,provider_session_id,provider,started);
            CREATE TABLE attempt_evidence(task_id,item_id,attempt,session_id,created,tool_call_count,
                                          summary,trace_status);
            CREATE TABLE dsh_recovery_dispatch(id,task_id,item_id,expected_attempt,previous_request_id,
                                               objective,note,revision,created_at);
            CREATE TABLE events(seq INTEGER PRIMARY KEY,task_id,item_id,action,at,data);
            INSERT INTO attempts VALUES('a','t','i',1,'x','yoncode',0),('b','t','i',2,'y','yoncode',0);
            INSERT INTO dsh_recovery_dispatch VALUES
                ('q','t','i',1,'a','private','【改向/未知】 reason',0,0),
                ('r','t','i',2,'b','second','【沿用/定论】 proof',0,0);
        """)
        self.event(-1, "checkpoint", request_id="a", generation=1, returned=self.start.timestamp()-1)
        self.event(1, "outcome_unknown")

    def event(self, seconds, action, **data):
        self.con.execute("INSERT INTO events(task_id,item_id,action,at,data) VALUES('t','i',?,?,?)",
                         (action, self.start.timestamp()+seconds, json.dumps(data)))

    def scan(self):
        return review._read(self.con, self.start, self.end)

    def launch(self, objective="private"):
        self.event(3, "dsh_recovery_queued", request_id="q", expected_attempt=1)
        self.event(4, "dsh_recovery_claimed", request_id="q", actual_generation=2)
        self.event(5, "provider_started", request_id="b")
        self.event(6, "checkpoint", request_id="b", generation=2, dsh_recovery=dict(
            id="q", previous_request_id="a", objective=objective))
        self.event(86401, "checkpoint", request_id="b", generation=2, returned=self.start.timestamp()+86401)
        self.event(86402, "outcome_unknown")
        self.event(86403, "dsh_recovery_queued", request_id="r", expected_attempt=2)

    def test_pilot_comparison_needs_actual_astra_and_objective(self):
        self.con.execute("""UPDATE events SET data=json_set(data,'$.yoncode_first',
            json_object('rounds',3,'stale',3,'seconds',51,'decision','stalled')) WHERE seq=1""")
        self.launch()
        calls = {('t','i',1,'a',2): {'turn':(self.start.timestamp()+2,'gpt-6.3-astra')}}
        report = review._read(self.con,self.start,self.end,calls)(self.start,self.end)
        self.assertIn("连续三轮无新证据 | 51 | 改向 | 86401", "\n".join(review.markdown(report)))
        unlinked = self.scan()(self.start,self.end)
        self.assertNotIn("after_astra_seconds", unlinked["rows"][0])

    def test_exact_chain_and_day_boundary(self):
        self.launch()
        self.con.execute("""INSERT INTO attempt_evidence VALUES
            ('t','i',2,'y',?,4,'{"repeat_episodes":1}','captured')""", (self.start.timestamp()+86401,))
        measure = self.scan()
        report = measure(self.start, self.end)
        self.assertEqual([1, 2, 1, 1, 1], [report[k] for k in
                         ("originals", "queue", "target", "next_return", "tool_evidence")])
        self.assertEqual([8], report["repeated"])
        self.assertEqual("定论", report["rows"][0]["result"])
        self.assertEqual(0, report["completed"])
        self.assertNotIn("private", json.dumps(report))
        daily = measure(self.start, self.start+timedelta(days=1))
        self.assertEqual(2, daily["queue_seconds"])
        self.assertEqual(1, daily["claim_seconds"])
        self.assertEqual(0, daily["next_return"])
        self.assertEqual(0, daily["tool_evidence"])
        self.assertIn("| 改向 | 1 | 0 | 0 | 0 | 0 | 1 |", review.markdown(daily))

    def test_no_credit_for_unmatched_target_session_or_signoff(self):
        self.launch("different")
        self.con.execute("""INSERT INTO attempt_evidence VALUES
            ('t','i',2,'other',?,99,'{}','captured')""", (self.start.timestamp()+6,))
        self.event(86404, "receipt_disposition_recorded", source_return=dict(
            generation=2, task_id="t", item_id="i", seq=8, request_id="a"))
        report = self.scan()(self.start, self.end)
        self.assertFalse(any(report[k] for k in ("ack", "target", "tool_evidence", "covered")))
        self.assertIsNone(report["rows"][0].get("result"))

    def test_no_dispatch_still_counted_and_completion_requires_generation(self):
        self.event(2, "receipt_disposition_recorded", source_return=dict(
            generation=1, task_id="t", item_id="i", seq=2, request_id="a"), state="验收通过")
        self.event(3, "completed", generation=2)
        pending = self.scan()(self.start, self.end)
        self.assertEqual(1, pending["ack"])
        self.assertEqual(1, pending["no_queue"])
        self.assertIsNone(pending["queue_seconds"])
        self.event(4, "completed", generation=1)
        accepted = self.scan()(self.start, self.end)
        self.assertEqual(1, accepted["completed"])
        self.assertEqual(0, accepted["no_queue"])

    def test_unavailable_ledger_does_not_become_zero_returns(self):
        result = review.collect("missing-binding-for-test.json", self.start, self.end)
        self.assertIn("error", result)
        self.assertNotIn("rows", result)

    def test_l1_uses_the_exact_queue_and_lifetime_cost_follows_the_original(self):
        self.launch()
        self.con.execute("""UPDATE events SET data=json_set(data,'$.route','L1','$.source_return',
            json_object('request_id','a','generation',1,'task_id','t','item_id','i','seq',2)) WHERE seq=3""")
        self.con.execute("UPDATE dsh_recovery_dispatch SET note='【细化/返工/实施】 proof' WHERE id='r'")
        self.con.execute("UPDATE attempts SET started=? WHERE id='a'", (self.start.timestamp()-100,))
        self.con.execute("UPDATE attempts SET started=? WHERE id='b'", (self.start.timestamp()+5,))
        self.event(86404, "dsh_recovery_claimed", request_id="r", actual_generation=3)
        self.con.execute("INSERT INTO attempts VALUES('c','t','i',3,'z','yoncode',?)",(self.start.timestamp()+86405,))
        self.event(86405, "provider_started", request_id="c")
        self.event(86406, "completed", generation=3)
        at = self.start.timestamp()+86402.5
        calls = {("t","i",2,"b",8):{"turn":(at,"gpt-6.3-astra")},
                 ("t","i",2,"wrong",8):{"foreign":(at,"gpt-6.3-astra")}}
        measure = review._read(self.con,self.start,self.end,calls)
        weekly = measure(self.start,self.end)["efficiency"]
        self.assertEqual(1, weekly["L1"]["queued"])
        self.assertEqual(1, weekly["L1"]["linked"])
        self.assertEqual(1, weekly["L1"]["rework"])
        self.assertEqual(1, weekly["L1"]["evaluated"])
        self.assertEqual(1, weekly["Astra"]["queued"])
        self.assertEqual(1, weekly["astra_turns"])
        self.assertEqual(0, weekly["Astra"]["closed"])
        self.assertEqual(1, weekly["L1"]["closed"])
        self.assertEqual(3, weekly["total"]["rounds"])
        self.assertEqual(86506, weekly["total"]["seconds"])
        self.assertEqual(1, weekly["total"]["astra_per_close"])
        second = measure(self.start+timedelta(days=1),self.end)["efficiency"]
        self.assertEqual(0, second["L1"]["queued"])
        self.assertEqual(1, second["L1"]["closed"])
        self.assertEqual(weekly["total"], second["total"])

    def test_unattributed_turn_is_not_zero_and_phase_requires_a_matching_target(self):
        self.launch()
        self.con.execute("UPDATE dsh_recovery_dispatch SET note='【沿用/定论/实施】' WHERE id='q'")
        self.event(86403, "completed", generation=2)
        calls = {("t","i",1,"a",2):{"turn":(self.start.timestamp()+2,None)}}
        data = review._read(self.con,self.start,self.end,calls)(self.start,self.end)["efficiency"]
        self.assertEqual(1,data["unknown_model"])
        self.assertIsNone(data["total"]["astra_per_close"])
        self.assertEqual(0,data["Astra"]["queued"])
        self.assertEqual({"实施":1},data["after_conclusion"])
        self.assertEqual(4,data["to_implementation_seconds"])
        self.assertEqual(0,data["L1"]["evaluated"])

    def test_failure_investigation_before_terminal_checkpoint_is_not_a_second_return(self):
        self.event(2, "provider_started", request_id="b")
        self.event(3, "provider_finished", request_id="b")
        self.event(4, "attempt_evidence_recorded", attempt=2, evidence_id="proof")
        self.event(5, "reflection_required")
        self.event(6, "checkpoint", returned=self.start.timestamp()+6,
                   attempt_traces=[dict(attempt=2, evidence_id="proof")])
        self.event(7, "outcome_unknown")
        report = self.scan()(self.start, self.end)
        self.assertEqual([2, 8], [r["seq"] for r in report["rows"]])
        self.assertFalse(report["unmatched"])
