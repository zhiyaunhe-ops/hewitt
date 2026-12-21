"""Original task supply across a private historical route; no business endpoints."""
import json
import unittest
from unittest.mock import patch

import test_dsh_recovery_dispatch as fixture
from test_dsh_recovery_dispatch import bridge
from recovery_dispatch import status
from routing import resolve_scope, worker_scope
from runtime import TaskError
from supervisor_actions import _route_locked
from work_handoff import claim_work


class HistoricalTaskSupplyTests(unittest.TestCase):
    setUp = fixture.DshRecoveryDispatchTests.setUp
    unsafe = fixture.DshRecoveryDispatchTests.unsafe
    request = fixture.DshRecoveryDispatchTests.request
    current = fixture.DshRecoveryDispatchTests.current
    fake_workspace = fixture.DshRecoveryDispatchTests.fake_workspace
    wait_for_end = fixture.DshRecoveryDispatchTests.wait_for_end
    add_competitor = fixture.DshRecoveryDispatchTests.add_competitor

    def configure(self, task_id, item_ids):
        self.cfg.update(publisher={'fixture': 'shared primary'},
                        yoncode_permission_mode='ASK',
                        supervisor={'task_ids': [task_id], 'routes': {
                            task_id: {'workspace': str(self.root), 'project_tag': 'PrivateFixture',
                                      'item_ids': item_ids}}})
        self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')

    def test_bound_new_original_defaults_to_dispatch_and_honors_revocation(self):
        from routing import checked_launch
        old = self.task()
        self.cfg['auto_dispatch_new_tasks'] = ['PrivateFixture']
        self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')
        self.store._dispatch_binding = self.binding
        tid = self.task()
        linked = self.store.add_item(tid, 'linked', 'Linked', payload={'source_task': old})
        item = self.store.add_item(tid, 'new', 'Read the fixture')
        startup = dict(self.cfg, _binding_file=str(self.binding))
        with patch.object(bridge, 'start_claimed_turn', return_value=True) as start:
            bridge.dispatch_workspaces(startup, self.store)
            claimed = next(c.args for c in start.call_args_list if c.args[1]['queue'] == tid)
        _, scope, got = claimed
        self.assertEqual(item['id'], got['id'])
        self.assertEqual(0, self.current(linked)['attempt'])
        with self.assertRaises(ValueError):
            bridge.supervisor_route_scope(startup, self.store, old)
        with self.store.read_snapshot() as con:
            checked_launch(con, self.store, scope, got)
            self.cfg.pop('auto_dispatch_new_tasks')
            self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')
            with self.assertRaises(ValueError):
                checked_launch(con, self.store, scope, got)

    def task(self):
        return self.store.create_task('Historical original', 'Complete only approved scope',
                                      project_tag='PrivateFixture')['id']

    def bind(self, item):
        with self.store.tx() as con:
            return _route_locked(self.store, con, item['task_id'], self.cfg,
                                 item=self.store.row(con, 'items', item['id']))

    def queue_original(self, item, **changes):
        with patch.object(bridge, 'launch') as launch:
            result = bridge.call(self.binding, 'review_original', dict(
                original_task_id=item['task_id'], original_item_id=item['id'],
                expected_attempt=1, decision='resume',
                note='Independently read the synthetic object; do not repeat any writes',
            ) | changes)
            launch.assert_not_called()
            return result['recovery']

    def test_exact_historical_supply_uses_original_and_not_publishing_sibling(self):
        tid = self.task()
        sibling, original = [self.store.add_item(tid, k, k) for k in ('sibling', 'original')]
        self.configure(tid, [sibling['id'], original['id']])
        shared = self.cfg | {'board_project_tag': 'PrivateFixture'}
        with self.assertRaisesRegex(TaskError, 'outside the member board'):
            with self.store.tx() as con:
                _route_locked(self.store, con, tid, shared,
                              item=self.store.row(con, 'items', original['id']))
        self.assertEqual([original['id']], self.bind(original)['supervisor_item_ids'])
        with self.assertRaisesRegex(ValueError, 'outside the member board'):
            bridge.supervisor_route_scope(shared, self.store, tid)
        self.assertEqual([original['id']], self.bind(original)['supervisor_item_ids'])
        scope = bridge.supervisor_route_scope(self.cfg, self.store, tid)
        self.assertNotIn('publisher', scope)
        self.assertEqual(tid, scope['queue'])
        self.assertEqual(original['id'], claim_work(self.store, scope)['id'])
        self.assertIsNone(claim_work(self.store, scope))
        self.assertEqual(0, self.current(sibling)['attempt'])

    def test_live_host_grant_supplies_concrete_original_without_a_second_review(self):
        from routing import supply_configured_originals
        tid = self.task()
        payload = {'brief': 'Read the isolated fixture', 'criteria': 'Return fixture evidence'}
        original = self.store.add_item(tid, 'first', 'Existing authorized original', payload=payload)
        unrelated = self.store.add_item(tid, 'unrelated', 'Outside host grant', payload=payload)
        vague = self.store.add_item(tid, 'vague', 'Needs planning')
        startup = dict(self.cfg, _binding_file=str(self.binding))
        self.configure(tid, [original['id'], vague['id']])
        # The binding was updated AFTER the daemon's startup snapshot.
        # No handoff, explicit one-shot or prior route registration is required.
        with self.fake_workspace(original) as launches:
            self.assertTrue(bridge.dispatch_workspaces(startup, self.store))
        # The fixture joins its real dispatch worker on context exit. This is
        # a fresh original (generation 1), not a held recovery (generation 2).
        self.assertEqual('needs_verification', self.current(original)['state'])
        self.assertEqual([(self.root, None, 'ASK')], launches)
        self.assertEqual(1, self.current(original)['attempt'])
        self.assertEqual(0, self.current(unrelated)['attempt'])
        self.assertEqual(0, self.current(vague)['attempt'])
        self.assertEqual([], supply_configured_originals(self.store, startup, tid))
        with self.store.tx() as con:
            events = con.execute("SELECT item_id FROM events WHERE action='dispatch_intake_supplied'").fetchall()
            self.assertEqual([original['id']], [row[0] for row in events])
            self.assertEqual(1, con.execute("SELECT COUNT(*) FROM attempts WHERE item_id=?", (original['id'],)).fetchone()[0])
            self.assertEqual(3, con.execute("SELECT COUNT(*) FROM items WHERE task_id=?", (tid,)).fetchone()[0])

    def test_automatic_supply_keeps_dependency_pause_and_unknown_effect_boundaries(self):
        from routing import supply_configured_originals
        tid = self.task()
        payload = {'brief': 'Read the fixture', 'criteria': 'Return evidence'}
        prerequisite = self.store.add_item(tid, 'prior', 'Unfinished prerequisite')
        dependent = self.store.add_item(tid, 'dependent', 'Depends on prior', payload=payload,
                                        depends_on=[prerequisite['id']])
        unknown = self.unsafe(tid)
        self.configure(tid, [dependent['id'], unknown['id']])
        self.store.pause_task(tid)
        self.assertEqual([], supply_configured_originals(self.store, self.cfg, tid))
        self.store.resume_task(tid)
        self.assertEqual([dependent['id']], supply_configured_originals(self.store, self.cfg, tid))
        scope = bridge.supervisor_route_scope(self.cfg, self.store, tid)
        self.assertIsNone(claim_work(self.store, scope))
        self.assertEqual(0, self.current(dependent)['attempt'])
        self.assertEqual('needs_verification', self.current(unknown)['state'])
        self.assertEqual(1, self.current(unknown)['attempt'])

    def test_reviewed_pending_original_waits_for_its_real_prerequisite(self):
        tid = self.task()
        prerequisite = self.store.add_item(tid, 'prerequisite', 'Prepare prior evidence')
        original = self.store.add_item(tid, 'original', 'Use previous evidence',
                                       depends_on=[prerequisite['id']])
        self.configure(tid, [original['id']])
        self.bind(original)
        scope = bridge.supervisor_route_scope(self.cfg, self.store, tid)
        self.assertIsNone(claim_work(self.store, scope))
        self.assertEqual(0, self.current(original)['attempt'])
        existing_owner = self.store.claim(tid, 'existing authorized reviewer',
                                          item_key=prerequisite['key'])
        self.store.complete(prerequisite['id'], existing_owner['claim_token'], {
            'source': 'isolated evidence', 'summary': 'Prerequisite observed',
            'expected': {'done': True}, 'observed': {'done': True},
        })
        self.assertEqual(original['id'], claim_work(self.store, scope)['id'])
        self.assertIsNone(claim_work(self.store, scope))

    def test_auxiliary_followup_and_shared_primary_are_refused(self):
        tid = self.task()
        followup = self.store.add_item(tid, 'diagnostic', 'Diagnostic',
                                       payload={'non_delivery_followup': True})
        self.configure(tid, [followup['id']])
        with self.assertRaisesRegex(TaskError, 'diagnostic follow-up'):
            self.bind(followup)
        plan_step = self.store.add_item(tid, 'step', 'Auxiliary step')
        self.configure(tid, [plan_step['id']])
        with self.store.tx() as con:
            con.execute('INSERT INTO dsh_item_plans VALUES(?,?)', (followup['id'], tid))
        with self.assertRaisesRegex(TaskError, 'auxiliary plan step'):
            self.bind(plan_step)
        primary = self.store.add_item(self.task_id, 'primary', 'Publishing scope')
        self.configure(self.task_id, [primary['id']])
        self.cfg['supervisor']['routes'][self.task_id]['project_tag'] = None
        with self.assertRaisesRegex(TaskError, 'not the primary'):
            self.bind(primary)

    def test_single_writer_rechecks_live_original_permit_for_claim_and_invoke(self):
        from resident_dispatch import OrdinaryCommands
        from types import SimpleNamespace
        tid = self.task()
        first, second = [self.store.add_item(tid, key, key) for key in ('first', 'second')]
        self.configure(tid, [first['id'], second['id']])
        self.bind(first)
        context = dict(self.cfg, _binding_file=str(self.binding))
        owner = OrdinaryCommands(self.store, {tid: (str(self.root), 'PrivateFixture')},
                                 claim_open=lambda: True, binding=context)
        command = SimpleNamespace(task_id=tid, item_id=first['id'])
        with self.store.read_snapshot() as con:
            self.assertTrue(owner._original_allowed(con, command))
            self.assertFalse(owner._original_allowed(con, SimpleNamespace(task_id=tid, item_id=second['id'])))
            self.configure(tid, [second['id']])
            self.assertFalse(owner._original_allowed(con, command))

    def test_workspace_observes_committed_last_claim_after_delayed_ack(self):
        """Real SQLite writer commits before the workspace receives its first reply."""
        from ledger_commands import CommandResult, LedgerCommandExecutor
        from resident_dispatch import OrdinaryCommands
        from types import SimpleNamespace

        for recovery in (False, True):
            with self.subTest(recovery=recovery):
                if recovery:
                    self.setUp()
                tid = self.task()
                item = self.unsafe(tid) if recovery else self.store.add_item(
                    tid, 'last', 'Only pending authorized original')
                self.configure(tid, [item['id']])
                self.bind(item)
                if recovery:
                    self.queue_original(item)
                cfg = {**self.cfg, '_binding_file': str(self.binding)}
                normal = OrdinaryCommands(self.store, {tid: (str(self.root), 'PrivateFixture')},
                                          claim_open=lambda: True, binding=cfg)
                cfg['_resident_owner'] = SimpleNamespace(normal=normal)
                held = []
                native = normal._submit
                kind = 'recovery_claim' if recovery else 'normal_claim'

                def delayed_ack(cmd, wait):
                    result = native(cmd, wait=2)
                    if cmd.kind == kind and result.status == 'committed' and not held:
                        held.append(cmd.operation_id)
                        return CommandResult('pending', cmd.operation_id)
                    return result

                def start(store, exact, claimed):
                    self.assertEqual(tid, exact['queue'])
                    self.assertEqual(item['id'], claimed['id'])
                    normal.attempt_start(claimed)
                    return True

                with LedgerCommandExecutor(self.store, normal.handlers(), owner_guard=lambda: True) as writer:
                    normal.connect(writer)
                    with patch.object(normal, '_submit', side_effect=delayed_ack), \
                         patch.object(bridge, 'start_claimed_turn', side_effect=start) as started:
                        observed = bridge.dispatch_workspaces(cfg, self.store)
                        self.assertEqual('ordinary_exact_operation_pending', observed.reason)
                        started.assert_not_called()
                        self.assertEqual(1, len(held))
                        self.assertEqual({tid}, {entry.command.task_id for entry in normal.pending.values()})
                        with self.store.read_snapshot() as con:
                            self.assertEqual(0, con.execute("SELECT count(*) FROM items WHERE task_id=? AND state='pending'", (tid,)).fetchone()[0])
                            self.assertEqual(('reserved',None), tuple(con.execute(
                                "SELECT state,request_id FROM provider_slots WHERE item_id=? AND state='reserved'",(item['id'],)).fetchone()))
                        self.assertTrue(bridge.dispatch_workspaces(cfg, self.store))
                        self.assertFalse(bridge.dispatch_workspaces(cfg, self.store))
                        started.assert_called_once()
                        self.assertEqual(frozenset(), normal.pending_claim_queues())
                        self.assertEqual(2 if recovery else 1, len(self.store.list_attempts(tid)))

    def test_queued_recovery_only_is_discovered_without_pending_and_runs_on_same_original(self):
        tid = self.task()
        item = self.unsafe(tid)
        self.configure(tid, [item['id']])
        self.bind(item)
        queued = self.queue_original(item)
        self.assertEqual(queued, self.queue_original(item))
        other_task = self.add_competitor()
        before = self.current(item)
        with self.fake_workspace(item) as launches:
            self.assertTrue(bridge.dispatch_workspaces(
                self.cfg | {'_binding_file': str(self.binding)}, self.store))
            returned = self.wait_for_end(item)
        self.assertEqual([(self.root, None, 'ASK')], launches)
        self.assertEqual(('claimed', 2), (self.request(item)['state'], self.request(item)['generation']))
        self.assertEqual(before['evidence'], returned['evidence'])
        self.assertIsNone(self.store.claim(other_task, 'duplicate writer'))
        self.assertFalse(bridge.dispatch_workspaces(self.cfg, self.store))
        self.assertEqual(2, len(self.store.list_attempts(tid)))
        with self.store.tx() as con:
            self.assertEqual(0, con.execute("SELECT count(*) FROM dsh_workspace_queues").fetchone()[0])
            self.assertEqual(1, con.execute("SELECT COUNT(*) FROM events WHERE action='dsh_recovery_claimed'").fetchone()[0])
            self.assertEqual(0, con.execute('SELECT COUNT(*) FROM items WHERE task_id=?', (self.task_id,)).fetchone()[0])

    def test_no_route_unreviewed_paused_or_unknown_terminal_no_request(self):
        tid = self.task()
        item = self.unsafe(tid, status_value='running')
        self.configure(tid, [item['id']])
        with self.assertRaisesRegex(ValueError, 'registered scope'):
            self.queue_original(item)
        self.bind(item)
        with self.assertRaisesRegex(ValueError, 'workspace selectors'):
            self.queue_original(item, workspace=str(self.root))
        self.store.pause_task(tid)
        with self.assertRaisesRegex(ValueError, 'paused'):
            self.queue_original(item)
        self.store.resume_task(tid)
        with self.assertRaisesRegex(TaskError, 'termination is unproven'):
            self.queue_original(item)
        self.assertIsNone(status(self.store, item['id']))
        self.assertEqual(('needs_verification', 1), (self.current(item)['state'], self.current(item)['attempt']))

    def test_revocation_after_enqueue_cannot_launch_sibling_or_fallback(self):
        tid = self.task()
        item = self.unsafe(tid)
        self.configure(tid, [item['id']])
        self.bind(item)
        queued = self.queue_original(item)
        self.configure(tid, [])
        with self.fake_workspace(item) as launches:
            self.assertFalse(bridge.dispatch_workspaces(
                self.cfg | {'_binding_file': str(self.binding)}, self.store))
        self.assertEqual([], launches)
        self.assertEqual(1, self.current(item)['attempt'])
        self.assertEqual('needs_verification', self.current(item)['state'])
        self.assertEqual(queued['id'], self.request(item)['id'])
        self.assertEqual('rejected', self.request(item)['state'])
        self.assertIn('no exact reviewed route', self.request(item)['error'])

    def pending_scope(self, tid, item, siblings=()):
        self.configure(tid, [item['id'], *siblings])
        self.bind(item)
        live = self.cfg | {'_binding_file': str(self.binding)}
        return bridge.inherited_execution_scope(live, bridge.supervisor_route_scope(live, self.store, tid))

    def test_removed_exact_route_never_falls_back_to_overlapping_workspace(self):
        ordinary = resolve_scope(self.store, self.cfg, {'project_tag': 'PrivateFixture'}, create=True)
        tid = ordinary['queue']
        unrelated = self.store.add_item(tid, 'unrelated', 'Must not inherit another authorization')
        original = self.store.add_item(tid, 'original', 'Only selected item')
        scoped = self.pending_scope(tid, original, siblings=(unrelated['id'],))
        self.assertTrue(scoped['_supervisor_route'])
        with self.assertRaisesRegex(ValueError, 'not a workspace route'):
            resolve_scope(self.store, self.cfg, {'project_tag': 'PrivateFixture'})
        # Remove the current owner entry entirely. Even a stale worker holding
        # the broad workspace scope cannot overwrite/reuse the persisted record.
        self.cfg.pop('supervisor')
        self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'not a workspace route'):
            worker_scope(self.store, self.cfg, tid)
        with self.assertRaisesRegex(ValueError, 'not a workspace route'):
            claim_work(self.store, ordinary | {'_binding_file': str(self.binding)})
        with self.assertRaisesRegex(ValueError, 'No separate host-configured supervisor route'):
            claim_work(self.store, scoped)
        self.assertFalse(bridge.dispatch_workspaces(self.cfg, self.store))
        with self.store.tx() as con:
            registered = json.loads(con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?',
                                                (tid,)).fetchone()['scope'])
        self.assertEqual([original['id']], registered['supervisor_item_ids'])
        self.assertEqual([0, 0], [self.current(i)['attempt'] for i in (original, unrelated)])

    def test_valid_pending_route_starts_only_reviewed_original(self):
        tid = self.task()
        sibling = self.store.add_item(tid, 'sibling', 'Untested configuration sibling')
        item = self.store.add_item(tid, 'original', 'Exact pending business scope',
            payload={'brief': 'Use synthetic only', 'criteria': 'No real endpoints'})
        self.pending_scope(tid, item, siblings=(sibling['id'],))
        with self.fake_workspace(item) as launches:
            self.assertTrue(bridge.dispatch_workspaces(
                self.cfg | {'_binding_file': str(self.binding)}, self.store))
        self.assertEqual([(self.root, None, 'ASK')], launches)
        attempt = self.store.list_attempts(tid)[0]
        run = self.store.inspect_attempt(attempt['id'])['run']
        self.assertEqual(item['id'], run['item_id'])
        self.assertIs(True, run['provider_invoked'])
        self.assertEqual(0, self.current(sibling)['attempt'])

    def test_claimed_historical_recovery_stops_before_invocation_after_revocation(self):
        tid = self.task()
        item = self.unsafe(tid)
        scoped = self.pending_scope(tid, item)
        queued = self.queue_original(item)
        claim = claim_work(self.store, scoped)
        self.assertEqual(queued['id'], claim['_dsh_recovery_request']['id'])
        self.add_competitor()
        self.configure(tid, [])
        with self.fake_workspace(item) as launches:
            bridge.run_item(self.store, scoped, claim)
        self.assertEqual([], launches)
        attempt = self.store.list_attempts(tid)[0]
        run = self.store.inspect_attempt(attempt['id'])['run']
        self.assertEqual(2, run['generation'])
        self.assertIs(False, run['provider_invoked'])
        self.assertEqual('needs_verification', self.current(item)['state'])
        self.add_competitor()

    def test_stale_exact_whitelist_cannot_claim_after_live_revocation(self):
        tid = self.task()
        item = self.store.add_item(tid, 'original', 'No revoked admission')
        scoped = self.pending_scope(tid, item)
        self.configure(tid, [])
        self.assertIsNone(claim_work(self.store, scoped))
        self.assertEqual(('pending', 0), (self.current(item)['state'], self.current(item)['attempt']))

    def test_pending_provider_start_rechecks_live_label_whitelist_and_pause(self):
        for change in ('classification', 'board', 'whitelist', 'pause', 'removed', 'workspace'):
            with self.subTest(change=change):
                # Each fixture has its own ledger, immutable original generation
                # and session. No process can see or reach business endpoints.
                if change != 'classification':
                    self.setUp()
                tid = self.task()
                item = self.store.add_item(tid, 'original', 'Initially authorized',
                    payload={'brief': 'Use synthetic only', 'criteria': 'No real endpoints'})
                scoped = self.pending_scope(tid, item)
                claim = claim_work(self.store, scoped)
                if change == 'classification':
                    self.store.task_classify(tid, project_tag='NotTheSameTenant')
                elif change == 'board':
                    self.cfg['board_project_tag'] = 'PrivateFixture'
                elif change == 'whitelist':
                    self.cfg['supervisor']['routes'][tid]['item_ids'] = []
                elif change == 'pause':
                    self.store.pause_task(tid)
                elif change == 'removed':
                    self.cfg.pop('supervisor')
                else:
                    alternate = self.root / 'other'
                    alternate.mkdir()
                    self.cfg['supervisor']['routes'][tid]['workspace'] = str(alternate)
                self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')
                with self.fake_workspace(item) as launches:
                    bridge.run_item(self.store, scoped, claim)
                self.assertEqual([], launches)
                attempts = self.store.list_attempts(tid)
                self.assertEqual(1, len(attempts))
                run = self.store.inspect_attempt(attempts[0]['id'])['run']
                self.assertIs(False, run['provider_invoked'])
                self.assertIsNone(run['process_id'])
                self.assertNotEqual('running', self.current(item)['state'])
