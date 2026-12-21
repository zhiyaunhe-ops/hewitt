"""A host cutover proves physical exit, never a native result or permission to write."""
import json
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'runtime'), str(ROOT / 'dsh')]
import test_dsh_recovery_unstarted as fixture
from ledger_commands import LedgerCommandExecutor
from recovery_dispatch import enqueue, validate_launch
from resident_dispatch import OrdinaryCommands
from routing import register_worker_scope
from runtime import TaskError


class PhysicalExitTests(unittest.TestCase):
    setUp = fixture.UnstartedRecoveryTests.setUp
    claim_request = fixture.UnstartedRecoveryTests.claim_request
    change_policy = fixture.UnstartedRecoveryTests.change_policy
    current = fixture.UnstartedRecoveryTests.current
    fail_launch = fixture.UnstartedRecoveryTests.fail_launch
    submit = fixture.UnstartedRecoveryTests.submit

    def original(self, *, labels=True):
        s = self.store
        item = s.add_item(self.task_id, 'read', 'Verify existing object')
        if labels:
            s.set_resources(item['id'], ['fixture:object'])
        claim = s.claim(self.task_id, 'old DSH / YonCode', session_id='old-runtime')
        attempt = s.attempt_start(item['id'], claim['claim_token'], 'yoncode')
        self.rid = attempt['id']
        self.directory = self.root / self.rid
        self.directory.mkdir()
        run = dict(request_id=self.rid, item_id=item['id'], generation=1,
                   provider='yoncode', provider_session_id=None, process_id=None, returncode=None,
                   status='unknown', finished_at=None, launch_stage='invoke_committed',
                   provider_invoked=True, artifact_dir=str(self.directory))
        (self.directory / 'run.json').write_text(json.dumps(run), encoding='utf8')
        s.attempt_event(self.rid, run)
        s.attempt_finish(self.rid, 'unknown', run)
        s.abandon(item['id'], claim['claim_token'], 'Prior write unknown')
        with s.tx() as con:
            returned = con.execute("SELECT at FROM events WHERE item_id=? AND action='provider_finished'",
                                   (item['id'],)).fetchone()[0]
            start = con.execute('SELECT started FROM attempts WHERE id=?', (self.rid,)).fetchone()[0]
            proof = dict(status='past_local_executor_boundary', request_id=self.rid, generation=1,
                         original_started=start, adapter_returned=returned, successor_confirmed=time.time(),
                         possible_survivors=0, snapshot_live_native=2, business_effects='unknown')
            con.execute("UPDATE provider_slots SET state='released',released_at=?,terminal_detail=? WHERE request_id=?",
                        (time.time(), json.dumps(proof, indent=1), self.rid))
            s.event(con, self.task_id, item['id'], 'historical_local_executor_fenced', proof)
        return item

    def test_resident_claim_and_invoke_keep_business_and_native_outcome_unknown(self):
        item = self.original(labels=False)
        inspect = self.store.inspect_attempt(self.rid)
        self.assertFalse(inspect['execution_terminal'])
        self.assertEqual('host_process_census', inspect['local_executor_exit']['basis'])
        with self.assertRaisesRegex(TaskError, 'termination is unproven'):
            self.store.resume_item(item['id'], 'DSH / YonCode', 'continue', 1)
        with self.assertRaisesRegex(TaskError, 'termination is unproven'):
            with self.store.read_snapshot() as con:
                attempt = self.store.row(con, 'attempts', self.rid)
            self.store._review_execution(attempt, 'continue')
        scope = register_worker_scope(self.store, self.cfg)
        self.submit(item, 1)
        owner = OrdinaryCommands(self.store, {self.task_id:(scope['workspace'],scope['project_tag'])},
                                 claim_open=lambda: True, binding=self.cfg)
        scope['_resident_owner'] = SimpleNamespace(normal=owner)
        with LedgerCommandExecutor(self.store, owner.handlers(), owner_guard=lambda: True) as writer:
            owner.connect(writer)
            claim, _ = owner.claim_recovery(scope)
            self.assertEqual((item['id'], 2), (claim['id'], claim['attempt']))
            attempt = owner.attempt_start(claim)
            event = dict(request_id=attempt['id'], generation=2, item_id=item['id'],
                         provider='yoncode', launch_stage='invoke_committed', provider_invoked=True)
            self.assertEqual('verify', validate_launch(self.store, scope, claim, event)['purpose'])
        self.assertIsNone(self.store.inspect_attempt(self.rid)['run']['returncode'])

    def test_missing_conflicting_or_stale_evidence_stops_verification(self):
        for fault in ('event', 'survivor', 'identity', 'adapter', 'result'):
            with self.subTest(fault=fault):
                if fault != 'event':
                    self.setUp()
                item = self.original()
                with self.store.read_snapshot() as con:
                    attempt = self.store.row(con, 'attempts', self.rid)
                inspection, _ = self.store._review_execution(attempt, 'verify')
                with self.store.tx() as con:
                    if fault == 'event':
                        con.execute("DELETE FROM events WHERE action='historical_local_executor_fenced'")
                    elif fault == 'survivor':
                        con.execute("UPDATE provider_slots SET terminal_detail=json_set(terminal_detail,'$.possible_survivors',1)")
                        con.execute("UPDATE events SET data=json_set(data,'$.possible_survivors',1) WHERE action='historical_local_executor_fenced'")
                    elif fault == 'identity':
                        con.execute('UPDATE provider_execution_identity SET conflict=1 WHERE request_id=?', (self.rid,))
                    elif fault == 'adapter':
                        self.store.event(con, self.task_id, item['id'], 'provider_finished',
                                         {'request_id':self.rid, 'status':'unknown'})
                    else:
                        (self.directory / 'result.json').write_text('{', encoding='utf8')
                    if fault != 'result':
                        with self.assertRaisesRegex(TaskError, 'Host exit evidence changed'):
                            self.store._assert_recovery_chain_current(con, inspection)
                with self.assertRaises(TaskError):
                    self.submit(item, 1)
                self.assertEqual('needs_verification', self.current(item)['state'])

    def test_proven_unstarted_verification_retains_the_original_effect(self):
        item = self.original()
        self.fail_launch(item, 2)
        with self.assertRaisesRegex(TaskError, 'termination is unproven'):
            self.store.resume_item(item['id'], 'DSH / YonCode', 'continue', 2)
        self.submit(item, 2)
        claim = self.claim_request()
        self.assertEqual(3, claim['attempt'])
        self.assertEqual('verify', validate_launch(self.store, self.cfg, claim)['purpose'])
