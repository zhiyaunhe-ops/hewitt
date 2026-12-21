"""Claim/session joins and native DSH attempt totals use conservative coverage."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runtime import Store  # noqa: E402
from task_efficiency import _usage_for_claim, build_report  # noqa: E402


HKT = timezone(timedelta(hours=8))
DAY = '2026-11-17'
START = datetime.strptime(DAY, '%Y-%m-%d').replace(tzinfo=HKT).timestamp()
LEASE = START + 100


class ClaimReceiptEfficiencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / 'tasks.sqlite3'
        self.store = Store(self.db)
        self.task = self.store.create_task('Receipt join fixture', 'Synthetic only', project_tag='test')

    def tearDown(self):
        self.temp.cleanup()

    def _item(self, key, claim_offset=10, finish_offset=80, *, session_binding=None, lease=LEASE):
        item = self.store.add_item(self.task['id'], key, key)
        ident = item['id']
        with self.store.tx() as con:
            con.execute("UPDATE events SET at=? WHERE item_id=? AND action='item_added'",
                        (START, ident))
            con.execute('INSERT INTO events(task_id,item_id,action,data,at) VALUES(?,?,?,?,?)',
                        (self.task['id'], ident, 'claimed', json.dumps({
                            'worker': 'worker-1', 'attempt': 1, 'lease_until': lease}), START + claim_offset))
            if session_binding:
                con.execute('INSERT INTO events(task_id,item_id,action,data,at) VALUES(?,?,?,?,?)',
                            (self.task['id'], ident, 'session_bound', json.dumps({'session_id': session_binding}),
                             START + claim_offset + 2))
            con.execute('INSERT INTO events(task_id,item_id,action,data,at) VALUES(?,?,?,?,?)',
                        (self.task['id'], ident, 'completed', json.dumps({
                            'source': 'independent item validators',
                            'checks': [{'passed': True, 'name': 'receipt fixture'}]}), START + finish_offset))
            con.execute('UPDATE items SET state=?,attempt=1 WHERE id=?', ('completed', ident))
            con.execute('INSERT INTO item_validators(item_id,validator,updated) VALUES(?,?,?)',
                        (ident, json.dumps({'type': 'fixture'}), START - 1))
            con.execute('INSERT INTO claim_activity(item_id,generation,last_contact,heartbeat_at,lease_until) VALUES(?,?,?,?,?)',
                        (ident, 1, START + claim_offset, None, lease))
        return ident

    def _receipt(self, item_id, *, session='physical-child', lease=LEASE, called=9, received=12,
                 worker='worker-1', generation=1, bound=None):
        return {'call_id': 'claim-call-' + item_id, 'session_id': session, 'harness': 'codex',
                'task_id': self.task['id'], 'item_id': item_id, 'worker': worker,
                'generation': generation, 'lease_until': lease, 'called_at': START + called,
                'received_at': START + received, 'bound_session_id': bound,
                'evidence': {'file': 'claim.jsonl', 'call_line': 2, 'line': 3}}

    @staticmethod
    def _record(ident, *, session='physical-child', started=20, ended=30, input_tokens=100, output_tokens=10):
        return {'id': ident, 'harness': 'codex', 'session_id': session, 'identity_known': True,
                'started_at': START + started, 'ended_at': START + ended,
                'metrics': {'input_tokens': input_tokens, 'output_tokens': output_tokens,
                            'cached_input_tokens': 25},
                'evidence': [{'file': 'usage.jsonl', 'line': 8}]}

    def _report(self, usage):
        return build_report(self.db, DAY, token_usage=usage, now=START + 86400)

    def test_unique_exact_claim_receipt_links_only_contained_physical_session_usage(self):
        ident = self._item('linked')
        usage = {'records': [self._record('response-1')], 'claim_receipts': [self._receipt(ident)]}
        report = self._report(usage)
        row = next(x for x in report['items'] if x['item_id'] == ident)
        self.assertEqual('partial', row['tokens']['coverage'])
        self.assertEqual(100, row['tokens']['observed_input_tokens'])
        self.assertEqual(10, row['tokens']['observed_output_tokens'])
        self.assertEqual(0, report['unattributed_usage']['records'])
        self.assertEqual(1, report['unattributed_usage']['linked_log_records'])

    def test_wrong_claim_identity_session_worker_lease_or_time_never_links(self):
        ident = self._item('unlinked')
        bad_receipts = [
            self._receipt(ident, session='other-session'),
            self._receipt(ident, worker='other-worker'),
            self._receipt(ident, lease=LEASE + 1),
            self._receipt(ident, called=12, received=14),  # does not bracket the claim event
            self._receipt('other-item'),
        ]
        report = self._report({'records': [self._record('response-1')], 'claim_receipts': bad_receipts})
        row = next(x for x in report['items'] if x['item_id'] == ident)
        self.assertEqual('unknown', row['tokens']['coverage'])
        self.assertEqual(1, report['unattributed_usage']['records'])
        self.assertEqual({'unbound_session': 1}, report['unattributed_usage']['reason_counts'])

    def test_preexisting_conflicting_binding_and_overlapping_claims_are_unknown(self):
        conflict_id = self._item('conflict', session_binding='preexisting-session')
        conflict = self._report({'records': [self._record('r-conflict')],
                                 'claim_receipts': [self._receipt(conflict_id)]})
        self.assertEqual({'conflicting_receipt': 1}, conflict['unattributed_usage']['reason_counts'])
        self.assertEqual('unknown', next(x for x in conflict['items'] if x['item_id'] == conflict_id)['tokens']['coverage'])

        first = self._item('overlap-a', claim_offset=10, finish_offset=80)
        second = self._item('overlap-b', claim_offset=20, finish_offset=90)
        overlap = self._report({'records': [self._record('r-overlap')],
                                'claim_receipts': [self._receipt(first, called=9, received=12),
                                                   self._receipt(second, called=19, received=22)]})
        self.assertEqual({'ambiguous_claim': 1}, overlap['unattributed_usage']['reason_counts'])
        self.assertEqual(0, overlap['unattributed_usage']['linked_log_records'])

    def test_duplicate_usage_identity_is_counted_once_and_outside_interval_is_unknown(self):
        ident = self._item('dedupe')
        duplicate = self._record('response-duplicate')
        report = self._report({'records': [duplicate, dict(duplicate)],
                               'claim_receipts': [self._receipt(ident)]})
        row = next(x for x in report['items'] if x['item_id'] == ident)
        self.assertEqual(100, row['tokens']['observed_input_tokens'])
        self.assertEqual(1, report['unattributed_usage']['linked_log_records'])

        crossed = self._report({'records': [self._record('crossed', started=5, ended=30)],
                                'claim_receipts': [self._receipt(ident)]})
        self.assertEqual({'outside_claim_interval': 1}, crossed['unattributed_usage']['reason_counts'])
        self.assertEqual(0, crossed['unattributed_usage']['linked_log_records'])

    def test_legacy_dsh_counts_are_partial_but_explicit_per_attempt_counts_can_be_complete(self):
        def attempt(provider, usage):
            return {'id': 'attempt-1', 'provider': provider, 'status': 'done',
                    'finished': START + 50, 'generation': 1, 'usage': usage, 'detail': '{}'}

        known, complete, _ = _usage_for_claim([attempt('dsh-headless', {
            'source': 'dsh-headless', 'input_tokens': 80, 'output_tokens': 0})], START + 100)
        self.assertFalse(complete)
        self.assertEqual([80], known['input_tokens'])
        self.assertEqual([], known['output_tokens'])

        known, complete, _ = _usage_for_claim([attempt('dsh-headless', {
            'source': 'dsh-headless', 'aggregation': 'per_attempt',
            'input_tokens_semantics': 'includes_cache', 'input_tokens': 80,
            'cached_input_tokens': 20, 'output_tokens': 12})], START + 100)
        self.assertTrue(complete)
        self.assertEqual([80], known['input_tokens'])
        self.assertEqual([12], known['output_tokens'])

        known, complete, _ = _usage_for_claim([attempt('fixture', {
            'source': 'dsh-headless', 'aggregation': 'per_attempt',
            'input_tokens_semantics': 'provider_reported_unspecified', 'input_tokens': 80,
            'output_tokens': 12})], START + 100)
        self.assertFalse(complete)
        self.assertEqual([], known['input_tokens'])
        self.assertEqual([12], known['output_tokens'])


if __name__ == '__main__':
    unittest.main()
