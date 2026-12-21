import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

APP = Path(__file__).resolve().parents[1] / "app.py"

# Localhost must never go through an ambient HTTP proxy. Company machines export
# http_proxy, and urlopen would then send 127.0.0.1 requests to that proxy.
NO_PROXY_OPENER = build_opener(ProxyHandler({}))


class AppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "tasks.sqlite"

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args, input_text=None):
        return subprocess.run([sys.executable, "-X", "utf8", str(APP), "--db", str(self.db), *args],
                              input=input_text, text=True, encoding="utf-8", capture_output=True, timeout=10)

    def test_cli_reads_stdin_and_input_file_and_reports_errors(self):
        created = self.run_cli("call", "create_task", input_text=json.dumps({"title": "续跑", "goal": "完成"}))
        self.assertEqual(0, created.returncode, created.stderr)
        task = json.loads(created.stdout)["data"]
        self.assertEqual("续跑", task["title"])

        input_file = Path(self.temp.name) / "args.json"
        input_file.write_text(json.dumps({"task_id": task["id"]}), encoding="utf-8")
        listed = self.run_cli("call", "get_task", "--input", str(input_file))
        self.assertEqual(0, listed.returncode, listed.stderr)
        self.assertEqual(task["id"], json.loads(listed.stdout)["data"]["id"])

        bad = self.run_cli("call", "get_task", input_text="{}")
        self.assertEqual(1, bad.returncode)
        self.assertFalse(json.loads(bad.stderr)["ok"])

    def test_cli_accepts_utf8_bom_and_keeps_malformed_json_as_error(self):
        payload = "\ufeff" + json.dumps({"title": "中文任务", "goal": "接受 PowerShell JSON"}, ensure_ascii=False)
        created = self.run_cli("call", "create_task", input_text=payload)
        self.assertEqual(0, created.returncode, created.stderr)
        self.assertEqual("中文任务", json.loads(created.stdout)["data"]["title"])

        malformed = self.run_cli("call", "create_task", input_text="{not valid json")
        self.assertEqual(1, malformed.returncode)
        self.assertFalse(json.loads(malformed.stderr)["ok"])

    def test_cli_accepts_versioned_input_and_plan_actions(self):
        created = self.run_cli("call", "create_task", input_text=json.dumps({"title": "P1 CLI", "goal": "verify"}))
        task_id = json.loads(created.stdout)["data"]["id"]
        update = self.run_cli("call", "update_input", input_text=json.dumps({
            "task_id": task_id, "source_key": "file", "change_id": "file-1",
            "content": {"path": "sample.json", "sha256": "abc"}, "expected_revision": 0}))
        self.assertEqual(0, update.returncode, update.stderr)
        self.assertEqual(1, json.loads(update.stdout)["data"]["revision"])
        plan = self.run_cli("call", "set_plan", input_text=json.dumps({
            "task_id": task_id, "change_id": "plan-1", "expected_plan_revision": 0,
            "steps": [{"key": "verify", "title": "Verify", "input_keys": ["file"]}]}))
        self.assertEqual(0, plan.returncode, plan.stderr)
        self.assertEqual(1, json.loads(plan.stdout)["data"]["plan_revision"])

    def test_mcp_initialize_list_call_and_invalid_requests(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "task_create_task", "arguments": {"title": "MCP task", "goal": "persist"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "task_get_task", "arguments": {"task_id": "missing"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "unknown"},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "other_tool"}},
        ]
        stream = "\n".join(json.dumps(request, ensure_ascii=False) for request in requests) + "\n"
        stream += "{broken json\n"
        result = self.run_cli("mcp", input_text=stream)
        self.assertEqual(0, result.returncode, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(list(range(1, 7)), [reply["id"] for reply in replies[:6]])
        self.assertIsNone(replies[6]["id"])
        self.assertEqual("2025-06-18", replies[0]["result"]["protocolVersion"])
        names = {tool["name"] for tool in replies[1]["result"]["tools"]}
        self.assertIn("task_create_task", names)
        self.assertIn("task_import_run", names)
        created = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertEqual("MCP task", created["title"])
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertEqual(-32601, replies[4]["error"]["code"])
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertEqual(-32700, replies[6]["error"]["code"])

    def test_mcp_rejects_invalid_jsonrpc_envelope_and_notifications_are_silent(self):
        stream = "\n".join([
            json.dumps({"jsonrpc": "1.0", "id": 1, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "method": "ping"}),
        ]) + "\n"
        result = self.run_cli("mcp", input_text=stream)
        self.assertEqual(0, result.returncode, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(1, len(replies))
        self.assertEqual(-32600, replies[0]["error"]["code"])

    def test_mcp_exposes_revision_and_recovery_tools_with_step_object_schema(self):
        task_id = ""
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "task_create_task", "arguments": {"title": "Revision MCP", "goal": "verify input"}}},
        ]
        # Create via the same MCP process so the test verifies durable P1 actions over stdio.
        result = self.run_cli("mcp", input_text="\n".join(json.dumps(r) for r in requests) + "\n")
        self.assertEqual(0, result.returncode, result.stderr)
        first, created_reply = [json.loads(line) for line in result.stdout.splitlines()]
        tools = {tool["name"]: tool for tool in first["result"]["tools"]}
        for name in ("task_update_input", "task_get_input", "task_set_plan", "task_get_plan",
                     "task_list_revisions", "task_set_validator", "task_recover_item"):
            self.assertIn(name, tools)
        step_schema = tools["task_set_plan"]["inputSchema"]["properties"]["steps"]["items"]
        self.assertEqual("object", step_schema["type"])
        for prop in ("key", "title", "depends_on", "input_keys", "resources", "validator"):
            self.assertIn(prop, step_schema["properties"])
        task_id = json.loads(created_reply["result"]["content"][0]["text"])["id"]

        calls = [
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "task_update_input", "arguments": {"task_id": task_id, "source_key": "src",
                    "change_id": "src-1", "content": {"value": 1}, "expected_revision": 0}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "task_set_plan", "arguments": {"task_id": task_id, "change_id": "plan-1",
                    "expected_plan_revision": 0, "steps": [{"key": "verify", "title": "Verify",
                    "input_keys": ["src"], "resources": ["src"], "depends_on": []}]}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                "name": "task_get_plan", "arguments": {"task_id": task_id}}},
        ]
        roundtrip = self.run_cli("mcp", input_text="\n".join(json.dumps(r) for r in calls) + "\n")
        self.assertEqual(0, roundtrip.returncode, roundtrip.stderr)
        replies = [json.loads(line) for line in roundtrip.stdout.splitlines()]
        self.assertEqual([3, 4, 5], [r["id"] for r in replies])
        for reply in replies:
            self.assertFalse(reply["result"]["isError"], reply)
        plan = json.loads(replies[-1]["result"]["content"][0]["text"])
        self.assertEqual(1, plan["revision"])
        self.assertEqual("verify", plan["members"][0]["logical_key"])


class HttpAppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "tasks.sqlite"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc = subprocess.Popen([sys.executable, "-X", "utf8", str(APP), "--db", str(self.db),
                                      "serve", "--port", str(self.port)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     encoding="utf-8")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self.fail(f"server exited early: {self.proc.stderr.read()}")
            try:
                with NO_PROXY_OPENER.open(self.base + "/api/health", timeout=0.3) as response:
                    self.health = json.load(response)
                    break
            except Exception:
                time.sleep(0.05)
        else:
            self.fail("HTTP server did not become ready")

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)
        self.proc.communicate(timeout=1)
        self.temp.cleanup()

    def get(self, path):
        with NO_PROXY_OPENER.open(self.base + path, timeout=3) as response:
            return response.status, response.headers.get_content_type(), json.load(response) if "json" in response.headers.get_content_type() else response.read()

    def post(self, value, path="/api/call"):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        request = Request(self.base + path, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            response = NO_PROXY_OPENER.open(request, timeout=3)
        except HTTPError as error:
            return error.code, json.load(error)
        with response:
            return response.status, json.load(response)

    def test_http_health_dashboard_and_task_api(self):
        self.assertTrue(self.health["ok"])
        status, content_type, html = self.get("/")
        self.assertEqual(200, status)
        self.assertEqual("text/html", content_type)
        self.assertIn("Hewitt", html.decode("utf-8"))

        status, _, listing = self.get("/api/tasks")
        self.assertEqual(200, status)
        self.assertTrue(listing["ok"])
        self.assertEqual([], listing["data"])

        status, created = self.post({"action": "create_task", "arguments": {"title": "HTTP", "goal": "test"}})
        self.assertEqual(200, status)
        task_id = created["data"]["id"]
        first = self.post({"action": "add_item", "arguments": {"task_id": task_id, "key": "one", "title": "One"}})[1]["data"]
        self.assertEqual("pending", first["state"])
        second = self.post({"action": "add_item", "arguments": {
            "task_id": task_id, "key": "two", "title": "Two", "depends_on": [first["id"]]}})[1]["data"]
        self.assertEqual([first["id"]], second["deps"])
        _, _, task = self.get("/api/task?id=" + task_id)
        self.assertEqual(2, len(task["data"]["items"]))
        _, paused = self.post({"action": "pause_task", "arguments": {"task_id": task_id}})
        self.assertTrue(paused["data"]["paused"])

    def test_http_api_errors_are_json_and_unknown_paths_are_404(self):
        status, body = self.post({"action": "missing", "arguments": {}})
        self.assertEqual(400, status)
        self.assertFalse(body["ok"])
        request = Request(self.base + "/api/nope")
        with self.assertRaises(HTTPError) as caught:
            NO_PROXY_OPENER.open(request, timeout=3)
        self.assertEqual(404, caught.exception.code)
        self.assertFalse(json.load(caught.exception)["ok"])

    def test_http_versioned_plan_and_recovery_views(self):
        task_id = self.post({"action": "create_task", "arguments": {"title": "HTTP P1", "goal": "replan"}})[1]["data"]["id"]
        status, update = self.post({"action": "update_input", "arguments": {
            "task_id": task_id, "source_key": "source", "change_id": "source-1",
            "content": {"revision": 1}, "expected_revision": 0}})
        self.assertEqual(200, status)
        self.assertEqual(1, update["data"]["revision"])
        status, plan = self.post({"action": "set_plan", "arguments": {
            "task_id": task_id, "change_id": "plan-1", "expected_plan_revision": 0,
            "steps": [{"key": "step", "title": "Step", "input_keys": ["source"]}]}})
        self.assertEqual(200, status)
        self.assertEqual(1, plan["data"]["plan_revision"])
        status, _, task = self.get("/api/task?id=" + task_id)
        self.assertEqual(200, status)
        self.assertEqual(1, task["data"]["versions"]["plan_revision"])
        self.assertEqual("step", task["data"]["items"][0]["version"]["logical_key"])
        status, verification = self.post({"action": "verify_item", "arguments": {
            "item_id": task["data"]["items"][0]["id"]}})
        self.assertEqual(200, status)
        self.assertFalse(verification["data"]["configured"])


if __name__ == "__main__":
    unittest.main()
