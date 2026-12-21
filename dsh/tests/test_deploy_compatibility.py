"""The deployment merge retains live business features and explicit one-shot limits."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import json
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'dsh'))
sys.path.insert(0, str(ROOT / 'dsh' / 'tests'))

import test_execution_permissions as fixtures
import bridge
import work_handoff
import provider_capacity
from routing import resolve_scope


class DeploymentCompatibilityTests(unittest.TestCase):
    setUp = fixtures.ExecutionPermissionsTests.setUp
    bound_config = fixtures.ExecutionPermissionsTests.bound_config
    original = fixtures.ExecutionPermissionsTests.original
    submit = fixtures.ExecutionPermissionsTests.submit
    collect_claim = fixtures.ExecutionPermissionsTests.collect_claim
    current = fixtures.ExecutionPermissionsTests.current

    def test_one_shot_records_live_failure_evidence_without_automatic_continuation(self):
        self.cfg.update(max_auto_explore_retries=20, max_receipt_repairs=20,
                        auto_followup_on_unknown_failure=True)
        self.bound_config()
        original = self.original()
        self.submit(original)
        scope, claim = self.collect_claim()
        failure = {
            'format':'toolkit.failure.v1', 'assignment_id':original['id'],
            'failure_level':'path_failure', 'category':'unexplored_path',
            'summary':'Synthetic path needs a new observation', 'raw_error':'fixture missing field',
            'tried':[{'hypothesis':'Fixture field exists', 'action':'Read fixture metadata',
                      'observed':'Field was absent', 'raw_error':'fixture missing field',
                      'evidence':'fixture.json', 'ruled_out':True}],
            'consulted_sources':[],
            'remaining_hypotheses':[{'hypothesis':'Different fixture revision',
                                    'next_action':'Inspect the other revision', 'requires':'none'}],
            'unblock_condition':None, 'continuable':True,
        }
        # Keep the actual local failure.v1 validator in this path.
        self.assertEqual('toolkit.failure.v1', work_handoff.read_receipt(
            json.dumps(failure), original['id'], [original['key']])['format'])
        calls = []

        @contextmanager
        def workspace(path, resume, permission):
            calls.append((path, resume, permission))
            def turn(prompt, on_update):
                on_update({'sessionUpdate':'agent_message_chunk',
                           'content':{'text':json.dumps(failure)}})
                return {'stopReason':'end_turn'}
            yield SimpleNamespace(id=str(uuid4()), turn=turn,
                agent=SimpleNamespace(process=SimpleNamespace(pid=123, poll=lambda:0)))

        with patch.dict(sys.modules, {'yoncode':SimpleNamespace(open_workspace=workspace)}):
            bridge.run_item(self.store, scope, claim)
        self.assertEqual(['BYPASS_PERMISSIONS'], [entry[2] for entry in calls])
        current = self.current(original)
        self.assertEqual('needs_verification', current['state'])
        self.assertEqual(1, current['attempt'])
        self.assertEqual(1, len(current['checkpoint']['attempt_traces']))
        self.assertEqual(1, self.store.exploration_frontier(original['id'])['attempts_recorded'])
        self.assertEqual([], self.store.list_followups(original['id']))
        self.assertFalse(self.store.get_task(original['task_id'])['automation']['enabled'])
        self.assertFalse(bridge.dispatch_one_shot(self.cfg, self.store))
        with self.store.tx() as con:
            self.assertEqual(0, provider_capacity.status(con)['occupied'])
            self.assertFalse(con.execute("SELECT 1 FROM events WHERE item_id=? AND action='exploration_continued'",
                                         (original['id'],)).fetchone())

    def test_configured_workspace_alias_retains_the_original_queue(self):
        alias = self.root / 'retired-workspace-name'
        self.cfg['workspace_aliases'] = {str(alias):str(self.root)}
        self.bound_config('ASK')
        scope = resolve_scope(self.store, self.cfg, {'workspace':str(alias)}, create=True)
        self.assertEqual(self.cfg['queue'], scope['queue'])
        self.assertEqual(str(self.root), scope['workspace'])
        inherited = bridge.inherited_execution_scope(self.cfg, scope)
        from one_shot import execution_permission
        self.assertEqual('ASK', execution_permission(inherited))


if __name__ == '__main__':
    unittest.main()
