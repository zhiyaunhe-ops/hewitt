"""Windows compact relay integration tests. Set HEWITT_TEST_STDIO to the installed binary."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime import Store

EXE = os.getenv('HEWITT_TEST_STDIO')


@unittest.skipUnless(sys.platform == 'win32' and EXE, 'requires the installed Windows relay')
class CompactRelayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / '测试 ledger.sqlite3'
        self.command = [EXE, sys.executable, '-X', 'utf8', str(ROOT / 'app.py'),
                        '--db', str(self.db), 'mcp', '--profile', 'compact']

    def run_lines(self, *requests):
        data = ''.join(json.dumps(request) + '\n' for request in requests)
        result = subprocess.run(self.command, input=data, capture_output=True,
                                encoding='utf8', timeout=15, check=True)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_notification_pipeline_large_input_and_no_bootstrap(self):
        replies = self.run_lines(
            dict(jsonrpc='2.0', id=0, method='initialize'),
            dict(jsonrpc='2.0', method='notifications/initialized'),
            dict(jsonrpc='2.0', id='tools', method='tools/list'),
            dict(jsonrpc='2.0', id=2, method='ping', params={'text': '测试' * 65536}),
            dict(jsonrpc='2.0', id=3, method='unknown'))
        self.assertEqual([r['id'] for r in replies], [0, 'tools', 2, 3])
        self.assertIn('task_call', [t['name'] for t in replies[1]['result']['tools']])
        self.assertEqual(replies[2]['result'], {})
        self.assertEqual(replies[3]['error']['code'], -32601)
        self.assertFalse(self.db.exists())

    def test_idle_wake_preserves_one_write_and_reads_new_ledger_state(self):
        store = Store(self.db)
        with subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              encoding='utf8') as client:
            def call(seq, name, args):
                request = dict(jsonrpc='2.0', id=seq, method='tools/call',
                               params=dict(name=name, arguments=args))
                print(json.dumps(request), file=client.stdin, flush=True)
                response = json.loads(client.stdout.readline())
                self.assertEqual(response['id'], seq)
                self.assertFalse(response['result']['isError'])
                return json.loads(response['result']['content'][0]['text'])

            first = call(1, 'task_create_task', dict(title='一', goal='one'))['id']
            time.sleep(11)  # Cross the ten-second idle threshold on the same pipe.
            other = store.create_task('二', 'two')['id']
            rows = call(2, 'task_list_tasks', {})
            self.assertCountEqual([row['id'] for row in rows], [first, other])
            client.stdin.close()
            self.assertEqual(client.wait(timeout=5), 0)

    def test_parent_loss_with_open_pipe_records_exit_without_releasing_claim(self):
        store = Store(self.db)
        task = store.create_task('test', 'check exit')['id']
        store.add_item(task, 'one', 'one')
        claim = store.claim(task, 'test')
        # A short-lived harness leaves our stdin pipe open in the relay.
        launcher = """
import subprocess, sys
p = subprocess.Popen(sys.argv[1:], stdin=sys.stdin, stdout=subprocess.PIPE)
assert p.stdout.readline()
"""
        with subprocess.Popen([sys.executable, '-c', launcher, *self.command],
                              stdin=subprocess.PIPE) as harness:
            harness.stdin.write(b'{"id":1,"jsonrpc":"2.0","method":"ping"}\n')
            harness.stdin.flush()
            self.assertEqual(harness.wait(timeout=10), 0)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                record = store.get_task(task)
                if any(e['action'] == 'session_exit' for e in record['events']):
                    break
                time.sleep(0.1)
        self.assertEqual([e['action'] for e in record['events']].count('session_exit'), 1)
        self.assertEqual(record['items'][0]['claim_token'], claim['claim_token'])
