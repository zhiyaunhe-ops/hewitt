"""One-shot CLI binding uses the invoking physical thread, not parent session fallback."""
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as task_app  # noqa: E402


class FakeStore:
    def __init__(self, db):
        self.args = None

    def call(self, action, arguments):
        self.args = (action, arguments)
        return {'ok': True}


class SessionCliEnvironmentTests(unittest.TestCase):
    def _call(self, input_text='{}', *, action='claim', thread_id=None, session_id=None):
        fake = FakeStore(':memory:')
        env = {}
        if thread_id is not None:
            env['CODEX_THREAD_ID'] = thread_id
        if session_id is not None:
            env['CODEX_SESSION_ID'] = session_id
        with patch.dict(task_app.os.environ, env, clear=True), \
             patch.object(task_app, 'Store', side_effect=lambda db: fake) as store_type, \
             patch.object(sys, 'argv', ['app.py', 'call', action]), \
             patch.object(sys, 'stdin', io.StringIO(input_text)), \
             patch.object(sys, 'stdout', io.StringIO()):
            store_type.open_existing.return_value = fake
            self.assertEqual(0, task_app.main())
        return fake.args[1]

    def test_thread_id_wins_when_session_id_is_inherited_from_parent(self):
        child = '20000000-0000-4000-8000-000000000005'
        parent = '20000000-0000-4000-8000-000000000004'
        self.assertEqual(child, self._call(thread_id=child, session_id=parent)['session_id'])

    def test_session_only_is_left_unbound_as_possible_parent_identity(self):
        arguments = self._call(session_id='parent-thread')
        self.assertNotIn('session_id', arguments)

    def test_explicit_null_or_value_has_priority_over_environment(self):
        self.assertIsNone(self._call('{"session_id":null}', thread_id='child')['session_id'])
        self.assertEqual('explicit', self._call('{"session_id":"explicit"}', thread_id='child')['session_id'])

    def test_environment_is_ignored_for_nonclaim_actions(self):
        arguments = self._call('{"task_id":"t1"}', action='get_task', thread_id='child')
        self.assertEqual({'task_id': 't1'}, arguments)


if __name__ == '__main__':
    unittest.main()
