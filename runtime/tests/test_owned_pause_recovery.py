"""Windows pause transition audit, writer contention, and lost-parent recovery."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from runtime import Store, TaskError


class OwnedPauseTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.temp / 'ledger.sqlite3')
        self.tasks = [self.store.create_task(f'Task {i}', 'Goal')['id'] for i in range(3)]
        self.transition = str(uuid4())

    def test_full_legacy_projection_and_compact_receipt_each_take_one_write_transaction(self):
        task = self.tasks[0]
        with patch.object(self.store, 'tx', wraps=self.store.tx) as tx, \
             patch.object(self.store, 'read_snapshot', side_effect=AssertionError('second snapshot not allowed')):
            full = self.store.pause_task(task, expected_pause_seq=0, transition_id=self.transition)
            self.assertEqual(1, tx.call_count)
            self.assertEqual(1, full['paused'])
            self.assertEqual([], full['items'])
            self.assertIn('versions', full)
            compact = self.store.resume_task(task, expected_pause_seq=full['pause_receipt']['pause_event_seq'],
                                             transition_id=self.transition, receipt_only=True)
            self.assertEqual(2, tx.call_count)
            self.assertEqual(0, compact['paused'])
            self.assertNotIn('items', compact)
        self.assertEqual(compact['pause_event_seq'], self.store.pause_status(task)['pause_event_seq'])

    def test_killed_fixture_parent_recovery_leaves_later_manual_entry_and_active_checkpoint(self):
        t0, t1, t2 = self.tasks
        self.store.pause_task(t2, receipt_only=True)
        item = self.store.add_item(t0, 'active', 'Active fixture executor')
        claim = self.store.claim(t0, 'fixture-only worker')
        self.store.checkpoint(item['id'], claim['claim_token'], {'prior_receipt': 'retained'})
        pending = self.store.add_item(t0, 'next', 'Independent pending fixture item')
        journal = self.temp / 'pre-pause-intent.json'
        before = [self.store.pause_status(t) for t in self.tasks]
        with journal.open('x', encoding='utf8') as f:
            json.dump({'transition_id': self.transition, 'flags': before}, f);f.flush();os.fsync(f.fileno())
        code = ("import json,sys,time; from runtime import Store; st=Store(sys.argv[1]); "
                "j=json.load(open(sys.argv[2],encoding='utf8')); "
                "[st.pause_task(q['id'],expected_pause_seq=q['pause_event_seq'],transition_id=j['transition_id'],receipt_only=True) "
                "for q in j['flags'] if q['paused']==0]; print('committed',flush=True); time.sleep(30)")
        runtime_path = str(Path(__file__).resolve().parents[1]); env=dict(os.environ,PYTHONPATH=runtime_path)
        with subprocess.Popen([sys.executable, '-B', '-c', code, self.store.db, str(journal)],
                              text=True, stdout=subprocess.PIPE, env=env) as launcher:
            try:
                self.assertEqual('committed', launcher.stdout.readline().strip())
                self.assertIsNone(self.store.claim(t0, 'paused fixture must not start new work'))
            finally:
                launcher.terminate(); launcher.wait(timeout=5) # disposable test child, never live
        # A second owner intentionally pauses one already paused queue. The guard
        # may restore only the unchanged audit it owns, not that later decision.
        stale = self.store.pause_status(t1)
        self.store.pause_task(t1, receipt_only=True)
        with self.assertRaisesRegex(TaskError, 'audit changed'):
            self.store.resume_task(t1, expected_pause_seq=stale['pause_event_seq'], transition_id=self.transition, receipt_only=True)
        for q in json.loads(journal.read_text(encoding='utf8'))['flags']:
            now = self.store.pause_status(q['id'])
            if q['paused'] == 0 and now['paused'] == 1 and now['pause_transition_id'] == self.transition:
                self.store.resume_task(q['id'], expected_pause_seq=now['pause_event_seq'], transition_id=self.transition, receipt_only=True)
        self.assertEqual([0, 1, 1], [self.store.pause_status(t)['paused'] for t in self.tasks])
        active = next(i for i in self.store.get_task(t0)['items'] if i['id'] == item['id'])
        self.assertEqual(claim['claim_token'], active['claim_token'])
        self.assertEqual('retained', active['checkpoint']['prior_receipt'])
        self.assertEqual(pending['id'], self.store.claim(t0, 'next eligible fixture')['id'])
        self.assertIsNone(self.store.claim(t0, 'cannot claim twice'))

    def test_fresh_cli_reports_pause_audit_without_schema_write_or_database_creation(self):
        task = self.tasks[0]
        paused = self.store.pause_task(task, transition_id=self.transition, receipt_only=True)
        app = str(Path(__file__).resolve().parents[1] / 'app.py')
        action = [sys.executable, '-B', '-X', 'utf8', app, '--db', self.store.db, 'call', 'pause_status']
        other = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN IMMEDIATE'); "
                 "print('reserved',flush=True); sys.stdin.readline(); c.rollback(); c.close()")
        with subprocess.Popen([sys.executable, '-B', '-c', other, self.store.db], text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as writer:
            try:
                self.assertEqual('reserved', writer.stdout.readline().strip())
                native = subprocess.run(action, input=json.dumps({'task_id': task}),
                                        text=True, capture_output=True, timeout=4, check=True)
                self.assertEqual({'id': task, 'paused': 1, 'pause_event_seq': paused['pause_event_seq'],
                                  'pause_transition_id': self.transition}, json.loads(native.stdout)['data'])
            finally:
                writer.stdin.write('release\n'); writer.stdin.flush(); writer.wait(timeout=5)
        missing = self.temp / 'absent' / 'ledger.sqlite3'
        action[6] = str(missing)
        failure = subprocess.run(action, input=json.dumps({'task_id': task}), text=True, capture_output=True, timeout=4)
        self.assertEqual(1, failure.returncode)
        self.assertFalse(missing.parent.exists())
