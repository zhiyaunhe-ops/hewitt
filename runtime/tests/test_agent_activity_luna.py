"""Focused contract tests for persisted agent activity and task output folders."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_activity import task_activity  # noqa: E402
import runtime as runtime_module  # noqa: E402
from runtime import Store, TaskError  # noqa: E402
from workbench import Workbench  # noqa: E402
from workbench_runner import _ManagedStore  # noqa: E402


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'tasks.sqlite3')
        self.task = self.store.create_task('Activity task', 'Track local claim activity')
        self.task_id = self.task['id']
        self.item = self.store.add_item(self.task_id, 'work', 'Prepare the deliverable')

    def tearDown(self):
        self.temp.cleanup()

    def test_claim_checkpoint_and_heartbeat_are_persisted_and_heartbeat_is_not_progress(self):
        claim = self.store.claim(self.task_id, 'Codex', session_id='exact-session')
        with self.store.tx() as con:
            claimed_at = con.execute("SELECT at FROM events WHERE action='claimed' AND item_id=?",
                                     (claim['id'],)).fetchone()[0]
            initial = dict(con.execute('SELECT * FROM claim_activity WHERE item_id=? AND generation=1',
                                       (claim['id'],)).fetchone())
        self.assertAlmostEqual(initial['last_contact'], claimed_at, delta=1)
        self.assertIsNone(initial['heartbeat_at'])

        self.store.checkpoint(claim['id'], claim['claim_token'], {'progress': 'Reviewed inputs'})
        with self.store.tx() as con:
            progress_at = con.execute("SELECT at FROM events WHERE action='checkpoint' AND item_id=?",
                                      (claim['id'],)).fetchone()[0]
        time.sleep(0.01)
        self.store.heartbeat(claim['id'], claim['claim_token'])
        with self.store.tx() as con:
            contact = dict(con.execute('SELECT * FROM claim_activity WHERE item_id=? AND generation=1',
                                       (claim['id'],)).fetchone())
        activity = task_activity(self.store, self.store.get_task(self.task_id), now=time.time())
        row = activity['items'][0]
        self.assertEqual('exact-session', row['session_id'])
        self.assertEqual('claim_binding', row['session_source'])
        self.assertEqual(progress_at, row['last_progress_at'])
        self.assertEqual(contact['heartbeat_at'], row['last_heartbeat_at'])
        self.assertGreater(row['last_contact_at'], row['last_progress_at'])
        self.assertEqual('Reviewed inputs', row['message'])
        self.assertTrue(row['claim_live'])
        self.assertEqual('recent', row['contact_state'])

    def test_claim_elapsed_is_capped_at_lease_and_finished_wait_time_is_excluded(self):
        claim = self.store.claim(self.task_id, 'Codex', lease_seconds=30)
        with self.store.tx() as con:
            start = con.execute("SELECT at FROM events WHERE action='claimed' AND item_id=?",
                                (claim['id'],)).fetchone()[0]
            con.execute('UPDATE items SET lease_until=? WHERE id=?', (start + 5, claim['id']))
            con.execute('UPDATE claim_activity SET lease_until=? WHERE item_id=? AND generation=1',
                        (start + 5, claim['id']))
        expired = task_activity(self.store, self.store.get_task(self.task_id), now=start + 100)['items'][0]
        self.assertEqual(5, expired['elapsed_seconds'])
        self.assertFalse(expired['claim_live'])
        self.assertEqual('expired', expired['contact_state'])

    def test_wait_between_claim_generations_is_not_added_to_total(self):
        first = self.store.claim(self.task_id, 'Codex')
        self.store.defer(first['id'], first['claim_token'], {'progress': 'Waiting for input'},
                         'Need input', wait_for='answer')
        with self.store.tx() as con:
            start = con.execute("SELECT at FROM events WHERE action='claimed' AND item_id=? ORDER BY seq LIMIT 1",
                                (first['id'],)).fetchone()[0]
            con.execute("UPDATE events SET at=? WHERE seq=(SELECT MIN(seq) FROM events WHERE action='claimed' AND item_id=?)",
                        (start - 100, first['id']))
            con.execute("UPDATE events SET at=? WHERE seq=(SELECT MAX(seq) FROM events WHERE action='deferred' AND item_id=?)",
                        (start - 95, first['id']))
        self.store.wake_item(first['id'], 'Answer received')
        second = self.store.claim(self.task_id, 'Codex')
        self.assertEqual(first['id'], second['id'])
        with self.store.tx() as con:
            second_start = con.execute("SELECT MAX(at) FROM events WHERE action='claimed' AND item_id=?",
                                       (first['id'],)).fetchone()[0]
            con.execute("UPDATE events SET at=? WHERE seq=(SELECT MAX(seq) FROM events WHERE action='claimed' AND item_id=?)",
                        (second_start - 1, first['id']))
        row = task_activity(self.store, self.store.get_task(self.task_id), now=time.time())['items'][0]
        self.assertLess(row['total_seconds'], 20)

    def test_activity_reads_full_event_history_and_uses_only_matching_attempt(self):
        claim = self.store.claim(self.task_id, 'Codex', session_id='claim-session')
        with self.store.tx() as con:
            start = con.execute("SELECT at FROM events WHERE action='claimed' AND item_id=?",
                                (claim['id'],)).fetchone()[0]
            # A provider session from an older generation must not be projected.
            con.execute("INSERT INTO attempts(id,task_id,item_id,claim_token,generation,provider,status,started,finished,duration,provider_session_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        ('old-attempt', self.task_id, claim['id'], 'old-token', 0, 'old-provider',
                         'completed', start - 10, start - 5, 5, 'old-provider-session'))
            # Add enough events that the current progress falls outside get_task's 100-event window.
            for idx in range(125):
                con.execute('INSERT INTO events(task_id,item_id,action,data,at) VALUES(?,?,?,?,?)',
                            (self.task_id, self.item['id'], 'checkpoint', json.dumps({'step': idx}), start + idx / 1000))
            con.execute('INSERT INTO events(task_id,item_id,action,data,at) VALUES(?,?,?,?,?)',
                        (self.task_id, self.item['id'], 'checkpoint', json.dumps({'progress': 'Beyond recent event window'}), start + 1))
            con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                        (json.dumps({'progress': 'Beyond recent event window'}), self.item['id']))
            con.execute("INSERT INTO attempts(id,task_id,item_id,claim_token,generation,provider,status,started,finished,duration,provider_session_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        ('current-attempt', self.task_id, claim['id'], claim['claim_token'], 1, 'test-provider',
                         'running', start, None, None, 'provider-session-current'))
        task = self.store.get_task(self.task_id)
        # Keep enough unrelated task events after the latest progress to evict it from get_task's 100-row view.
        with self.store.tx() as con:
            for idx in range(120):
                con.execute('INSERT INTO events(task_id,item_id,action,data,at) VALUES(?,?,?,?,?)',
                            (self.task_id, None, 'noise', json.dumps({'n': idx}), start + 2 + idx / 1000))
        task = self.store.get_task(self.task_id)
        self.assertNotIn('Beyond recent event window', json.dumps(task['events']))
        row = task_activity(self.store, task, now=start + 2)['items'][0]
        self.assertEqual('Beyond recent event window', row['message'])
        self.assertEqual('claim-session', row['session_id'])
        self.assertEqual('claim_binding', row['session_source'])
        self.assertEqual('test-provider', row['provider'])

    def test_provider_session_is_fallback_only_when_claim_has_no_binding(self):
        claim = self.store.claim(self.task_id, 'Codex')
        with self.store.tx() as con:
            start = con.execute("SELECT at FROM events WHERE action='claimed' AND item_id=?",
                                (claim['id'],)).fetchone()[0]
            con.execute("INSERT INTO attempts(id,task_id,item_id,claim_token,generation,provider,status,started,finished,duration,provider_session_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        ('provider-attempt', self.task_id, claim['id'], claim['claim_token'], 1, 'provider-x',
                         'running', start, None, None, 'provider-session'))
        row = task_activity(self.store, self.store.get_task(self.task_id), now=start + 1)['items'][0]
        self.assertEqual('provider-session', row['session_id'])
        self.assertEqual('provider', row['session_source'])

    def test_legacy_running_claim_without_events_or_contacts_keeps_duration_unknown(self):
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='running',worker='legacy-worker',attempt=1,lease_until=? WHERE id=?",
                        (time.time() + 100, self.item['id']))
        row = task_activity(self.store, self.store.get_task(self.task_id), now=time.time())['items'][0]
        self.assertEqual('legacy-worker', row['worker'])
        self.assertIsNone(row['started_at'])
        self.assertIsNone(row['elapsed_seconds'])
        self.assertIsNone(row['last_heartbeat_at'])
        self.assertEqual('unconfirmed', row['contact_state'])


class OutputFolderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / 'tasks.sqlite3'
        self.store = Store(self.db)
        self.task = self.store.create_task('Output task', 'Save a reviewable file')
        self.task_id = self.task['id']
        self.item = self.store.add_item(self.task_id, 'file', 'Create review copy')

    def tearDown(self):
        self.temp.cleanup()

    def test_default_folder_is_persisted_and_can_be_changed_only_before_first_claim(self):
        expected = (Path(self.temp.name) / 'outputs' / self.task_id).resolve()
        self.assertEqual(str(expected), self.task['output_folder'])
        self.assertTrue(expected.is_dir())
        chosen = Path(self.temp.name) / 'review-files'
        result = self.store.call('set_output_folder', {'task_id': self.task_id, 'path': str(chosen)})
        self.assertEqual(str(chosen.resolve()), result['output_folder'])
        self.assertEqual(result['output_folder'], self.store.get_task(self.task_id)['output_folder'])
        self.store.call('set_output_folder', {'task_id': self.task_id, 'path': str(chosen)})
        claim = self.store.claim(self.task_id, 'Codex')
        self.assertEqual(str(chosen.resolve()), claim['output_folder'])
        with self.assertRaisesRegex(TaskError, 'fixed after the first claim'):
            self.store.call('set_output_folder', {'task_id': self.task_id,
                                                  'path': str(Path(self.temp.name) / 'changed')})
        self.assertEqual(str(chosen.resolve()), self.store.get_task(self.task_id)['output_folder'])

    def test_legacy_task_read_does_not_invent_folder_but_claim_allocates_it(self):
        legacy_db = Path(self.temp.name) / 'legacy.sqlite3'
        import sqlite3
        con = sqlite3.connect(legacy_db)
        con.executescript('''CREATE TABLE tasks(id TEXT PRIMARY KEY,title TEXT NOT NULL,goal TEXT NOT NULL,
          paused INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL);
          CREATE TABLE items(id TEXT PRIMARY KEY,task_id TEXT NOT NULL,key TEXT NOT NULL,title TEXT NOT NULL,
          kind TEXT NOT NULL,payload TEXT NOT NULL,deps TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
          checkpoint TEXT NOT NULL DEFAULT '{}',worker TEXT,claim_token TEXT,lease_until REAL,
          attempt INTEGER NOT NULL DEFAULT 0,evidence TEXT,UNIQUE(task_id,key));
          CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT,task_id TEXT NOT NULL,item_id TEXT,
          action TEXT NOT NULL,data TEXT NOT NULL,at REAL NOT NULL);
          CREATE TABLE runs(bridge TEXT NOT NULL,run_id TEXT NOT NULL,item_id TEXT NOT NULL,snapshot TEXT NOT NULL,
          PRIMARY KEY(bridge,run_id));
          INSERT INTO tasks VALUES('legacy-id','Legacy','Existing task',0,1);
          INSERT INTO items(id,task_id,key,title,kind,payload,deps) VALUES('legacy-item','legacy-id','one','One','manual','{}','[]');''')
        con.commit()
        con.close()
        legacy = Store(legacy_db)
        self.assertIsNone(legacy.get_task('legacy-id')['output_folder'])
        claim = legacy.claim('legacy-id', 'Codex')
        self.assertTrue(legacy.get_task('legacy-id')['output_folder'])
        self.assertEqual('legacy-item', claim['id'])

    def test_resume_context_includes_exact_folder_and_instructions(self):
        chosen = Path(self.temp.name) / 'review-files'
        self.store.call('set_output_folder', {'task_id': self.task_id, 'path': str(chosen)})
        claim = self.store.claim(self.task_id, 'Codex')
        packet = self.store.resume_packet(claim['id'], claim['claim_token'])
        self.assertEqual(str(chosen.resolve()), packet['output_folder'])
        self.assertIn('output_folder', packet['output_instructions'])
        workbench = Workbench(self.store)
        try:
            enriched = _ManagedStore(self.store).resume_packet(claim['id'], claim['claim_token'])
            self.assertEqual(str(chosen.resolve()), enriched['workbench']['output_folder'])
            self.assertIn('deliveries', enriched['workbench']['instructions'])
        finally:
            workbench.close()

    def test_completion_requires_real_deliverables_inside_folder_and_allows_no_file(self):
        claim = self.store.claim(self.task_id, 'Codex')
        outside = Path(self.temp.name) / 'outside.txt'
        outside.write_text('outside', encoding='utf-8')
        evidence = {'summary': 'File saved', 'source': 'test', 'expected': 'ok', 'observed': 'ok',
                    'deliveries': [{'path': str(outside)}]}
        with mock.patch.object(self.store, 'verify_item', return_value={'configured': False, 'verified': False, 'note': ''}):
            with self.assertRaisesRegex(TaskError, 'Deliverable files must exist'):
                self.store.complete(claim['id'], claim['claim_token'], evidence)

        folder = Path(self.task['output_folder'])
        valid = folder / 'report.txt'
        valid.write_text('inside', encoding='utf-8')
        evidence['deliveries'] = [{'path': 'report.txt'}]
        with mock.patch.object(self.store, 'verify_item', return_value={'configured': False, 'verified': False, 'note': ''}):
            result = self.store.complete(claim['id'], claim['claim_token'], evidence)
        self.assertEqual('completed', result['state'])

        remote = self.store.add_item(self.task_id, 'remote', 'Share a link')
        remote_claim = self.store.claim(self.task_id, 'Codex')
        self.assertEqual(remote['id'], remote_claim['id'])
        no_file = {'summary': 'Link shared', 'source': 'test', 'expected': 'shared', 'observed': 'shared',
                   'deliveries': [{'title': 'Remote document', 'url': 'https://example.test/doc'}]}
        with mock.patch.object(self.store, 'verify_item', return_value={'configured': False, 'verified': False, 'note': ''}):
            self.assertEqual('completed', self.store.complete(remote_claim['id'], remote_claim['claim_token'], no_file)['state'])

    def test_checkpoint_file_delivery_cannot_be_hidden_by_independent_verifier_evidence(self):
        claim = self.store.claim(self.task_id, 'Codex')
        outside = Path(self.temp.name) / 'checkpoint-delivery.txt'
        outside.write_text('outside', encoding='utf-8')
        self.store.checkpoint(claim['id'], claim['claim_token'], {'deliveries': [{'path': str(outside)}]})
        evidence = {'summary': 'Verified', 'source': 'test', 'expected': 1, 'observed': 1}
        verification = {'configured': True, 'verified': True, 'note': '', 'validator': None,
                        'evidence': {**evidence, 'deliveries': []}}
        with mock.patch.object(self.store, 'verify_item', return_value=verification):
            with self.assertRaisesRegex(TaskError, 'Deliverable files must exist'):
                self.store.complete(claim['id'], claim['claim_token'], evidence)

    def test_open_output_uses_recorded_folder_with_mocked_shell_opener(self):
        workbench = Workbench(self.store)
        try:
            with mock.patch.object(os, 'startfile', create=True) as open_folder, \
                    mock.patch.object(workbench, '_update'):
                workbench.act('open_output', {'task_id': self.task_id})
            open_folder.assert_called_once_with(self.task['output_folder'])
        finally:
            workbench.close()


if __name__ == '__main__':
    unittest.main()
