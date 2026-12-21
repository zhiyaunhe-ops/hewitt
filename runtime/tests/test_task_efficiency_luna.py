"""Focused tests for completed-item time and usage accounting."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runtime import Store  # noqa: E402
from task_efficiency import build_report, daily_summaries  # noqa: E402
from providers import _usage  # noqa: E402


HKT = timezone(timedelta(hours=8))
DAY = "2026-11-16"
START = datetime.strptime(DAY, "%Y-%m-%d").replace(tzinfo=HKT).timestamp()


class EfficiencyReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "tasks.sqlite3"
        self.store = Store(self.db)
        self.task = self.store.create_task("Efficiency test", "Synthetic local fixture", project_tag="test")

    def tearDown(self):
        self.temp.cleanup()

    def test_daily_trend_matches_separate_reads_across_midnight(self):
        self._item("prior", claims=(30,), completion_offset=86399)
        self._item("next", claims=(4200, 86500), waiting=(4500, 86400), completion_offset=86900)
        self._item("pending", claims=(87000,), unknown=True, completion_offset=87100)
        now = START + 87200
        days = {DAY: None, "2026-11-17": None}
        summaries = daily_summaries(self.db, days, now=now)
        for day in days:
            self.assertEqual(summaries[day], build_report(self.db, day, now=now)["summary"])
        self.assertEqual(summaries[DAY]["accepted_items"], 1)
        self.assertEqual(summaries["2026-11-17"]["needs_verification_items"], 1)

    def _item(self, key, *, accepted=True, claims=(), waiting=None, usage=None,
              unknown=False, completion_offset=100):
        item = self.store.add_item(self.task["id"], key, key.title())
        ident = item["id"]
        events = []
        events.append(("item_added", {"key": key}, 0))
        generation = 0
        for offset in claims:
            generation += 1
            events.append(("claimed", {"worker": "fixture", "attempt": generation,
                                       "lease_until": START + offset + 1000}, offset))
            if waiting and generation == 1:
                defer_at, wake_at = waiting
                events.append(("deferred", {"state": "waiting", "wait_for": "fixture"}, defer_at))
                events.append(("event_woke_item", {"reason": "fixture"}, wake_at))
        if unknown:
            events.append(("outcome_unknown", {"note": "fixture uncertainty"}, completion_offset))
        else:
            evidence = ({"source": "independent item validators",
                         "checks": [{"passed": True, "name": "fixture"}]}
                        if accepted else {"source": "caller assertion", "note": "unverified"})
            events.append(("completed", evidence, completion_offset))
            if accepted:
                with self.store.tx() as con:
                    con.execute("INSERT INTO item_validators(item_id,validator,updated) VALUES(?,?,?)",
                                (ident, json.dumps({"type": "fixture"}), START - 1))
        with self.store.tx() as con:
            for seq, (action, data, offset) in enumerate(events, 1):
                if action == "item_added":
                    con.execute("UPDATE events SET data=?,at=? WHERE item_id=? AND action='item_added'",
                                (json.dumps(data), START + offset, ident))
                else:
                    con.execute("INSERT INTO events(task_id,item_id,action,data,at) VALUES(?,?,?,?,?)",
                                (self.task["id"], ident, action, json.dumps(data), START + offset))
            final_state = "needs_verification" if unknown else "completed"
            con.execute("UPDATE items SET state=?,attempt=? WHERE id=?",
                        (final_state, generation, ident))
            for gen, offset in enumerate(claims, 1):
                con.execute("INSERT INTO claim_activity(item_id,generation,last_contact,heartbeat_at,lease_until) VALUES(?,?,?,?,?)",
                            (ident, gen, START + offset, None, START + offset + 1000))
            for gen, row in enumerate(usage or [], 1):
                con.execute("""INSERT INTO attempts
                    (id,task_id,item_id,claim_token,generation,provider,status,started,finished,duration,
                     provider_session_id,detail,usage) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (f"{ident}-attempt-{gen}", self.task["id"], ident, f"claim-{gen}", gen,
                     "fixture", row.get("status", "done"), START + claims[gen-1],
                     START + claims[gen-1] + 1, 1, f"session-{gen}", "{}",
                     json.dumps(row["usage"])))
        return ident

    def _report(self, token_usage=None):
        return build_report(self.db, DAY, token_usage=token_usage,
                            now=START + 86400 + 10)

    def test_acceptance_and_first_claim_denominator_exclude_asserted_and_unknown(self):
        accepted = self._item("accepted", claims=[10, 80], waiting=(20, 70))
        self._item("asserted", accepted=False, claims=[5], completion_offset=50)
        self._item("uncertain", claims=[15], unknown=True, completion_offset=60)

        report = self._report()
        self.assertEqual(1, report["summary"]["accepted_items"])
        self.assertEqual(2, report["summary"]["completed_items"])
        self.assertEqual(1, report["summary"]["asserted_completions"])
        self.assertEqual(1, report["summary"]["needs_verification_items"])
        self.assertEqual(0, report["summary"]["first_claim_accepted_items"])
        self.assertEqual(0, report["summary"]["first_claim_acceptance_rate"])
        row = next(r for r in report["items"] if r["item_id"] == accepted)
        self.assertTrue(row["accepted"])
        self.assertEqual("independent_validator", row["acceptance_source"])
        self.assertEqual(2, row["claim_count"])

    def test_lifetime_cohort_time_excludes_wait_and_counts_claims(self):
        ident = self._item("time", claims=[10, 80], waiting=(20, 70))
        row = next(r for r in self._report()["items"] if r["item_id"] == ident)
        self.assertEqual(100, row["time"]["lifetime_seconds"])
        self.assertEqual(50, row["time"]["waiting_seconds"])
        self.assertEqual(30, row["time"]["claimed_seconds"])
        self.assertEqual(20, row["time"]["unclassified_seconds"])
        self.assertEqual("complete", row["time"]["coverage"])

    def test_expired_claim_duration_is_capped_at_recorded_lease(self):
        ident = self._item("lease-cap", claims=[10], completion_offset=100)
        with self.store.tx() as con:
            con.execute("UPDATE claim_activity SET lease_until=? WHERE item_id=? AND generation=1",
                        (START + 25, ident))
            con.execute("UPDATE events SET data=? WHERE item_id=? AND action='claimed'",
                        (json.dumps({"attempt": 1, "lease_until": START + 25}), ident))
        row = next(r for r in self._report()["items"] if r["item_id"] == ident)
        self.assertEqual(100, row["time"]["lifetime_seconds"])
        self.assertEqual(15, row["time"]["claimed_seconds"])
        self.assertEqual(85, row["time"]["unclassified_seconds"])

    def test_accepted_item_without_claim_history_has_unknown_first_claim_rate(self):
        self._item("no-claim", claims=[], completion_offset=100)
        report = self._report()
        self.assertEqual(1, report["summary"]["accepted_items"])
        self.assertIsNone(report["summary"]["first_claim_acceptance_rate"])

    def test_failed_provider_attempt_usage_is_included_and_cache_is_subset(self):
        usage = [
            {"status": "failed", "usage": {"input_tokens": 10, "output_tokens": 2,
                                               "cached_input_tokens": 3}},
            {"status": "done", "usage": {"input_tokens": 15, "output_tokens": 4,
                                              "cached_input_tokens": 5}},
        ]
        ident = self._item("tokens", claims=[10, 80], waiting=(20, 70), usage=usage)
        report = self._report()
        row = next(r for r in report["items"] if r["item_id"] == ident)
        self.assertEqual("complete", row["tokens"]["coverage"])
        self.assertEqual(25, row["tokens"]["input_tokens"])
        self.assertEqual(6, row["tokens"]["output_tokens"])
        self.assertEqual(8, row["tokens"]["cached_input_tokens"])
        self.assertEqual(31, report["summary"]["tokens"]["tokens_per_accepted_item"])

    def test_missing_claim_usage_remains_unknown_and_does_not_become_zero(self):
        self._item("no-usage", claims=[10])
        report = self._report()
        tokens = report["summary"]["tokens"]
        self.assertEqual(0, tokens["covered_items"])
        self.assertEqual(1, tokens["unknown_items"])
        self.assertIsNone(tokens["input_tokens"])
        self.assertIsNone(tokens["output_tokens"])
        self.assertIsNone(tokens["tokens_per_accepted_item"])

    def test_cumulative_provider_usage_is_not_summed_as_attempt_deltas(self):
        usage = [
            {"status": "done", "usage": {"input_tokens": 10, "output_tokens": 2,
                                              "cached_input_tokens": 1}},
            {"status": "done", "usage": {"input_tokens": 30, "output_tokens": 5,
                                              "cached_input_tokens": 2, "scope": "session_cumulative"}},
        ]
        ident = self._item("cumulative", claims=[10, 80], usage=usage)
        row = next(r for r in self._report()["items"] if r["item_id"] == ident)
        self.assertEqual("partial", row["tokens"]["coverage"])
        self.assertEqual(10, row["tokens"]["observed_input_tokens"])
        self.assertIsNone(row["tokens"]["input_tokens"])

    def test_report_is_read_only(self):
        self._item("readonly", claims=[10])
        with self.store.tx() as con:
            before = (con.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                      con.execute("SELECT COUNT(*) FROM attempts").fetchone()[0],
                      con.execute("SELECT state FROM items WHERE title='Readonly'").fetchone()[0])
        self._report()
        with self.store.tx() as con:
            after = (con.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                     con.execute("SELECT COUNT(*) FROM attempts").fetchone()[0],
                     con.execute("SELECT state FROM items WHERE title='Readonly'").fetchone()[0])
        self.assertEqual(before, after)

    def test_log_usage_is_partial_and_bound_only_to_one_exact_claim_session(self):
        ident = self._item("bound-log", claims=[10], completion_offset=100)
        with self.store.tx() as con:
            con.execute("UPDATE events SET data=? WHERE item_id=? AND action='claimed'",
                        (json.dumps({"attempt": 1, "session_id": "bound-session",
                                     "lease_until": START + 1010}), ident))
        record = {"id": "ledger-row", "harness": "yonbuddy", "session_id": "bound-session",
                  "started_at": START + 20, "ended_at": START + 30,
                  "metrics": {"input_tokens": 50, "output_tokens": 10, "cached_input_tokens": 5}}
        report = self._report({"records": [record]})
        row = next(r for r in report["items"] if r["item_id"] == ident)
        self.assertEqual("partial", row["tokens"]["coverage"])
        self.assertEqual(50, row["tokens"]["observed_input_tokens"])
        self.assertIsNone(row["tokens"]["input_tokens"])
        self.assertEqual(0, report["unattributed_usage"]["records"])

    def test_ambiguous_harness_or_unknown_identity_logs_are_not_allocated(self):
        ident = self._item("ambiguous-log", claims=[10], completion_offset=100)
        with self.store.tx() as con:
            con.execute("UPDATE events SET data=? WHERE item_id=? AND action='claimed'",
                        (json.dumps({"attempt": 1, "session_id": "shared-session",
                                     "lease_until": START + 1010}), ident))
        common = {"session_id": "shared-session", "started_at": START + 20,
                  "ended_at": START + 30,
                  "metrics": {"input_tokens": 50, "output_tokens": 10}}
        report = self._report({"records": [
            {"id": "h1", "harness": "harness-a", **common},
            {"id": "h2", "harness": "harness-b", **common},
            {"id": "identity-unknown", "harness": "harness-a", **common,
             "identity_known": False},
        ]})
        row = next(r for r in report["items"] if r["item_id"] == ident)
        self.assertEqual("unknown", row["tokens"]["coverage"])
        self.assertIsNone(row["tokens"]["observed_input_tokens"])
        self.assertEqual(3, report["unattributed_usage"]["records"])

    def test_daily_log_record_ending_at_midnight_or_in_future_is_not_allocated(self):
        ident = self._item("midnight-log", claims=[10], completion_offset=100)
        with self.store.tx() as con:
            con.execute("UPDATE events SET data=? WHERE item_id=? AND action='claimed'",
                        (json.dumps({"attempt": 1, "session_id": "midnight-session",
                                     "lease_until": START + 1010}), ident))
        records = [{"id": "boundary", "harness": "yonbuddy", "session_id": "midnight-session",
                    "started_at": START + 20, "ended_at": START + 86400,
                    "metrics": {"input_tokens": 9, "output_tokens": 3}},
                   {"id": "future", "harness": "yonbuddy", "session_id": "midnight-session",
                    "started_at": START + 20, "ended_at": START + 86401,
                    "metrics": {"input_tokens": 12, "output_tokens": 4}}]
        report = self._report({"records": records})
        row = next(r for r in report["items"] if r["item_id"] == ident)
        self.assertEqual("unknown", row["tokens"]["coverage"])
        self.assertIsNone(row["tokens"]["observed_input_tokens"])
        self.assertEqual(0, report["unattributed_usage"]["records"])

    def test_known_cross_midnight_claim_interval_contributes_only_partial_lifetime_tokens(self):
        ident = self._item("cross-midnight", claims=[10], completion_offset=100)
        with self.store.tx() as con:
            con.execute("UPDATE events SET at=? WHERE item_id=? AND action='item_added'",
                        (START - 200, ident))
            con.execute("UPDATE events SET at=?,data=? WHERE item_id=? AND action='claimed'",
                        (START - 100, json.dumps({"attempt": 1, "session_id": "cross-day-session",
                                                "lease_until": START + 1000}), ident))
        report = self._report({"records": [{"id": "cross-day-row", "harness": "yonbuddy",
            "session_id": "cross-day-session", "started_at": START - 50, "ended_at": START + 20,
            "metrics": {"input_tokens": 70, "output_tokens": 15}}]})
        row = next(r for r in report["items"] if r["item_id"] == ident)
        self.assertEqual("partial", row["tokens"]["coverage"])
        self.assertEqual(70, row["tokens"]["observed_input_tokens"])
        self.assertEqual(15, row["tokens"]["observed_output_tokens"])
        self.assertIsNone(row["tokens"]["input_tokens"])

    def test_provider_retains_optional_cache_and_source_semantics(self):
        result = _usage({"input_tokens": 120, "output_tokens": 30, "cached_input_tokens": 25,
                         "total_tokens": 150}, source="codex.turn.completed", input_semantics="includes_cache")
        self.assertEqual(120, result["input_tokens"])
        self.assertEqual(25, result["cached_input_tokens"])
        self.assertEqual("codex.turn.completed", result["source"])
        self.assertEqual("includes_cache", result["input_tokens_semantics"])

    def test_usage_observed_before_transport_failure_survives_empty_unknown_finish(self):
        item = self.store.add_item(self.task["id"], "streamed", "Streamed attempt")
        claim = self.store.claim(self.task["id"], "fixture")
        attempt = self.store.attempt_start(item["id"], claim["claim_token"], "codex")
        self.store.attempt_event(attempt["id"], {"provider_session_id": "session-stream",
            "usage": {"input_tokens": 40, "output_tokens": 7, "cached_input_tokens": 12}})
        finished = self.store.attempt_finish(attempt["id"], "unknown",
                                              detail={"error": "transport lost"}, usage={})
        saved = json.loads(finished["usage"])
        self.assertEqual({"input_tokens": 40, "output_tokens": 7, "cached_input_tokens": 12},
                         {k: saved[k] for k in ("input_tokens", "output_tokens", "cached_input_tokens")})
        self.assertIsInstance(saved["_observed_at"], (int, float))
        listed = self.store.list_attempts(self.task["id"])[0]
        self.assertEqual("unknown", listed["status"])
        self.assertEqual(40, listed["usage"]["input_tokens"])
        self.assertEqual(12, listed["usage"]["cached_input_tokens"])

    def test_finished_future_usage_is_not_included_before_completion_cutoff(self):
        item_id = self._item("future-usage", claims=[10], unknown=True, completion_offset=100,
                             usage=[{"status": "unknown", "usage": {"input_tokens": 90, "output_tokens": 18}}])
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET started=?,finished=? WHERE item_id=?",
                        (START + 86401, START + 86402, item_id))
        report = build_report(self.db, DAY, now=START + 86410)
        row = next(r for r in report["items"] if r["item_id"] == item_id)
        self.assertEqual("unknown", row["tokens"]["coverage"])
        self.assertIsNone(row["tokens"]["observed_input_tokens"])

    def test_native_attempt_start_or_finish_exactly_at_midnight_is_excluded(self):
        finish_boundary = self._item("finish-at-midnight", claims=[10], unknown=True,
            completion_offset=100, usage=[{"status": "done", "usage": {
                "input_tokens": 50, "output_tokens": 8, "cached_input_tokens": 10}}])
        start_boundary = self._item("start-at-midnight", claims=[10], unknown=True,
            completion_offset=100, usage=[{"status": "done", "usage": {
                "input_tokens": 70, "output_tokens": 12, "cached_input_tokens": 20}}])
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET finished=? WHERE item_id=?", (START + 86400, finish_boundary))
            con.execute("UPDATE attempts SET started=?,finished=? WHERE item_id=?",
                        (START + 86400, START + 86401, start_boundary))
        report = self._report()
        for ident in (finish_boundary, start_boundary):
            row = next(r for r in report["items"] if r["item_id"] == ident)
            self.assertEqual("unknown", row["tokens"]["coverage"])
            self.assertIsNone(row["tokens"]["observed_input_tokens"])

    def test_running_attempt_usage_is_observed_only_before_as_of_cutoff(self):
        ident = self._item("running-usage", claims=[10], unknown=True, completion_offset=100)
        with self.store.tx() as con:
            con.execute("INSERT INTO attempts(id,task_id,item_id,claim_token,generation,provider,status,started,detail,usage) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("running-observed", self.task["id"], ident, "claim-1", 1, "fixture", "running",
                         START + 10, "{}", json.dumps({"input_tokens": 45, "output_tokens": 9,
                                                       "cached_input_tokens": 12, "_observed_at": START + 50})))
        before_cutoff = build_report(self.db, DAY, now=START + 86410)
        row = next(r for r in before_cutoff["items"] if r["item_id"] == ident)
        self.assertEqual("partial", row["tokens"]["coverage"])
        self.assertEqual(45, row["tokens"]["observed_input_tokens"])
        self.assertIsNone(row["tokens"]["input_tokens"])
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET usage=? WHERE id=?",
                        (json.dumps({"input_tokens": 45, "output_tokens": 9, "_observed_at": START + 86405}),
                         "running-observed"))
        after_future_observation = build_report(self.db, DAY, now=START + 86410)
        row = next(r for r in after_future_observation["items"] if r["item_id"] == ident)
        self.assertEqual("unknown", row["tokens"]["coverage"])
        self.assertIsNone(row["tokens"]["observed_input_tokens"])


if __name__ == "__main__":
    unittest.main()
