"""Verify the Windows idle upgrade only on disposable, local ledgers."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'runtime'))
from switch_originals import configure, enable_local_wal, restore_delete_journal


class AdmissionPolicyTest(unittest.TestCase):
    def test_local_handoff_applies_legacy_limits_only_in_fixed_mode(self):
        args = SimpleNamespace(new_defaults=True, local_profile=True, private_original=None)
        with closing(sqlite3.connect(':memory:')) as con:
            con.executescript('''
                CREATE TABLE provider_capacity_migrations(version, diagnostics);
                CREATE TABLE provider_limits(provider, max_active);
                INSERT INTO provider_limits VALUES ('yoncode', 10);
            ''')
            for mode, expected in [('fixed', 5), ('memory', 3)]:
                with self.subTest(mode=mode):
                    con.execute("INSERT INTO provider_capacity_migrations VALUES ('yoncode-memory-admission-v1', json_object('mode', ?))", (mode,))
                    config = dict(resident_terminal_recovery=True, resident_dispatch_lanes=['ordinary'],
                                  supervisor=dict(enabled=True, max_parallel=3))
                    configure(config, args, con)
                    self.assertEqual(expected, config['supervisor']['max_parallel'])



@unittest.skipUnless(os.name == "nt", "Windows local deployment")
class LocalJournalTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "ledger.sqlite3"
        self.backup = self.db.with_suffix(".offline")
        with closing(sqlite3.connect(self.db)) as con:
            con.executescript("""
                CREATE TABLE items(state);
                CREATE TABLE events(seq INTEGER PRIMARY KEY);
                CREATE TABLE provider_slots(request_id, state, released_at);
                CREATE TABLE attempts(id, status, finished);
                CREATE TABLE provider_execution_identity(request_id, invocation_possible,
                                                         conflict, process_id, session_id);
                INSERT INTO events VALUES(1);
            """)

    def test_reader_does_not_block_commit_and_revert_preserves_new_work(self):
        self.assertTrue(enable_local_wal(self.db, self.backup))
        with closing(sqlite3.connect(self.db)) as reader, closing(sqlite3.connect(self.db, timeout=.1)) as writer:
            reader.execute("BEGIN")
            self.assertEqual([(1,)], reader.execute("SELECT * FROM events").fetchall())
            writer.execute("INSERT INTO events VALUES(2)")
            writer.commit()
            self.assertEqual([(1,)], reader.execute("SELECT * FROM events").fetchall())
        self.assertFalse(enable_local_wal(self.db, self.backup))
        restore_delete_journal(self.db)
        with closing(sqlite3.connect(self.db)) as live, closing(sqlite3.connect(self.backup)) as snapshot:
            self.assertEqual(("delete",), live.execute("PRAGMA journal_mode").fetchone())
            self.assertEqual([(1,), (2,)], live.execute("SELECT * FROM events ORDER BY seq").fetchall())
            self.assertEqual([(1,)], snapshot.execute("SELECT * FROM events").fetchall())

    def test_running_claim_prevents_offline_switch(self):
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("INSERT INTO items VALUES('running')")
            con.commit()
        with self.assertRaisesRegex(RuntimeError, "New work"):
            enable_local_wal(self.db, self.backup)
        self.assertFalse(self.backup.exists())
