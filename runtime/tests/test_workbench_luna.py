"""Targeted business-workbench contract regressions (isolated SQLite only)."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from unittest.mock import patch
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import runtime
from workbench import Workbench, HUMAN_EVENT


class WorkbenchContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = runtime.Store(self.root / "tasks.sqlite3")
        self.board = Workbench(self.store, provider_config={"type": "command", "command": [sys.executable, "-c", "pass"]})

    def tearDown(self):
        self.board.close()
        self.temp.cleanup()

    def test_create_opts_in_and_existing_task_requires_explicit_start(self):
        legacy = self.store.create_task("Existing", "Continue existing work")
        before = self.board.view(legacy["id"])
        self.assertFalse(before["managed"])
        self.assertEqual("idle", before["execution"]["state"])
        self.assertEqual("尚无工作项／待拆解", before["execution"]["label"])
        self.assertFalse(before["execution"]["active"])
        self.assertEqual([], before["progress"])

        started = self.board.act("start", {"task_id": legacy["id"]})
        self.assertTrue(started["managed"])
        policies = self.store.automation_status()["tasks"]
        self.assertTrue(next(row["enabled"] for row in policies if row["task_id"] == legacy["id"]))
        self.assertEqual(1, len(self.store.get_task(legacy["id"])["items"]))

        created = self.board.act("create", {"title": "New goal", "goal": "Make a bounded deliverable"})
        self.assertTrue(created["managed"])
        self.assertEqual("New goal", created["task"]["title"])
        self.assertGreaterEqual(len(self.store.get_task(created["task"]["id"])["items"]), 1)

    def test_disabled_automation_is_not_queued_and_view_does_not_enable_it(self):
        created = self.board.act("create", {"title": "Disabled", "goal": "Keep dispatch disabled"})
        task_id = created["task"]["id"]
        self.store.configure_task(task_id, enabled=False)
        before = self.store.get_task(task_id)
        for available in (True, False):
            with self.subTest(executor_available=available), patch.object(
                    self.board.runner, "status", return_value={"available": available, "message": "Offline"}):
                view = self.board.view(task_id)
                self.assertEqual("disabled", view["execution"]["state"])
                self.assertEqual("自动推进未启用", view["execution"]["label"])
                self.assertIn("后续步骤不会自动执行", view["execution"]["message"])
                self.assertFalse(view["execution"]["active"])
                self.assertEqual("待推进", view["progress"][0]["message"])
        after = self.store.get_task(task_id)
        self.assertEqual(before["automation"], after["automation"])
        self.assertEqual(before["items"], after["items"])
        self.assertEqual([], self.store.list_attempts(task_id))
        with self.store.tx() as con:
            con.execute("INSERT INTO workbench_attention(id,task_id,item_id,generation,question,context,status,created) VALUES(?,?,?,?,?,?,?,?)",
                        ("disabled-question", task_id, before["items"][0]["id"], 0, "Which period?", "", "open", time.time()))
        self.assertEqual("disabled", self.board.view(task_id)["execution"]["state"],
                         "Saving an answer does not turn automation on")
        self.store.pause_task(task_id)
        self.assertEqual("paused", self.board.view(task_id)["execution"]["state"])
        self.assertFalse(self.store.get_task(task_id)["automation"]["enabled"])

    def test_unmanaged_pending_does_not_claim_never_assigned(self):
        task = self.store.create_task("Existing work", "Continue a task assigned elsewhere")
        self.store.add_item(task["id"], "existing", "Existing pending item")
        view = self.board.view(task["id"])
        self.assertEqual("not_started", view["execution"]["state"])
        self.assertEqual("未启用工作台自动推进", view["execution"]["label"])
        self.assertFalse(view["execution"]["active"])
        self.assertIsNone(self.store.get_task(task["id"])["automation"])

    def test_investigating_with_pending_work_preserves_managed_execution_controls(self):
        created = self.board.act("create", {"title": "Investigation", "goal": "Check evidence and advance independent work"})
        task_id = created["task"]["id"]
        item = self.store.get_task(task_id)["items"][0]
        self.store.add_item(task_id, "independent", "Independent pending step")
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='investigating' WHERE id=?", (item["id"],))
        for expected, enabled, used, checkpoint_every in (
                ("disabled", False, 0, 0),
                ("limit_reached", True, 2, 0),
                ("investigating", True, 1, 1)):
            with self.subTest(execution_gate=expected):
                self.store.configure_task(task_id, enabled=enabled, max_turns=2,
                                          checkpoint_every=checkpoint_every)
                with self.store.tx() as con:
                    con.execute("UPDATE automation SET used_turns=?,checkpoint_turns=0 WHERE task_id=?", (used, task_id))
                before = self.store.get_task(task_id)
                view = self.board.view(task_id)
                self.assertEqual("investigating", view["task"]["state"])
                self.assertEqual(expected, view["execution"]["state"])
                self.assertFalse(view["execution"]["active"])
                self.assertEqual(["investigating", "pending"], [row["status"] for row in view["progress"]])
                after = self.store.get_task(task_id)
                self.assertEqual(before["automation"], after["automation"])
                self.assertEqual(before["items"], after["items"])
        self.assertEqual([], self.store.list_attempts(task_id))

    def test_empty_managed_plan_is_idle_without_creating_work(self):
        task = self.store.create_task("Parent plan", "Related delivery may belong to another task")
        self.store.configure_task(task["id"], enabled=True)
        with self.store.tx() as con:
            con.execute("INSERT INTO workbench_managed(task_id,created) VALUES(?,?)", (task["id"], time.time()))
        view = self.board.view(task["id"])
        self.assertEqual("idle", view["execution"]["state"])
        self.assertEqual("尚无工作项／待拆解", view["execution"]["label"])
        self.assertIn("原任务和历史记录", view["execution"]["message"])
        self.assertFalse(view["execution"]["active"])
        self.assertEqual((0, 0), (view["task"]["done"], view["task"]["total"]))
        self.assertEqual([], self.store.get_task(task["id"])["items"])
        self.assertEqual([], self.store.list_attempts(task["id"]))
        self.store.configure_task(task["id"], enabled=False)
        disabled = self.board.view(task["id"])
        self.assertEqual("idle", disabled["task"]["state"])
        self.assertEqual("disabled", disabled["execution"]["state"])
        self.assertFalse(disabled["execution"]["active"])
        self.assertEqual([], self.store.get_task(task["id"])["items"])
        self.assertFalse(self.store.get_task(task["id"])["automation"]["enabled"])

    def test_investigating_and_retired_items_do_not_appear_queued_or_running(self):
        task = self.store.create_task("Status truth", "Retain the actual work state")
        item = self.store.add_item(task["id"], "investigate", "Check available evidence")
        retired = self.store.add_item(task["id"], "retired", "Replaced step")
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='investigating' WHERE id=?", (item["id"],))
            con.execute("UPDATE items SET state='superseded' WHERE id=?", (retired["id"],))
        investigating = self.board.view(task["id"])
        self.assertEqual("investigating", investigating["execution"]["state"])
        self.assertEqual("待查证", investigating["execution"]["label"])
        self.assertFalse(investigating["execution"]["active"])
        self.assertEqual("待查证，当前未在执行", investigating["progress"][0]["message"])
        # Terminal work must stay terminal even when managed automation is off.
        self.store.configure_task(task["id"], enabled=False)
        with self.store.tx() as con:
            con.execute("INSERT INTO workbench_managed(task_id,created) VALUES(?,?)", (task["id"], time.time()))
            con.execute("UPDATE items SET state='completed' WHERE id=?", (item["id"],))
        completed = self.board.view(task["id"])
        self.assertEqual("completed", completed["execution"]["state"])
        self.assertEqual((1, 1), (completed["task"]["done"], completed["task"]["total"]))
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='superseded' WHERE id=?", (item["id"],))
        superseded = self.board.view(task["id"])
        self.assertEqual("superseded", superseded["execution"]["state"])
        self.assertFalse(superseded["execution"]["active"])

    def test_pause_and_review_keep_a_live_historical_claim_visible(self):
        task = self.store.create_task("Replanned work", "Retain the actual executing generation")
        self.store.set_plan(task["id"], "old-plan", [{"key": "old", "title": "Old work"}], 0)
        claim = self.store.claim(task["id"], "original worker", session_id="fixture-live-session")
        self.store.set_plan(task["id"], "new-plan", [], 1)
        review = self.board.view(task["id"])
        self.assertEqual("verifying", review["execution"]["state"])
        self.assertTrue(review["execution"]["active"])
        self.store.pause_task(task["id"])
        paused = self.board.view(task["id"])
        self.assertEqual("paused", paused["execution"]["state"])
        self.assertTrue(paused["execution"]["active"])
        self.assertIn("当前执行段结束", paused["execution"]["message"])
        historical = self.store.get_task(task["id"])["historical_items"][0]
        self.assertEqual(claim["claim_token"], historical["claim_token"])
        self.assertGreater(historical["lease_until"], time.time())
        self.store.abandon(claim["id"], claim["claim_token"], "Execution ended; effect unknown")
        settled = self.board.view(task["id"])
        self.assertFalse(settled["execution"]["active"])
        self.assertEqual("needs_verification", self.store.get_task(task["id"])["historical_items"][0]["state"])

    def test_answer_is_persisted_and_wakes_only_the_known_human_wait(self):
        created = self.board.act("create", {"title": "Question", "goal": "Ask for one business input"})
        task_id = created["task"]["id"]
        item = self.store.get_task(task_id)["items"][0]
        claim = self.store.claim(task_id, "fixture-worker")
        self.assertEqual(item["id"], claim["id"])
        question = {"user_question": {"question": "Which reporting period?", "context": "Needed to choose source data."}}
        self.store.defer(item["id"], claim["claim_token"], question, "Waiting for the user's answer", wait_for=HUMAN_EVENT)

        waiting = self.board.view(task_id)
        self.assertEqual("needs_input", waiting["execution"]["state"])
        self.assertEqual("Which reporting period?", waiting["attention"][0]["question"])
        attention_id = waiting["attention"][0]["id"]

        answered = self.board.act("submit", {"task_id": task_id, "attention_id": attention_id,
                                               "text": "Use fiscal year 2026; source workbook is D:/temp/source.xlsx"})
        self.assertEqual("pending", self.store.get_task(task_id)["items"][0]["state"])
        self.assertTrue(any(row["status"] == "answered" for row in answered["attention"]))
        with self.store.tx() as con:
            rows = con.execute("SELECT source_key,content FROM input_revisions WHERE task_id=?", (task_id,)).fetchall()
            submissions = con.execute("SELECT text,attention_id FROM workbench_submissions WHERE task_id=?", (task_id,)).fetchall()
        snapshot = next(json.loads(row["content"]) for row in rows if row["source_key"] == "workbench-human")
        self.assertIn("Use fiscal year 2026", snapshot["latest"])
        self.assertEqual(attention_id, submissions[0]["attention_id"])

    def test_delivery_requires_independent_validator_for_verified_label(self):
        task = self.store.create_task("Verified file", "Create expected file content")
        item = self.store.add_item(task["id"], "make", "Write result")
        artifact = Path(task["output_folder"]) / "result.json"
        artifact.write_text('{"result":"ready"}', encoding="utf-8")
        self.store.set_validator(item["id"], {"type": "json_file", "path": str(artifact),
                                                 "json_path": "result", "expected": "ready"})
        claim = self.store.claim(task["id"], "fixture-worker")
        self.store.checkpoint(item["id"], claim["claim_token"], {
            "deliveries": [{"title": "Result", "summary": "Ready", "path": str(artifact)}]})
        completed = self.store.complete(item["id"], claim["claim_token"], {
            "summary": "Result file created", "source": "provider claim", "expected": {"result": "ready"},
            "observed": {"result": "ready"}, "deliveries": [{"title": "Result", "summary": "Ready", "path": str(artifact)}]})
        self.assertEqual("completed", completed["state"])
        view = self.board.view(task["id"])
        self.assertEqual(1, len(view["deliveries"]))
        self.assertTrue(view["deliveries"][0]["verified"])
        self.assertEqual(str(artifact), view["deliveries"][0]["path"])

    def test_managed_native_completion_and_resolution_require_independent_verification(self):
        managed = self.store.create_task("Managed", "Require independent file proof")
        self.board.act("start", {"task_id": managed["id"]})
        managed_item = self.store.get_task(managed["id"])["items"][0]
        claim = self.store.claim(managed["id"], "native-cli-fixture")
        evidence = {"summary": "caller says done", "source": "caller assertion",
                    "expected": {"count": 1}, "observed": {"count": 1}}
        with self.assertRaisesRegex(runtime.TaskError, "independent verification"):
            self.store.complete(managed_item["id"], claim["claim_token"], evidence)
        self.assertEqual("running", self.store.get_task(managed["id"])["items"][0]["state"])

        self.store.abandon(managed_item["id"], claim["claim_token"], "uncertain native action")
        self.assertEqual("needs_verification", self.store.get_task(managed["id"])["items"][0]["state"])
        with self.assertRaisesRegex(runtime.TaskError, "independent verification"):
            self.store.resolve(managed_item["id"], "verified", "caller requests verified", evidence)
        self.assertEqual("needs_verification", self.store.get_task(managed["id"])["items"][0]["state"])

        legacy = self.store.create_task("Legacy", "Retain old completion behavior")
        legacy_item = self.store.add_item(legacy["id"], "legacy", "Legacy item")
        legacy_claim = self.store.claim(legacy["id"], "legacy-fixture")
        completed = self.store.complete(legacy_item["id"], legacy_claim["claim_token"], evidence)
        self.assertEqual("completed", completed["state"])

    def test_registered_core_gate_reports_desktop_restart_without_attempts(self):
        script = self.root / "should-not-run.py"
        script.write_text("raise SystemExit('readiness gate failed to stop provider')\n", encoding="utf-8")
        config = {"type": "command", "command": [sys.executable, str(script)],
                  "cwd": str(self.root), "artifact_dir": str(self.root / "gate-artifacts"),
                  "launch_from_desktop_required": True}
        legacy = self.store.create_task("Unmanaged", "Do not auto-start")
        board = Workbench(self.store, provider_config=config)
        try:
            with patch.dict(os.environ, {"CODEX_WINDOWS_REGISTERED_CORE": "1"}):
                board.start()
                deadline = time.time() + 8
                status = board.runner.status()
                while (status.get("pid") is None or "Windows 桌面" not in status.get("message", "")) and time.time() < deadline:
                    time.sleep(0.1)
                    status = board.runner.status()
                self.assertEqual("unavailable", status["state"])
                self.assertIn("Windows 桌面", status["message"])
                self.assertEqual(0, len(self.store.list_attempts(legacy["id"])))
                self.assertEqual(0, len(self.store.get_task(legacy["id"])["items"]))
                self.assertFalse(board.view(legacy["id"])["managed"])
        finally:
            board.close()

    def test_pause_does_not_cancel_running_claim_and_resume_preserves_checkpoint(self):
        created = self.board.act("create", {"title": "Pause", "goal": "Persist one continuation"})
        task_id = created["task"]["id"]
        item = self.store.claim(task_id, "fixture-worker")
        checkpoint = {"phase": "waiting-on-local-step", "kept": "value"}
        self.store.checkpoint(item["id"], item["claim_token"], checkpoint)
        paused = self.board.act("pause", {"task_id": task_id})
        self.assertTrue(paused["task"]["paused"])
        self.assertEqual("running", self.store.get_task(task_id)["items"][0]["state"])
        self.assertEqual(checkpoint, self.store.get_task(task_id)["items"][0]["checkpoint"])
        resumed = self.board.act("resume", {"task_id": task_id})
        self.assertFalse(resumed["task"]["paused"])
        self.assertEqual(checkpoint, self.store.get_task(task_id)["items"][0]["checkpoint"])

    def test_submitted_answer_never_releases_uncertain_effect(self):
        created = self.board.act("create", {"title": "Uncertain", "goal": "Keep uncertain effect fenced"})
        task_id = created["task"]["id"]
        item = self.store.claim(task_id, "fixture-worker")
        self.store.abandon(item["id"], item["claim_token"], "simulated uncertain external outcome")
        self.assertEqual("needs_verification", self.store.get_task(task_id)["items"][0]["state"])
        with self.store.tx() as con:
            con.execute("INSERT INTO workbench_attention(id,task_id,item_id,generation,question,context,status,created) VALUES(?,?,?,?,?,?,?,?)",
                         ("manual-test-attention", task_id, item["id"], 1, "Supply additional information?", "", "answered", 1.0))
        self.board._wake_answered(task_id)
        self.assertEqual("needs_verification", self.store.get_task(task_id)["items"][0]["state"])

    def test_idle_managed_poll_never_takes_the_writer(self):
        from workbench_runner import _ManagedStore
        scoped = _ManagedStore(self.store)
        self.store.add_item(self.store.create_task("Other", "Outside managed work")["id"], "one", "Other")
        with patch.object(self.store, "tx", side_effect=AssertionError("idle writer")):
            scoped.recover_pending()
            self.assertIsNone(scoped.claim_any("workbench:fixture"))

    def test_unreviewed_sibling_does_not_block_independent_work(self):
        from workbench_runner import _ManagedStore
        task_id = self.board.act("create", {"title": "Independent work",
                                           "goal": "Verify several unrelated fields"})["task"]["id"]
        first = self.store.get_task(task_id)["items"][0]
        self.store.set_resources(first["id"], ["template:test:field:A"])
        conflict = self.store.add_item(task_id, "same-field", "Same field")
        self.store.set_resources(conflict["id"], ["template:test"])
        dependent = self.store.add_item(task_id, "dependent", "Dependent", depends_on=[first["id"]])
        independent = self.store.add_item(task_id, "independent", "Independent")
        self.store.set_resources(independent["id"], ["template:test:field:B"])
        scoped = _ManagedStore(self.store)
        claim = scoped.claim_any("workbench:fixture")
        self.assertEqual(first["id"], claim["id"])
        self.store.abandon(first["id"], claim["claim_token"], "Uncertain write")
        self.assertTrue(self.store.get_provider_admission(independent["id"])["ready"])
        self.assertTrue(self.store.get_provider_admission(conflict["id"])["ready"])
        self.assertEqual(conflict["id"], scoped.claim_any("workbench:fixture")["id"])
        self.assertFalse(self.store.get_provider_admission(dependent["id"])["ready"])
        self.assertEqual(independent["id"], scoped.claim_any("workbench:fixture")["id"])
        self.assertIsNone(scoped.claim_any("workbench:fixture"))
        self.assertEqual("needs_verification", self.store.get_task(task_id)["items"][0]["state"])

    def test_idle_executor_is_single_owner_and_restart_preserves_unmanaged_tasks(self):
        # A real command executable is configured, but the test DB contains no
        # opted-in tasks. The executor must become ready without invoking it.
        (self.root / "executor.py").write_text("raise SystemExit('must remain idle')\n", encoding="utf-8")
        config = {"type": "command", "command": [sys.executable, str(self.root / "executor.py")],
                  "cwd": str(self.root), "artifact_dir": str(self.root / "artifacts")}
        existing = self.store.create_task("Legacy untouched", "Not opted in")
        first = Workbench(self.store, provider_config=config)
        second = Workbench(self.store, provider_config=config)
        try:
            first.start()
            deadline = time.time() + 8
            status = first.runner.status()
            # Ownership and PID are published in 'starting' before provider
            # configuration finishes. Wait for actual readiness, as on restart.
            while (status.get("owner") != first.runner.owner or status.get("state") != "ready") and time.time() < deadline:
                time.sleep(0.1)
                status = first.runner.status()
            self.assertEqual("ready", status["state"], status)
            self.assertEqual(first.runner.owner, status["owner"], status)
            owner = status["owner"]
            second.start()
            time.sleep(0.35)
            self.assertEqual(owner, first.runner.status()["owner"])
            with self.store.tx() as con:
                self.assertEqual(0, con.execute("SELECT COUNT(*) FROM attempts").fetchone()[0])
                self.assertEqual(0, con.execute("SELECT COUNT(*) FROM workbench_managed").fetchone()[0])
            first.close()
            second.close()
            restarted = Workbench(self.store, provider_config=config)
            try:
                restarted.start()
                deadline = time.time() + 8
                status = restarted.runner.status()
                while (status.get("owner") != restarted.runner.owner or status.get("state") != "ready") and time.time() < deadline:
                    time.sleep(0.1)
                    status = restarted.runner.status()
                self.assertEqual("ready", status["state"])
                self.assertFalse(restarted.view(existing["id"])["managed"])
                self.assertEqual(0, len(self.store.get_task(existing["id"])["items"]))
                with self.store.tx() as con:
                    self.assertEqual(0, con.execute("SELECT COUNT(*) FROM attempts").fetchone()[0])
            finally:
                restarted.close()
        finally:
            first.close()
            second.close()

    def test_continue_only_extends_exhausted_budgets_and_preserves_usage(self):
        created = self.board.act("create", {"title": "Budget continuation", "goal": "Continue within policy"})
        task_id = created["task"]["id"]
        self.store.configure_task(task_id, enabled=True, max_turns=2, max_seconds=90,
                                  context_chars=12000, checkpoint_every=0)
        with self.store.tx() as con:
            con.execute("UPDATE automation SET used_turns=2,used_seconds=90 WHERE task_id=?", (task_id,))
        self.board.act("continue", {"task_id": task_id})
        policy = next(row for row in self.store.automation_status()["tasks"] if row["task_id"] == task_id)
        self.assertEqual((52, 3690), (policy["max_turns"], policy["max_seconds"]))
        self.assertEqual((2, 90), (policy["used_turns"], policy["used_seconds"]))
        self.board.act("continue", {"task_id": task_id})
        again = next(row for row in self.store.automation_status()["tasks"] if row["task_id"] == task_id)
        self.assertEqual((52, 3690), (again["max_turns"], again["max_seconds"]))
        with self.store.tx() as con:
            count = con.execute("SELECT COUNT(*) FROM events WHERE task_id=? AND action='workbench_continuation_authorized'", (task_id,)).fetchone()[0]
        self.assertEqual(1, count)

    def test_continue_does_not_extend_an_unspent_budget_or_invent_checkpoint(self):
        created = self.board.act("create", {"title": "Checkpoint gate", "goal": "Save before another segment"})
        task_id = created["task"]["id"]
        self.store.configure_task(task_id, enabled=True, max_turns=10, max_seconds=600,
                                  context_chars=12000, checkpoint_every=1)
        with self.store.tx() as con:
            con.execute("UPDATE automation SET used_turns=1,checkpoint_turns=0 WHERE task_id=?", (task_id,))
        before = next(row for row in self.store.automation_status()["tasks"] if row["task_id"] == task_id)
        self.board.act("continue", {"task_id": task_id})
        after = next(row for row in self.store.automation_status()["tasks"] if row["task_id"] == task_id)
        self.assertEqual((before["max_turns"], before["max_seconds"], before["used_turns"]),
                         (after["max_turns"], after["max_seconds"], after["used_turns"]))
        with self.store.tx() as con:
            count = con.execute("SELECT COUNT(*) FROM events WHERE task_id=? AND action='workbench_continuation_authorized'", (task_id,)).fetchone()[0]
        self.assertEqual(0, count)

    @unittest.skipUnless(os.name == "nt", "Windows process-tree assertion")
    def test_shutdown_cancels_provider_child_tree_and_preserves_unknown_outcome(self):
        child_pid_file = self.root / "child.pid"
        child_script = self.root / "child.py"
        parent_script = self.root / "parent.py"
        child_script.write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
        parent_script.write_text(
            "import subprocess,sys,time,os\n"
            "flags=getattr(subprocess,'CREATE_NO_WINDOW',0)\n"
            "child=subprocess.Popen([sys.executable,sys.argv[1]],creationflags=flags)\n"
            "open(sys.argv[2],'w').write(str(child.pid))\n"
            "time.sleep(120)\n", encoding="utf-8")
        config = {"type": "command", "command": [sys.executable, str(parent_script),
                  str(child_script), str(child_pid_file)], "cwd": str(self.root),
                  "artifact_dir": str(self.root / "cancel-artifacts")}
        board = Workbench(self.store, provider_config=config)
        created = board.act("create", {"title": "Stop safely", "goal": "Cancellation must preserve uncertainty"})
        task_id = created["task"]["id"]
        board.start()
        try:
            deadline = time.time() + 12
            while time.time() < deadline and (not child_pid_file.exists() or not self.store.list_attempts(task_id)):
                time.sleep(0.1)
            self.assertTrue(child_pid_file.exists(), "provider parent did not start its child process")
            child_pid = int(child_pid_file.read_text(encoding="utf-8"))

            import ctypes
            kernel32 = ctypes.windll.kernel32
            def alive(pid):
                handle = kernel32.OpenProcess(0x00100000, False, pid)
                if not handle:
                    return False
                try:
                    return kernel32.WaitForSingleObject(handle, 0) == 0x102
                finally:
                    kernel32.CloseHandle(handle)

            self.assertTrue(alive(child_pid), "child process exited before shutdown cancellation")
            self.assertTrue(board.close(), "executor thread did not stop after cancellation")
            deadline = time.time() + 4
            while alive(child_pid) and time.time() < deadline:
                time.sleep(0.1)
            self.assertFalse(alive(child_pid), "shutdown left the provider child process running")
            task = self.store.get_task(task_id)
            self.assertEqual("needs_verification", task["items"][0]["state"])
            attempt = self.store.list_attempts(task_id)[0]
            self.assertEqual("unknown", attempt["status"])
        finally:
            board.close()

    def test_http_business_api_download_and_legacy_routes(self):
        root = self.root / "http"
        root.mkdir()
        workspace = root / "provider cwd"
        workspace.mkdir()
        database = root / "http.sqlite3"
        store = runtime.Store(database)
        existing = store.create_task("Legacy verified", "Preserve the existing API")
        artifact = Path(existing["output_folder"]) / "已核验结果.json"
        artifact.write_text('{"status":"ready"}', encoding="utf-8")
        item = store.add_item(existing["id"], "deliver", "Deliver file")
        store.set_validator(item["id"], {"type": "json_file", "path": str(artifact),
                                          "json_path": "status", "expected": "ready"})
        claim = store.claim(existing["id"], "fixture")
        store.checkpoint(item["id"], claim["claim_token"], {"deliveries": [
            {"title": "结果文件", "summary": "通过独立 JSON 核验", "path": str(artifact)}]})
        store.complete(item["id"], claim["claim_token"], {"summary": "ready", "source": "fixture",
                       "expected": {"status": "ready"}, "observed": {"status": "ready"}})

        provider_config = root / "provider.json"
        provider_config.write_text(json.dumps({"type": "command", "name": "fixture",
            "command": [sys.executable, str(ROOT / "tests" / "fixtures" / "provider_stub.py")],
            "cwd": str(workspace), "artifact_dir": str(root / "provider artifacts"),
            "env": {"YONCLAW_PROVIDER_MODE": "wait"}}, ensure_ascii=False), encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--db", str(database),
            "serve", "--host", "127.0.0.1", "--port", str(port), "--provider", str(provider_config)],
            cwd=str(workspace), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        base = f"http://127.0.0.1:{port}"

        def request(path, method="GET", body=None):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            req = urllib.request.Request(base + path, data=data, method=method,
                headers={"Content-Type": "application/json; charset=utf-8"} if data is not None else {})
            with urllib.request.urlopen(req, timeout=4) as response:
                return response.status, response.headers, response.read()

        try:
            deadline = time.time() + 15
            health = None
            while time.time() < deadline:
                try:
                    health = json.loads(request("/api/health")[2])
                    break
                except (OSError, urllib.error.URLError):
                    time.sleep(0.1)
            self.assertIsNotNone(health, "isolated HTTP server did not start")
            self.assertTrue(health["ok"])
            self.assertEqual("Persistant_Worker", health["product"])

            _, _, board_bytes = request("/api/workbench")
            board = json.loads(board_bytes)["data"]
            self.assertTrue(any(task["id"] == existing["id"] for task in board["tasks"]))

            _, _, detail_bytes = request(f"/api/workbench/task?id={existing['id']}")
            detail = json.loads(detail_bytes)["data"]
            self.assertTrue(detail["deliveries"][0]["verified"])
            self.assertIn("/api/workbench/file?", detail["deliveries"][0]["url"])
            status, headers, content = request(detail["deliveries"][0]["url"])
            self.assertEqual(200, status)
            self.assertEqual(artifact.read_bytes(), content)
            self.assertIn("filename*=UTF-8''", headers.get("Content-Disposition", ""))

            _, _, create_bytes = request("/api/workbench", "POST", {"action": "create", "arguments": {
                "title": "HTTP goal", "goal": "Wait for the fixture event"}})
            created = json.loads(create_bytes)["data"]
            new_id = created["task"]["id"]
            self.assertTrue(created["managed"])
            deadline = time.time() + 12
            while time.time() < deadline:
                _, _, view_bytes = request(f"/api/workbench/task?id={new_id}")
                view = json.loads(view_bytes)["data"]
                if view["task"]["state"] == "waiting":
                    break
                time.sleep(0.15)
            self.assertEqual("waiting", view["task"]["state"])
            _, _, submit_bytes = request("/api/workbench", "POST", {"action": "submit", "arguments": {
                "task_id": new_id, "text": "Keep the additional requirement in the record."}})
            self.assertEqual(new_id, json.loads(submit_bytes)["data"]["task"]["id"])
            with store.tx() as con:
                saved = con.execute("SELECT content FROM input_revisions WHERE task_id=? AND source_key='workbench-human'", (new_id,)).fetchone()
            self.assertIsNotNone(saved)
            self.assertIn("Keep the additional requirement", json.loads(saved["content"])["latest"])

            _, _, legacy_bytes = request("/api/tasks")
            self.assertTrue(any(row["id"] == existing["id"] for row in json.loads(legacy_bytes)["data"]))
            _, _, call_bytes = request("/api/call", "POST", {"action": "list_tasks", "arguments": {}})
            call = json.loads(call_bytes)
            self.assertTrue(any(row["id"] == existing["id"] for row in call["data"]))
            _, _, stop_bytes = request("/api/service/stop", "POST")
            self.assertEqual("stopping", json.loads(stop_bytes)["data"]["state"])
            process.wait(timeout=8)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


class WorkbenchPresentationContractTests(unittest.TestCase):
    def test_dashboard_mounts_exactly_four_business_sections_and_hides_raw_item_editor(self):
        js = (ROOT / "workbench-ui.js").read_text(encoding="utf-8")
        html = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        for section_id in ("goal", "progress", "deliveries", "attention"):
            self.assertIn(f'id="{section_id}"', js)
        self.assertEqual(4, js.count('<section class="panel workbench-section"'))
        self.assertNotIn('name="payload"', js)
        self.assertNotIn('name="deps"', js)
        self.assertNotIn('name="checkpoint"', js)
        self.assertIn('data-draft-key', js)
        self.assertIn("rememberDrafts", js)
        self.assertNotIn('<section class="panel workbench-section"', html)


if __name__ == "__main__":
    unittest.main()
