"""Receipt capture is limited to successful native task_claim calls in one physical log session."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import eval_runner  # noqa: E402
from usage import UsageLedger, build_token_usage  # noqa: E402


HKT = timezone(timedelta(hours=8))
START = datetime(2026, 11, 17, tzinfo=HKT)
END = START + timedelta(days=1)


class ClaimReceiptTests(unittest.TestCase):
    def _observe(self, *, result=None, args=None, name='task_claim', namespace='mcp__yonclaw_tasks',
                 result_error=False, output_present=True, change_session=False):
        ledger = UsageLedger('fixture.jsonl', START, END)
        ledger.observe({'type': 'session_meta', 'payload': {'id': 'physical-child'}}, 1)
        ledger.observe({'type': 'response_item', 'timestamp': '2026-11-17T10:00:00+08:00', 'payload': {
            'type': 'function_call', 'call_id': 'claim-call', 'name': name, 'namespace': namespace,
            'arguments': json.dumps(args if args is not None else {'task_id': 'task-1', 'worker': 'worker-1'})}}, 2)
        if change_session:
            ledger.observe({'type': 'session_meta', 'payload': {'id': 'different-session'}}, 3)
        out = {'type': 'function_call_output', 'call_id': 'claim-call'}
        if output_present:
            out['output'] = json.dumps(result) if isinstance(result, dict) else result
        if result_error:
            out['is_error'] = True
        ledger.observe({'type': 'response_item', 'timestamp': '2026-11-17T10:00:02+08:00', 'payload': out}, 4)
        return ledger

    @staticmethod
    def _claim_result(**updates):
        return {'id': 'item-1', 'task_id': 'task-1', 'state': 'running', 'worker': 'worker-1',
                'attempt': 3, 'lease_until': START.timestamp() + 7200, 'session_id': 'physical-child', **updates}

    def test_exact_native_claim_receipt_carries_physical_session_and_claim_generation(self):
        ledger = self._observe(result=self._claim_result())
        rows = ledger.finish()['claim_receipts']
        self.assertEqual(1, len(rows))
        self.assertEqual(('physical-child', 'item-1', 'task-1', 3, 'worker-1'),
                         (rows[0]['session_id'], rows[0]['item_id'], rows[0]['task_id'],
                          rows[0]['generation'], rows[0]['worker']))
        self.assertEqual([{'file': 'fixture.jsonl', 'line': 4, 'call_line': 2}], [rows[0]['evidence']])

    def test_failed_mismatched_or_wrong_session_claim_output_is_not_a_receipt(self):
        cases = [
            self._observe(result=self._claim_result(), result_error=True),
            self._observe(result=self._claim_result(task_id='other-task')),
            self._observe(result=self._claim_result(worker='other-worker')),
            self._observe(result=self._claim_result(attempt=True)),
            self._observe(result=self._claim_result(), change_session=True),
            self._observe(result=self._claim_result(), name='task_list'),
            self._observe(result=self._claim_result(), namespace='mcp__other'),
            self._observe(result=self._claim_result(), output_present=False),
        ]
        for ledger in cases:
            with self.subTest(claim_calls=len(ledger.claim_calls)):
                self.assertEqual([], ledger.finish()['claim_receipts'])

    def test_report_aggregates_receipts_with_source_call_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'session.jsonl'
            rows = [
                {'timestamp': '2026-11-17T10:00:00+08:00', 'type': 'session_meta', 'payload': {'id': 's1'}},
                {'timestamp': '2026-11-17T10:00:01+08:00', 'type': 'response_item', 'payload': {
                    'type': 'function_call', 'call_id': 'c1', 'name': 'task_claim', 'namespace': 'mcp__yonclaw_tasks',
                    'arguments': '{"task_id":"t1","worker":"w1"}'}},
                {'timestamp': '2026-11-17T10:00:02+08:00', 'type': 'response_item', 'payload': {
                    'type': 'function_call_output', 'call_id': 'c1', 'output': json.dumps({
                        'id': 'i1', 'task_id': 't1', 'state': 'running', 'worker': 'w1', 'attempt': 1,
                        'lease_until': START.timestamp() + 3600, 'session_id': 's1'})}},
            ]
            path.write_text(''.join(json.dumps(x) + '\n' for x in rows), encoding='utf-8')
            session = eval_runner.analyze_file(path, [], START, END)
        session.update(source_id='codex', role='secondary')
        usage = build_token_usage([session])
        self.assertEqual(1, usage['claim_receipt_version'])
        self.assertEqual(1, len(usage['claim_receipts']))
        self.assertEqual(('c1', 'i1', 's1'), (usage['claim_receipts'][0]['call_id'],
                                              usage['claim_receipts'][0]['item_id'],
                                              usage['claim_receipts'][0]['session_id']))


if __name__ == '__main__':
    unittest.main()
