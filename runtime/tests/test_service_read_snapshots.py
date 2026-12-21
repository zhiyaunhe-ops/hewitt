"""Windows/native SQLite tests for service reads while a real writer is reserved."""
from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from evaluation_service import EvaluationService, HKT
from runtime import Store

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'dsh'))
from bridge import _public_board_initial_snapshot, public_board, sync_legacy


class ReadSnapshotTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(scratch)
        self.store = Store(self.root / 'ledger.sqlite3')
        self.task = self.store.create_task('Committed', 'Goal', project_tag='SAMPLE-Test')['id']

    @contextmanager
    def reserved_writer(self):
        # The process holds a real RESERVED writer while the parent reads.
        code = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                "c.execute('BEGIN IMMEDIATE'); "
                "c.execute('UPDATE tasks SET title=? WHERE id=?',('Writer commit',sys.argv[2])); "
                "print('reserved',flush=True); sys.stdin.readline(); c.commit(); c.close()")
        with subprocess.Popen([sys.executable, '-B', '-c', code, self.store.db, self.task],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), 'reserved')
                yield
            finally:
                if child.poll() is None:
                    child.stdin.write('commit\n'); child.stdin.flush()
                    self.assertEqual(0, child.wait(timeout=5))

    @contextmanager
    def old_immediate_short_timeout(self):
        # Counterfactual old transaction mode with a deliberately short busy timeout.
        con = sqlite3.connect(self.store.db, timeout=.06, isolation_level=None)
        try:
            con.execute('BEGIN IMMEDIATE')
            yield con
        finally:
            con.close()

    def test_public_board_initial_queries_can_read_under_real_reserved_writer(self):
        with self.reserved_writer():
            with patch.object(self.store, 'read_snapshot', self.old_immediate_short_timeout):
                with self.assertRaises(sqlite3.OperationalError) as locked:
                    _public_board_initial_snapshot(self.store, {}, 'SAMPLE-Test')
            self.assertEqual(sqlite3.SQLITE_BUSY, locked.exception.sqlite_errorcode)
            self.assertEqual(([self.task], set(), {}, {}),
                             _public_board_initial_snapshot(self.store, {}, 'SAMPLE-Test'))
        self.assertEqual('Writer commit', self.store.get_task(self.task)['title'])

    def test_unchanged_board_skips_writer_and_full_task_history(self):
        log = self.root / 'history'
        log.write_text('[]', encoding='utf-8')
        cfg = {'board_project_tag': 'SAMPLE-Test', 'history': {
            'session': str(log), 'node': 'node', 'directory': str(self.root)}}
        self.store.set_plan(self.task, 'v1', [{'key': 'one', 'title': 'Old', 'input_keys': []}], 0)
        self.store.set_plan(self.task, 'v2', [{'key': 'one', 'title': 'Current', 'input_keys': []}], 1)
        with patch('bridge.subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'[]')) as reader:
            sync_legacy(self.store, cfg)
            with patch.object(self.store, 'tx', side_effect=AssertionError('idle write')), \
                 patch.object(self.store, '_task_snapshot', side_effect=AssertionError('full history')):
                sync_legacy(self.store, cfg)
                rows = public_board(self.store, cfg)['rows']
            reader.assert_called_once()
        self.assertEqual(['Current'], [r['title'] for r in rows])

    def test_no_due_evaluation_snapshot_does_not_try_to_reserve_writer(self):
        self.store.set_output_folder(self.task, str(self.root / 'out'))
        config = {'task_id': self.task, 'first_review_date_hkt': '2031-01-01', 'review_hour_hkt': 9}
        (self.root / 'daily_review_config.json').write_text(json.dumps(config), encoding='utf8')
        service = EvaluationService(self.store, self.root)
        with self.reserved_writer():
            when = datetime(2026, 12, 10, 9, tzinfo=HKT)
            with patch.object(self.store, 'read_snapshot', self.old_immediate_short_timeout):
                with self.assertRaises(sqlite3.OperationalError) as locked:
                    service.reconcile_reviews(when)
            self.assertEqual(sqlite3.SQLITE_BUSY, locked.exception.sqlite_errorcode)
            service.reconcile_reviews(when)
        self.assertEqual([], self.store.get_task(self.task)['items'])
        self.assertEqual('Writer commit', self.store.get_task(self.task)['title'])

    def test_snapshot_is_consistent_readonly_and_does_not_inherit_writer_settings(self):
        reader = None
        with self.reserved_writer():
            with self.store.read_snapshot() as reader:
                self.assertTrue(reader.in_transaction)
                self.assertEqual('Committed', reader.execute('SELECT title FROM tasks WHERE id=?', (self.task,)).fetchone()[0])
                self.assertEqual(1, reader.execute('SELECT count(*) FROM tasks').fetchone()[0])
                with self.assertRaises(sqlite3.OperationalError) as ro:
                    reader.execute('UPDATE tasks SET paused=1 WHERE id=?', (self.task,))
                self.assertEqual(sqlite3.SQLITE_READONLY, ro.exception.sqlite_errorcode)
        with self.assertRaises(sqlite3.ProgrammingError):
            reader.execute('SELECT 1')
        with self.store.tx() as writable:
            self.assertEqual('Writer commit', writable.execute('SELECT title FROM tasks WHERE id=?', (self.task,)).fetchone()[0])
            writable.execute('UPDATE tasks SET paused=1 WHERE id=?', (self.task,))
        self.assertEqual(1, self.store.get_task(self.task)['paused'])

    def test_multiple_selects_stay_on_one_snapshot_across_committed_update(self):
        # WAL is an isolated test tool to let the independent writer commit
        # while this reader owns a snapshot; the candidate changes no mode.
        from contextlib import closing
        with closing(sqlite3.connect(self.store.db)) as con:
            self.assertEqual('wal', con.execute('PRAGMA journal_mode=WAL').fetchone()[0])
        def title(con):
            return con.execute('SELECT title FROM tasks WHERE id=?', (self.task,)).fetchone()[0]
        with self.store.read_snapshot() as reader:
            self.assertEqual('Committed', title(reader))
            with self.reserved_writer():
                self.assertEqual('Committed', title(reader))
            with self.store.read_snapshot() as fresh:
                self.assertEqual('Writer commit', title(fresh))
            self.assertEqual('Committed', title(reader))


if __name__ == '__main__':
    unittest.main()
