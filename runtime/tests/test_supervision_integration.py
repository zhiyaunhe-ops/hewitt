"""Cross-lane regression fixtures; no live ledger or business endpoint is used."""
import json
import time
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'dsh'))

import sample_return_wake
import bridge
import provider_capacity
from routing import register_worker_scope
from runtime import Store
from supervisor_dispatch import Coordinator
from work_handoff import instructions, one_shot_instructions, read_receipt


class SupervisionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'fixture.sqlite3')
        self.queue = self.store.create_task('Dispatch fixture', 'Run independent fixture work')['id']
        self.cfg = {'db': self.store.db, 'queue': self.queue, 'workspace': str(self.root),
                    'python': sys.executable, 'launcher': str(self.root)}
        register_worker_scope(self.store, self.cfg)

    def add(self, key, task_id=None):
        return self.store.add_item(task_id or self.queue, key, key,
                                   payload={'brief': 'Inspect the isolated fixture',
                                            'criteria': 'Read the exact fixture output'})

    def occupied(self):
        with self.store.tx() as con:
            return provider_capacity.status(con)['occupied']

    def test_active_supervisor_does_not_consume_the_ten_execution_slots_or_stop_refill(self):
        other = self.store.create_task('Unrouted fixture', 'Determine the missing fixture route')['id']
        review = self.add('review-me', other)
        self.store.scan_supervision([other])
        supervisor = self.store.claim_supervision('fixture advanced supervisor', [other])
        self.assertEqual(review['id'], supervisor['item_id'])
        self.assertEqual(0, self.occupied())
        originals = [self.add('independent-' + str(i)) for i in range(12)]
        delivered = []

        def start(store, scope, claim):
            attempt = store.attempt_start(claim['id'], claim['claim_token'], 'yoncode')
            store.attempt_event(attempt['id'], {
                'status': 'running', 'request_id': attempt['id'], 'item_id': claim['id'],
                'generation': claim['attempt'], 'process_id': 8000 + len(delivered),
                'provider_session_id': 'fixture-session-' + attempt['id'],
            })
            delivered.append((claim, attempt))
            return True

        with patch.object(bridge, 'start_claimed_turn', side_effect=start):
            for _ in range(10):
                self.assertTrue(bridge.dispatch_next(self.store, self.cfg))
            self.assertEqual(10, self.occupied())
            self.assertFalse(bridge.dispatch_next(self.store, self.cfg))
            for index in range(2):
                claim, attempt = delivered[index]
                self.store.attempt_finish(attempt['id'], 'done', {
                    'status': 'finished', 'returncode': 0, 'request_id': attempt['id'],
                    'item_id': claim['id'], 'generation': claim['attempt'],
                })
                self.store.abandon(claim['id'], claim['claim_token'], 'Fixture execution returned; review its result')
                self.assertEqual(9, self.occupied())
                self.assertTrue(bridge.dispatch_next(self.store, self.cfg))
                self.assertEqual(10, self.occupied())
                self.assertEqual(originals[10 + index]['id'], delivered[-1][0]['id'])
        self.assertEqual(12, len(delivered))
        self.assertEqual('claimed', self.store.get_supervisor_handoff(supervisor['handoff_id'])['state'])
        rows = {item['id']: item for item in self.store.get_task(self.queue)['items']}
        self.assertEqual('needs_verification', rows[originals[0]['id']]['state'])
        self.assertEqual('need_help', rows[originals[0]['id']]['dispatch_disposition'])
        self.assertEqual('running', rows[originals[-1]['id']]['state'])

    def test_worker_explanation_survives_receipt_and_original_checkpoint(self):
        item = self.add('handoff')
        explanation = {
            'goal': 'Inspect the isolated fixture', 'acceptance': 'Read the saved version',
            'actions_taken': [{'action': 'Read fixture', 'result': 'Version 3 returned'}],
            'evidence': [{'source': 'fixture://readback/3', 'summary': 'Exact saved version'}],
            'current_state': {'version': 3}, 'blockers': ['Independent comparison is still required'],
            'why_escalate': 'The worker lacks the independent comparison result',
            'questions': ['Does version 3 meet the original criterion?'],
            'next_action': 'Read the independent fixture comparator result',
        }
        receipt = read_receipt(json.dumps({
            'format': 'toolkit.return.v1', 'assignment_id': item['id'],
            'results': [{'key': item['key'], 'outcome': 'partial', 'next': explanation['next_action'],
                'failure_receipt': {
                    'format':'toolkit.failure.v1', 'failure_level':'path_failure',
                    'category':'unexplored_path', 'summary':'Independent fixture comparison remains open',
                    'tried':[{'hypothesis':'Read saved fixture', 'action':'Read version',
                              'observed':'Version 3; criterion still unverified',
                              'evidence':'fixture://readback/3', 'ruled_out':False}],
                    'consulted_sources':[],
                    'remaining_hypotheses':[{'hypothesis':'Compare independently',
                        'next_action':explanation['next_action'], 'requires':'none'}],
                    'unblock_condition':None, 'continuable':True,
                }}],
            'handoff': explanation,
        }), item['id'], [item['key']])
        claim = self.store.claim(self.queue, 'fixture worker', item_key=item['key'])
        self.store.checkpoint(item['id'], claim['claim_token'], {'receipt': receipt})
        self.store.abandon(item['id'], claim['claim_token'], explanation['why_escalate'])
        self.store.scan_supervision([self.queue])
        job = self.store.claim_supervision('fixture reviewer', [self.queue])
        packet = job['packet']
        self.assertEqual(explanation, packet['already_done']['checkpoint']['receipt']['handoff'])
        self.assertNotIn(claim['claim_token'], json.dumps(packet))
        self.assertEqual(item['id'], packet['original']['item_id'])
        normal, _ = instructions(self.store, self.cfg, item)
        one_shot, _ = one_shot_instructions(item, {'objective': 'Inspect fixture', 'criteria': 'Read back'})
        for prompt in (normal, one_shot):
            self.assertIn('why_escalate', prompt)
            self.assertIn('actions_taken', prompt)
            self.assertIn('next_action', prompt)

    def test_advisory_wake_is_not_claim_and_configured_native_consumer_owns_exact_review(self):
        scoped = self.store.create_task('Scoped review', 'Inspect fixture evidence', project_tag='SAMPLE')['id']
        other = self.store.create_task('Excluded review', 'Do not inspect', project_tag='SAMPLE')['id']
        item, excluded = self.add('scoped', scoped), self.add('excluded', other)
        before_path = self.root / 'return.cursor'
        before_path.write_text('0')
        for row in (item, excluded):
            claim = self.store.claim(row['task_id'], 'fixture worker', item_key=row['key'])
            self.store.checkpoint(row['id'], claim['claim_token'], {
                'yoncode_session':'fixture-provider-session', 'request_id':'fixture-provider-request',
                'generation':claim['attempt'], 'returned':time.time(), 'reply':'Observed; independent review needed'})
            self.store.abandon(row['id'], claim['claim_token'], 'Verify the fixture output without replay')

        disabled = Coordinator(self.cfg, self.store)
        self.addCleanup(disabled.close)
        sent = []
        def advisory(*args, **kwargs):
            sent.append(args)
            return {'ok':True}
        receipt = sample_return_wake.deliver(Path(self.store.db), before_path, 'unused',
                                          'fixture-codex-thread', deliver_fn=advisory)
        self.assertTrue(receipt['delivered'])
        self.assertEqual(1, len(sent))
        self.assertFalse(disabled.tick())
        self.assertIsNone(self.store.get_supervision(item['id'])['handoff_id'])
        self.assertIsNone(self.store.get_supervision(excluded['id'])['handoff_id'])

        # Real Windows/POSIX subprocess in the existing Coordinator/Store path.
        # This is an inert deterministic command, not a model/real-tool smoke.
        release = self.root / 'let-test-subprocess-return'
        harness = self.root / 'review_fixture.py'
        harness.write_text("""import json, pathlib, sys, time
context = json.load(sys.stdin)
deadline = time.monotonic() + 10
while not pathlib.Path(sys.argv[1]).exists():
    if time.monotonic() >= deadline:
        sys.exit(7)
    time.sleep(0.02)
review = {'version': 1, 'handoff_id': context['supervision']['handoff_id'],
          'action': 'need_help', 'note': 'No evidence for business acceptance',
          'details': {'cause':'Missing independent standards', 'next_action':'Inspect newly attached fixture standards',
                      'evidence':{'source':'fixture://test', 'summary':'Missing expected values'},
                      'wait_for':'fixture_reference_arrived'}}
print(json.dumps({'decision':'continue','checkpoint':{'supervision':review}}))
""", encoding='utf-8')
        options = {'enabled':True,'task_ids':[scoped], 'provider_config':{
            'type':'command','name':'isolated-review-fixture',
            'command':[sys.executable,str(harness),str(release)],'cwd':str(self.root),
            'artifact_dir':str(self.root/'review-artifacts')}}
        owner = Coordinator({**self.cfg,'supervisor':options}, self.store)
        self.addCleanup(owner.close)
        self.addCleanup(release.touch)
        self.assertTrue(owner.tick())
        lookup = self.store.get_supervision(item['id'])
        ident = lookup['handoff_id']
        self.assertTrue(ident)
        self.assertEqual('claimed', lookup['supervisor_state'])
        self.assertEqual(owner.worker, lookup['supervisor_owner'])
        request = owner.status()['request_id']
        end = time.monotonic() + 8
        while time.monotonic() < end:
            started = self.store.get_supervisor_handoff(ident)
            if started['provider_started']:
                break
            time.sleep(0.02)
        self.assertTrue(started['provider_started'])
        self.assertEqual(request, started['provider_receipt']['request_id'])
        self.assertGreater(started['provider_receipt']['process_id'], 0)
        self.assertEqual(item['id'], started['item_id'])
        self.assertIsNone(self.store.get_supervision(excluded['id'])['handoff_id'])
        self.assertEqual(0, self.occupied())
        release.touch()
        owner._thread.join(timeout=8)
        self.assertFalse(owner._thread.is_alive())
        finished = self.store.get_supervisor_handoff(ident)
        self.assertTrue(finished['provider_terminal'])
        self.assertEqual('waiting', finished['state'])
        self.assertEqual(0, finished['provider_receipt']['returncode'])
        self.assertEqual('fixture_reference_arrived', finished['details']['wait_for'])
        self.assertEqual('needs_verification', self.store.get_task(scoped)['items'][0]['state'])
        self.assertEqual('needs_verification', self.store.get_task(other)['items'][0]['state'])

    def test_plain_original_without_dsh_payload_has_a_real_goal_handoff(self):
        original = self.store.add_item(self.queue, 'plain-original', 'Inspect the original saved fixture',
                                       payload={'instructions': 'Original Workbench intake record'})
        prompt, keys = instructions(self.store, self.cfg, original)
        self.assertEqual([original['key']], keys)
        self.assertIn('Run independent fixture work', prompt)
        self.assertIn(original['title'], prompt)
        self.assertIn('No separate acceptance criterion was recorded', prompt)
        self.assertIn('why_escalate', prompt)
        current = next(row for row in self.store.get_task(self.queue)['items'] if row['id'] == original['id'])
        self.assertEqual(original['payload'], current['payload'])
        self.assertEqual('pending', current['state'])


if __name__ == '__main__':
    unittest.main()
