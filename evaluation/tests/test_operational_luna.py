"""Focused Luna coverage for the additive per-harness operational projection."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import eval_runner  # noqa: E402
from operational import build_operational, component_identity, tool_identity  # noqa: E402


def call(name, namespace=None, *, skills=(), args='same', status='succeeded'):
    return {'name': name, 'namespace': namespace, 'skills': list(skills), 'args_hash': args,
            'status': status, 'error_type': None, 'has_output': True, 'duration_ms': 10,
            'start': 1, 'file': 'session.jsonl', 'line': 4, 'call_id': name}


class OperationalProjectionTests(unittest.TestCase):
    def test_harness_denominators_and_primary_secondary_roles_stay_separate(self):
        sessions = [
            {'source_id': 'yonclaw', 'session_id': 'p1', 'role': 'primary', 'skills': ['s'],
             'repository': 'repo', 'tool_calls': [call('mcp__files__read', 'mcp__files')]},
            {'source_id': 'codex', 'session_id': 'c1', 'role': 'secondary', 'skills': [],
             'repository': None, 'tool_calls': [call('exec_command', 'native')]},
            {'source_id': 'codex-archived', 'session_id': 'c2', 'role': 'secondary', 'skills': ['s'],
             'repository': 'repo', 'tool_calls': [call('mcp__files__read', 'mcp__files', skills=['s'])]},
        ]
        result = build_operational(sessions, [{'name': 's', 'repository': 'repo'}], eval_runner.call_metrics)
        secondary, primary = result['harnesses']
        self.assertEqual(('yonclaw', 'primary', 1), (primary['id'], primary['role'], primary['active_sessions']))
        self.assertEqual(('codex', 'secondary', 2), (secondary['id'], secondary['role'], secondary['active_sessions']))
        self.assertEqual(1, primary['metrics']['calls'])
        self.assertEqual(1, primary['skills'][0]['invoked_sessions'])
        self.assertAlmostEqual(.5, secondary['skills'][0]['usage_share'])
        self.assertEqual(3, len(result['observed_tool_calls']))

    def test_native_mcp_identity_uses_transport_namespace_without_text_inference(self):
        self.assertEqual(('mcp__drive', 'mcp_service'), component_identity(call('search', 'mcp__drive')))
        self.assertEqual(('mcp__drive', 'mcp_service'), component_identity(call('mcp__drive__search')))
        wrapped = call('exec_command', 'native')
        wrapped['arguments'] = 'text mentions mcp__drive__search'
        self.assertEqual(('native', 'native_tools'), component_identity(wrapped))
        self.assertEqual('native::exec_command', tool_identity(wrapped))

    def test_repositories_are_union_counts_and_repeats_are_session_scoped(self):
        sessions = [
            {'source_id': 'codex', 'session_id': 'one', 'role': 'secondary', 'skills': ['a', 'b'],
             'repository': 'repo', 'tool_calls': [call('mcp__drive__list', skills=['a'], status='failures'),
                                                 call('mcp__drive__list', skills=['b'])]},
            {'source_id': 'codex', 'session_id': 'two', 'role': 'secondary', 'skills': ['a'],
             'repository': 'repo', 'tool_calls': [call('mcp__drive__list', skills=['a'])]},
        ]
        result = build_operational(sessions, [{'name': 'a', 'repository': 'repo'},
                                               {'name': 'b', 'repository': 'repo'}], eval_runner.call_metrics)
        harness = result['harnesses'][0]
        self.assertEqual(1, len(harness['repositories']))
        self.assertEqual(2, harness['repositories'][0]['invoked_sessions'])
        self.assertEqual(3, harness['repositories'][0]['calls'])
        tool = harness['tools'][0]
        self.assertEqual(1, tool['exact_repeat_calls'])
        self.assertEqual(1, tool['failed_exact_call_groups'])
        self.assertEqual('mcp__drive__list', tool['name'])


if __name__ == '__main__':
    unittest.main()
