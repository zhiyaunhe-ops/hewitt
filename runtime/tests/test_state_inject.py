import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app.py"
sys.path.insert(0, str(ROOT))

import app as app_module  # noqa: E402
from runtime import Store  # noqa: E402


class StateDigestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "tasks.sqlite3"
        self.store = Store(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def seed(self):
        task = self.store.create_task("AR 期初迁移", "三个批次全部核验")
        first = self.store.add_item(task["id"], "batch-001", "batch 1", kind="manual")
        self.store.add_item(task["id"], "batch-002", "batch 2", kind="browser")
        self.store.add_item(task["id"], "batch-003", "batch 3", kind="manual", depends_on=[first["id"]])
        return task

    def test_state_separates_ready_from_dependency_wait(self):
        task = self.seed()
        view = self.store.state()
        self.assertEqual(1, view["open_tasks"])
        self.assertEqual(2, view["ready"])
        self.assertEqual(0, view["verify"])
        self.assertEqual(["batch-001", "batch-002"], view["tasks"][0]["ready"])
        self.assertEqual([], view["tasks"][0]["blocked"])
        self.assertEqual(["batch-003"], view["tasks"][0]["dependency_wait"])
        self.assertEqual({"action": "claim", "task_id": task["id"], "item_key": "batch-001"}, view["next"])

    def test_state_skips_completed_tasks_and_surfaces_verification(self):
        task = self.store.create_task("done", "done")
        item = self.store.add_item(task["id"], "only", "only")
        claim = self.store.claim(task["id"], "tester")
        self.store.complete(claim["id"], claim["claim_token"], {
            "summary": "checked", "source": "local", "expected": {"ok": 1}, "observed": {"ok": 1}})
        self.assertEqual([], self.store.state()["tasks"])

        other = self.store.create_task("uncertain", "resolve")
        item = self.store.add_item(other["id"], "work", "work")
        claim = self.store.claim(other["id"], "tester")
        self.store.abandon(claim["id"], claim["claim_token"], "interrupted")
        view = self.store.state()
        self.assertEqual(1, view["verify"])
        self.assertEqual("resolve", view["next"]["action"])
        self.assertEqual("work", view["next"]["item_key"])

    def test_older_ready_work_survives_more_than_limit_empty_and_terminal_tasks(self):
        task = self.store.create_task("Original business", "Do the outstanding work")
        item = self.store.add_item(task["id"], "original", "Original work")
        for index in range(25):
            self.store.create_task(f"Empty linked plan {index}", "Retain the delivery context")
        terminal = self.store.create_task("Finished records", "No outstanding work")
        retired = self.store.add_item(terminal["id"], "retired", "Retired work")
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='superseded' WHERE id=?", (retired["id"],))
        with self.store.tx() as con:
            before = con.execute("SELECT MAX(seq) FROM events").fetchone()[0]
        view = self.store.state(limit=1)
        self.assertEqual((1, 1, 1, 0),
                         (view["open_tasks"], view["returned"], view["ready"], view["verify"]))
        self.assertEqual(task["id"], view["tasks"][0]["id"])
        self.assertEqual({"action": "claim", "task_id": task["id"], "item_key": "original"}, view["next"])
        with self.store.tx() as con:
            after = con.execute("SELECT MAX(seq) FROM events").fetchone()[0]
            current = con.execute("SELECT state,attempt,claim_token FROM items WHERE id=?", (item["id"],)).fetchone()
        self.assertEqual(before, after, "Reading the digest must not claim or emit a dispatch event")
        self.assertEqual(("pending", 0, None), tuple(current))
        brief = app_module.state_brief(self.store, limit=1, width=300)
        self.assertIn("Original business", brief)
        self.assertIn("Next claim", brief)
        self.assertLessEqual(len(brief), 300)

    def test_ready_and_verification_totals_cover_tasks_outside_the_display_limit(self):
        for index in range(3):
            task = self.store.create_task(f"Ready {index}", "Outstanding work")
            self.store.add_item(task["id"], "ready", "Ready work")
        for index in range(2):
            task = self.store.create_task(f"Uncertain {index}", "Inspect the actual result")
            self.store.add_item(task["id"], "uncertain", "Unknown effect")
            claim = self.store.claim(task["id"], "old-worker")
            self.store.abandon(claim["id"], claim["claim_token"], "Inspect before retrying")
        short = self.store.state(limit=1)
        full = self.store.state(limit=20)
        self.assertEqual((5, 3, 2), (short["open_tasks"], short["ready"], short["verify"]))
        self.assertEqual((full["open_tasks"], full["ready"], full["verify"]),
                         (short["open_tasks"], short["ready"], short["verify"]))
        self.assertEqual(1, short["returned"])
        self.assertEqual(1, len(short["tasks"]))
        self.assertEqual("claim", short["next"]["action"])
        self.assertTrue(short["tasks"][0]["ready"])
        self.assertEqual([], short["tasks"][0]["needs_verification"])

    def test_older_verification_is_selected_before_recent_nonactionable_waiters(self):
        task = self.store.create_task("Inspect original", "Reconcile unknown effects")
        self.store.add_item(task["id"], "original", "Original work")
        claim = self.store.claim(task["id"], "old-worker")
        self.store.abandon(claim["id"], claim["claim_token"], "Outcome unknown")
        for index in range(7):
            waiter = self.store.create_task(f"Waiting {index}", "Await external input")
            self.store.add_item(waiter["id"], "wait", "Wait for input")
            claim = self.store.claim(waiter["id"], "fixture-worker")
            self.store.defer(claim["id"], claim["claim_token"], {}, "Input not received", wait_for="input.ready")
        view = self.store.state(limit=1)
        self.assertEqual((8, 0, 1), (view["open_tasks"], view["ready"], view["verify"]))
        self.assertEqual(task["id"], view["tasks"][0]["id"])
        self.assertEqual({"action": "resolve", "task_id": task["id"], "item_key": "original"}, view["next"])

    def test_ready_ranking_respects_pause_budget_and_checkpoint_admission(self):
        ready = self.store.create_task("Actually ready", "Permitted next work")
        self.store.add_item(ready["id"], "ready", "Ready work")
        paused = self.store.create_task("Paused", "Wait for resume")
        self.store.add_item(paused["id"], "paused", "Paused work")
        self.store.pause_task(paused["id"])
        budget = self.store.create_task("Spent budget", "Wait for more budget")
        self.store.configure_task(budget["id"], max_turns=1)
        self.store.add_item(budget["id"], "first", "Current work")
        self.store.add_item(budget["id"], "next", "No budget to claim")
        self.store.claim(budget["id"], "fixture-worker")
        checkpoint = self.store.create_task("Checkpoint due", "Persist current progress first")
        self.store.configure_task(checkpoint["id"], max_turns=5, checkpoint_every=1)
        self.store.add_item(checkpoint["id"], "first", "Current work")
        self.store.add_item(checkpoint["id"], "next", "No checkpoint saved")
        self.store.claim(checkpoint["id"], "fixture-worker")
        view = self.store.state(limit=20)
        self.assertEqual(2, view["ready"])
        eligible = {row["id"]: row["ready"] for row in view["tasks"] if row["ready"]}
        self.assertEqual({ready["id"]: ["ready"], checkpoint["id"]: ["next"]}, eligible)
        self.assertIn(view["next"]["task_id"], eligible)
        limited = self.store.state(limit=1)
        self.assertEqual(2, limited["ready"])
        self.assertIn(limited["tasks"][0]["id"], eligible)

    def test_state_counts_only_the_current_plan_after_replanning_completed_work(self):
        task = self.store.create_task("Replanned delivery", "Verify the current scope")
        self.store.set_plan(task["id"], "old-plan", [{"key": "old", "title": "Old scope"}], 0)
        old = self.store.claim(task["id"], "fixture-worker")
        self.store.complete(old["id"], old["claim_token"], {
            "summary": "Old scope verified", "source": "fixture", "expected": 1, "observed": 1})
        self.store.set_plan(task["id"], "new-plan", [{"key": "new", "title": "New scope"}], 1)
        current = self.store.get_task(task["id"])
        view = self.store.state(limit=1)
        row = view["tasks"][0]
        self.assertEqual((0, 1), (current["done"], current["total"]))
        self.assertEqual((current["done"], current["total"]), (row["done"], row["total"]))
        self.assertEqual([current["items"][0]["key"]], row["ready"])
        self.assertEqual((1, 0), (view["ready"], view["verify"]))
        self.assertEqual(old["id"], current["historical_items"][0]["id"])

    def test_completed_history_can_satisfy_an_explicit_current_dependency(self):
        task = self.store.create_task("Historical dependency", "Reuse verified evidence")
        self.store.set_plan(task["id"], "old-plan", [{"key": "old", "title": "Verified input"}], 0)
        old = self.store.claim(task["id"], "fixture-worker")
        self.store.complete(old["id"], old["claim_token"], {
            "summary": "Input verified", "source": "fixture", "expected": 1, "observed": 1})
        self.store.set_plan(task["id"], "retire-plan", [], 1)
        dependent = self.store.add_item(task["id"], "dependent", "Use the old verified input", depends_on=[old["id"]])
        row = self.store.state(limit=1)["tasks"][0]
        self.assertEqual((0, 1), (row["done"], row["total"]))
        self.assertEqual([dependent["key"]], row["ready"])
        self.assertEqual(dependent["id"], self.store.claim(task["id"], "next-worker")["id"])

    def test_unresolved_history_remains_reviewable_outside_current_plan_totals(self):
        for historical_state in ("running", "needs_verification"):
            for current_completed in (False, True):
                with self.subTest(historical_state=historical_state, current_completed=current_completed):
                    task = self.store.create_task("Changed scope", "Retain unresolved effects")
                    self.store.set_plan(task["id"], "old-plan", [{"key": "old", "title": "Old operation"}], 0)
                    old = self.store.claim(task["id"], "old-worker")
                    steps = [{"key": "new", "title": "Independent current scope"}] if current_completed else []
                    self.store.set_plan(task["id"], "new-plan", steps, 1)
                    if historical_state == "needs_verification":
                        self.store.abandon(old["id"], old["claim_token"], "Inspect the original effect")
                    if current_completed:
                        new = self.store.claim(task["id"], "new-worker")
                        self.store.complete(new["id"], new["claim_token"], {
                            "summary": "Current scope verified", "source": "fixture", "expected": 1, "observed": 1})
                    view = self.store.state(limit=20)
                    row = next(row for row in view["tasks"] if row["id"] == task["id"])
                    count = int(current_completed)
                    self.assertEqual((count, count), (row["done"], row["total"]))
                    self.assertEqual([old["key"]] if historical_state == "needs_verification" else [],
                                     row["needs_verification"])
                    self.assertEqual([old["key"]] if historical_state == "running" else [], row["running"])
                    self.assertEqual([], row["ready"])
                    actual = self.store.get_task(task["id"])
                    self.assertEqual("needs_verification", actual["state"])
                    self.assertEqual(historical_state, actual["historical_items"][0]["state"])
        self.assertEqual((4, 0, 2), (view["open_tasks"], view["ready"], view["verify"]))

    def test_historical_running_claim_is_not_given_an_inapplicable_resolve_action(self):
        task = self.store.create_task("Changed scope", "Inspect only after the owner stops")
        self.store.set_plan(task["id"], "old-plan", [{"key": "old", "title": "Active original work"}], 0)
        old = self.store.claim(task["id"], "original-worker", session_id="original-session")
        self.store.set_plan(task["id"], "empty-current-plan", [], 1)
        view = self.store.state(limit=1)
        self.assertEqual((1, 0, 0), (view["open_tasks"], view["ready"], view["verify"]))
        self.assertEqual([old["key"]], view["tasks"][0]["running"])
        self.assertIsNone(view["next"])
        with self.assertRaisesRegex(ValueError, "Only needs_verification items can be resolved"):
            self.store.resolve(old["id"], "retry", "The original owner is still running")
        still_owned = self.store.checkpoint(old["id"], old["claim_token"], {"original_owner": "active"})
        self.assertEqual(old["claim_token"], still_owned["claim_token"])
        self.assertEqual("running", still_owned["state"])

        self.store.abandon(old["id"], old["claim_token"], "Fixture owner stopped; inspect its result")
        view = self.store.state(limit=1)
        self.assertEqual([], view["tasks"][0]["running"])
        self.assertEqual([old["key"]], view["tasks"][0]["needs_verification"])
        self.assertEqual({"action": "resolve", "task_id": task["id"], "item_key": old["key"]}, view["next"])
        actual = self.store.get_task(view["next"]["task_id"])
        target = next(item for item in actual["historical_items"] if item["key"] == view["next"]["item_key"])
        self.assertEqual("needs_verification", target["state"])
        resolved = self.store.call(view["next"]["action"], {
            "item_id": target["id"], "decision": "retry", "note": "Fixture review confirms no external effect"})
        self.assertEqual("superseded", resolved["state"])
        self.assertEqual(0, self.store.state()["open_tasks"])

    def test_state_rejects_out_of_range_limit(self):
        for limit in (0, 21, -1, True, 1.5):
            with self.subTest(limit=limit), self.assertRaises(Exception):
                self.store.state(limit=limit)


class InjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "tasks.sqlite3"

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args, input_text=None):
        return subprocess.run([sys.executable, "-X", "utf8", str(APP), "--db", str(self.db), *args],
                              input=input_text, text=True, encoding="utf-8", capture_output=True, timeout=20)

    def handshake(self):
        stream = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]) + "\n"
        result = self.run_cli("mcp", input_text=stream)
        self.assertEqual(0, result.returncode, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def create(self, action, payload):
        result = self.run_cli("call", action, input_text=json.dumps(payload, ensure_ascii=False))
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)["data"]

    def test_initialize_carries_live_state_for_a_fresh_session(self):
        task = self.create("create_task", {"title": "AR 期初迁移", "goal": "三个批次全部核验"})
        self.create("add_item", {"task_id": task["id"], "key": "batch-001", "title": "batch 1"})
        replies = self.handshake()
        text = replies[0]["result"]["instructions"]
        self.assertIn("1 open, 1 ready", text)
        self.assertIn("AR 期初迁移", text)
        self.assertIn(task["id"][:8], text)
        self.assertIn("Next claim", text)
        described = [t for t in replies[1]["result"]["tools"] if t["name"] == "task_state"][0]["description"]
        self.assertIn("AR 期初迁移", described)

    def test_empty_database_still_tells_the_session_what_to_do(self):
        initialized = self.run_cli("init")
        self.assertEqual(0, initialized.returncode, initialized.stderr)
        text = self.handshake()[0]["result"]["instructions"]
        self.assertIn("No open tasks", text)
        self.assertIn("task_create_task", text)

    def test_uninitialized_database_message_does_not_report_zero_tasks(self):
        text = self.handshake()[0]["result"]["instructions"]
        self.assertIn("Ledger snapshot unavailable", text)
        self.assertNotIn("No open tasks", text)


class ParentWatchdogTests(unittest.TestCase):
    def test_parent_alive_tracks_a_real_process(self):
        self.assertTrue(app_module.parent_alive(__import__("os").getpid()))
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=20)
        time.sleep(0.5)
        self.assertFalse(app_module.parent_alive(proc.pid))

    def test_watch_parent_exits_after_spawner_disappears(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=20)
        script = (
            "import sys, time\n"
            f"sys.path.insert(0, r'{ROOT}')\n"
            "import app\n"
            f"app.os.getppid = lambda: {proc.pid}\n"
            "app.watch_parent(0.2)\n"
            "time.sleep(30)\n"
            "raise SystemExit(3)\n"
        )
        watched = subprocess.Popen([sys.executable, "-X", "utf8", "-c", script],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(0, watched.wait(timeout=25))
        finally:
            if watched.poll() is None:
                watched.kill()


if __name__ == "__main__":
    unittest.main()
