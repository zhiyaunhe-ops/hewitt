"""Dispatch packets preserve the original deliveries' exclusive resources."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

import dispatch
from runtime import Store, TaskError


class DispatchPacketResourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'state.sqlite3')
        self.source = self.store.create_task('Deliveries', 'Verify fixture fields', project_tag='fixture')['id']
        self.queue = self.store.create_task('Dispatch queue', 'Execute fixture deliveries', project_tag='fixture')['id']
        self.plan = {
            'batch': 'fixture-batch', 'task': self.source, 'brief': 'Use the fixture role.',
            'supervisor': 'fixture supervisor', 'browser_scope': {'environment': 'fixture'}, 'packets': [],
        }
        self.cfg = {'queue': self.queue, 'dispatch_plan': str(self.root / 'plan.json')}

    def original(self, key, resources):
        return self.store.add_item(self.source, key, key, payload={'criteria': 'Read back the fixture result'},
                                   resources=resources)

    def packet(self, reference, covers):
        self.plan['packets'].append({
            'reference': reference, 'title': reference, 'covers': covers,
            'instructions': {key: 'Inspect ' + key for key in covers},
        })

    def release(self):
        Path(self.cfg['dispatch_plan']).write_text(json.dumps(self.plan), encoding='utf-8')
        return dispatch.release(self.store, self.cfg, self.plan['batch'])

    def resources(self, item):
        with self.store.tx() as con:
            return {row['resource'] for row in con.execute(
                'SELECT resource FROM item_resources WHERE item_id=?', (item['id'],))}

    def current(self, item):
        with self.store.tx() as con:
            return self.store.decode(self.store.row(con, 'items', item['id']))

    def legacy_packet(self, reference, covers, resources):
        return self.store.add_item(self.queue, reference, reference, payload={
            'batch': self.plan['batch'], 'source_task': self.source, 'covers': covers,
            'brief': 'Existing packet', 'criteria': 'Read back the fixture result',
        }, resources=resources)

    def test_new_packet_inherits_union_and_enforces_field_exclusion(self):
        self.original('a', ['SAMPLE:template:T:field:amount'])
        self.original('b', ['SAMPLE:template:T:field:approver', 'SAMPLE:template:T:field:amount'])
        self.packet('packet-a', ['a', 'b'])
        receipt = self.release()['assignments'][0]
        packet = self.current(receipt)
        self.assertEqual({'SAMPLE:template:T:field:amount', 'SAMPLE:template:T:field:approver'}, self.resources(packet))
        self.assertEqual(['a', 'b'], packet['payload']['covers'])
        self.assertEqual(self.plan['browser_scope'], packet['payload']['browser_scope'])
        self.assertEqual(packet['id'], self.store.claim(self.queue, 'packet worker', item_key='packet-a')['id'])
        same = self.store.add_item(self.queue, 'same', 'Same field', resources=['SAMPLE:template:T:field:amount'])
        other = self.store.add_item(self.queue, 'other', 'Other field', resources=['SAMPLE:template:T:field:notes'])
        self.assertEqual(same['id'], self.store.claim(self.queue, 'competing writer', item_key=same['key'])['id'])
        self.assertEqual(other['id'], self.store.claim(self.queue, 'parallel writer', item_key=other['key'])['id'])

    def test_new_packet_excludes_already_completed_deliveries(self):
        done = self.original('done', ['template:T:field:finished'])
        self.original('open', ['template:T:field:remaining'])
        claim = self.store.claim(self.source, 'fixture verifier', item_key='done')
        self.store.complete(done['id'], claim['claim_token'], {
            'source': 'fixture readback', 'summary': 'Result matches', 'expected': 1, 'observed': 1,
        })
        self.packet('packet-a', ['done', 'open'])
        packet = self.current(self.release()['assignments'][0])
        self.assertEqual(['open'], packet['payload']['covers'])
        self.assertEqual({'template:T:field:remaining'}, self.resources(packet))
        self.assertEqual(packet['id'], self.release()['assignments'][0]['id'])

    def test_pending_legacy_packet_adds_union_without_discarding_old_resources(self):
        original = self.original('a', ['template:T:field:amount'])
        self.packet('packet-a', ['a'])
        packet = self.legacy_packet('packet-a', ['a'], ['legacy:protected'])
        self.assertEqual(packet['id'], self.release()['assignments'][0]['id'])
        self.assertEqual({'legacy:protected', 'template:T:field:amount'}, self.resources(packet))
        self.store.set_resources(original['id'], ['template:T:field:approver'])
        self.release()
        self.assertEqual({'legacy:protected', 'template:T:field:amount', 'template:T:field:approver'},
                         self.resources(packet))
        self.assertEqual(('pending', 0), (self.current(packet)['state'], self.current(packet)['attempt']))

    def test_active_packet_resource_drift_keeps_original_claim_without_blocking(self):
        for state in ('running', 'needs_verification', 'investigating'):
            with self.subTest(state=state):
                key = state
                self.original(key, ['template:' + key + ':field:amount'])
                self.packet('packet-' + key, [key])
                packet = self.legacy_packet('packet-' + key, [key], ['legacy:' + key])
                claim = self.store.claim(self.queue, 'existing owner', item_key=packet['key'])
                if state == 'needs_verification':
                    self.store.abandon(packet['id'], claim['claim_token'], 'Effect still unknown')
                elif state == 'investigating':
                    self.store.defer(packet['id'], claim['claim_token'], {}, 'Investigate unknown effect',
                                     investigating=True)
                before = self.current(packet)
                self.release()
                self.assertEqual(before, self.current(packet))
                self.assertEqual({'legacy:' + key}, self.resources(packet))
                self.plan['packets'].clear()

    def test_active_packet_metadata_drift_does_not_block_an_independent_packet(self):
        self.original('a', ['template:T:field:a'])
        self.original('b', ['template:T:field:b'])
        self.packet('new-packet', ['a'])
        self.packet('active-packet', ['b'])
        existing = self.legacy_packet('active-packet', ['b'], [])
        self.store.claim(self.queue, 'existing owner', item_key=existing['key'])
        self.release()
        with self.store.tx() as con:
            self.assertIsNotNone(con.execute('SELECT id FROM items WHERE task_id=? AND key=?',
                                          (self.queue, 'new-packet')).fetchone())

    def test_changed_coverage_does_not_expand_an_existing_packet(self):
        self.original('a', ['template:T:field:a'])
        self.original('b', ['template:T:field:b'])
        self.packet('packet-a', ['a', 'b'])
        existing = self.legacy_packet('packet-a', ['a'], ['template:T:field:a'])
        before = self.current(existing)
        with self.assertRaisesRegex(ValueError, 'coverage changed'):
            self.release()
        self.assertEqual(before, self.current(existing))
        self.assertEqual({'template:T:field:a'}, self.resources(existing))

    def test_concurrent_claim_cannot_observe_packet_without_inherited_resources(self):
        self.original('a', ['template:T:field:amount'])
        self.packet('packet-a', ['a'])
        holder = self.store.add_item(self.queue, 'holder', 'Existing writer',
                                     resources=['template:T:field:amount'])
        self.store.claim(self.queue, 'existing owner', item_key=holder['key'])
        peer = Store(self.store.db)
        inside, publish, started, returned = Event(), Event(), Event(), Event()
        set_resources = self.store._set_resources_locked

        def delayed_resources(con, item_id, resources):
            inside.set()
            if not publish.wait(5):
                raise AssertionError('Fixture publication was not released')
            return set_resources(con, item_id, resources)

        def compete():
            started.set()
            try:
                return peer.claim(self.queue, 'concurrent dispatcher', item_key='packet-a')
            finally:
                returned.set()

        with patch.object(self.store, '_set_resources_locked', side_effect=delayed_resources), \
                ThreadPoolExecutor(max_workers=2) as pool:
            creating = pool.submit(self.release)
            try:
                self.assertTrue(inside.wait(5))
                with closing(sqlite3.connect(self.store.db, timeout=1)) as observer:
                    self.assertIsNone(observer.execute('SELECT id FROM items WHERE task_id=? AND key=?',
                                                       (self.queue, 'packet-a')).fetchone())
                competing = pool.submit(compete)
                self.assertTrue(started.wait(5))
                self.assertFalse(returned.wait(.03))
            finally:
                publish.set()
            packet = self.current(creating.result(timeout=5)['assignments'][0])
            self.assertEqual(packet['id'], competing.result(timeout=5)['id'])
            packet = self.current(packet)
        self.assertEqual({'template:T:field:amount'}, self.resources(packet))
        self.assertEqual(('running', 1), (packet['state'], packet['attempt']))

    def test_bare_and_namespaced_template_resources_follow_the_same_claim_rules(self):
        cases = (
            ('template:T', 'template:T:field:amount', True),
            ('template:T:field:amount', 'template:T', True),
            ('template:T:field:amount', 'template:T:field:amount', True),
            ('template:T:field:amount', 'template:T:field:approver', True),
            ('template:T:field:amount', 'template:T:field:amount2', True),
            ('template:T', 'template:T2:field:amount', True),
            ('template:T%', 'template:T2:field:amount', True),
        )
        for prefix in ('', 'SAMPLE:'):
            for first, second, allowed in cases:
                with self.subTest(prefix=prefix, holder=first, candidate=second):
                    fixture = Store(self.root / ('locks-' + str(len(list(self.root.glob('locks-*')))) + '.sqlite3'))
                    task = fixture.create_task('Field fixture', 'Test real claims')['id']
                    fixture.add_item(task, 'holder', 'Holder', resources=[prefix + first])
                    candidate = fixture.add_item(task, 'candidate', 'Candidate', resources=[prefix + second])
                    fixture.claim(task, 'first owner', item_key='holder')
                    claim = fixture.claim(task, 'second owner', item_key='candidate')
                    self.assertEqual(allowed, claim is not None)
                    if allowed:
                        self.assertEqual(candidate['id'], claim['id'])

    def test_legacy_investigating_holds_resources_until_verified_guarded_continuation(self):
        from supervisor_actions import apply_supervision_decision

        original = self.store.add_item(self.queue, 'legacy', 'Original legacy writer',
                                       payload={'brief': 'Complete original fixture', 'criteria': 'Read value 17'},
                                       resources=['template:T:field:amount'])
        observed = self.root / 'actual.json'
        observed.write_text('{"value":17}', encoding='utf-8')
        self.store.set_validator(original['id'], {'type': 'json_file', 'path': str(observed),
                                                  'expected': {'value': 17}})
        claim = self.store.claim(self.queue, 'legacy owner', item_key=original['key'])
        attempt = self.store.attempt_start(original['id'], claim['claim_token'], 'yoncode')
        directory = self.root / attempt['id']
        directory.mkdir()
        run = {'provider': 'yoncode', 'request_id': attempt['id'], 'item_id': original['id'],
               'generation': claim['attempt'], 'process_id': 424242, 'status': 'running',
               'provider_session_id': 'fixture-session-' + attempt['id'], 'artifact_dir': str(directory)}
        run_file = directory / 'run.json'
        run_file.write_text(json.dumps(run), encoding='utf-8')
        self.store.attempt_event(attempt['id'], run)
        self.store.attempt_finish(attempt['id'], 'unknown', run)
        # This is the old bridge's actual return path. Reopening the database
        # models an upgrade without rewriting the original ledger state.
        self.store.defer(original['id'], claim['claim_token'], {}, 'Inspect uncertain write', investigating=True)
        self.store = Store(self.store.db)
        self.assertEqual('investigating', self.current(original)['state'])
        competing = self.original('competing', ['template:T:field:amount'])
        independent = self.original('independent', ['template:T:field:notes'])
        self.assertEqual(competing['id'], self.store.claim(self.source, 'competing owner', item_key=competing['key'])['id'])
        self.assertEqual(independent['id'], self.store.claim(self.source, 'independent owner',
                                                           item_key=independent['key'])['id'])
        with self.assertRaisesRegex(TaskError, 'Resources cannot change'):
            self.store.set_resources(original['id'], [])

        scope = {'queue': self.queue, 'workspace': str(self.root), 'project_tag': 'fixture'}
        with self.store.tx() as con:
            con.execute('INSERT INTO dsh_provider_routes VALUES(?,?,0)', (self.queue, json.dumps(scope)))
        self.store.scan_supervision([self.queue])
        job = self.store.claim_supervision('fixture supervisor', [self.queue])
        self.assertEqual(original['id'], job['item_id'])
        verification = self.store.verify_item(original['id'])
        self.assertTrue(verification['verified'])
        proof = verification['evidence']
        decision = {
            'version': 1, 'handoff_id': job['id'], 'action': 'retry',
            'note': 'Read the original output and continue its remaining acceptance', 'evidence': proof,
            'details': {
                'previous_request_id': attempt['id'], 'readback': proof,
                'reason': 'Independently read the original fixture result',
                'next_action': 'Finish remaining original acceptance without repeating the write',
                'reflection': {
                    'evidence_analysis': 'The original output has independently read value 17',
                    'root_cause_assessment': 'The legacy return lost its final acknowledgement',
                    'knowledge_plan_or_findings': 'The configured validator reads the original output',
                    'plan_adjustment': 'Inspect only the original remaining acceptance criteria',
                },
                'adjusted_plan': 'Inspect only remaining original acceptance criteria',
                'next_hypothesis': 'The saved original output can satisfy the remaining acceptance',
            },
        }
        with self.assertRaisesRegex(TaskError, 'termination is unproven'):
            apply_supervision_decision(self.store, job['id'], job['claim_token'], decision, [self.queue], scope=scope)
        self.assertEqual('investigating', self.current(original)['state'])
        self.assertIsNone(self.store.claim(self.source, 'competing owner', item_key=competing['key']))

        run.update(status='finished', returncode=0)
        run_file.write_text(json.dumps(run), encoding='utf-8')
        with self.assertRaisesRegex(TaskError, 'guarded supervisor recovery'):
            self.store.resolve_investigation(
                original['id'], 'redispatch', decision['details']['reflection'],
                adjusted_plan=decision['details']['adjusted_plan'],
                next_hypothesis=decision['details']['next_hypothesis'])
        self.assertEqual('investigating', self.current(original)['state'])
        self.assertIsNone(self.store.claim(self.source, 'competing owner', item_key=competing['key']))
        result = apply_supervision_decision(self.store, job['id'], job['claim_token'], decision,
                                            [self.queue], scope=scope)
        self.assertEqual('pending', result['item']['state'])
        self.assertEqual({'template:T:field:amount'}, self.resources(original))
        resumed = self.store.claim(self.queue, 'continuing original owner', item_key=original['key'])
        self.assertEqual((original['id'], 2), (resumed['id'], resumed['attempt']))
        self.assertIsNone(self.store.claim(self.source, 'competing owner', item_key=competing['key']))
        self.store.complete(original['id'], resumed['claim_token'], proof)
        self.assertEqual('completed', self.current(original)['state'])
        self.assertEqual('running', self.current(competing)['state'])


if __name__ == '__main__':
    unittest.main()
