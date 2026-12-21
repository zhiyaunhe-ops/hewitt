"""Unit tests for the compact MCP profile (task_catalog + task_call)."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import COMPACT_ACTIONS, HOST_SUPERVISION_ACTIONS, _catalog_lookup, tools_list
from runtime import ACTIONS, Store


class CompactMcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'test.sqlite3'
        self.store = Store(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_profile_remains_default_and_complete(self):
        full = tools_list(self.store, workspace_bound=False)
        self.assertEqual(len(full), len(ACTIONS) - len(HOST_SUPERVISION_ACTIONS))

    def test_compact_profile_exposes_only_core_plus_catalog_and_call(self):
        compact = tools_list(self.store, workspace_bound=False, profile='compact')
        names = [t['name'] for t in compact]
        self.assertEqual(len(compact), len(COMPACT_ACTIONS) + 2)
        self.assertIn('task_state', names)
        self.assertIn('task_catalog', names)
        self.assertIn('task_call', names)
        self.assertNotIn('task_eval_history', names)

    def test_catalog_browses_and_returns_exact_schema(self):
        all_groups = _catalog_lookup(self.store, {})
        self.assertEqual(all_groups['total'], len(ACTIONS) - len(HOST_SUPERVISION_ACTIONS))
        self.assertIn('eval', all_groups['groups'])

        filtered = _catalog_lookup(self.store, {'query': 'recover'})
        self.assertGreater(filtered['total'], 0)
        self.assertLess(filtered['total'], len(ACTIONS))

        schema = _catalog_lookup(self.store, {'action': 'task_resolve'})
        self.assertEqual(schema['action'], 'resolve')
        self.assertEqual(schema['inputSchema']['properties']['decision']['enum'], ['retry', 'verified'])

    def test_worker_cannot_claim_or_finish_other_supervision_on_either_mcp_surface(self):
        task = self.store.create_task("Independent delivery B", "Review B only")["id"]
        self.store.add_item(task, "B", "Review B", payload={"criteria": "Exact readback"})
        scan = self.store.scan_supervision([task])
        self.assertEqual(scan["enqueued"], 1)
        handoff = scan["jobs"][0]["handoff_id"]
        attempted_claim = {"worker": "readback A", "task_ids": [task], "lease_seconds": 900}
        actions = [("task_" + act, attempted_claim) for act in sorted(HOST_SUPERVISION_ACTIONS)]
        actions += [("task_call", {"action": "task_" + act, "arguments": attempted_claim})
                    for act in sorted(HOST_SUPERVISION_ACTIONS)]
        actions += [("task_catalog", {"action": "claim_supervision"})]
        for profile in ("compact", "full"):
            reqs = [{"jsonrpc": "2.0", "id": n, "method": "tools/call",
                     "params": {"name": name, "arguments": args}}
                    for n, (name, args) in enumerate(actions)]
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "app.py"), "--db", str(self.db),
                 "mcp", "--profile", profile], input="\n".join(map(json.dumps, reqs)) + "\n",
                text=True, encoding="utf-8", capture_output=True, timeout=15, check=True)
            replies = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
            self.assertEqual(len(replies), len(actions))
            self.assertTrue(all(r["isError"] and "reserved for the scheduler host" in
                                r["content"][0]["text"] for r in replies))
        claim = self.store.claim_supervision("host", [task])
        self.assertIsNotNone(claim)
        self.assertEqual(claim["handoff_id"], handoff)

    def test_stdio_mcp_compact_roundtrip(self):
        task = self.store.create_task('TRVL01', 'Check room nights')
        self.store.create_task('Travel', 'Review trvl02')
        self.store.create_task('Other', 'Unrelated')
        reqs = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'task_catalog', 'arguments': {'action': 'pause_task'}}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'task_call', 'arguments': {'action': 'list_tasks', 'arguments': {}}}},
            {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {'name': 'task_list_tasks', 'arguments': {'query': 'TRVL', 'limit': 1}}},
        ]
        proc = subprocess.run(
            [sys.executable, '-X', 'utf8', str(ROOT / 'app.py'), '--db', str(self.db), 'mcp', '--profile', 'compact'],
            input='\n'.join(json.dumps(r) for r in reqs) + '\n',
            text=True, capture_output=True, timeout=15, check=True, encoding='utf-8',
        )
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(replies), 5)
        self.assertIn('Compact profile active', replies[0]['result']['instructions'])
        listed = [t['name'] for t in replies[1]['result']['tools']]
        self.assertLessEqual(len(listed), len(COMPACT_ACTIONS) + 3)
        self.assertIn('task_catalog', listed)
        self.assertIn('task_call', listed)
        cat_data = json.loads(replies[2]['result']['content'][0]['text'])
        self.assertEqual(cat_data['action'], 'pause_task')
        call_data = json.loads(replies[3]['result']['content'][0]['text'])
        self.assertEqual(len(call_data), 3)
        result = replies[4]['result']
        self.assertFalse(result['isError'])
        self.assertEqual([r['title'] for r in json.loads(result['content'][0]['text'])], ['Travel'])
        self.assertEqual(self.store.list_tasks(query='room nights')[0]['id'], task['id'])


if __name__ == '__main__':
    unittest.main()
