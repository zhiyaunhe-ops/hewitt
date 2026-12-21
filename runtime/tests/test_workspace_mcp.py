import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime import Store
from workspace_tool import TOOL, unpack


class WorkspaceMcpTests(unittest.TestCase):
    def test_public_envelope_cannot_reach_service_commands_or_override_scope(self):
        for args in ({}, {"serve": {}}, {"start": {}}, {"toolkit": {}}, {"assign": {"key": "k"}},
                     {"status": {}, "step": {}}, {"status": {"workspace": "/other"}},
                     {"status": {"project_tag": "other"}}, {"status": None}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                unpack(args if not args else {"workspace": "/here", **args})
        self.assertEqual(unpack({"workspace": "/here", "project_tag": None}),
                         ("overview", {"workspace": "/here", "project_tag": None}))

    def test_stdio_reads_bound_item_and_preserves_legacy_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            db = workspace / "bound.db"
            store = Store(db)
            q = store.create_task("Bound queue", "Read returns", project_tag="Q")["id"]
            ticket = store.add_item(q, "ticket", "Bound ticket")
            binding = workspace / "binding.json"
            binding.write_text(json.dumps({"python": sys.executable, "db": str(db), "queue": q,
                                           "workspace": tmp, "launcher": tmp}), encoding="utf-8")
            calls = [("tools/list", {}), ("tools/call", {"name": "toolkit", "arguments":
                     {"workspace": tmp, "status": {"key": "ticket"}}}),
                     ("tools/call", {"name": "toolkit", "arguments": {"status": {"key": "ticket"}}}),
                     ("tools/call", {"name": "task_list_tasks", "arguments": {}})]
            stream = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}) + "\n"
                             for i, (m, p) in enumerate(calls))
            # Existing standalone ledger stays independent from the bound
            # workspace. The status tool no longer creates a missing ledger.
            standalone = workspace / "legacy.db"
            Store.bootstrap(standalone)
            proc = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "app.py"), "--db",
                                   str(standalone), "mcp"], input=stream,
                                  capture_output=True, text=True, encoding="utf-8", check=True, timeout=20,
                                  env={**os.environ, "YONCLAW_TOOLKIT_CONFIG": str(binding)})
            tools, status, no_scope, legacy = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
            spec = next(t for t in tools["tools"] if t["name"] == "toolkit")["inputSchema"]
            self.assertEqual(spec["properties"], TOOL["inputSchema"]["properties"])
            self.assertEqual(spec["required"], ["workspace"])
            self.assertEqual(ticket["id"], json.loads(status["content"][0]["text"])["id"])
            self.assertTrue(no_scope["isError"])
            self.assertIn("workspace", no_scope["content"][0]["text"])
            self.assertFalse(legacy["isError"])
            self.assertNotIn(q, legacy["content"][0]["text"])
