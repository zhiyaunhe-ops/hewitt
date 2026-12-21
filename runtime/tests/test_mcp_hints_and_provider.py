import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1]
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import app
import browser_eval_local as bel
from runtime import Store


class McpHintsAndProviderTests(unittest.TestCase):
    def test_mcp_typeerror_includes_required_and_allowed_parameters(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'ledger.sqlite3')
            requests = [
                json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                            'params': {'name': 'task_complete', 'arguments': {'item_id': 'x', 'summary': 'bad'}}}),
                json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                            'params': {'name': 'task_call', 'arguments': {'action': 'reattach', 'arguments': {'item_id': 'x'}}}}),
            ]
            stdout = io.StringIO()
            with patch.object(sys, 'stdin', io.StringIO('\n'.join(requests) + '\n')), \
                 patch.object(sys, 'stdout', stdout), \
                 patch.object(app, 'watch_parent'):
                app.mcp(store, profile='compact')
            responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(responses), 2)
            for resp, expected_req in ((responses[0], 'claim_token'), (responses[1], 'worker')):
                self.assertTrue(resp['result']['isError'])
                msg = resp['result']['content'][0]['text']
                self.assertIn('required=', msg)
                self.assertIn('allowed=', msg)
                self.assertIn(expected_req, msg)

    def test_discover_provider_falls_back_to_yoncode_mcp_json_and_prefers_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = root / 'browser-ai-custom' / 'scripts' / 'review-provider.js'
            mcp_entry = root / 'browser-ai-custom' / 'src' / 'mcp.js'
            provider.parent.mkdir(parents=True)
            mcp_entry.parent.mkdir(parents=True)
            provider.write_text('// stub', encoding='utf-8')
            mcp_entry.write_text('// stub', encoding='utf-8')
            fake_home = root / 'home'
            mcp_json = fake_home / '.yoncode' / 'mcp.json'
            mcp_json.parent.mkdir(parents=True)
            mcp_json.write_text(json.dumps({
                'mcpServers': {'browser-ai': {'args': [str(mcp_entry), '--tools', 'execution']}}
            }), encoding='utf-8')

            env_clean = {k: v for k, v in os.environ.items() if k != 'YONCLAW_BROWSER_REVIEW_PROVIDER'}
            with patch.dict(os.environ, env_clean, clear=True), \
                 patch.object(Path, 'home', return_value=fake_home):
                discovered = bel._discover_provider()
                self.assertEqual(discovered.resolve(), provider.resolve())

            explicit = root / 'explicit-provider.js'
            with patch.dict(os.environ, {'YONCLAW_BROWSER_REVIEW_PROVIDER': str(explicit)}):
                self.assertEqual(bel._discover_provider(), explicit)


if __name__ == '__main__':
    unittest.main()
