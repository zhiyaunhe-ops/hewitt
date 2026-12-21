"""Failure sidecars follow verified acceptance, never a provider success claim."""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'dsh'))
import bridge
from runtime import Store, TaskError
from test_exploration_failure_receipts import continuable_receipt, valid_reflection


class InvestigationLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'ledger.sqlite3')
        self.task = self.store.create_task('Original delivery', 'Verify the actual saved effect')
        self.item = self.store.add_item(self.task['id'], 'save', 'Save fixture', payload={
            'brief': 'Save the fixture then read it back', 'criteria': 'Actual accepted value is true'})
        self.effect = self.root / 'effect.json'
        self.effect.write_text('{"accepted":false}', encoding='utf-8')
        self.resource = 'fixture:exclusive-original'
        self.store.set_resources(self.item['id'], [self.resource])
        self.cfg = {'db': str(self.store.db), 'queue': self.task['id'], 'workspace': str(self.root)}

    def current(self):
        return next(item for item in self.store.get_task(self.task['id'])['items']
                    if item['id'] == self.item['id'])

    def failed_turn(self):
        """Exercise the real bridge receipt, evidence, artifact and ledger paths."""
        claim = self.store.claim(self.task['id'], 'fixture worker', item_key=self.item['key'])
        self.assertIsNotNone(claim)
        receipt = {**continuable_receipt(), 'assignment_id': self.item['id']}
        process = SimpleNamespace(pid=4242, returncode=None)
        process.poll = lambda: process.returncode

        def turn(prompt, on_update):
            on_update({'sessionUpdate': 'agent_message_chunk',
                       'content': {'text': json.dumps(receipt)}})
            return {'stopReason': 'end_turn'}

        @contextmanager
        def open_workspace(*args, **kwargs):
            try:
                yield SimpleNamespace(id='failed-provider-session', turn=turn,
                                      agent=SimpleNamespace(process=process))
            finally:
                # The process exited cleanly, but its actual delivery failed.
                process.returncode = 0

        with patch.dict(sys.modules, {'yoncode': SimpleNamespace(open_workspace=open_workspace)}):
            bridge.run_item(self.store, self.cfg, claim)
        item = self.current()
        self.assertNotIn('error', item['checkpoint'])
        self.assertNotIn('receipt_error', item['checkpoint'])
        self.assertEqual('needs_verification', item['state'])
        investigation = self.store.get_investigation(item['id'])['open']
        self.assertIsNotNone(investigation, 'A clean provider exit must retain the failed original investigation')
        packet = investigation['reflection_packet']
        self.assertEqual('needs_verification', packet['state'])
        self.assertIn('verify_item', packet['available_actions'])
        self.assertNotIn('resolve_investigation', packet['available_actions'])
        self.assertEqual([], packet['allowed_decisions'])
        run = json.loads((Path(item['checkpoint']['artifact_dir']) / 'run.json').read_text(encoding='utf-8'))
        self.assertEqual(('finished', 0), (run['status'], run['returncode']))
        return investigation

    def test_real_failure_to_independent_recovery_closes_only_verified_original(self):
        self.store.set_validator(self.item['id'], {
            'type': 'json_file', 'path': str(self.effect), 'json_path': 'accepted', 'expected': True})
        other_task = self.store.create_task('Competitor', 'Must wait for original verification')
        other = self.store.add_item(other_task['id'], 'other', 'Same resource')
        self.store.set_resources(other['id'], [self.resource])
        opened = self.failed_turn()
        original_attempt = self.current()['attempt']
        failures = self.store.list_failure_receipts(self.item['id'])
        self.assertEqual(1, len(failures))
        self.assertEqual(other['id'], self.store.claim(other_task['id'], 'competitor')['id'])

        self.assertFalse(self.store.verify_item(self.item['id'])['verified'])
        with self.assertRaisesRegex(TaskError, 'Independent business verification failed'):
            self.store.resolve(self.item['id'], 'verified', 'Worker claims success', evidence={
                'source': 'worker', 'summary': 'Self asserted', 'expected': True, 'observed': True})
        self.assertEqual('pending_verification', self.store.recover_item(self.item['id'])['outcome'])
        self.assertIsNotNone(self.store.get_investigation(self.item['id'])['open'])

        self.effect.write_text('{"accepted":true}', encoding='utf-8')
        self.assertTrue(self.store.verify_item(self.item['id'])['verified'])
        self.assertIsNotNone(self.store.get_investigation(self.item['id'])['open'],
                             'A read-only verifier does not itself accept an item')
        recovered = self.store.recover_item(self.item['id'])
        self.assertEqual('verified_done', recovered['outcome'])
        self.assertEqual('completed', recovered['item']['state'])
        self.assertEqual(self.item['id'], recovered['item']['id'])
        self.assertEqual(original_attempt, recovered['item']['attempt'])
        self.assertNotIn('reflection_packet', recovered['item']['checkpoint'])
        self.assertFalse(recovered['provider_called'])
        self.assertEqual(failures, self.store.list_failure_receipts(self.item['id']))
        after = self.store.get_investigation(self.item['id'])
        self.assertIsNone(after['open'])
        self.assertEqual([], self.store.list_investigations(task_id=self.task['id']))
        closed = after['history'][0]
        self.assertEqual(opened['id'], closed['id'])
        self.assertEqual(('resolved', 'effect_verified'), (closed['status'], closed['decision']))
        self.assertIsNone(closed['reflection'], 'Effect verification must not invent a reflection')
        self.assertEqual(opened['reflection_packet'], closed['reflection_packet'])
        self.assertIsNotNone(closed['resolved_at'])
        self.assertIsNone(self.store.claim(other_task['id'], 'duplicate'))

    def test_worker_completion_without_validator_cannot_close_sidecar(self):
        self.failed_turn()
        self.store.resolve(self.item['id'], 'retry', 'Inspect the same original again')
        claim = self.store.claim(self.task['id'], 'fixture worker', item_key=self.item['key'])
        completed = self.store.complete(self.item['id'], claim['claim_token'], {
            'source': 'worker', 'summary': 'Self reported completion', 'expected': True, 'observed': True})
        self.assertEqual('completed', completed['state'])
        self.assertIsNotNone(self.store.get_investigation(self.item['id'])['open'])

    def test_formal_verified_acceptance_closes_without_fabricated_reflection(self):
        self.failed_turn()
        self.effect.write_text('{"accepted":true}', encoding='utf-8')
        completed = self.store.resolve(self.item['id'], 'verified', 'Reviewer accepted the inspected result',
                                       evidence={'source': str(self.effect), 'summary': 'Formally accepted',
                                                 'expected': True, 'observed': True})
        self.assertEqual('completed', completed['state'])
        investigation = self.store.get_investigation(self.item['id'])
        self.assertIsNone(investigation['open'])
        self.assertEqual('effect_verified', investigation['history'][0]['decision'])
        self.assertIsNone(investigation['history'][0]['reflection'])

    def test_legacy_provider_investigation_cannot_leave_on_reflection_alone(self):
        claim = self.store.claim(self.task['id'], 'legacy worker', item_key=self.item['key'])
        self.store.attempt_start(self.item['id'], claim['claim_token'], 'fixture')
        self.store.defer(self.item['id'], claim['claim_token'], {}, 'Legacy provider failure',
                         investigating=True, failure_receipt=continuable_receipt())
        opened = self.store.get_investigation(self.item['id'])['open']
        self.assertEqual('investigating', opened['reflection_packet']['state'])
        self.assertIn('get_supervision', opened['reflection_packet']['available_actions'])
        self.assertNotIn('resolve_investigation', opened['reflection_packet']['available_actions'])
        for decision in ('redispatch', 'execution_stop', 'goal_failure'):
            with self.subTest(decision=decision):
                with self.assertRaisesRegex(TaskError, 'guarded supervisor recovery'):
                    self.store.resolve_investigation(
                        self.item['id'], decision, valid_reflection(),
                        adjusted_plan='Inspect entity metadata', next_hypothesis='Inspect entity refRetAttrCode')
        self.assertEqual('investigating', self.current()['state'])
        self.assertEqual(opened, self.store.get_investigation(self.item['id'])['open'])


if __name__ == '__main__':
    unittest.main()
