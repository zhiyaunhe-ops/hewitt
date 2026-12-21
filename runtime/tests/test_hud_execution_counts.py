"""HUD attribution must not turn a review queue into execution telemetry."""
from contextlib import closing
from unittest.mock import patch
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime import Store
from hud_service import HudService, ledger_projection


class HudExecutionCountsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = Store(str(root / "ledger.sqlite3"))
        self.task = self.store.create_task("SAMPLE execution fixture", "Inspect HUD counts")
        self.hud = HudService(self.store, journal_db=root / "wake.sqlite3",
                              probe_processes=False, probe_tailscale=False)

    def tearDown(self):
        self.tmp.cleanup()

    def test_preview_is_read_only_bounded_and_monotonic(self):
        from app import HudPreview
        preview = HudPreview()
        self.assertEqual(preview.html(), "")
        snap = self.hud.snapshot()
        snap["attention_inbox"] = [{"title": "<test>", "detail": "not displayed"}] * 8
        snap["highlights"]["review"] = [{"title": "</template><script>unsafe</script>"}]
        snap["wake_config"]["target_id"] = "private-target"
        preview.remember(snap)
        body = preview.html()
        self.assertEqual(body.count("&lt;test&gt;"), 5)
        self.assertNotIn("not displayed", body)
        self.assertNotIn("private-target", body)
        self.assertIn("&lt;/template&gt;&lt;script&gt;", body)
        preview.remember({**snap, "generated_at": snap["generated_at"] - 1, "attention_inbox": []})
        self.assertEqual(preview.html(), body)
        with patch("app.time.time", return_value=snap["generated_at"] + 86400):
            self.assertEqual(preview.html(), "")

    def test_writer_commits_while_projection_retains_old_view(self):
        with ledger_projection(self.store.db) as view:
            with closing(sqlite3.connect(self.store.db, timeout=0)) as writer, writer:
                writer.execute("UPDATE tasks SET title='changed' WHERE id=?", (self.task['id'],))
            title = view.execute('SELECT title FROM tasks WHERE id=?', (self.task['id'],)).fetchone()[0]
            self.assertEqual(title, 'SAMPLE execution fixture')

    def test_flow_projection_keeps_each_head_and_all_coordinates(self):
        ids = [self.store.add_item(self.task['id'], key, key)['id'] for key in ('one', 'two')]
        with self.store.tx() as con:
            for phase in ('queued', 'verifying'):
                for ident in ids:
                    self.store.event(con, self.task['id'], ident, 'supervisor_flow', {'phase': phase})
        sql = "SELECT seq, at, item_id, data FROM events WHERE action='supervisor_flow' ORDER BY seq"
        with ledger_projection(self.store.db) as view:
            projected = list(view.execute(sql))
        with self.store.read_snapshot() as con:
            full = list(con.execute(sql))
        self.assertEqual(len(full), 4)
        self.assertEqual([r[:3] for r in projected], [r[:3] for r in full])
        self.assertEqual([r[3] for r in projected], [None, None, full[2][3], full[3][3]])
        self.assertEqual(json.loads(full[0][3])['phase'], 'queued')

    def test_list_snapshot_detaches_without_copying_archives_or_losing_detail(self):
        item = self.store.add_item(self.task["id"], "check", "Check")
        token = self.store.claim(self.task["id"], "fixture")["claim_token"]
        self.store.checkpoint(item["id"], token, {"finding": "old evidence"})
        self.store.checkpoint(item["id"], token, {"finding": "new evidence"})
        with ledger_projection(self.store.db) as view:
            self.assertEqual(["main"], [r[1] for r in view.execute("PRAGMA database_list")])
            self.assertEqual(1, view.execute("PRAGMA query_only").fetchone()[0])
            self.assertFalse(view.execute("""SELECT 1 FROM sqlite_master WHERE name IN
                ('ledger_command_receipts','recovery_receipts')""").fetchone())
            stamps = view.execute("""SELECT seq, at, data FROM events
                WHERE action='checkpoint' AND item_id=? ORDER BY seq""", (item["id"],)).fetchall()
            self.assertEqual(2, len(stamps))
            self.assertTrue(all(r["at"] and r["data"] is None for r in stamps))
        detail = self.hud.item_detail(item["id"])
        self.assertEqual("new evidence", detail["checkpoint"]["finding"])
        with self.store.read_snapshot() as con:
            self.assertIn("old evidence", con.execute("SELECT data FROM events WHERE seq=?",
                          (stamps[0]["seq"],)).fetchone()[0])

    def item(self, key, *, provider=None, worker="DSH / YonCode", state="running",
             generation=1, attempt_generation=None, attempt_token=None, expired=False,
             attempt_status="running", detail=None, checkpoint=None):
        item = self.store.add_item(self.task["id"], key, key)
        token = "claim-" + key
        now = time.time()
        with self.store.tx() as con:
            con.execute("""UPDATE items SET state=?,worker=?,claim_token=?,lease_until=?,
                        attempt=?,checkpoint=? WHERE id=?""",
                        (state, worker, token, now - 60 if expired else now + 300,
                         generation, json.dumps(checkpoint or {}), item["id"]))
            if provider:
                observed = {"provider": provider, "request_id": "request-" + key,
                            "item_id": item["id"], "generation": generation, "status": "running",
                            "provider_session_id": "session-" + key, "process_id": 100}
                if detail is not None:
                    observed.update(detail)
                con.execute("""INSERT INTO attempts(id,task_id,item_id,claim_token,generation,
                            provider,status,started,provider_session_id,detail)
                            VALUES(?,?,?,?,?,?,?,?,?,?)""",
                            ("request-" + key, self.task["id"], item["id"], attempt_token or token,
                             attempt_generation or generation, provider, attempt_status, now,
                             "session-" + key, json.dumps(observed)))
        return item["id"]

    def snapshot(self):
        snap = self.hud.snapshot()
        return snap, {h["id"]: h for h in snap["harnesses"]}

    def test_streams_share_one_read_without_changing_counts_or_republishing_elapsed_time(self):
        self.item("running", provider="yoncode", checkpoint={"started": 100})
        for n in range(12):
            self.item(f"row-{n}", state="needs_verification")
        with patch.object(self.hud, "_load_ledger_rows", wraps=self.hud._load_ledger_rows) as reads:
            light = self.hud.snapshot(shared=True)
            full = self.hud.snapshot(scope="full", shared=True)
            self.assertEqual(reads.call_count, 1)
            self.assertEqual(light["paging"]["items"], {"returned": 12, "total": 13})
            self.assertEqual(full["paging"]["items"], {"returned": 13, "total": 13})
            self.assertEqual(light["summary"], full["summary"])
            self.assertEqual(light["revision"], full["revision"])
            with patch("hud_service.time.time", return_value=full["generated_at"] + 10):
                later = self.hud.snapshot()
            self.assertEqual(reads.call_count, 2)
            self.assertEqual(later["revision"], light["revision"])
            self.assertEqual(later["running_items"][0]["elapsed_seconds"],
                             light["running_items"][0]["elapsed_seconds"] + 10)
            self.item("new-review", state="needs_verification")
            self.assertNotEqual(later["revision"], self.hud.snapshot()["revision"])

    def test_overview_index_and_desk_are_projections_of_the_same_work(self):
        for i in range(17):
            self.item(f"review-{i}", state="needs_verification")
        self.item("running", provider="yoncode")
        full, home, tasks, desk = (self.hud.snapshot(scope=scope, shared=True)
                                   for scope in ("full", "overview", "tasks", "desk"))
        for sample in (home, tasks, desk):
            self.assertEqual(full["revision"], sample["revision"])
            self.assertEqual(full["summary"], sample["summary"])
            self.assertEqual(full["highlights"], sample["highlights"])
        self.assertEqual(len(home["highlights"]["review"]), 5)
        self.assertEqual(home["summary"]["status_counts"]["review"], 17)
        self.assertEqual(home["highlights"]["running"][0]["id"], full["running_items"][0]["id"])
        self.assertEqual(home["task_lanes"], [])
        self.assertEqual(home["attention_inbox"], [])
        self.assertEqual(desk["task_lanes"], [])
        self.assertEqual(desk["attention_inbox"], full["attention_inbox"])
        self.assertEqual(desk["running_items"], full["running_items"])
        self.assertEqual(tasks["attention_inbox"], [])
        self.assertEqual(tasks["paging"]["items"], {"returned": 18, "total": 18})
        expected = full["task_lanes"][0]["items"]
        index = tasks["task_lanes"][0]["items"]
        self.assertEqual([i["id"] for i in expected], [i["id"] for i in index])
        for item, row in zip(expected, index):
            self.assertNotIn("supervision", row)
            self.assertNotIn("handoff_id", row["presentation"])
            self.assertEqual(row["flow"], item["flow"])
            self.assertEqual(row["presentation"]["reason"], item["presentation"]["reason"])

    def test_three_dsh_yoncode_executions_and_thirteen_reviews(self):
        for n in range(3):
            self.item(f"running-{n}", provider="yoncode", detail={"status": "running", "process_id": 100 + n})
        for n in range(13):
            self.item(f"review-{n}", state="needs_verification")
        snap, cards = self.snapshot()
        self.assertEqual(snap["summary"]["running"], 3)  # Existing API retained.
        self.assertEqual(snap["summary"]["executing"], 3)
        self.assertEqual(cards["yoncode"]["active_count"], 3)
        self.assertEqual(cards["codex"]["active_count"], 0)
        self.assertEqual(cards["codex"]["review_count"], 13)
        self.assertEqual(cards["dsh"]["active_count"], 3)
        self.assertEqual(cards["dsh"]["active_count_kind"], "managed_execution")
        self.assertEqual(cards["dsh"]["scheduler_status"], "unconfirmed")
        self.assertIn("已计入对应执行端", cards["dsh"]["detail"])
        self.assertNotIn("unknown", cards)

    def test_current_attempt_overrides_worker_and_old_checkpoint(self):
        ident = self.item("codex-now", provider="codex", generation=2,
                          checkpoint={"yoncode_session": "old-session"})
        self.item("agy-now", provider="antigravity", worker="peer")
        snap, cards = self.snapshot()
        self.assertEqual(cards["codex"]["active_count"], 1)
        self.assertTrue(cards["codex"]["online"])
        self.assertEqual(cards["codex"]["status"], "running")
        self.assertEqual(cards["antigravity"]["active_count"], 1)
        self.assertEqual(cards["yoncode"]["active_count"], 0)
        row = next(it for it in snap["running_items"] if it["id"] == ident)
        self.assertEqual(row["provider_source"], "attempt")
        self.assertEqual(row["provider_request_id"], "request-codex-now")

    def test_unknown_sources_and_stale_attempts_do_not_become_codex(self):
        self.item("new-provider", provider="unregistered-provider", worker="DSH / YonCode")
        self.item("old-generation", provider="codex", worker="unlabelled", generation=2,
                  attempt_generation=1, checkpoint={"yoncode_session": "old-session"})
        self.item("wrong-claim", provider="codex", worker="unlabelled", attempt_token="old-claim")
        snap, cards = self.snapshot()
        self.assertEqual(cards["unknown"]["active_count"], 1)
        self.assertEqual(cards["unknown"]["unconfirmed_count"], 2)
        self.assertEqual(snap["summary"]["unknown_provider_running"], 1)
        self.assertEqual(cards["codex"]["active_count"], 0)
        self.assertEqual(cards["yoncode"]["active_count"], 0)

    def test_expired_or_terminal_attempts_remain_visible_but_unconfirmed(self):
        self.item("expired", provider="yoncode", expired=True)
        self.item("finished-attempt", provider="yoncode", attempt_status="completed")
        self.item("finished-process", provider="yoncode", detail={"status": "finished", "returncode": 0})
        self.item("preparing", provider="yoncode", detail={"status": "preparing"})
        snap, cards = self.snapshot()
        self.assertEqual(snap["summary"]["running"], 4)
        self.assertEqual(snap["summary"]["executing"], 0)
        self.assertEqual(snap["summary"]["unconfirmed_running"], 4)
        self.assertEqual(cards["yoncode"]["active_count"], 0)
        self.assertEqual(cards["yoncode"]["unconfirmed_count"], 4)
        self.assertEqual(cards["dsh"]["active_count"], 0)
        self.assertEqual(cards["dsh"]["unconfirmed_count"], 4)
        with self.store.tx() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM items WHERE state='running'").fetchone()[0], 4)

    def test_legacy_worker_attribution_is_explicit_and_read_only(self):
        self.item("legacy-yoncode")
        self.item("legacy-unknown", worker="unlabelled")
        snap, cards = self.snapshot()
        self.assertEqual(cards["yoncode"]["active_count"], 0)
        self.assertEqual(cards["yoncode"]["unconfirmed_count"], 1)
        self.assertEqual(cards["unknown"]["active_count"], 0)
        self.assertEqual(cards["unknown"]["unconfirmed_count"], 1)
        self.assertEqual(cards["codex"]["active_count"], 0)
        row = next(it for it in snap["running_items"] if it["key"] == "legacy-yoncode")
        self.assertEqual(row["provider_source"], "worker")
        with self.store.tx() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)

    def test_nine_actual_yoncode_requests_remain_nine(self):
        for n in range(9):
            self.item(f"real-{n}", provider="yoncode")
        snap, cards = self.snapshot()
        self.assertEqual(snap["summary"]["executing"], 9)
        self.assertEqual(cards["yoncode"]["active_count"], 9)
        self.assertEqual(cards["dsh"]["active_count"], 9)

    def test_four_child_claims_without_provider_requests_are_not_executions(self):
        for n in range(4):
            self.item(f"child-{n}", checkpoint={"yoncode_session": "parent-session"})
        snap, cards = self.snapshot()
        self.assertEqual(snap["summary"]["running"], 4)
        self.assertEqual(snap["summary"]["executing"], 0)
        self.assertEqual(cards["yoncode"]["unconfirmed_count"], 4)
        self.assertEqual(cards["dsh"]["active_count"], 0)

    def test_native_provider_events_and_identity_mismatches(self):
        for n, event in enumerate(("provider.started", "provider.session", "provider.usage")):
            self.item(f"codex-{n}", provider="codex", worker="codex",
                      detail={"status": None, "type": event,
                              "process_id": 123 if event == "provider.started" else None})
        self.item("wrong-request", provider="yoncode", detail={"request_id": "some-other-request"})
        self.item("wrong-session", provider="yoncode", detail={"provider_session_id": "old-session"})
        self.item("prepared", provider="codex", detail={"status": None, "type": "provider.prepared"})
        snap, cards = self.snapshot()
        self.assertEqual(cards["codex"]["active_count"], 3)
        self.assertEqual(cards["codex"]["unconfirmed_count"], 1)
        self.assertEqual(cards["yoncode"]["active_count"], 0)
        self.assertEqual(cards["yoncode"]["unconfirmed_count"], 2)

    def test_released_exact_slot_with_unsettled_attempt_is_not_execution(self):
        self.item("released", provider="yoncode")
        self.item("still-running", provider="yoncode")
        with self.store.tx() as con:
            con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
                        WHERE request_id='request-released'""",
                        (time.time(), json.dumps({"status": "finished", "returncode": 0})))
        snap, cards = self.snapshot()
        self.assertEqual(cards["yoncode"]["active_count"], 1)
        self.assertEqual(cards["yoncode"]["unconfirmed_count"], 1)
        with self.store.tx() as con:
            attempt = con.execute("SELECT status FROM attempts WHERE id='request-released'").fetchone()
            self.assertEqual(attempt["status"], "running")


if __name__ == "__main__":
    unittest.main()
