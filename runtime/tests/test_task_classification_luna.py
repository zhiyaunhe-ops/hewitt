"""Offline persistence and API regression tests for durable task classification."""
import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

from app import tools_list
from runtime import ACTIONS, Store, TaskError

APP = Path(__file__).resolve().parents[1] / "app.py"
NO_PROXY = build_opener(ProxyHandler({}))


class ClassificationStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "tasks.sqlite3"
        self.store = Store(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def create(self, **fields):
        return self.store.call("create_task", {"title": "Task", "goal": "Goal", **fields})

    def test_create_classify_and_list_keep_project_fun_and_unassigned_distinct(self):
        legacy = self.create()
        project = self.create(project_tag="中国能源 · 示例实施")
        fun = self.create(for_fun=True)

        self.assertEqual((None, False), (legacy["project_tag"], legacy["for_fun"]))
        self.assertEqual(("中国能源 · 示例实施", False), (project["project_tag"], project["for_fun"]))
        self.assertEqual((None, True), (fun["project_tag"], fun["for_fun"]))
        self.assertEqual({
            legacy["id"]: (None, False),
            project["id"]: ("中国能源 · 示例实施", False),
            fun["id"]: (None, True),
        }, {task["id"]: (task["project_tag"], task["for_fun"]) for task in self.store.list_tasks()})

    def test_reclassification_is_durable_idempotent_and_independent_of_legacy_tags(self):
        task = self.create()
        ident = task["id"]
        legacy_tags_supported = "task_tag" in ACTIONS
        if legacy_tags_supported:
            self.store.call("task_tag", {"task_id": ident, "tags": ["demo"]})
        project = self.store.call("task_classify", {"task_id": ident, "project_tag": "研发 Ω / 日本語"})
        self.assertEqual("研发 Ω / 日本語", project["project_tag"])
        if legacy_tags_supported:
            self.assertEqual(["demo"], project["tags"])
        event_count = len(project["events"])

        same = self.store.call("task_classify", {"task_id": ident, "project_tag": "研发 Ω / 日本語"})
        self.assertEqual(event_count, len(same["events"]), "identical classifications should not add duplicate events")
        fun = self.store.call("task_classify", {"task_id": ident, "for_fun": True})
        self.assertIsNone(fun["project_tag"])
        self.assertTrue(fun["for_fun"])
        if legacy_tags_supported:
            self.assertEqual(["demo"], fun["tags"])

        cleared = self.store.call("task_classify", {"task_id": ident})
        self.assertIsNone(cleared["project_tag"])
        self.assertFalse(cleared["for_fun"])
        reloaded = Store(self.db).get_task(ident)
        self.assertEqual((None, False), (reloaded["project_tag"], reloaded["for_fun"]),
                         "classification must persist across Store instances")
        if legacy_tags_supported:
            self.assertEqual(["demo"], reloaded["tags"], "project classification must remain separate from task_tags")

    def test_invalid_classification_is_atomic_and_does_not_create_tasks(self):
        task = self.create(project_tag="原有项目")
        ident = task["id"]
        before = self.store.get_task(ident)
        count_before = len(self.store.list_tasks())
        invalid_values = [
            {"project_tag": "另一个项目", "for_fun": True},
            {"project_tag": "x" * 81},
            {"project_tag": "bad\x1flabel"},
            {"project_tag": 42},
            {"for_fun": 1},
        ]
        for values in invalid_values:
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.store.call("task_classify", {"task_id": ident, **values})
            after = self.store.get_task(ident)
            self.assertEqual((before["project_tag"], before["for_fun"]),
                             (after["project_tag"], after["for_fun"]))
            self.assertEqual(len(before["events"]), len(after["events"]))

        with self.assertRaises(ValueError):
            self.create(project_tag="不可同时分类", for_fun=True)
        self.assertEqual(count_before, len(self.store.list_tasks()))
        with self.assertRaises(TaskError):
            self.store.call("task_classify", {"task_id": "missing-task", "for_fun": True})

    def test_old_database_migrates_without_losing_tasks_and_delete_snapshots_classification(self):
        old_id = "legacy-task"
        old_db = Path(self.temp.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(old_db)) as con:
            con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY,title TEXT NOT NULL,goal TEXT NOT NULL,paused INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL)")
            con.execute("INSERT INTO tasks VALUES(?,?,?,?,?)", (old_id, "Old task", "Old goal", 0, time.time()))
            con.commit()

        migrated = Store(old_db)
        old = migrated.get_task(old_id)
        self.assertEqual("Old task", old["title"])
        self.assertIsNone(old["project_tag"])
        self.assertFalse(old["for_fun"])
        self.assertEqual([old_id], [task["id"] for task in migrated.list_tasks()])
        with closing(sqlite3.connect(old_db)) as con:
            self.assertIsNotNone(con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='task_classification'").fetchone())

        fun = migrated.task_classify(old_id, for_fun=True)
        if not hasattr(migrated, "delete_task"):
            return
        deleted = migrated.delete_task(old_id)
        snapshot = json.loads(Path(deleted["snapshot"]).read_text(encoding="utf-8"))
        self.assertEqual(old_id, deleted["deleted"])
        self.assertIsNone(snapshot["project_tag"])
        self.assertTrue(snapshot["for_fun"])
        with closing(sqlite3.connect(old_db)) as con:
            self.assertIsNone(con.execute("SELECT task_id FROM task_classification WHERE task_id=?", (old_id,)).fetchone())
            self.assertIsNone(con.execute("SELECT id FROM tasks WHERE id=?", (old_id,)).fetchone())

    def test_action_and_mcp_schema_advertise_optional_classification(self):
        self.assertEqual(["title", "goal"], ACTIONS["create_task"][2])
        self.assertEqual("string", ACTIONS["create_task"][1]["project_tag"])
        self.assertEqual("boolean", ACTIONS["create_task"][1]["for_fun"])
        self.assertEqual(["task_id"], ACTIONS["task_classify"][2])
        self.assertEqual("string", ACTIONS["task_classify"][1]["project_tag"])
        self.assertEqual("boolean", ACTIONS["task_classify"][1]["for_fun"])
        tool = next(tool for tool in tools_list(self.store) if tool["name"] == "task_task_classify")
        schema = tool["inputSchema"]
        self.assertEqual(["task_id"], schema["required"])
        self.assertEqual("string", schema["properties"]["project_tag"]["type"])
        self.assertEqual("boolean", schema["properties"]["for_fun"]["type"])


class ClassificationHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "http tasks.sqlite3"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(APP), "--db", str(self.db), "serve", "--port", str(self.port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                error = self.proc.stderr.read()
                self.fail(f"HTTP server exited early: {error}")
            try:
                with NO_PROXY.open(self.base + "/api/health", timeout=0.5) as response:
                    self.health = json.load(response)
                    break
            except Exception:
                time.sleep(0.05)
        else:
            self.fail("temporary HTTP server did not become ready")

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)
        if self.proc.stderr:
            self.proc.stderr.close()
        self.temp.cleanup()

    def get(self, path):
        with NO_PROXY.open(self.base + path, timeout=3) as response:
            content_type = response.headers.get_content_type()
            body = response.read()
            return response.status, content_type, body

    def post(self, payload):
        request = Request(self.base + "/api/call", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        try:
            with NO_PROXY.open(request, timeout=3) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_http_create_classify_get_list_reopen_and_script_route(self):
        status, content_type, html = self.get("/")
        self.assertEqual((200, "text/html"), (status, content_type))
        self.assertIn(b"/dashboard-navigation.js", html)
        status, content_type, source = self.get("/dashboard-navigation.js")
        self.assertEqual((200, "text/javascript"), (status, content_type))
        self.assertIn(b"WorkbenchNavigation", source)

        status, created = self.post({"action": "create_task", "arguments": {
            "title": "客户迁移", "goal": "保留中文标签", "project_tag": "长安 · 示例分公司"}})
        self.assertEqual(200, status)
        task_id = created["data"]["id"]
        self.assertEqual("长安 · 示例分公司", created["data"]["project_tag"])
        self.assertFalse(created["data"]["for_fun"])

        status, fun = self.post({"action": "task_classify", "arguments": {"task_id": task_id, "for_fun": True}})
        self.assertEqual(200, status)
        self.assertIsNone(fun["data"]["project_tag"])
        self.assertTrue(fun["data"]["for_fun"])

        status, invalid = self.post({"action": "task_classify", "arguments": {
            "task_id": task_id, "project_tag": "冲突", "for_fun": True}})
        self.assertEqual(400, status)
        self.assertFalse(invalid["ok"])

        status, _, listed = self.get("/api/tasks")
        self.assertEqual(200, status)
        self.assertTrue(listed)
        self.assertTrue(any(row["id"] == task_id and row["for_fun"] and row["project_tag"] is None for row in json.loads(listed)["data"]))
        status, _, detail = self.get("/api/task?id=" + quote(task_id))
        self.assertEqual(200, status)
        self.assertTrue(json.loads(detail)["data"]["for_fun"])

        reopened = Store(self.db)
        persisted = reopened.get_task(task_id)
        self.assertIsNone(persisted["project_tag"])
        self.assertTrue(persisted["for_fun"])


if __name__ == "__main__":
    unittest.main()
