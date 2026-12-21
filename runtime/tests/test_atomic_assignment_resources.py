"""New assignments become visible only with their resource requirements."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from runtime import Store, TaskError


class AtomicAssignmentResourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.store=Store(self.root/'fixture.sqlite3')
        self.queue=self.store.create_task('Fixture assignments','Verify exclusive fields')['id']

    def test_intake_timeout_and_no_replay_after_begin(self):
        from ledger_connections import intake_transaction
        from hud_wake import file_lock
        db = self.store.db
        with file_lock(Path(db + ".intake.lock"), blocking=False) as locked:
            self.assertTrue(locked)
            with self.assertRaisesRegex(TimeoutError, "intake_busy"):
                with intake_transaction(db, preflight=None, timeout=0.1):
                    self.fail("unexpected admission")
        entered = []
        busy = sqlite3.OperationalError("busy inside transaction")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with self.assertRaisesRegex(sqlite3.OperationalError, "busy inside"):
            with self.store.intake() as con:
                entered.append(True)
                con.execute("UPDATE tasks SET title='rollback'")
                raise busy
        self.assertEqual(entered, [True])
        self.assertEqual(self.store.get_task(self.queue)["title"], "Fixture assignments")

    def resources(self, item):
        with self.store.tx() as con:
            return {row[0] for row in con.execute('SELECT resource FROM item_resources WHERE item_id=?',
                                                (item['id'],))}

    def test_concurrent_distinct_claim_waits_for_metadata_commit_not_an_object_lock(self):
        holder=self.store.add_item(self.queue,'holder','Existing writer',resources=['field:approver'])
        claim=self.store.claim(self.queue,'existing owner',item_key='holder')
        self.assertEqual(holder['id'],claim['id'])
        peer=Store(self.store.db)
        inside,release,claim_started,claim_returned=Event(),Event(),Event(),Event()
        original=self.store._set_resources_locked

        def delayed_resources(con,item_id,resources):
            inside.set()
            if not release.wait(5):
                raise AssertionError('Fixture resource transaction was not released')
            return original(con,item_id,resources)

        def compete():
            claim_started.set()
            try:
                return peer.claim(self.queue,'concurrent dispatcher',item_key='new')
            finally:
                claim_returned.set()

        with patch.object(self.store,'_set_resources_locked',side_effect=delayed_resources), \
                ThreadPoolExecutor(max_workers=2) as pool:
            create=pool.submit(self.store.add_item,self.queue,'new','Competing writer',resources=['field:approver'])
            try:
                self.assertTrue(inside.wait(5))
                with closing(sqlite3.connect(self.store.db,timeout=1)) as observer:
                    self.assertIsNone(observer.execute('SELECT id FROM items WHERE task_id=? AND key=?',
                                                       (self.queue,'new')).fetchone())
                competing=pool.submit(compete)
                self.assertTrue(claim_started.wait(5))
                self.assertFalse(claim_returned.wait(.03))
            finally:
                release.set()
            created=create.result(timeout=5)
            self.assertEqual(created['id'],competing.result(timeout=5)['id'])
        self.assertEqual({'field:approver'},self.resources(created))
        current=next(row for row in self.store.get_task(self.queue)['items'] if row['id']==created['id'])
        self.assertEqual(('running',1),(current['state'],current['attempt']))

    def test_invalid_resources_roll_back_the_item_and_its_events(self):
        with self.store.tx() as con:
            event_count=con.execute('SELECT count(*) FROM events').fetchone()[0]
        for value in ('field:approver',[''],[None]):
            with self.subTest(resources=value), self.assertRaises(TaskError):
                self.store.add_item(self.queue,'invalid','Invalid field requirements',resources=value)
            with self.store.tx() as con:
                self.assertEqual(0,con.execute('SELECT count(*) FROM items WHERE task_id=?',(self.queue,)).fetchone()[0])
                self.assertEqual(event_count,con.execute('SELECT count(*) FROM events').fetchone()[0])

    def test_replay_preserves_unspecified_resources_and_rejects_active_changes(self):
        item=self.store.add_item(self.queue,'original','Original writer',resources=['field:approver'])
        same=self.store.add_item(self.queue,'original','Original writer')
        self.assertEqual(item['id'],same['id'])
        self.assertEqual({'field:approver'},self.resources(item))
        claimed=self.store.claim(self.queue,'current owner',item_key='original')
        same=self.store.add_item(self.queue,'original','Original writer',resources=['field:approver','field:approver'])
        self.assertEqual(item['id'],same['id'])
        with self.assertRaisesRegex(TaskError,'Resources cannot change'):
            self.store.add_item(self.queue,'original','Original writer',resources=[])
        self.store.abandon(item['id'],claimed['claim_token'],'Outcome still requires review')
        with self.assertRaisesRegex(TaskError,'Resources cannot change'):
            self.store.add_item(self.queue,'original','Original writer',resources=['field:other'])
        self.assertEqual({'field:approver'},self.resources(item))


if __name__=='__main__':
    unittest.main()
