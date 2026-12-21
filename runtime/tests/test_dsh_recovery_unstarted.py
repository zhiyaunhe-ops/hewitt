"""A failed recovery launch must keep protection for earlier unknown effects."""
import json
import sqlite3
import subprocess
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'runtime' / 'tests'))
sys.path.insert(0, str(ROOT / 'dsh'))

import bridge
from recovery_dispatch import enqueue
from runtime import TaskError
import test_dsh_recovery_continuation as fixture


class UnstartedRecoveryTests(unittest.TestCase):
    setUp = fixture.RecoveryContinuationTests.setUp
    unsafe = fixture.RecoveryContinuationTests.unsafe
    current = fixture.RecoveryContinuationTests.current
    request = fixture.RecoveryContinuationTests.request
    claim_request = fixture.RecoveryContinuationTests.claim_request
    fake_workspace = fixture.RecoveryContinuationTests.fake_workspace
    add_competitor = fixture.RecoveryContinuationTests.add_competitor
    change_policy = fixture.RecoveryContinuationTests.change_policy

    def submit(self, item, generation):
        return enqueue(self.store, self.task_id, item['id'], generation,
                       'Read back the same original after the launch prerequisite is corrected',
                       cfg=self.cfg, purpose='verify')

    def fail_launch(self, item, generation):
        self.submit(item, generation - 1)
        claim = self.claim_request()
        self.assertEqual(generation, claim['attempt'])
        self.change_policy('PLAN' if self.cfg['yoncode_permission_mode'] == 'ASK' else 'ASK')
        factory = Mock()
        with patch.dict(sys.modules, {'yoncode': SimpleNamespace(open_workspace=factory)}):
            bridge.run_item(self.store, self.cfg, claim)
        factory.assert_not_called()
        current = self.current(item)
        self.assertEqual(('needs_verification', generation), (current['state'], current['attempt']))
        attempt = self.store.list_attempts(self.task_id)[0]
        self.assertEqual('not_started', attempt['detail']['status'])
        self.assertIsNone(attempt['detail']['process_id'])
        self.assertIsNone(attempt['provider_session_id'])
        return attempt

    def test_true_windows_writer_contention_at_final_validate_and_invoke_commit(self):
        for target in ('first_observation', 'final_commit', 'exhausted', 'changed_policy'):
            with self.subTest(target=target):
                if target != 'first_observation':
                    self.setUp()
                item = self.unsafe()
                competitor = self.add_competitor()
                self.submit(item, 1)
                claim = self.claim_request()
                db = str(self.store.db)
                child_code = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                              "sys.stdin.readline(); c.execute('BEGIN IMMEDIATE'); "
                              "print('held',flush=True); sys.stdin.readline(); c.rollback(); c.close()")
                with subprocess.Popen([sys.executable, '-B', '-c', child_code, db],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
                    import recovery_dispatch
                    real_validate = recovery_dispatch.validate_launch
                    real_resume = self.store._resume_terminal_provider
                    real_connect = sqlite3.connect
                    real_busy = bridge._sqlite_busy
                    calls = {'validation': 0, 'busy': 0}
                    held = False
                    def hold():
                        nonlocal held
                        child.stdin.write('hold\n'); child.stdin.flush()
                        self.assertEqual(child.stdout.readline().strip(), 'held')
                        held = True
                    def release():
                        nonlocal held
                        if held:
                            child.stdin.write('release\n'); child.stdin.flush()
                            child.wait(timeout=5)
                            held = False
                    def connect(path, *args, **kwargs):
                        if held and str(path) == Path(db).resolve().as_uri() + '?mode=rw' and kwargs.get('timeout') == 15:
                            kwargs['timeout'] = .03
                        return real_connect(path, *args, **kwargs)
                    def validate(*args):
                        calls['validation'] += 1
                        if calls['validation'] == 2 and target != 'final_commit':
                            hold()
                        return real_validate(*args)
                    def observe_previous(*args):
                        result = real_resume(*args)
                        if calls['validation'] == 2 and target == 'final_commit' and not calls['busy']:
                            hold()
                        return result
                    def busy(error):
                        yes = real_busy(error)
                        if held and yes:
                            calls['busy'] += 1
                            if target != 'exhausted' or calls['busy'] == 2:
                                release()
                                if target == 'changed_policy':
                                    self.change_policy('PLAN' if self.cfg['yoncode_permission_mode'] == 'ASK' else 'ASK')
                        return yes
                    try:
                        with patch.object(sqlite3, 'connect', side_effect=connect), \
                             patch.object(recovery_dispatch, 'validate_launch', side_effect=validate), \
                             patch.object(self.store, '_resume_terminal_provider', side_effect=observe_previous), \
                             patch.object(bridge, '_sqlite_busy', side_effect=busy), self.fake_workspace(item) as sdk:
                            bridge.run_item(self.store, self.cfg, claim)
                    finally:
                        release()
                        if child.poll() is None:
                            child.stdin.close(); child.wait(timeout=5)
                hit = self.store.list_attempts(self.task_id)[0]['detail']['launch_contention']
                if target in ('exhausted', 'changed_policy'):
                    self.assertEqual([], sdk)
                    self.assertEqual(2 if target == 'exhausted' else 1, len(hit))
                    self.assertEqual('held_recovery_not_started', self.store.recover_item(item['id'])['outcome'])
                else:
                    self.assertEqual(1, len(sdk))
                    self.assertEqual(['recovery_validate_and_commit'], [entry['stage'] for entry in hit])
                self.assertEqual(3, calls['validation'])
                self.assertTrue(all(x['sqlite_error'] == 'SQLITE_BUSY' for x in hit))
                self.assertTrue(all(any(frame.startswith('ledger_connections.py:') and frame.endswith(':write_transaction')
                                        for frame in x['frames']) for x in hit))
                self.assertIsNone(self.store.claim(competitor, 'cannot steal earlier unknown protection'))

    def test_waiting_under_busy_timeout_observes_committed_pause_before_sdk(self):
        item = self.unsafe()
        competitor = self.add_competitor()
        self.submit(item, 1)
        claim = self.claim_request()
        import recovery_dispatch
        validator = recovery_dispatch.validate_launch
        inspect_previous = self.store._resume_terminal_provider
        validations = 0
        child_code = ("import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1]); "
                      "sys.stdin.readline(); c.execute('BEGIN IMMEDIATE'); "
                      "c.execute('UPDATE tasks SET paused=1 WHERE id=?',(sys.argv[2],)); "
                      "print('held',flush=True); time.sleep(.25); c.commit(); c.close()")
        with subprocess.Popen([sys.executable, '-B', '-c', child_code, str(self.store.db), self.task_id],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            def validate(*args):
                nonlocal validations
                validations += 1
                return validator(*args)
            def inspect(*args):
                result = inspect_previous(*args)
                if validations == 2:
                    child.stdin.write('hold\n'); child.stdin.flush()
                    self.assertEqual(child.stdout.readline().strip(), 'held')
                return result
            try:
                with patch.object(recovery_dispatch, 'validate_launch', side_effect=validate), \
                     patch.object(self.store, '_resume_terminal_provider', side_effect=inspect), self.fake_workspace(item) as sdk:
                    bridge.run_item(self.store, self.cfg, claim)
            finally:
                if child.poll() is None:
                    child.stdin.close(); child.wait(timeout=5)
        self.assertEqual([], sdk)
        self.assertEqual(2, validations)
        detail = self.store.list_attempts(self.task_id)[0]['detail']
        self.assertIn('paused or obsolete', detail['error'])
        self.assertNotIn('launch_contention', detail)
        self.assertFalse(detail['provider_invoked'])
        self.assertEqual('prelaunch_no_invoke', detail['launch_stage'])
        self.assertIsNone(self.store.claim(competitor, 'cannot steal old unknown effects'))

    def test_required_artifact_failure_before_atomic_intent_does_not_occupy_slot(self):
        item = self.unsafe()
        competitor = self.add_competitor()
        self.submit(item, 1)
        claim = self.claim_request()
        write = bridge._write_json
        failures = []
        def fail_once(path, metadata):
            if path.name == 'run.json' and metadata.get('launch_stage') == 'invoke_committed' and not failures:
                failures.append(path)
                raise PermissionError('simulated Windows denial before provider launch')
            return write(path, metadata)
        with patch.object(bridge, '_write_json', side_effect=fail_once), self.fake_workspace(item) as sdk:
            bridge.run_item(self.store, self.cfg, claim)
        self.assertEqual(1, len(failures))
        self.assertEqual([], sdk)
        attempt = self.store.list_attempts(self.task_id)[0]
        self.assertFalse(attempt['detail']['provider_invoked'])
        self.assertEqual('prelaunch_no_invoke', attempt['detail']['launch_stage'])
        self.assertEqual('not_started', json.loads(failures[0].read_text(encoding='utf-8'))['status'])
        with self.store.tx() as con:
            slot = con.execute('SELECT e.invocation_possible, s.released_at FROM provider_slots s '
                               'JOIN provider_execution_identity e ON e.request_id=s.request_id WHERE s.request_id=?',
                               (attempt['id'],)).fetchone()
        self.assertEqual(0, slot['invocation_possible'])
        self.assertIsNotNone(slot['released_at'])
        self.assertEqual('held_recovery_not_started', self.store.recover_item(item['id'])['outcome'])
        self.assertIsNone(self.store.claim(competitor, 'cannot steal old unknown effects'))

    def rewrite_run(self, attempt, **changes):
        path = Path(attempt['detail']['artifact_dir']) / 'run.json'
        data = json.loads(path.read_text(encoding='utf-8'))
        data.update(changes)
        path.write_text(json.dumps(data), encoding='utf-8')

    def test_failed_preflight_keeps_older_lock_and_corrected_review_reaches_next_generation(self):
        item = self.unsafe()
        competitor = self.add_competitor()
        previous_checkpoint = self.current(item)['checkpoint']
        attempt = self.fail_launch(item, 2)
        recovered = self.store.recover_item(item['id'])
        self.assertEqual('held_recovery_not_started', recovered['outcome'])
        self.assertEqual('needs_verification', recovered['item']['state'])
        self.assertEqual(previous_checkpoint, recovered['item']['checkpoint'])
        self.assertIsNone(self.store.claim(competitor, 'must not acquire the old uncertain object'))
        self.submit(item, 2)
        claim = self.claim_request()
        self.assertEqual(3, claim['attempt'])
        self.assertEqual(previous_checkpoint, claim['checkpoint'])
        self.assertEqual([2, 1], [link['generation'] for link in claim['recovery_receipt']['facts']['held_recovery_chain']])
        with self.fake_workspace(item) as calls:
            bridge.run_item(self.store, self.cfg, claim)
        self.assertEqual([(self.root, None, self.cfg['yoncode_permission_mode'])], calls)
        self.assertEqual(('needs_verification', 3),
                         (self.current(item)['state'], self.current(item)['attempt']))
        self.assertIsNone(self.store.claim(competitor, 'no business acceptance yet'))
        self.assertEqual(3, len(self.store.list_attempts(self.task_id)))
        self.assertEqual('not_started', self.store.inspect_attempt(attempt['id'])['run']['status'])

    def test_retryable_flag_cannot_release_protection_for_the_older_effect(self):
        item = self.unsafe()
        competitor = self.add_competitor()
        attempt = self.fail_launch(item, 2)
        self.rewrite_run(attempt, retryable=True)
        with self.store.tx() as con:
            detail = dict(attempt['detail'], retryable=True)
            con.execute('UPDATE attempts SET detail=? WHERE id=?', (json.dumps(detail), attempt['id']))
        result = self.store.recover_item(item['id'])
        self.assertEqual('held_recovery_not_started', result['outcome'])
        self.assertEqual(('needs_verification', 2), (result['item']['state'], result['item']['attempt']))
        self.assertIsNone(self.store.claim(competitor, 'retry is not evidence about the old write'))

    def test_repeated_unstarted_reviews_require_a_strict_older_terminated_chain(self):
        item = self.unsafe()
        self.fail_launch(item, 2)
        self.fail_launch(item, 3)
        self.submit(item, 3)
        claim = self.claim_request()
        self.assertEqual(4, claim['attempt'])
        self.assertEqual([3, 2, 1], [link['generation'] for link in claim['recovery_receipt']['facts']['held_recovery_chain']])
        self.assertEqual(self.business, {key: claim['checkpoint'][key] for key in self.business})

    def test_mismatched_or_missing_ancestry_never_releases_the_original(self):
        for corruption in ('previous_request', 'previous_generation', 'process', 'result', 'origin', 'claim'):
            with self.subTest(corruption=corruption):
                if corruption != 'previous_request':
                    self.setUp()
                item = self.unsafe()
                competitor = self.add_competitor()
                attempt = self.fail_launch(item, 2)
                if corruption == 'previous_request':
                    self.rewrite_run(attempt, previous_request_id='unrelated-request')
                elif corruption == 'previous_generation':
                    self.rewrite_run(attempt, previous_generation=2)
                elif corruption == 'process':
                    self.rewrite_run(attempt, process_id=123)
                elif corruption == 'result':
                    (Path(attempt['detail']['artifact_dir']) / 'result.json').write_text('{invalid', encoding='utf-8')
                elif corruption == 'origin':
                    self.old_artifact.write_text(json.dumps({'request_id': 'unrelated-origin'}), encoding='utf-8')
                else:
                    with self.store.tx() as con:
                        con.execute("UPDATE dsh_recovery_dispatch SET state='rejected' WHERE generation=2")
                before = self.current(item)
                with self.assertRaises(TaskError):
                    self.submit(item, 2)
                self.assertEqual(before, self.current(item))
                self.assertIsNone(self.store.claim(competitor, 'cannot take a malformed recovery chain'))
                self.assertEqual('needs_verification', self.store.recover_item(item['id'])['item']['state'])


if __name__ == '__main__':
    unittest.main()
