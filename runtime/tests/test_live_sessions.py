import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as app_module  # noqa: E402
import live_sessions  # noqa: E402
from runtime import Store, TaskError  # noqa: E402


class LiveSessionSourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.generation = time.time() - 10
        self.rows = []
        self.backends = [{'pid': 1234, 'started_at': self.generation}]

    def tearDown(self):
        self.temp.cleanup()

    def rollout(self, name, events):
        path = self.home / name
        with path.open('w', encoding='utf-8') as stream:
            for event in events:
                stream.write(json.dumps(event) + '\n')
        os.utime(path, (time.time(), time.time()))
        return str(path)

    def add_thread(self, session_id, events, parent=None):
        self.rows.append({'id': session_id, 'title': session_id, 'rollout_path': self.rollout(session_id + '.jsonl', events),
                          'updated_at': time.time(), 'parent_session_id': parent})

    @staticmethod
    def lifecycle(kind, turn_id, timestamp, started_at=None):
        payload = {'type': kind, 'turn_id': turn_id}
        if started_at is not None:
            payload['started_at'] = started_at
        return {'type': 'event_msg', 'timestamp': timestamp, 'payload': payload}

    def observe(self, *, backend=None, rows=None):
        with mock.patch.object(live_sessions, '_backend_processes', return_value=self.backends if backend is None else backend), \
                mock.patch.object(live_sessions, '_read_threads', return_value=self.rows if rows is None else rows):
            return live_sessions.session_status(self.home)

    def test_counts_running_top_level_and_child_turns_once_and_keeps_counts_untruncated(self):
        now = time.time()
        self.add_thread('parent-live', [self.lifecycle('task_started', 'turn-a', now, now)])
        self.add_thread('child-live', [self.lifecycle('task_started', 'turn-b', now, now)], parent='parent-live')
        self.add_thread('idle', [self.lifecycle('task_started', 'turn-c', now - 2, now - 2),
                                 self.lifecycle('task_complete', 'turn-c', now - 1)])
        view = self.observe()

        self.assertEqual('available', view['availability'])
        self.assertEqual(1, view['running_count'], view)
        self.assertEqual(1, view['child_running_count'])
        self.assertEqual(2, view['total_running_count'])
        self.assertEqual({'running', 'idle'}, {s['state'] for s in view['sessions']})
        self.assertEqual('parent-live', next(s for s in view['sessions'] if s['session_id'] == 'child-live')['parent_session_id'])

    def test_duplicate_session_rows_are_not_double_counted(self):
        now = time.time()
        self.add_thread('same-id', [self.lifecycle('task_started', 'turn-a', now, now)])
        self.rows.append(dict(self.rows[0]))

        view = self.observe()

        self.assertEqual(1, view['running_count'])
        self.assertEqual(1, view['total_sessions'])
        self.assertEqual(1, len(view['sessions']))

    def test_no_backend_is_confirmed_zero_even_with_old_rollout_starts(self):
        now = time.time() - 100
        self.add_thread('old', [self.lifecycle('task_started', 'old-turn', now, now)])

        view = self.observe(backend=[])

        self.assertEqual('stopped', view['backend']['state'])
        self.assertEqual('available', view['availability'])
        self.assertEqual(0, view['running_count'])
        self.assertEqual('interrupted', view['sessions'][0]['state'])

    def test_turn_started_before_current_backend_generation_is_not_currently_running(self):
        now = self.generation - 2
        self.add_thread('historical-turn', [self.lifecycle('task_started', 'old-turn', now, now)])

        view = self.observe()

        self.assertEqual(0, view['running_count'])
        self.assertEqual('interrupted', view['sessions'][0]['state'])
        self.assertEqual('turn_predates_backend_start', view['sessions'][0]['reason'])

    def test_old_unmatched_turn_does_not_hide_a_current_generation_turn(self):
        old = self.generation - 2
        current = time.time()
        self.add_thread('old-and-current', [self.lifecycle('task_started', 'old-turn', old, old),
                                            self.lifecycle('task_started', 'current-turn', current, current)])

        view = self.observe()

        self.assertEqual('available', view['availability'])
        self.assertEqual(1, view['running_count'])
        self.assertEqual('running', view['sessions'][0]['state'])
        self.assertEqual('current-turn', view['sessions'][0]['turn_id'])

    def test_malformed_rollout_means_unknown_count_not_zero(self):
        self.rows.append({'id': 'bad', 'title': 'bad', 'rollout_path': self.rollout('bad.jsonl', []) + '.missing',
                          'updated_at': time.time(), 'parent_session_id': None})

        view = self.observe()

        self.assertEqual('partial', view['availability'])
        self.assertIsNone(view['running_count'])
        self.assertIsNone(view['child_running_count'])
        self.assertIsNone(view['total_running_count'])
        self.assertEqual('unknown', view['sessions'][0]['state'])

    def test_process_query_error_is_unknown_and_db_error_is_unavailable(self):
        with mock.patch.object(live_sessions, '_read_threads', return_value=[]), \
                mock.patch.object(live_sessions, '_backend_processes', side_effect=OSError('process query failed')):
            process_error = live_sessions.session_status(self.home)
        self.assertEqual('partial', process_error['availability'])
        self.assertIsNone(process_error['running_count'])

        with mock.patch.object(live_sessions, '_read_threads', side_effect=sqlite3.OperationalError('db unavailable')):
            db_error = live_sessions.session_status(self.home)
        self.assertEqual('unavailable', db_error['availability'])
        self.assertIsNone(db_error['running_count'])

    def test_multiple_backend_processes_are_ambiguous_and_do_not_guess_zero(self):
        backends = [{'pid': 1, 'started_at': self.generation}, {'pid': 2, 'started_at': self.generation}]

        view = self.observe(backend=backends)

        self.assertEqual('partial', view['availability'])
        self.assertIsNone(view['running_count'])

    def test_limit_bounds_returned_sessions_not_counts(self):
        now = time.time()
        self.add_thread('new-idle', [self.lifecycle('task_started', 'idle-turn', now, now),
                                     self.lifecycle('task_complete', 'idle-turn', now + 1)])
        for index in range(2):
            self.add_thread(f's-{index}', [self.lifecycle('task_started', f'turn-{index}', now, now)])

        view = self.observe()
        # Use the injected rows and process inventory for the bounded public call.
        with mock.patch.object(live_sessions, '_backend_processes', return_value=self.backends), \
                mock.patch.object(live_sessions, '_read_threads', return_value=self.rows):
            limited = live_sessions.session_status(self.home, limit=1)
        self.assertEqual(2, view['running_count'])
        self.assertEqual(2, limited['running_count'])
        self.assertEqual(1, limited['returned'])
        self.assertTrue(limited['truncated'])
        self.assertEqual('running', limited['sessions'][0]['state'])

    def test_archived_thread_with_current_unmatched_turn_still_counts(self):
        now = time.time()
        rollout = self.rollout('archived.jsonl', [self.lifecycle('task_started', 'turn-a', now, now)])
        database = self.home / 'state_5.sqlite'
        con = sqlite3.connect(database)
        try:
            con.executescript('''CREATE TABLE threads(id TEXT,title TEXT,rollout_path TEXT,updated_at REAL,archived INTEGER);
                                 CREATE TABLE thread_spawn_edges(child_thread_id TEXT,parent_thread_id TEXT);''')
            con.execute('INSERT INTO threads VALUES(?,?,?,?,?)', ('archived-current', 'archived', rollout, now, 1))
            con.commit()
        finally:
            con.close()

        with mock.patch.object(live_sessions, '_backend_processes', return_value=self.backends):
            view = live_sessions.session_status(self.home)

        self.assertEqual(1, view['running_count'], view)
        self.assertEqual('archived-current', view['sessions'][0]['session_id'])

    def test_nonfinite_lifecycle_and_backend_timestamps_are_unknown(self):
        self.rows.append({'id': 'nan-time', 'title': 'bad timestamp',
                          'rollout_path': self.rollout('nan.jsonl', [{'type': 'event_msg', 'timestamp': float('nan'),
                              'payload': {'type': 'task_started', 'turn_id': 'turn-nan'}}]),
                          'updated_at': time.time(), 'parent_session_id': None})
        lifecycle = self.observe()
        self.assertEqual('partial', lifecycle['availability'])
        self.assertIsNone(lifecycle['running_count'])

        invalid = self.observe(backend=[{'pid': 9, 'started_at': float('inf')}])
        self.assertEqual('partial', invalid['availability'])
        self.assertIsNone(invalid['running_count'])


class SessionClaimTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / 'tasks.sqlite3'
        self.store = Store(self.db)
        task = self.store.create_task('status task', 'test task claim')
        self.task_id = task['id']
        self.item = self.store.add_item(self.task_id, 'one', 'One')

    def tearDown(self):
        self.temp.cleanup()

    def test_session_status_separates_harness_count_from_claim_count_and_reports_unclaimed(self):
        claim = self.store.claim(self.task_id, 'codex', session_id='session-1')
        another = self.store.create_task('another', 'second task')
        self.store.add_item(another['id'], 'two', 'Two')
        self.store.claim(another['id'], 'codex')  # a valid claim without a session binding
        observed = {'observed_at': time.time(), 'source': {'harness': 'yonbuddy'},
                    'availability': 'available', 'backend': {'state': 'running', 'processes': []},
                    'running_count': 2, 'child_running_count': 1, 'total_running_count': 3,
                    'sessions': [{'session_id': 'session-1', 'state': 'running', 'parent_session_id': None},
                                 {'session_id': 'session-2', 'state': 'running', 'parent_session_id': None},
                                 {'session_id': 'child-1', 'state': 'running', 'parent_session_id': 'session-1'}],
                    'returned': 3, 'total_sessions': 3, 'truncated': False, 'errors': []}
        with mock.patch('live_sessions.session_status', return_value=observed):
            view = self.store.sessions_status()

        self.assertEqual(2, view['running_count'])
        self.assertEqual(3, view['total_running_count'])
        self.assertEqual(2, view['valid_task_claims'])
        self.assertEqual(1, view['unclaimed_running_count'])
        first = next(s for s in view['sessions'] if s['session_id'] == 'session-1')
        second = next(s for s in view['sessions'] if s['session_id'] == 'session-2')
        self.assertEqual(claim['id'], first['claim']['item_id'])
        self.assertIsNone(second['claim'])

    def test_unknown_session_count_keeps_unclaimed_count_unknown(self):
        observed = {'observed_at': time.time(), 'source': {}, 'availability': 'unavailable',
                    'backend': {'state': 'unknown', 'processes': []}, 'running_count': None,
                    'child_running_count': None, 'total_running_count': None, 'sessions': [],
                    'returned': 0, 'total_sessions': 0, 'truncated': False, 'errors': ['error']}
        with mock.patch('live_sessions.session_status', return_value=observed):
            view = self.store.sessions_status()
        self.assertIsNone(view['running_count'])
        self.assertIsNone(view['unclaimed_running_count'])

    def test_require_claim_blocks_unbound_expired_and_wrong_session(self):
        with self.assertRaisesRegex(TaskError, 'no valid bound task claim'):
            self.store.require_claim('no-claim')
        claim = self.store.claim(self.task_id, 'codex', session_id='right-session')
        self.assertTrue(self.store.require_claim('right-session', item_id=claim['id'])['allowed'])
        with self.assertRaisesRegex(TaskError, 'no valid bound task claim'):
            self.store.require_claim('wrong-session')
        with self.store.tx() as con:
            con.execute('UPDATE items SET lease_until=? WHERE id=?', (time.time() - 1, claim['id']))
        with self.assertRaisesRegex(TaskError, 'no valid bound task claim'):
            self.store.require_claim('right-session')

    def test_one_session_cannot_claim_twice_but_unbound_claim_can_bind_once(self):
        claim = self.store.claim(self.task_id, 'codex', session_id='session-a')
        other_task = self.store.create_task('other', 'other')
        self.store.add_item(other_task['id'], 'two', 'Two')
        with self.assertRaisesRegex(TaskError, 'Session already has a live claim'):
            self.store.claim(other_task['id'], 'codex', session_id='session-a')
        # A different session cannot take ownership of an already-bound claim.
        with self.assertRaisesRegex(TaskError, 'already bound to a different session'):
            self.store.bind_session(claim['id'], claim['claim_token'], 'session-b')

    def test_bind_session_guards_duplicate_session_across_live_claims(self):
        first = self.store.claim(self.task_id, 'codex')
        other_task = self.store.create_task('other', 'other')
        self.store.add_item(other_task['id'], 'two', 'Two')
        second = self.store.claim(other_task['id'], 'codex')
        self.store.bind_session(first['id'], first['claim_token'], 'same-session')
        with self.assertRaisesRegex(TaskError, 'Session already has a live claim'):
            self.store.bind_session(second['id'], second['claim_token'], 'same-session')

    def test_legacy_schema_migrates_session_id_column(self):
        legacy = Path(self.temp.name) / 'legacy.sqlite3'
        con = sqlite3.connect(legacy)
        try:
            con.executescript('''
                CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
                CREATE TABLE items (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, key TEXT NOT NULL,
                    title TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, deps TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', checkpoint TEXT NOT NULL DEFAULT '{}',
                    worker TEXT, claim_token TEXT, lease_until REAL, attempt INTEGER NOT NULL DEFAULT 0,
                    evidence TEXT, UNIQUE(task_id,key));
                CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                    item_id TEXT, action TEXT NOT NULL, data TEXT NOT NULL, at REAL NOT NULL);
                CREATE TABLE runs (bridge TEXT NOT NULL, run_id TEXT NOT NULL, item_id TEXT NOT NULL,
                    snapshot TEXT NOT NULL, PRIMARY KEY(bridge,run_id));
            ''')
        finally:
            con.close()
        Store(legacy)
        con = sqlite3.connect(legacy)
        try:
            columns = {row[1] for row in con.execute('PRAGMA table_info(items)')}
        finally:
            con.close()
        self.assertIn('session_id', columns)


class SessionsMcpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'mcp.sqlite3')

    def tearDown(self):
        self.temp.cleanup()

    def test_mcp_advertises_and_calls_standalone_live_session_status(self):
        observed = {'observed_at': 123.0, 'source': {'harness': 'yonbuddy'}, 'availability': 'available',
                    'backend': {'state': 'stopped', 'processes': []}, 'running_count': 0,
                    'child_running_count': 0, 'total_running_count': 0, 'sessions': [],
                    'returned': 0, 'total_sessions': 0, 'truncated': False, 'errors': [],
                    'valid_task_claims': 1, 'unclaimed_running_count': 0}
        requests = [{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}},
                    {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
                    {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
                        'name': 'task_sessions_status', 'arguments': {'limit': 2}}}]
        stdin, stdout = io.StringIO('\n'.join(json.dumps(r) for r in requests) + '\n'), io.StringIO()
        with mock.patch.object(app_module, 'watch_parent'), \
                mock.patch.object(self.store, 'sessions_status', return_value=observed) as status_call, \
                mock.patch('sys.stdin', stdin), mock.patch('sys.stdout', stdout):
            app_module.mcp(self.store)

        replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertIn('task_sessions_status', replies[0]['result']['instructions'])
        tools = {tool['name']: tool for tool in replies[1]['result']['tools']}
        self.assertIn('task_sessions_status', tools)
        self.assertIn('task_require_claim', tools)
        self.assertEqual(['limit'], list(tools['task_sessions_status']['inputSchema']['properties']))
        self.assertFalse(replies[2]['result']['isError'])
        self.assertEqual(observed, json.loads(replies[2]['result']['content'][0]['text']))
        status_call.assert_called_once_with(limit=2)


if __name__ == '__main__':
    unittest.main()
