"""Atomic supervisor decisions use isolated ledgers and explicit fixture artifacts.

These tests exercise actual SQLite transactions and existing validators. The
run.json fixtures are deterministic unit evidence, not claims of real providers.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'dsh'))
from runtime import Store, TaskError
from supervisor_actions import apply_supervision_decision
from work_handoff import claim_work


class SupervisorActionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'state.sqlite3')
        self.task = self.store.create_task('Original goal', 'Deliver the original acceptance result', project_tag='fixture')
        self.tid = self.task['id']
        self.scope = {'queue': self.tid, 'workspace': str(self.root), 'project_tag': 'fixture',
                      'supervisor': {'routes': {self.tid: {'workspace': str(self.root), 'project_tag': 'fixture'}}}}

    @staticmethod
    def evidence():
        return {'source': 'isolated independent fixture readback', 'summary': 'Read current fixture state',
                'expected': {'value': 17}, 'observed': {'value': 17}}

    def item(self, key='original'):
        return self.store.add_item(self.tid, key, 'Original item ' + key,
                                   payload={'brief': 'Perform existing original goal', 'criteria': 'Read back value 17'})

    def current(self, item_id):
        with self.store.tx() as con:
            return self.store.row(con, 'items', item_id)

    def claim_help(self):
        self.store.scan_supervision([self.tid])
        job = self.store.claim_supervision('fixture advanced supervisor', [self.tid])
        self.assertIsNotNone(job)
        return job

    def apply(self, job, action, details=None, evidence=None, allowed=None):
        decision = {'version': 1, 'handoff_id': job['id'], 'action': action,
                    'note': 'Independent fixture observation with exact original identity',
                    'details': details or {}}
        if evidence is not None:
            decision['evidence'] = evidence
        return apply_supervision_decision(self.store, job['id'], job['claim_token'], decision,
                                          [self.tid] if allowed is None else allowed, scope=self.scope)

    def returned(self, item, terminal=True, investigating=False):
        claim = self.store.claim(self.tid, 'fixture executor', item_key=item['key'])
        attempt = self.store.attempt_start(item['id'], claim['claim_token'], 'yoncode')
        directory = self.root / attempt['id']
        directory.mkdir()
        run = {'provider': 'yoncode', 'request_id': attempt['id'], 'item_id': item['id'],
               'generation': claim['attempt'], 'process_id': 424242,
               'provider_session_id': 'fixture-session-' + attempt['id'],
               'status': 'finished' if terminal else 'running', 'artifact_dir': str(directory)}
        if terminal:
            run['returncode'] = 0
        (directory / 'run.json').write_text(json.dumps(run), encoding='utf-8')
        self.store.attempt_event(attempt['id'], run)
        self.store.attempt_finish(attempt['id'], 'unknown', run)
        if investigating:
            self.store.defer(item['id'], claim['claim_token'], {}, 'Inspect the failed fixture path',
                             investigating=True, failure_receipt=self.failure_receipt())
        else:
            self.store.abandon(item['id'], claim['claim_token'], 'Read back before continuing')
        return attempt, directory

    @staticmethod
    def failure_receipt(hypothesis='Repeated fixture path'):
        return {
            'format': 'toolkit.failure.v1', 'failure_level': 'path_failure',
            'category': 'unexplored_path', 'summary': 'Fixture path did not satisfy acceptance',
            'raw_error': 'FIXTURE_PATH_MISMATCH',
            'tried': [{'hypothesis': hypothesis, 'action': 'Read the fixture output',
                       'observed': 'Acceptance value was not returned',
                       'raw_error': 'FIXTURE_PATH_MISMATCH', 'evidence': 'fixture://failed-read',
                       'ruled_out': True}],
            'consulted_sources': [{'source': 'fixture handbook', 'reference': 'fixture://handbook',
                                   'specific_query': 'Which fixture adapter owns the saved value?',
                                   'finding': 'The saved value is exposed by the versioned adapter'}],
            'remaining_hypotheses': [{'hypothesis': 'Inspect versioned fixture adapter',
                                      'next_action': 'Read the saved fixture version', 'requires': 'none'}],
            'unblock_condition': None, 'continuable': True,
        }

    def investigating_details(self, attempt):
        return {**self.retry_details(attempt),
                'reflection': {
                    'evidence_analysis': 'The fixture output proves only that the old path failed',
                    'root_cause_assessment': 'The previous read used the obsolete adapter',
                    'knowledge_plan_or_findings': 'The fixture handbook names the versioned adapter',
                    'plan_adjustment': 'Read the versioned fixture adapter and compare acceptance',
                },
                'adjusted_plan': 'Read the versioned fixture adapter and compare acceptance',
                'next_hypothesis': 'Inspect versioned fixture adapter'}

    def require_investigation_adapter(self):
        if not callable(getattr(self.store, '_resolve_investigation_locked', None)):
            self.skipTest('Installed R2 investigation adapter is not part of this core runtime')

    def register_original_route(self):
        with self.store.tx() as con:
            con.execute('INSERT INTO dsh_provider_routes VALUES(?,?,0)',
                        (self.tid, json.dumps({k: self.scope[k] for k in ('queue', 'workspace', 'project_tag')})))

    def retry_details(self, attempt):
        return {'previous_request_id': attempt['id'], 'readback': self.evidence(),
                'reason': 'Fixture original state independently checked',
                'next_action': 'Continue only the remaining original acceptance check'}

    def test_route_preserves_original_and_becomes_claimable(self):
        item = self.item()
        before = self.current(item['id'])
        job = self.claim_help()
        result = self.apply(job, 'route')
        self.assertEqual('executable', result['disposition'])
        self.assertEqual(before, self.current(item['id']))
        self.assertNotIn(job['claim_token'], json.dumps(result))
        claimed = claim_work(self.store, self.scope)
        self.assertEqual(item['id'], claimed['id'])
        self.assertEqual(1, claimed['attempt'])

    def test_scope_and_model_route_overrides_cannot_widen_execution(self):
        item = self.item()
        job = self.claim_help()
        before = self.current(item['id'])
        with self.assertRaisesRegex(TaskError, 'outside'):
            self.apply(job, 'route', allowed=[])
        with self.assertRaisesRegex(TaskError, 'cannot change'):
            self.apply(job, 'route', {'workspace': str(self.root)})
        with self.store.tx() as con:
            self.assertEqual(0, con.execute('SELECT COUNT(*) FROM dsh_provider_routes').fetchone()[0])
        self.assertEqual(before, self.current(item['id']))

    def test_decompose_preserves_goal_and_finishes_revision_change_atomically(self):
        job = self.claim_help()
        result = self.apply(job, 'decompose', {'reason': 'Split two independent acceptance checks', 'steps': [
            {'key': 'a', 'title': 'Check A', 'payload': {'brief': 'Read A', 'criteria': 'A equals 17'}},
            {'key': 'b', 'title': 'Check B', 'payload': {'brief': 'Read B', 'criteria': 'B equals 17'}},
        ]})
        self.assertEqual('executable', result['disposition'])
        current = self.store.get_task(self.tid)
        self.assertEqual(self.task['goal'], current['goal'])
        self.assertEqual(1, current['versions']['plan_revision'])
        self.assertEqual(2, len(current['items']))
        self.assertEqual('resolved', self.store.get_supervisor_handoff(job['id'])['state'])
        self.assertIsNotNone(claim_work(self.store, self.scope))

    def test_decompose_rejects_item_handoff_without_mutations(self):
        item = self.item()
        job = self.claim_help()
        with self.assertRaisesRegex(TaskError, 'task-level'):
            self.apply(job, 'decompose', {'reason': 'wrong', 'steps': []})
        self.assertEqual('pending', self.current(item['id'])['state'])
        self.assertEqual(0, self.store.get_task(self.tid)['versions']['plan_revision'])

    def test_decompose_cycle_rolls_back_route_and_plan(self):
        job = self.claim_help()
        steps = [{'key': key, 'title': key, 'depends_on': [other],
                  'payload': {'brief': key, 'criteria': 'Read back ' + key}}
                 for key, other in [('a', 'b'), ('b', 'a')]]
        with self.assertRaisesRegex(TaskError, 'cycle'):
            self.apply(job, 'decompose', {'reason': 'Invalid cycle', 'steps': steps})
        with self.store.tx() as con:
            self.assertEqual(0, con.execute('SELECT COUNT(*) FROM dsh_provider_routes').fetchone()[0])
            self.assertEqual(0, con.execute('SELECT COUNT(*) FROM items').fetchone()[0])

    def test_intake_route_marks_only_the_reviewed_original(self):
        first, second = self.item('first'), self.item('second')
        with self.store.tx() as con:
            con.execute('CREATE TABLE dsh_issue_details(item_id TEXT PRIMARY KEY)')
            con.executemany('INSERT INTO dsh_issue_details VALUES(?)', [(first['id'],), (second['id'],)])
        primary = self.store.create_task('Primary fixture', 'Different workspace route')['id']
        self.scope.update(queue=primary, db=str(self.store.db), python=sys.executable,
                          launcher=str(self.root))
        self.scope['supervisor']['task_ids'] = [self.tid]
        self.scope['supervisor']['routes'][self.tid]['item_ids'] = [first['id'], second['id']]
        job = self.claim_help()
        result = self.apply(job, 'route')
        self.assertEqual([first['id']], result['route']['supervisor_item_ids'])
        self.assertTrue(self.store.get_provider_admission(first['id'])['ready'])
        self.assertFalse(self.store.get_provider_admission(second['id'])['ready'])
        import bridge
        restricted = bridge.supervisor_route_scope(self.scope, self.store, self.tid)
        claimed = claim_work(self.store, restricted)
        self.assertEqual(first['id'], claimed['id'])
        self.assertIsNone(claim_work(self.store, restricted))

    def test_verified_uses_actual_independent_validator(self):
        item = self.item()
        observed = self.root / 'actual.json'
        observed.write_text('{"value":17}', encoding='utf-8')
        self.store.set_validator(item['id'], {'type': 'json_file', 'path': str(observed), 'expected': {'value': 17}})
        self.returned(item)
        job = self.claim_help()
        result = self.apply(job, 'verified', evidence=self.evidence())
        self.assertEqual('completed', result['disposition'])
        self.assertEqual('completed', self.current(item['id'])['state'])
        proof = json.loads(self.current(item['id'])['evidence'])
        self.assertTrue(observed.samefile(proof['checks'][0]['source']))

    def test_failed_independent_verification_never_becomes_completion(self):
        item = self.item()
        observed = self.root / 'actual.json'
        observed.write_text('{"value":18}', encoding='utf-8')
        self.store.set_validator(item['id'], {'type': 'json_file', 'path': str(observed), 'expected': {'value': 17}})
        self.returned(item)
        job = self.claim_help()
        with self.assertRaisesRegex(TaskError, 'verification failed'):
            self.apply(job, 'verified', evidence=self.evidence())
        self.assertEqual('needs_verification', self.current(item['id'])['state'])
        self.assertIsNone(self.current(item['id'])['evidence'])

    def test_retry_requires_exact_terminal_and_readback_then_refills_original(self):
        item = self.item()
        attempt, _ = self.returned(item)
        # This fixture already has its real host execution route registered.
        with self.store.tx() as con:
            con.execute('INSERT INTO dsh_provider_routes VALUES(?,?,0)',
                        (self.tid, json.dumps({k: self.scope[k] for k in ('queue', 'workspace', 'project_tag')})))
        job = self.claim_help()
        result = self.apply(job, 'retry', self.retry_details(attempt), self.evidence())
        self.assertEqual('executable', result['disposition'])
        claimed = claim_work(self.store, self.scope)
        self.assertEqual(item['id'], claimed['id'])
        self.assertEqual(2, claimed['attempt'])

    def test_unknown_provider_blocks_retry_even_when_model_claims_success(self):
        item = self.item()
        attempt, _ = self.returned(item, terminal=False)
        job = self.claim_help()
        with self.assertRaisesRegex(TaskError, 'termination is unproven'):
            self.apply(job, 'retry', self.retry_details(attempt), self.evidence())
        self.assertEqual('needs_verification', self.current(item['id'])['state'])
        with self.store.tx() as con:
            self.assertEqual(1, con.execute("SELECT COUNT(*) FROM provider_slots WHERE state<>'released'").fetchone()[0])

    def test_stale_generation_or_revision_cannot_apply_old_decision(self):
        self.item()
        job = self.claim_help()
        self.store.revise_goal(self.tid, 'new-goal', goal='A new requested goal', expected_revision=1)
        with self.assertRaisesRegex(TaskError, 'revision changed'):
            self.apply(job, 'route')
        with self.store.tx() as con:
            self.assertEqual(0, con.execute('SELECT COUNT(*) FROM dsh_provider_routes').fetchone()[0])

    def test_original_change_during_external_observation_is_fenced(self):
        item = self.item()
        attempt, _ = self.returned(item)
        job = self.claim_help()
        original = self.store._resume_terminal_provider
        def concurrent_readback_change(record):
            observation = original(record)
            with self.store.tx() as con:
                con.execute('UPDATE items SET checkpoint=? WHERE id=?', ('{"new_external_receipt":true}', item['id']))
            return observation
        with patch.object(self.store, '_resume_terminal_provider', side_effect=concurrent_readback_change):
            with self.assertRaisesRegex(TaskError, 'changed during'):
                self.apply(job, 'retry', self.retry_details(attempt), self.evidence())
        self.assertEqual('needs_verification', self.current(item['id'])['state'])
        self.assertEqual({'new_external_receipt': True}, json.loads(self.current(item['id'])['checkpoint']))

    def test_supervisor_nonterminal_finish_rolls_back_route_as_one_transaction(self):
        item = self.item()
        job = self.claim_help()
        self.store.observe_supervision(job['id'], job['claim_token'], {
            'type': 'provider_start', 'provider': 'codex', 'request_id': 'fixture-supervisor',
            'process_id': 121212, 'status': 'running'})
        with self.assertRaisesRegex(TaskError, 'termination'):
            self.apply(job, 'route')
        with self.store.tx() as con:
            self.assertEqual(0, con.execute('SELECT COUNT(*) FROM dsh_provider_routes').fetchone()[0])
        self.assertEqual('pending', self.current(item['id'])['state'])

    def test_investigating_retry_preserves_reflection_and_refills_original(self):
        self.require_investigation_adapter()
        item = self.item()
        attempt, _ = self.returned(item, investigating=True)
        self.register_original_route()
        job = self.claim_help()
        details = self.investigating_details(attempt)
        result = self.apply(job, 'retry', details, self.evidence())
        self.assertEqual('executable', result['disposition'])
        self.assertEqual('redispatch', result['item']['investigation']['decision'])
        saved = json.loads(self.current(item['id'])['checkpoint'])['investigation_guidance']
        self.assertEqual(details['reflection'], saved['reflection'])
        self.assertEqual(details['next_hypothesis'], saved['next_hypothesis'])
        self.assertIsNone(self.store.get_investigation(item['id'])['open'])
        claim = claim_work(self.store, self.scope)
        self.assertEqual((item['id'], 2), (claim['id'], claim['attempt']))

    def test_investigating_retry_rejects_ruled_out_path_without_state_rewrite(self):
        self.require_investigation_adapter()
        item = self.item()
        attempt, _ = self.returned(item, investigating=True)
        job = self.claim_help()
        before = self.current(item['id'])
        details = {**self.investigating_details(attempt), 'next_hypothesis': 'Repeated fixture path'}
        with self.assertRaisesRegex(TaskError, 'ruled-out dead end'):
            self.apply(job, 'retry', details, self.evidence())
        self.assertEqual(before, self.current(item['id']))
        self.assertIsNotNone(self.store.get_investigation(item['id'])['open'])
        self.assertEqual('claimed', self.store.get_supervisor_handoff(job['id'])['state'])

    def test_investigating_retry_requires_the_original_reflection_fields(self):
        self.require_investigation_adapter()
        item = self.item()
        attempt, _ = self.returned(item, investigating=True)
        job = self.claim_help()
        details = self.investigating_details(attempt)
        details['reflection'] = {'evidence_analysis': 'Incomplete analysis'}
        with self.assertRaisesRegex(TaskError, 'reflection.root_cause_assessment'):
            self.apply(job, 'retry', details, self.evidence())
        self.assertEqual('investigating', self.current(item['id'])['state'])

    def test_investigation_changed_during_observation_is_fenced(self):
        self.require_investigation_adapter()
        item = self.item()
        attempt, _ = self.returned(item, investigating=True)
        job = self.claim_help()
        observe = self.store._resume_terminal_provider
        def new_evidence(record):
            result = observe(record)
            self.store.record_failure_receipt(item['id'], self.failure_receipt('New failed fixture path'))
            return result
        with patch.object(self.store, '_resume_terminal_provider', side_effect=new_evidence):
            with self.assertRaisesRegex(TaskError, 'investigation changed during'):
                self.apply(job, 'retry', self.investigating_details(attempt), self.evidence())
        self.assertEqual('investigating', self.current(item['id'])['state'])
        self.assertEqual('claimed', self.store.get_supervisor_handoff(job['id'])['state'])

    def test_investigating_retry_still_rejects_an_unknown_executor(self):
        self.require_investigation_adapter()
        item = self.item()
        attempt, _ = self.returned(item, terminal=False, investigating=True)
        job = self.claim_help()
        with self.assertRaisesRegex(TaskError, 'termination is unproven'):
            self.apply(job, 'retry', self.investigating_details(attempt), self.evidence())
        self.assertEqual('investigating', self.current(item['id'])['state'])


if __name__ == '__main__':
    unittest.main()
