"""Handoff recovery and claim receipt contracts for concurrent sessions."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime import Store  # noqa: E402


class HandoffReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'tasks.sqlite3')
        self.task = self.store.create_task('handoff fixture', 'synthetic contract test')

    def tearDown(self):
        self.temp.cleanup()

    def test_unacknowledged_registration_reuses_the_same_key(self):
        missing = self.store.call('handoff_status', {'task_id': self.task['id'], 'key': 'stable-key'})
        self.assertEqual(('not_registered', 'register_same_key'), (missing['state'], missing['next']))

        original = self.store.add_item(self.task['id'], 'stable-key', 'first registration')
        found = self.store.call('handoff_status', {'task_id': self.task['id'], 'key': 'stable-key'})
        self.assertEqual(original['id'], found['item_id'])
        self.assertEqual('follow_existing_item', found['next'])
        self.assertEqual(1, sum(item['key'] == 'stable-key' for item in self.store.get_task(self.task['id'])['items']))

    def test_claim_receipt_is_persisted_in_claimed_event_and_activity(self):
        self.store.add_item(self.task['id'], 'stable-key', 'first registration')
        claim = self.store.call('claim', {'task_id': self.task['id'], 'worker': 'codex', 'session_id': 'physical-session'})
        receipt = claim['claim_receipt']
        self.assertEqual({'task_id', 'item_id', 'worker', 'attempt', 'lease_until', 'session_id', 'output_folder'}, set(receipt))
        self.assertEqual(self.task['id'], receipt['task_id'])
        self.assertEqual(claim['id'], receipt['item_id'])
        self.assertEqual('codex', receipt['worker'])
        self.assertEqual('physical-session', receipt['session_id'])
        self.assertEqual(1, receipt['attempt'])

        events = self.store.get_task(self.task['id'])['events']
        claimed = next(event for event in events if event['action'] == 'claimed')
        self.assertEqual(receipt, claimed['data'])
        status = self.store.call('handoff_status', {'task_id': self.task['id'], 'key': 'stable-key'})
        self.assertEqual('follow_existing_item', status['next'])
        self.assertTrue(status['activity']['claim_live'])
        self.assertEqual('physical-session', status['activity'].get('session_id'))

    def test_claim_can_select_a_later_ready_key_without_consuming_earlier_pending_work(self):
        earlier = self.store.add_item(self.task['id'], 'first-key', 'earlier pending item')
        requested = self.store.add_item(self.task['id'], 'requested-key', 'specific target')
        claim = self.store.call('claim', {'task_id': self.task['id'], 'worker': 'codex',
                                          'item_key': 'requested-key', 'session_id': 'selected-session'})
        self.assertEqual(requested['id'], claim['id'])
        self.assertEqual('requested-key', claim['key'])
        self.assertEqual(requested['id'], claim['claim_receipt']['item_id'])
        items = {item['id']: item for item in self.store.get_task(self.task['id'])['items']}
        self.assertEqual('pending', items[earlier['id']]['state'])
        self.assertEqual('running', items[requested['id']]['state'])
        self.assertEqual('selected-session', items[requested['id']]['session_id'])

    def test_completed_and_expired_work_route_to_delivery_or_attempt_inspection(self):
        item = self.store.add_item(self.task['id'], 'done-key', 'read existing delivery')
        claim = self.store.claim(self.task['id'], 'codex')
        self.store.complete(claim['id'], claim['claim_token'], {
            'summary': 'validated fixture', 'source': 'fixture', 'expected': 'saved', 'observed': 'saved'})
        complete = self.store.handoff_status(self.task['id'], 'done-key')
        self.assertEqual('read_delivery', complete['next'])
        self.assertEqual(item['id'], complete['item_id'])

        stale = self.store.add_item(self.task['id'], 'stale-key', 'inspect uncertain attempt')
        self.store.claim(self.task['id'], 'codex')
        with self.store.tx() as con:
            con.execute('UPDATE items SET lease_until=0 WHERE id=?', (stale['id'],))
        uncertain = self.store.handoff_status(self.task['id'], 'stale-key')
        self.assertEqual('running', uncertain['state'])
        self.assertEqual('inspect_attempt', uncertain['next'])


if __name__ == '__main__':
    unittest.main()
