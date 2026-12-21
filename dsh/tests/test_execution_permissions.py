"""Execution policy is inherited across native routes without extra user approval."""
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import json
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'runtime' / 'tests'))
sys.path.insert(0, str(ROOT / 'dsh'))

import test_dsh_recovery_dispatch as fixture
import bridge
import provider_capacity
from execution_policy import execution_permission, route_policy_gate
from workspace_tool import TOOL, unpack
from routing import resolve_scope
from runtime import TaskError
from workbench import Workbench
from work_handoff import WITHIN_ASSIGNMENT


class ExecutionPermissionsTests(unittest.TestCase):
    def setUp(self):
        fixture.DshRecoveryDispatchTests.setUp(self)
        self.binding = self.binding.resolve()
        self.cfg.update(workspace=str(self.root), launcher=str(self.root))
        self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')

    current = fixture.DshRecoveryDispatchTests.current
    fake_workspace = fixture.DshRecoveryDispatchTests.fake_workspace
    unsafe = fixture.DshRecoveryDispatchTests.unsafe
    queue = fixture.DshRecoveryDispatchTests.queue
    claim_request = fixture.DshRecoveryDispatchTests.claim_request

    def bound_config(self, mode=None):
        if mode is not None:
            self.cfg['yoncode_permission_mode'] = mode
        self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')
        self.cfg['_binding_file'] = str(self.binding.resolve())
        return self.cfg

    def original(self):
        view = Workbench(self.store).act('create', {
            'title': 'Authorized UAT approver change',
            'goal': 'Replace the approver on the identified SAMPLE UAT test flow and verify it',
        })
        task = view['task']['id']
        self.store.configure_task(task, enabled=False)
        item, = self.store.get_task(task)['items']
        return item

    def submit(self, item):
        return bridge.call(str(self.binding), 'toolkit', {
            'workspace': str(self.root),
            'one_shot': {
                'operation': 'submit', 'item_id': item['id'],
                'request_key': 'explicit-' + item['id'], 'provider': 'yoncode',
                'expected_generation': item['attempt'],
                'objective': 'In the identified SAMPLE UAT test flow, replace the approver and publish the test configuration',
                'criteria': 'Read the same test flow back and verify the selected approver',
            },
        })

    def collect_claim(self):
        captured = []
        with patch.object(bridge, 'start_claimed_turn', side_effect=lambda store, scope, item: captured.append((scope, item)) or True):
            self.assertTrue(bridge.dispatch_one_shot(self.cfg, self.store))
        return captured[0]

    def test_explicit_original_uses_existing_full_mode_without_a_per_item_permit(self):
        self.bound_config()
        original = self.original()
        queued = self.submit(original)
        self.assertEqual('BYPASS_PERMISSIONS', queued['route']['permission_mode'])
        self.assertNotIn('operator_one_shot_permits', self.cfg)
        scope, claim = self.collect_claim()
        with self.fake_workspace(original) as calls:
            bridge.run_item(self.store, scope, claim)
        self.assertEqual([(self.root, None, 'BYPASS_PERMISSIONS')], calls)
        prompt = self.marker.read_text(encoding='utf-8')
        self.assertIn('replace the approver and publish the test configuration', prompt)
        self.assertNotIn('Do not modify files', prompt)
        self.assertNotIn('Do not use Computer Use', prompt)
        self.assertNotIn('One explicitly authorized, read-only', prompt)
        self.assertIn('Do not change production', prompt)
        self.assertIn('host or tool still enforces confirmation', prompt)
        current = self.current(original)
        self.assertEqual('needs_verification', current['state'])
        self.assertFalse(self.store.get_task(original['task_id'])['automation']['enabled'])
        self.assertEqual(1, current['attempt'])
        latest = self.store.list_attempts(original['task_id'])[0]
        self.assertEqual('BYPASS_PERMISSIONS', latest['detail']['permission_mode'])

    def test_retired_operator_permit_registry_is_not_consulted_for_new_submission(self):
        # Old deployments may still contain a stale registry. New requests
        # must not depend on an entry, approval token or expiry in that file.
        self.cfg['operator_one_shot_permits'] = {
            'unrelated-expired-permit': {'permission_mode': 'PLAN', 'expires_at': 1},
        }
        self.bound_config()
        original = self.original()
        queued = self.submit(original)
        self.assertEqual('BYPASS_PERMISSIONS', queued['route']['permission_mode'])
        scope, claim = self.collect_claim()
        self.assertEqual(0, claim['_one_shot_intent']['authorization_expires'])
        with self.fake_workspace(original) as calls:
            bridge.run_item(self.store, scope, claim)
        self.assertEqual([(self.root, None, 'BYPASS_PERMISSIONS')], calls)
        self.assertEqual('needs_verification', self.current(original)['state'])

    def test_explicit_ask_setting_is_preserved_for_one_shot_and_secondary_routes(self):
        self.bound_config('ASK')
        original = self.original()
        queued = self.submit(original)
        self.assertEqual('ASK', queued['route']['permission_mode'])
        scope, claim = self.collect_claim()
        with self.fake_workspace(original) as calls:
            bridge.run_item(self.store, scope, claim)
        self.assertEqual('ASK', calls[0][2])
        second = self.root / 'secondary'
        second.mkdir()
        secondary = resolve_scope(self.store, self.cfg, {'workspace': str(second)}, create=True)
        inherited = bridge.inherited_execution_scope(self.cfg, secondary)
        self.assertEqual('ASK', execution_permission(inherited))
        for primary_only in ('dispatch_plan', 'publisher', 'oracle_receipts'):
            self.assertNotIn(primary_only, inherited)

    def test_one_shot_receives_bounded_host_knowledge_and_retains_ask(self):
        manifest = self.root / "knowledge.json"
        manifest.write_text(json.dumps({"sources": [
            {"id": f"handbook-{n}", "kind": "handbook", "locator": f"local://fixture-entry-{n}",
             "query_hint": "Read the confirmed example when it helps", "modules": ["all"]}
            for n in range(5)
        ]}), encoding="utf-8")
        self.cfg["knowledge_sources"] = str(manifest)
        self.bound_config("ASK")
        item = self.original()
        self.submit(item)
        scope, claim = self.collect_claim()
        with self.fake_workspace(item) as calls:
            bridge.run_item(self.store, scope, claim)
        prompt = self.marker.read_text(encoding="utf-8")
        self.assertEqual("ASK", calls[0][2])
        self.assertIn("handbook-0 (local://fixture-entry-0)", prompt)
        self.assertIn("handbook-2 (local://fixture-entry-2)", prompt)
        self.assertNotIn("local://fixture-entry-3", prompt)
        self.assertNotIn("local://fixture-entry-4", prompt)
        self.assertIn("do not substitute a different identity", prompt)
        self.assertIn("do not fabricate approval or change modes", prompt)
        self.assertIn("toolkit.return.v1", prompt)

    def test_tool_schema_has_no_task_authorization_parameter(self):
        props = TOOL['inputSchema']['properties']['one_shot']['properties']
        self.assertNotIn('authorization', props)
        request = {'workspace': str(self.root), 'one_shot': {
            'operation': 'submit', 'item_id': 'original',
        }}
        action, args = unpack(request)
        self.assertEqual('one_shot', action)
        self.assertNotIn('authorization', args)
        # Old direct callers may still replay their audit reference; it does
        # not establish new authority and isn't part of the exposed schema.
        request['one_shot']['authorization'] = 'historic-reference'
        self.assertEqual('historic-reference', unpack(request)[1]['authorization'])
        request['one_shot']['permission_mode'] = 'PLAN'
        with self.assertRaisesRegex(ValueError, 'unexpected'):
            unpack(request)

    def test_isolated_candidate_assignment_uses_normal_managed_executor(self):
        self.bound_config('ASK')
        isolated = self.root / 'candidate-workspace'
        isolated.mkdir()
        primary = self.store.add_item(self.task_id, 'normal', 'Normal assignment', payload={
            'brief': 'Read one synthetic value', 'criteria': 'Report the observed value',
        })
        with patch.object(bridge, 'launch'):
            candidate = bridge.call(str(self.binding), 'toolkit', {
                'workspace': str(isolated), 'assign': {
                    'key': 'candidate-check', 'title': 'Isolated MCP candidate check',
                    'brief': 'Check the configured candidate tool without writing business data',
                    'criteria': 'Report the actual tool result',
                },
            })
        captured = []
        with patch.object(bridge, 'start_claimed_turn',
                          side_effect=lambda store, scope, item: captured.append((scope, item)) or True):
            self.assertTrue(bridge.dispatch_next(self.store, self.cfg))
            self.assertTrue(bridge.dispatch_workspaces(self.cfg, self.store))
        self.assertEqual([primary['id'], candidate['id']], [item['id'] for _, item in captured])
        with self.store.tx() as con:
            self.assertEqual(2, provider_capacity.status(con)['occupied'])
        for (scope, item), workspace in zip(captured, (self.root, isolated)):
            with self.fake_workspace(item, provider_id=str(uuid4())) as calls:
                bridge.run_item(self.store, scope, item)
            self.assertEqual([(workspace, None, 'ASK')], calls)
            self.assertEqual('needs_verification', self.current(item)['state'])
            attempt = self.store.list_attempts(item['task_id'])[0]
            self.assertEqual('ASK', attempt['detail']['permission_mode'])
        with self.store.tx() as con:
            self.assertEqual(0, provider_capacity.status(con)['occupied'])

    def test_normal_dispatch_respects_configured_plan_mode(self):
        self.bound_config('PLAN')
        original = self.store.add_item(self.task_id, 'read', 'Inspect UAT evidence', payload={
            'brief': 'Read the current UAT test configuration', 'criteria': 'Report the current binding',
        })
        claim = self.store.claim(self.task_id, 'DSH / YonCode', item_key=original['key'])
        with self.fake_workspace(original) as calls:
            bridge.run_item(self.store, self.cfg, claim)
        self.assertEqual('PLAN', calls[0][2])
        self.assertIn('configured PLAN mode is read-only', self.marker.read_text(encoding='utf-8'))

    def test_policy_change_after_claim_does_not_silently_escalate_or_start_provider(self):
        self.bound_config('PLAN')
        original = self.original()
        self.submit(original)
        scope, claim = self.collect_claim()
        self.bound_config('BYPASS_PERMISSIONS')
        with patch.dict(sys.modules, {'yoncode': SimpleNamespace(open_workspace=unittest.mock.Mock())}):
            bridge.run_item(self.store, scope, claim)
            sys.modules['yoncode'].open_workspace.assert_not_called()
        current = self.current(original)
        self.assertIn('execution_policy_changed', current['checkpoint']['error'])
        attempt = self.store.list_attempts(original['task_id'])[0]
        self.assertEqual('not_started', attempt['detail']['status'])
        self.assertIsNone(attempt['detail']['process_id'])

    def test_legacy_recovery_remains_plan_even_when_normal_execution_is_full_permission(self):
        self.bound_config()
        original = self.unsafe()
        from recovery_dispatch import enqueue
        enqueue(self.store, self.task_id, original['id'], 1, 'Legacy read-only recovery')
        claim = self.claim_request()
        with self.fake_workspace(original) as calls:
            bridge.run_item(self.store, self.cfg, claim)
        self.assertEqual('PLAN', calls[0][2])
        self.assertIn('This turn is read-only', self.marker.read_text(encoding='utf-8'))

    def test_current_recovery_preserves_ask_and_verification_scope(self):
        self.bound_config('ASK')
        original = self.unsafe()
        self.queue(original)
        claim = self.claim_request()
        with self.fake_workspace(original) as calls:
            bridge.run_item(self.store, self.cfg, claim)
        self.assertEqual('ASK', calls[0][2])
        prompt = self.marker.read_text(encoding='utf-8')
        self.assertIn('This turn is read-only', prompt)
        self.assertIn('Do not write, submit, rerun', prompt)
        self.assertEqual('needs_verification', self.current(original)['state'])

    def test_host_confirmation_error_is_recorded_without_retry_or_permission_switch(self):
        self.bound_config('ASK')
        original = self.original()
        self.submit(original)
        scope, claim = self.collect_claim()
        calls = []
        @contextmanager
        def factory(path, resume, permission):
            calls.append(permission)
            def turn(prompt, on_update):
                raise RuntimeError('Tool mcp requires confirmation; approval channel unavailable')
            yield SimpleNamespace(id=str(uuid4()), agent=SimpleNamespace(process=None), turn=turn)
        with patch.dict(sys.modules, {'yoncode': SimpleNamespace(open_workspace=factory)}):
            bridge.run_item(self.store, scope, claim)
        self.assertEqual(['ASK'], calls)
        self.assertIn('requires confirmation', self.current(original)['checkpoint']['error'])
        self.assertEqual(1, len(self.store.list_attempts(original['task_id'])))

    def test_invalid_mode_does_not_fall_back_and_child_prompt_has_no_extra_ask_gate(self):
        with self.assertRaisesRegex(TaskError, 'unsupported yoncode_permission_mode'):
            execution_permission({'yoncode_permission_mode': 'invented'})
        self.assertEqual('execution_policy_changed', route_policy_gate({}, {'permission_mode': 'PLAN'}))
        self.assertNotIn('preserves ASK', WITHIN_ASSIGNMENT)
        self.assertIn('never as separate jobs', WITHIN_ASSIGNMENT)
        self.assertIn('do not require a step lease', WITHIN_ASSIGNMENT)
        child_policy = ' '.join(WITHIN_ASSIGNMENT.split())
        self.assertIn("Preserve the parent's configured tool policy and execution budget", child_policy)
        self.assertIn('Do not invent a model alias, add approval requirements, or widen authority', child_policy)
        self.assertIn('configured advanced executor for difficult diagnosis or repair', child_policy)

    def test_heartbeat_start_failure_records_no_launch_and_releases_its_slot(self):
        self.bound_config()
        original = self.original()
        self.submit(original)
        scope, claim = self.collect_claim()
        with patch.object(bridge.threading.Thread, 'start', side_effect=RuntimeError('cannot start heartbeat')), \
                patch.dict(sys.modules, {'yoncode': SimpleNamespace(open_workspace=unittest.mock.Mock())}):
            bridge.run_item(self.store, scope, claim)
            sys.modules['yoncode'].open_workspace.assert_not_called()
        current = self.current(original)
        self.assertEqual('needs_verification', current['state'])
        self.assertEqual('cannot start heartbeat', current['checkpoint']['error'])
        self.assertEqual([], self.store.list_attempts(original['task_id']))
        with self.store.tx() as con:
            self.assertEqual(0, provider_capacity.status(con)['occupied'])
            slot = con.execute('SELECT * FROM provider_slots WHERE item_id=?', (original['id'],)).fetchone()
            self.assertEqual('released', slot['state'])
            self.assertEqual('not_started', json.loads(slot['terminal_detail'])['status'])
        self.assertFalse(bridge.dispatch_one_shot(self.cfg, self.store))

    def test_legacy_owner_reconciles_exact_terminal_capacity_before_dispatch(self):
        class Idle(Exception):
            pass

        self.bound_config()
        original = self.unsafe(status_value='unknown', code=None)
        run = json.loads(self.old_artifact.read_text(encoding='utf-8'))
        run.update(status='finished', returncode=0)
        self.old_artifact.write_text(json.dumps(run), encoding='utf-8')
        ready = self.store.add_item(self.task_id, 'independent', 'Independent authorized assignment')
        with self.store.tx() as con:
            provider_capacity.set_limit(con, 1)
            self.assertEqual(1, provider_capacity.status(con)['occupied'])
        launched, waits = [], []
        def on_idle(since, timeout):
            waits.append(timeout)
            raise Idle
        with patch.object(bridge, 'worker_lock', return_value=nullcontext(True)), \
                patch.object(bridge, 'start_claimed_turn', side_effect=lambda store, scope, claim: launched.append(claim) or True), \
                patch.object(provider_capacity, 'reconcile', wraps=provider_capacity.reconcile) as reconcile, \
                patch('dispatch_health.WakeLatch.wait', side_effect=on_idle):
            with self.assertRaises(Idle):
                bridge.serve_workspaces(self.cfg, self.store)
            reconcile.assert_called_once_with(self.store)
        self.assertEqual(1, len(waits))
        self.assertTrue(0 < waits[0] <= 2)
        self.assertEqual([ready['id']], [claim['id'] for claim in launched])
        self.assertEqual('needs_verification', self.current(original)['state'])
        self.assertEqual(self.business_evidence, self.current(original)['evidence'])
        with self.store.tx() as con:
            old = con.execute('SELECT state FROM provider_slots WHERE item_id=?', (original['id'],)).fetchone()
            self.assertEqual('released', old['state'])
            self.assertEqual(1, provider_capacity.status(con)['occupied'])


if __name__ == '__main__':
    unittest.main()
