"""Recovery launch rejection preserves the original and records no-start proof."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import json
import sqlite3
import sys
from threading import Timer
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'runtime' / 'tests'))
sys.path.insert(0, str(ROOT / 'dsh'))

import bridge
import provider_capacity
from recovery_dispatch import enqueue, status, validate_launch
import test_dsh_recovery_dispatch as fixture


class MemoryAdmissionDeferred(RuntimeError):
    pass


class RecoveryPreflightTests(unittest.TestCase):
    def setUp(self):
        fixture.DshRecoveryDispatchTests.setUp(self)
        # These cases assert admission decisions, not the scheduler polling interval.
        from resident_dispatch import OrdinaryCommands
        submit = OrdinaryCommands._submit

        def wait_for_decision(owner, command, wait):
            return submit(owner, command, wait=max(wait, 5))

        self.enterContext(patch.object(OrdinaryCommands, "_submit", wait_for_decision))
        self.root = self.root.resolve()
        self.binding = self.binding.resolve()
        self.cfg.update(workspace=str(self.root), _binding_file=str(self.binding),
                        yoncode_permission_mode='ASK')
        self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')

    unsafe = fixture.DshRecoveryDispatchTests.unsafe
    current = fixture.DshRecoveryDispatchTests.current
    claim_request = fixture.DshRecoveryDispatchTests.claim_request
    fake_workspace = fixture.DshRecoveryDispatchTests.fake_workspace
    add_competitor = fixture.DshRecoveryDispatchTests.add_competitor

    def submit(self, item):
        return enqueue(self.store, self.task_id, item['id'], 1,
                       'Read the same original and preserve every existing checkpoint',
                       cfg=self.cfg, purpose='verify')

    def test_preflight_and_status_read_while_writer_holds_ledger(self):
        item = self.unsafe()
        self.submit(item)
        claim = self.claim_request()
        with self.store.tx(), patch.object(self.store, 'tx', side_effect=AssertionError('unexpected writer')):
            self.assertEqual('claimed', status(self.store, item['id'])['state'])
            self.assertEqual(claim['_dsh_recovery_request'], validate_launch(self.store, self.cfg, claim))
            self.assertIsNone(self.store._configured_validator(item['id']))

    def test_recovery_launch_waits_for_exclusive_writer_and_rechecks_pause(self):
        import recovery_dispatch

        for pause in (False, True):
            with self.subTest(pause=pause):
                if pause:
                    self.setUp()
                item = self.unsafe()
                self.submit(item)
                claim = self.claim_request()
                writer = sqlite3.connect(self.store.db, check_same_thread=False)
                timer = Timer(3, writer.commit)

                def validate(store, cfg, packet, invocation=None):
                    if invocation is not None and timer.ident is None:
                        # Block the final read, not just BEGIN IMMEDIATE. The two
                        # old poll-sized waits both expired before this commit.
                        writer.execute('BEGIN EXCLUSIVE')
                        if pause:
                            writer.execute('UPDATE tasks SET paused=1 WHERE id=?', (self.task_id,))
                        timer.start()
                    return validate_launch(store, cfg, packet, invocation)

                try:
                    with patch.object(recovery_dispatch, 'validate_launch', side_effect=validate), self.fake_workspace(item) as calls:
                        bridge.run_item(self.store, self.cfg, claim)
                finally:
                    if timer.ident is not None:
                        timer.join()
                    writer.close()
                self.assertIsNotNone(timer.ident)
                self.assertEqual(0 if pause else 1, len(calls))
                detail = self.store.list_attempts(self.task_id)[0]['detail']
                self.assertNotIn('launch_contention', detail)
                self.assertEqual(not pause, detail['provider_invoked'])
                if pause:
                    self.assertIn('paused', detail['error'])

    def test_resident_releases_only_new_execution_seat_after_sdk_preparation_refusal(self):
        from ledger_commands import LedgerCommandExecutor
        from resident_dispatch import OrdinaryCommands
        from routing import register_worker_scope
        scope = register_worker_scope(self.store, self.cfg)
        item = self.unsafe()
        competitor = self.add_competitor()
        self.submit(item)
        owner = OrdinaryCommands(self.store, {self.task_id: (scope['workspace'], scope['project_tag'])},
                                 claim_open=lambda: True, binding=self.cfg)
        scope['_resident_owner'] = SimpleNamespace(normal=owner)
        sdk = SimpleNamespace(NATIVE_LAUNCH_PROTOCOL=1, open_workspace=Mock(side_effect=RuntimeError("relay not ready")))
        with LedgerCommandExecutor(self.store, owner.handlers(), owner_guard=lambda: True) as writer:
            owner.connect(writer)
            claim, _ = owner.claim_recovery(scope)
            with patch.dict(sys.modules, {'yoncode': sdk}):
                bridge.run_item(self.store, scope, claim)
        attempt = self.store.list_attempts(self.task_id)[0]
        sdk.open_workspace.assert_called_once()
        inspected = self.store.inspect_attempt(attempt['id'])
        self.assertEqual('not_started', inspected['certainty'])
        self.assertTrue(inspected['execution_terminal'])
        self.assertEqual('held_recovery_not_started', self.store.recover_item(item['id'])['outcome'])
        self.assertIsNone(self.store.claim(competitor, 'cannot consume prior generation write lock'))
        with self.store.read_snapshot() as con:
            self.assertIsNotNone(con.execute('SELECT released_at FROM provider_slots WHERE request_id=?',
                (attempt['id'],)).fetchone()[0])
            self.assertFalse(con.execute("SELECT 1 FROM ledger_command_receipts WHERE kind='recovery_invoke_boundary'").fetchone())
            policy = con.execute("SELECT recovery_count,next_retry_at FROM item_recovery WHERE item_id=?",
                                 (item['id'],)).fetchone()
            self.assertEqual((0, None), tuple(policy))

    @contextmanager
    def resident(self):
        from ledger_commands import LedgerCommandExecutor
        from resident_dispatch import OrdinaryCommands
        from routing import register_worker_scope
        scope = register_worker_scope(self.store, self.cfg)
        owner = OrdinaryCommands(self.store, {self.task_id: (scope['workspace'], scope['project_tag'])},
                                 claim_open=lambda: True, binding=self.cfg)
        scope['_resident_owner'] = SimpleNamespace(normal=owner)
        with LedgerCommandExecutor(self.store, owner.handlers(), owner_guard=lambda: True) as writer:
            owner.connect(writer)
            yield owner, scope

    def defer_memory(self, scope, claim):
        @contextmanager
        def open_workspace(*_args, **_kwargs):
            raise MemoryAdmissionDeferred('Fixture observes host memory pressure')
            yield
        sdk = SimpleNamespace(NATIVE_LAUNCH_PROTOCOL=1, MemoryAdmissionDeferred=MemoryAdmissionDeferred,
                              open_workspace=open_workspace)
        with patch.dict(sys.modules, {'yoncode': sdk}):
            bridge.run_item(self.store, scope, claim)
        attempt = self.store.list_attempts(self.task_id)[0]
        proof = self.store.inspect_attempt(attempt['id'])['run']
        self.assertEqual(('recorded', 'not_started', 'memory_admission_deferred', False, None),
                         tuple(proof[k] for k in ('attempt_recording', 'status', 'prelaunch_reason',
                                                 'provider_invoked', 'process_id')))
        with self.store.read_snapshot() as con:
            self.assertEqual('released', con.execute('SELECT state FROM provider_slots WHERE request_id=?',
                                                    (attempt['id'],)).fetchone()[0])
            self.assertEqual(0, con.execute('SELECT tool_call_count FROM attempt_evidence WHERE item_id=? '
                                            'AND attempt=?', (claim['id'], claim['attempt'])).fetchone()[0])
        return attempt

    def make_memory_retry_due(self, item):
        with self.store.tx() as con:
            con.execute('UPDATE item_recovery SET next_retry_at=0 WHERE item_id=?', (item['id'],))

    def test_drop_after_claim_defers_before_sdk_spawn_and_recovers_with_original_backoff(self):
        with self.store.tx() as con:
            provider_capacity.set_policy(con, "memory", 10)
        item = self.store.add_item(self.task_id, "memory-race", "Before native launch")
        @contextmanager
        def fake_workspace(*args, before_spawn, **kwargs):
            before_spawn()
            self.fail("Must refuse before the ACP provider process")
            yield
        sdk = SimpleNamespace(open_workspace=fake_workspace, NATIVE_LAUNCH_PROTOCOL=1)
        with self.resident() as (owner, scope), patch("scheduler_pool.probe_memory") as probe:
            probe.return_value = {"available_mb": 3072}
            claim, _ = owner.claim(scope)
            probe.return_value = {"available_mb": 3071}
            with patch.dict(sys.modules, {"yoncode": sdk}):
                bridge.run_item(self.store, scope, claim)
            detail = self.store.list_attempts(self.task_id)[0]["detail"]
            self.assertFalse(detail["provider_invoked"])
            self.assertEqual("memory_admission_deferred", detail["prelaunch_reason"])
            self.assertEqual("pending", self.current(item)["state"])
            self.assertIsNone(owner.claim(scope)[0])
            self.make_memory_retry_due(item)
            self.assertIsNone(owner.claim(scope)[0])
            probe.return_value = {"available_mb": 3072}
            self.assertEqual(2, owner.claim(scope)[0]["attempt"])

    def test_memory_verify_request_keeps_its_identity_until_memory_recovers(self):
        item = self.unsafe()
        self.submit(item)
        with self.store.tx() as con:
            provider_capacity.set_policy(con, "memory", 10)
        with self.resident() as (owner, scope), patch("scheduler_pool.probe_memory") as probe:
            probe.return_value = {"available_mb": 3071}
            request = status(self.store, item["id"])
            self.assertIsNone(owner.claim_recovery(scope)[0])
            self.assertEqual(request["id"], status(self.store, item["id"])["id"])
            probe.return_value = {"available_mb": 3072}
            claim, _ = owner.claim_recovery(scope)
            self.assertEqual(item["id"], claim["id"])
            self.assertEqual(2, claim["attempt"])

    def test_new_ordinary_launch_defers_with_bounded_native_backoff(self):
        item = self.store.add_item(self.task_id, 'memory-original', 'Synthetic first ordinary attempt')
        with self.resident() as (owner, scope):
            for generation, delay in ((1, 30), (2, 60), (3, None)):
                claim, _ = owner.claim(scope)
                self.assertEqual((item['id'], generation), (claim['id'], claim['attempt']))
                before = time.time()
                self.defer_memory(scope, claim)
                current = self.current(item)
                with self.store.read_snapshot() as con:
                    policy = con.execute('SELECT * FROM item_recovery WHERE item_id=?', (item['id'],)).fetchone()
                if delay is None:
                    self.assertEqual('needs_verification', current['state'])
                    self.assertEqual(2, policy['recovery_count'])
                    self.assertIsNone(owner.claim(scope)[0])
                else:
                    self.assertEqual('pending', current['state'])
                    self.assertEqual(generation, policy['recovery_count'])
                    self.assertGreaterEqual(policy['next_retry_at'], before + delay)
                    self.assertLessEqual(policy['next_retry_at'], time.time() + delay)
                    self.assertIsNone(owner.claim(scope)[0])
                    self.make_memory_retry_due(item)

    def test_approved_verify_resumes_same_original_after_backoff_and_pause(self):
        item = self.unsafe()
        checkpoint = self.current(item)['checkpoint']
        self.submit(item)
        with self.resident() as (owner, scope):
            claim, _ = owner.claim_recovery(scope)
            failed = self.defer_memory(scope, claim)
            queued = status(self.store, item['id'])
            self.assertEqual(('queued', 'verify', 2, failed['id'], 'ASK'),
                             tuple(queued[k] for k in ('state', 'purpose', 'expected_attempt',
                                                       'previous_request_id', 'permission_mode')))
            self.assertEqual(('needs_verification', checkpoint),
                             tuple(self.current(item)[k] for k in ('state', 'checkpoint')))
            self.assertIsNone(owner.claim(scope)[0])
            self.assertIsNone(owner.claim_recovery(scope)[0])
            self.make_memory_retry_due(item)
        with self.store.tx() as con:
            con.execute('UPDATE tasks SET paused=1 WHERE id=?', (self.task_id,))
        # A fresh resident uses the persisted same intent without reopening the pause.
        with self.resident() as (owner, scope):
            self.assertIsNone(owner.claim_recovery(scope)[0])
            self.assertEqual(queued, status(self.store, item['id']))
            with self.store.tx() as con:
                con.execute('UPDATE tasks SET paused=0 WHERE id=?', (self.task_id,))
            retry, _ = owner.claim_recovery(scope)
            self.assertEqual((item['id'], 3, checkpoint), (retry['id'], retry['attempt'], retry['checkpoint']))
            facts = retry['recovery_receipt']['facts']
            self.assertEqual([2, 1], [link['generation'] for link in facts['held_recovery_chain']])
            self.assertEqual('verify', retry['_dsh_recovery_request']['purpose'])
            with self.fake_workspace(item, result={'key': item['key'], 'outcome': 'observed',
                                                   'evidence': self.business_evidence}) as calls:
                bridge.run_item(self.store, scope, retry)
            self.assertEqual([(self.root, None, 'ASK')], calls)
            self.assertEqual('needs_verification', self.current(item)['state'])
            self.assertEqual(queued['id'], status(self.store, item['id'])['id'])

    def test_memory_deferral_keeps_direct_command_and_original_session(self):
        item = self.unsafe()
        fixture.DshRecoveryDispatchTests.hud_command(self, item)
        with self.resident() as (owner, scope):
            claim, _ = owner.claim_recovery(scope)
            self.defer_memory(scope, claim)
            queued = status(self.store, item["id"])
            self.assertEqual(("queued", "hud_command"), (queued["state"], queued["purpose"]))
            self.assertIsNone(owner.claim_recovery(scope)[0])
            self.make_memory_retry_due(item)
            retry, _ = owner.claim_recovery(scope)
            with self.fake_workspace(item, provider_id=self.old_provider) as calls:
                bridge.run_item(self.store, scope, retry)
            self.assertEqual([(self.root, self.old_provider, "ASK")], calls)
            self.assertIn("核对原单 A17", self.marker.read_text(encoding="utf-8"))

    def test_memory_deferral_does_not_replay_a_continuation(self):
        from review_gaps import reconcile
        self.store.task_classify(self.task_id, project_tag='SAMPLE-Private')
        target = 'workspace:' + str(self.root)
        self.cfg.update(project_tag='SAMPLE-Private', resident_terminal_recovery=True,
                        idle_review_queues=[self.task_id], sample_return_wake=dict(
                            target_id=target, cursor=str(self.root/'review.cursor'),
                            review_policy=dict(transport='ephemeral')))
        self.binding.write_text(json.dumps(self.cfg), encoding='utf8')
        item = self.unsafe()
        previous_id = self.store.list_attempts(self.task_id)[0]['id']
        proof = dict(self.business_evidence, item_id=item['id'], generation=1, request_id=previous_id)
        queued = enqueue(self.store, self.task_id, item['id'], 1, 'Preserve the earlier effect',
                         cfg=self.cfg, purpose='continue', expected_request_id=previous_id,
                         objective='Finish previous synthetic write', criteria='Inspect that write',
                         evidence=proof)
        with self.resident() as (owner, scope):
            claim, _ = owner.claim_recovery(scope)
            self.defer_memory(scope, claim)
            self.assertIsNone(owner.claim_recovery(scope)[0])
            self.assertIsNone(owner.claim(scope)[0])
        self.assertEqual(queued['id'], status(self.store, item['id'])['id'])
        self.assertEqual('needs_verification', self.current(item)['state'])
        bg = SimpleNamespace(target=target, busy=lambda *_:False)
        with patch('provider_capacity.memory_mode',return_value=True), patch(
                'provider_capacity.can_reserve',return_value=True):
            request, reason = reconcile(self.store.db,self.binding,self.cfg,bg)
            self.assertIsNotNone(request,reason)
            self.assertIsNone(reconcile(self.store.db,self.binding,self.cfg,bg)[0])
        current = status(self.store, item['id'])
        self.assertEqual(('verify',2), (current['purpose'],current['expected_attempt']))
        self.assertNotEqual(queued['id'],current['id'])

    def test_memory_deferral_does_not_requeue_ordinary_with_a_prior_invocation(self):
        item = self.unsafe()
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='pending' WHERE id=?", (item['id'],))
        with self.resident() as (owner, scope):
            claim, _ = owner.claim(scope)
            self.assertEqual(2, claim['attempt'])
            self.defer_memory(scope, claim)
            self.assertIsNone(owner.claim(scope)[0])
        self.assertEqual('needs_verification', self.current(item)['state'])

    def test_recovery_invocation_commits_on_existing_owner_only(self):
        from ledger_commands import LedgerCommandExecutor
        from resident_dispatch import OrdinaryCommands
        from routing import register_worker_scope
        scope = register_worker_scope(self.store, self.cfg)
        # Two copies (reviewed and live) exceed the 256 KiB command envelope.
        self.business = {**self.business, "history": "原" * 50000}
        item = self.unsafe()
        self.submit(item)
        owner = OrdinaryCommands(self.store, {self.task_id: (scope['workspace'],scope['project_tag'])},
                                 claim_open=lambda: True, binding=self.cfg)
        scope['_resident_owner'] = SimpleNamespace(normal=owner)
        with LedgerCommandExecutor(self.store, owner.handlers(), owner_guard=lambda: True) as writer:
            owner.connect(writer)
            with patch.object(self.store, 'tx', side_effect=AssertionError('bypassed resident writer')):
                claim, waiting = owner.claim_recovery(scope)
                self.assertIsNone(waiting)
                self.assertIsNotNone(claim, status(self.store, item['id']))
            attempt = owner.attempt_start(claim)
            event = dict(request_id=attempt['id'], generation=claim['attempt'], item_id=item['id'],
                         provider='yoncode', launch_stage='invoke_committed', provider_invoked=True)
            with patch.object(self.store, 'tx', side_effect=AssertionError('bypassed resident writer')):
                self.assertEqual('committed', owner.heartbeat(claim, attempt['id'])(wait=1).status)
                owner.record_event(claim, attempt['id'], {**event, 'status':'preparing',
                    'launch_stage':'preparing', 'provider_invoked':False})
                validate_launch(self.store, scope, claim, event)
                with self.assertRaisesRegex(ValueError, 'rejected'):
                    validate_launch(self.store, scope, claim, event)
        with self.store.read_snapshot() as con:
            receipt = con.execute("SELECT result FROM ledger_command_receipts WHERE kind='recovery_invoke_boundary'").fetchone()
            self.assertEqual(attempt['id'], json.loads(receipt[0])['request_id'])
            row = con.execute('SELECT detail FROM attempts WHERE id=?', (attempt['id'],)).fetchone()
            self.assertTrue(json.loads(row[0])['provider_invoked'])

    def test_resident_recovery_returns_to_same_original_and_preserves_late_refusal(self):
        from ledger_commands import LedgerCommandExecutor
        from resident_dispatch import OrdinaryCommands
        from routing import register_worker_scope
        scope = register_worker_scope(self.store, self.cfg)
        item = self.unsafe()
        self.submit(item)
        owner = OrdinaryCommands(self.store, {self.task_id: (scope['workspace'], scope['project_tag'])},
                                 claim_open=lambda: True, binding=self.cfg)
        scope['_resident_owner'] = SimpleNamespace(normal=owner)
        with LedgerCommandExecutor(self.store, owner.handlers(), owner_guard=lambda: True) as writer:
            owner.connect(writer)
            claim, _ = owner.claim_recovery(scope)
            self.assertEqual(2, claim['attempt'])
            with self.fake_workspace(item, result={'key': item['key'], 'outcome': 'observed',
                                                   'evidence': self.business_evidence}) as calls:
                bridge.run_item(self.store, scope, claim)
            self.assertEqual(1, len(calls))
            current = self.current(item)
            self.assertEqual('needs_verification', current['state'])
            self.assertIn('receipt', current['checkpoint'], current['checkpoint'].get('error') or current['checkpoint'].get('receipt_error'))
            self.assertEqual(item['id'], current['checkpoint']['receipt']['assignment_id'])
            with self.store.read_snapshot() as con:
                kinds = {r[0] for r in con.execute("SELECT kind FROM ledger_command_receipts")}
                self.assertTrue({'recovery_claim','recovery_invoke_boundary','normal_checkpoint',
                    'normal_attempt_abandon','normal_attempt_finish'} <= kinds, kinds)
            enqueue(self.store, self.task_id, item['id'], 2, 'Verify the same original again',
                    cfg=self.cfg, purpose='verify')
            with self.store.tx() as con:
                con.execute("INSERT INTO dsh_member_reviews VALUES(?,?,1,'accept','','reviewer',0,1)",
                            ('test-review', item['id']))
            self.assertIsNone(owner.claim_recovery(scope)[0])
            self.assertEqual('rejected', status(self.store, item['id'])['state'])
            self.assertEqual((2,'needs_verification'), (self.current(item)['attempt'], self.current(item)['state']))

    def test_planned_primary_skips_packets_whose_originals_were_accepted(self):
        from ledger_commands import LedgerCommandExecutor
        from resident_dispatch import OrdinaryCommands
        from routing import register_worker_scope
        source = self.store.create_task('Originals', 'Existing member deliveries')['id']
        packets = []
        items = []
        for key in ('accepted', 'open'):
            original = self.store.add_item(source, key, key)
            packets.append({'reference':key, 'covers':[key]})
            items.append(self.store.add_item(self.task_id, key, key, payload={
                'batch':'live-batch', 'source_task':source, 'covers':[key]}))
            if key == 'accepted':
                with self.store.tx() as con:
                    con.execute("INSERT INTO dsh_member_reviews VALUES(?,?,1,'accept','','member',0,1)",
                                ('member-review', original['id']))
        plan = self.root / 'dispatch.json'
        plan.write_text(json.dumps({'batch':'live-batch','task':source,'packets':packets}), encoding='utf8')
        self.cfg['dispatch_plan'] = str(plan)
        self.binding.write_text(json.dumps(self.cfg), encoding='utf8')
        scope = register_worker_scope(self.store, self.cfg)
        owner = OrdinaryCommands(self.store, {self.task_id:(scope['workspace'],scope['project_tag'])},
                                 claim_open=lambda: True, binding=self.cfg)
        with LedgerCommandExecutor(self.store, owner.handlers(), owner_guard=lambda: True) as writer:
            owner.connect(writer)
            with patch.object(self.store, 'tx', side_effect=AssertionError('bypassed resident writer')):
                claim, waiting = owner.claim(scope)
            self.assertIsNone(waiting)
            self.assertEqual(items[1]['id'], claim['id'])
            self.assertEqual('pending', self.current(items[0])['state'])

    def reject_without_provider(self, claim):
        factory = Mock(side_effect=AssertionError('Rejected recovery invoked the provider'))
        with patch.dict(sys.modules, {'yoncode': SimpleNamespace(open_workspace=factory)}):
            bridge.run_item(self.store, self.cfg, claim)
        factory.assert_not_called()
        attempt = self.store.list_attempts(self.task_id)[0]
        inspection = self.store.inspect_attempt(attempt['id'])
        self.assertEqual('not_started', inspection['certainty'])
        self.assertTrue(inspection['execution_terminal'])
        self.assertFalse(inspection['retryable'])
        self.assertEqual('not_started', inspection['run']['status'])
        self.assertIsNone(inspection['run']['process_id'])
        self.assertIsNone(inspection['run']['provider_session_id'])
        self.assertIsNone(inspection['run']['returncode'])
        self.assertEqual((claim['id'], claim['attempt'], attempt['id']),
                         (inspection['run']['item_id'], inspection['run']['generation'],
                          inspection['run']['request_id']))
        self.assertEqual(claim['_dsh_recovery_request']['previous_request_id'],
                         inspection['run']['previous_request_id'])
        self.assertEqual(claim['_dsh_recovery_request']['previous_generation'],
                         inspection['run']['previous_generation'])
        self.assertEqual(claim['_dsh_recovery_request']['id'],
                         inspection['run']['recovery_request_id'])
        with self.store.tx() as con:
            self.assertEqual(0, provider_capacity.status(con)['occupied'])
            slot = con.execute('SELECT state FROM provider_slots WHERE request_id=?',
                               (attempt['id'],)).fetchone()
            self.assertEqual('released', slot['state'])
        return inspection

    def test_tagged_primary_load_matches_review_scope_and_dispatches_original(self):
        self.store.task_classify(self.task_id, project_tag='SAMPLE-Private')
        self.assertNotIn('project_tag', json.loads(self.binding.read_text(encoding='utf-8')))
        item = self.unsafe()
        with patch.object(bridge, 'launch') as launch:
            queued = bridge.call(str(self.binding), 'toolkit', {
                'workspace': str(self.root), 'review': {
                    'key': item['key'], 'decision': 'resume', 'expected_attempt': 1,
                    'note': 'Read the primary project original without repeating its prior work'}})
            launch.assert_not_called()
        cfg, loaded_store = bridge.load(str(self.binding))
        self.assertEqual('SAMPLE-Private', cfg['project_tag'])
        captured = []
        with patch.object(bridge, 'start_claimed_turn',
                          side_effect=lambda store, scope, claim: captured.append((scope, claim)) or True):
            self.assertTrue(bridge.dispatch_next(loaded_store, cfg))
        self.assertEqual(1, len(captured))
        scope, claim = captured[0]
        self.assertEqual(item['id'], claim['id'])
        self.assertEqual('SAMPLE-Private', scope['project_tag'])
        self.assertEqual(queued['recovery']['id'], claim['_dsh_recovery_request']['id'])
        with self.fake_workspace(item) as calls:
            bridge.run_item(loaded_store, scope, claim)
        self.assertEqual([(self.root, None, 'ASK')], calls)
        self.assertEqual(('needs_verification', 2),
                         (self.current(item)['state'], self.current(item)['attempt']))
        self.assertEqual('claimed', status(loaded_store, item['id'])['state'])

    def test_newer_durable_checkpoint_survives_rejected_launch_cleanup(self):
        item = self.unsafe()
        competitor = self.add_competitor()
        self.submit(item)
        claim = self.claim_request()
        newer = {**self.current(item)['checkpoint'], 'document_pk': 'newer-reviewed-original',
                 'latest_observation': {'template_revision': 'r8', 'saved': False}}
        self.store.checkpoint(item['id'], claim['claim_token'], newer)
        inspection = self.reject_without_provider(claim)
        self.assertIn('checkpoint changed', inspection['run']['error'])
        self.assertEqual(newer, self.current(item)['checkpoint'])
        self.assertEqual('needs_verification', self.current(item)['state'])
        self.assertIsNone(self.store.claim(competitor, 'must keep the original unknown-effect lock'))

    def test_policy_rejection_has_durable_no_start_proof_and_frees_capacity(self):
        item = self.unsafe()
        competitor = self.add_competitor()
        before = self.current(item)['checkpoint']
        self.submit(item)
        claim = self.claim_request()
        binding = json.loads(self.binding.read_text(encoding='utf-8'))
        binding['yoncode_permission_mode'] = 'PLAN'
        self.binding.write_text(json.dumps(binding), encoding='utf-8')
        inspection = self.reject_without_provider(claim)
        self.assertIn('execution_policy_changed', inspection['run']['error'])
        self.assertEqual(before, self.current(item)['checkpoint'])
        self.assertEqual('needs_verification', self.current(item)['state'])
        self.assertIsNone(self.store.claim(competitor, 'no-start does not settle previous effects'))

    def test_changed_packet_checkpoint_cannot_overwrite_durable_original(self):
        item = self.unsafe()
        before = self.current(item)['checkpoint']
        self.submit(item)
        claim = self.claim_request()
        claim['checkpoint']['document_pk'] = 'unreviewed-other-object'
        inspection = self.reject_without_provider(claim)
        self.assertIn('packet checkpoint', inspection['run']['error'])
        self.assertEqual(before, self.current(item)['checkpoint'])
        self.assertEqual('needs_verification', self.current(item)['state'])


if __name__ == '__main__':
    unittest.main()
