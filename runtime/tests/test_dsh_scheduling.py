"""DSH alone must progress durable waits without bypassing claim admission.

All fixtures use an isolated SQLite ledger. Worker delivery is intercepted before
any model, browser, or business endpoint can be invoked.
"""
from pathlib import Path
from threading import Event
from unittest.mock import patch
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'dsh'))
sys.path.insert(0, str(ROOT / 'runtime'))

import bridge
from routing import resolve_scope
from runtime import Store
from work_handoff import claim_work


class DshSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'ledger.sqlite3')
        self.task_id = self.store.create_task('Fixture queue', 'Exercise DSH timer admission')['id']
        self.cfg = {'db': str(self.store.db), 'queue': self.task_id,
                    'workspace': str(self.root), 'python': sys.executable,
                    'launcher': str(self.root)}

    def add(self, key='timed', task_id=None):
        return self.store.add_item(task_id or self.task_id, key, key,
                                   payload={'brief': 'Inspect fixture', 'criteria': 'Fixture only'})

    def wait(self, item, *, wake_at=None, wait_for=None):
        claim = self.store.claim(item['task_id'], 'previous fixture worker', item_key=item['key'])
        self.assertIsNotNone(claim)
        self.store.defer(item['id'], claim['claim_token'], {'cursor': 'preserved'},
                         'Await fixture condition', wake_at=wake_at, wait_for=wait_for)
        return claim

    def current(self, item):
        return next(row for row in self.store.get_task(item['task_id'])['items']
                    if row['id'] == item['id'])

    def events(self, action=None):
        with self.store.tx() as con:
            if action is None:
                return [dict(row) for row in con.execute('SELECT * FROM events ORDER BY seq')]
            return [dict(row) for row in con.execute('SELECT * FROM events WHERE action=? ORDER BY seq',
                                                    (action,))]

    def test_primary_due_wait_is_claimed_without_another_daemon(self):
        item = self.add()
        previous = self.wait(item, wake_at=time.time() - 1)

        claim = claim_work(self.store, self.cfg)

        self.assertEqual(item['id'], claim['id'])
        self.assertEqual(previous['attempt'] + 1, claim['attempt'])
        self.assertEqual({'cursor': 'preserved'}, claim['checkpoint'])
        self.assertNotEqual(previous['claim_token'], claim['claim_token'])
        self.assertEqual('DSH / YonCode', claim['worker'])
        self.assertGreater(claim['lease_until'], time.time())
        self.assertEqual(1, len(self.events('timer_woke_item')))
        self.assertIsNone(claim_work(self.store, self.cfg))
        self.assertEqual(1, len(self.events('timer_woke_item')))

    def test_secondary_queue_with_only_due_waiters_is_discovered_and_dispatched(self):
        scope = resolve_scope(self.store, self.cfg, {'project_tag': 'Secondary fixture'}, create=True)
        item = self.add(task_id=scope['queue'])
        previous = self.wait(item, wake_at=time.time() - 1)
        delivered = []
        ended = Event()

        def fixture_worker(store, dispatched_scope, claim):
            delivered.append((dispatched_scope, claim))
            ended.set()

        with patch.object(bridge, 'run_item', side_effect=fixture_worker):
            self.assertTrue(bridge.dispatch_workspaces(self.cfg, self.store))
            self.assertTrue(ended.wait(2), 'DSH did not deliver the claimed fixture to its worker')

        self.assertEqual(1, len(delivered))
        dispatched_scope, claim = delivered[0]
        self.assertEqual(scope['queue'], dispatched_scope['queue'])
        self.assertEqual(item['id'], claim['id'])
        self.assertEqual(previous['attempt'] + 1, claim['attempt'])
        self.assertEqual('running', self.current(item)['state'])

    def test_due_schedule_delivers_matching_event_once(self):
        item = self.add()
        self.wait(item, wait_for='fixture:ready')
        self.store.set_schedule(self.task_id, 'wake-fixture', time.time() - 1,
                                event_type='fixture:ready', payload={'source': 'fixture'})

        claim = claim_work(self.store, self.cfg)
        self.assertEqual(item['id'], claim['id'])
        self.assertEqual(1, len(self.events('event_woke_item')))
        # An old event must not satisfy a newly committed wait after this claim.
        self.store.defer(item['id'], claim['claim_token'], {'cursor': 'next'},
                         'Await a new event', wait_for='fixture:ready')
        self.assertIsNone(claim_work(self.store, self.cfg))
        self.assertEqual('waiting', self.current(item)['state'])
        self.assertEqual(1, len(self.events('event_woke_item')))

    def test_future_and_unmatched_waits_stay_idle_without_event_churn(self):
        future = self.add('future')
        unmatched = self.add('unmatched')
        self.wait(future, wake_at=time.time() + 3600)
        self.wait(unmatched, wait_for='receipt:not-arrived')
        before = self.events()
        for _ in range(2):
            self.assertIsNone(claim_work(self.store, self.cfg))
            self.assertFalse(bridge.dispatch_workspaces(self.cfg, self.store))
        self.assertEqual(before, self.events())
        self.assertEqual('waiting', self.current(future)['state'])
        self.assertEqual('waiting', self.current(unmatched)['state'])

    def test_due_wait_still_respects_pause(self):
        item = self.add()
        previous = self.wait(item, wake_at=time.time() - 1)
        self.store.pause_task(self.task_id)
        self.assertIsNone(claim_work(self.store, self.cfg))
        row = self.current(item)
        self.assertEqual('pending', row['state'])
        self.assertEqual(previous['attempt'], row['attempt'])
        self.assertIsNone(row['claim_token'])

    def test_due_wait_still_respects_spent_budget(self):
        self.store.configure_task(self.task_id, max_turns=1)
        item = self.add()
        previous = self.wait(item, wake_at=time.time() - 1)
        self.assertIsNone(claim_work(self.store, self.cfg))
        row = self.current(item)
        self.assertEqual('pending', row['state'])
        self.assertEqual(previous['attempt'], row['attempt'])

    def test_due_wait_cannot_take_resource_held_by_unknown_outcome(self):
        waiter = self.add()
        previous = self.wait(waiter, wake_at=time.time() - 1)
        other_task = self.store.create_task('Uncertain save', 'Must retain original resource')['id']
        holder = self.add('holder', task_id=other_task)
        for item in (holder, waiter):
            self.store.set_resources(item['id'], ['fixture:exclusive-document'])
        owner = self.store.claim(other_task, 'original writer')
        self.store.abandon(holder['id'], owner['claim_token'], 'Fixture outcome is unknown')
        holder_before = self.current(holder)

        self.assertEqual(waiter['id'], claim_work(self.store, self.cfg)['id'])

        self.assertEqual(holder_before, self.current(holder))
        self.assertEqual('needs_verification', self.current(holder)['state'])
        self.assertEqual('running', self.current(waiter)['state'])
        self.assertEqual(previous['attempt'] + 1, self.current(waiter)['attempt'])
        self.assertTrue(self.current(waiter)['claim_token'])


if __name__ == '__main__':
    unittest.main()
