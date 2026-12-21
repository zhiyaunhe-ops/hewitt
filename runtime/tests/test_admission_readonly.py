"""Admission reads preserve both bootstrapped and legacy query-only ledgers."""
import json
import sqlite3
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'dsh'))

from bridge import dispatch_one_shot, dispatch_workspaces
from runtime import Store
from planning import schema
from work_handoff import claim_work


class AdmissionReadonlyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.store = Store(self.root / 'ledger.sqlite')
        self.task = self.store.create_task('Original delivery', 'Do the authorized original work')['id']
        self.item = self.store.add_item(self.task, 'original', 'Original delivery')
        self.cfg = {'queue': self.task, 'workspace': str(self.root), 'project_tag': None}
        with self.store.tx() as con:
            con.execute('INSERT INTO dsh_provider_routes VALUES(?,?,?)',
                        (self.task, json.dumps(self.cfg), time.time()))

    def test_fresh_query_only_projection_preserves_entire_ledger_and_schema(self):
        with self.store.tx() as con:
            for table in ('dsh_member_reviews', 'dsh_item_plans'):
                self.assertIsNotNone(con.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone())
        self.assert_read_only_projection()

    def test_legacy_projection_does_not_create_missing_dsh_tables(self):
        # Reproduce a pre-bootstrap schema on the empty fixture only.
        with self.store.tx() as con:
            con.execute('DROP TABLE dsh_member_reviews')
            con.execute('DROP TABLE dsh_item_plans')
        self.assert_read_only_projection()

    def assert_read_only_projection(self):
        with self.store.tx() as con:
            before = tuple(con.iterdump())
            con.execute('PRAGMA query_only=ON')
            item = self.store.row(con, 'items', self.item['id'])
            disposition = self.store._supervision_view_locked(con, item)
            admission = self.store._provider_admission(con, self.store.row(con, 'tasks', self.task), item)
            self.assertEqual('executable', disposition['disposition'])
            self.assertTrue(admission['ready'])
            self.assertEqual(before, tuple(con.iterdump()))
            self.assertEqual(0, con.total_changes)

    def test_query_only_projection_honors_an_existing_acceptance(self):
        with self.store.tx() as con:
            schema(con)
            con.execute('INSERT INTO dsh_member_reviews VALUES(?,?,?,?,?,?,?,?)',
                        ('review-fixture', self.item['id'], 0, 'accept', 'Accepted existing evidence',
                         'fixture reviewer', time.time(), 1))
        with self.store.tx() as con:
            before = tuple(con.iterdump())
            con.execute('PRAGMA query_only=ON')
            item = self.store.row(con, 'items', self.item['id'])
            admission = self.store._provider_admission(con, self.store.row(con, 'tasks', self.task), item)
            self.assertFalse(admission['ready'])
            self.assertIn('delivery_already_reviewed', [reason['code'] for reason in admission['reasons']])
            self.assertEqual(before, tuple(con.iterdump()))
            self.assertEqual(0, con.total_changes)

    def test_empty_lane_scans_do_not_reserve_a_competing_writer(self):
        writer = sqlite3.connect(self.store.db)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        self.assertFalse(dispatch_one_shot(self.cfg, self.store))
        self.assertFalse(dispatch_workspaces(self.cfg, self.store))

    def test_actual_dispatch_keeps_default_schema_initialization_and_claim(self):
        claim = claim_work(self.store, self.cfg)
        self.assertEqual(self.item['id'], claim['id'])
        self.assertEqual(('running', 1), (claim['state'], claim['attempt']))
        with self.store.tx() as con:
            for table in ('dsh_item_plans', 'dsh_member_reviews'):
                self.assertIsNotNone(con.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone())


if __name__ == '__main__':
    unittest.main()
