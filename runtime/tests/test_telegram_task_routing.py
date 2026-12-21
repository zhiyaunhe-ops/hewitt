"""Offline functional regressions for automatic Telegram task routing."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime
from pilot_store import PilotStore
import telegram_task_router as classifier
from telegram_task_worker import Worker


def action(kind, text, target=None, title=''):
    return {'kind': kind, 'target': target, 'text': text, 'title': title or kind}


class ClassifierTests(unittest.TestCase):
    def test_mixed_actions_preserve_distinct_targets(self):
        targets = [{'id': 'alpha', 'title': 'Alpha'}, {'id': 'beta', 'title': 'Beta'}]
        expected = [action('update', 'Add logging', 'alpha'),
                    action('pause', 'Pause Beta', 'beta'),
                    action('new', 'Investigate gamma', title='Gamma')]
        with patch.object(classifier, '_classify', return_value={'actions': expected}):
            self.assertEqual(classifier.decide('mixed request', None, targets), expected)

    def test_rejects_unknown_target_and_invalid_action(self):
        targets = [{'id': 'alpha', 'title': 'Alpha'}]
        for bad in (action('update', 'change', 'unknown'), action('destroy', 'bad', 'alpha')):
            with self.subTest(bad=bad), patch.object(classifier, '_classify', return_value={'actions': [bad]}):
                with self.assertRaises(classifier.RoutingError):
                    classifier.decide('request', None, targets)

    def test_acknowledgement_can_produce_no_actions(self):
        with patch.object(classifier, '_classify', return_value={'actions': []}):
            self.assertEqual(classifier.decide('thanks', None, []), [])


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = PilotStore(Path(self.temp.name) / 'routing.sqlite3')
        self.calls = []
        def runner(prompt, cancel):
            self.calls.append(prompt)
            return 'Finished fixture work'
        self.runner = runner
        self.worker = Worker(self.store, 'telegram:test', runner=runner)

    def tearDown(self):
        self.temp.cleanup()

    def finish(self, event, actions):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.worker.apply(event, actions)
            if result is not None:
                return result
            time.sleep(.01)
        self.fail('routing event did not complete')

    def test_new_event_is_deduplicated_across_restart(self):
        actions = [action('new', 'Prepare a fixture report', title='Report')]
        self.finish('message-1', actions)
        first = self.worker.targets()
        self.assertEqual(len(first), 1)
        self.worker = Worker(self.store, 'telegram:test', runner=self.runner)
        self.finish('message-1', actions)
        self.assertEqual([t['id'] for t in self.worker.targets()], [first[0]['id']])
        self.assertEqual(len(self.calls), 1)

    def test_mixed_update_and_pause_only_touch_named_tasks(self):
        self.finish('create-a', [action('new', 'Prepare report', title='Report')])
        self.finish('create-b', [action('new', 'Investigate billing', title='Billing')])
        targets = {t['title']: t['id'] for t in self.worker.targets()}
        self.finish('mixed', [action('update', 'Add the total', targets['Report']),
                              action('pause', 'Pause billing', targets['Billing'])])
        with self.store.tx() as db:
            rows = db.execute("SELECT kind,task_id,instruction FROM telegram_task_actions WHERE event_id=? ORDER BY position", ('mixed',)).fetchall()
        self.assertEqual([(r['kind'], r['task_id'], r['instruction']) for r in rows],
                         [('update', targets['Report'], 'Add the total'),
                          ('pause', targets['Billing'], 'Pause billing')])
        self.assertTrue(self.store.get_task(targets['Billing'])['paused'])
        self.assertFalse(self.store.get_task(targets['Report'])['paused'])

    def test_native_toolkit_pause_and_resume_are_deduplicated(self):
        task = self.store.create_task('Existing', 'An existing toolkit task')
        target = 'tk:' + task['id']
        self.finish('pause-existing', [action('pause', 'Pause existing', target)])
        self.assertTrue(self.store.get_task(task['id'])['paused'])
        self.finish('pause-existing', [action('pause', 'Pause existing', target)])
        self.finish('resume-existing', [action('resume', 'Resume existing', target)])
        self.assertFalse(self.store.get_task(task['id'])['paused'])
        events = self.store.get_task(task['id'])['events']
        self.assertEqual(sum(e['action'] == 'paused' for e in events), 1)

    def test_unrelated_requests_create_separate_tasks(self):
        self.finish('message-1', [action('new', 'Prepare report', title='Report')])
        self.finish('message-2', [action('new', 'Investigate billing', title='Billing')])
        self.assertEqual({t['title'] for t in self.worker.targets()}, {'Report', 'Billing'})
        self.assertEqual(len(self.calls), 2)

class IntakeTests(unittest.TestCase):
    def test_attachment_is_attributed_only_to_matching_action(self):
        from telegram_task_intake import TaskRouting
        with tempfile.TemporaryDirectory() as directory:
            store = PilotStore(Path(directory) / 'state.sqlite3')
            class FakeTelegram:
                def download(self, file_id, path):
                    self.file_id = file_id
                    path.write_bytes(b'fixture')
            class FakeWorker:
                def search(self, text): return [{'id': 'a'}, {'id': 'b'}]
            telegram = FakeTelegram()
            plan = [action('update', 'Use invoice.pdf for reimbursement', 'a'),
                    action('update', 'Change deployment window', 'b')]
            router = TaskRouting(store, 'telegram:test', telegram, FakeWorker(), lambda *args: plan)
            router.related = lambda *args: None
            import json
            row = {'asset': json.dumps({'file_id': 'fake', 'file_name': 'invoice.pdf'}), 'parent_id': None}
            result = router.classify({'text': 'Apply these updates', 'message_id': 1, 'reply_to': None}, row)
            self.assertIn('Telegram 附件：', result[0]['text'])
            self.assertNotIn('Telegram 附件：', result[1]['text'])
            self.assertEqual(telegram.file_id, 'fake')
            router.pool.shutdown(wait=True)

    def test_plan_survives_restart_and_is_not_reclassified(self):
        from telegram_task_intake import TaskRouting
        with tempfile.TemporaryDirectory() as directory:
            store = PilotStore(Path(directory) / 'state.sqlite3')
            source = 'telegram:test'
            with store.tx() as db:
                db.execute('CREATE TABLE telegram_codex_messages(source TEXT, message_id INTEGER, text TEXT, reply_to TEXT, answer TEXT, card_id INTEGER)')
                db.execute('INSERT INTO telegram_codex_messages VALUES(?,?,?,?,?,?)', (source, 10, 'work on both', None, None, None))
            class FakeWorker:
                def __init__(self): self.received = []
                def search(self, text): return [{'id': 'a'}, {'id': 'b'}]
                def apply(self, event, actions):
                    self.received.append((event, actions))
                    return 'accepted'
                def progress(self, event): return None
            worker = FakeWorker()
            plan = [action('update', 'First', 'a'), action('pause', 'Second', 'b')]
            decisions = []
            def decide(text, quoted, targets):
                decisions.append((text, quoted, targets))
                return plan
            router = TaskRouting(store, source, None, worker, decide)
            with store.tx() as db:
                router.enqueue(db, {'message_id': 10})
            msg = {'message_id': 10, 'text': 'work on both', 'reply_to': None}
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                result = router.poll(msg)
                if result.get('answer'): break
                time.sleep(.01)
            self.assertEqual(result['answer'], 'accepted')
            router.pool.shutdown(wait=True)
            restarted = TaskRouting(store, source, None, worker, decide)
            self.assertEqual(restarted.poll(msg)['answer'], 'accepted')
            restarted.pool.shutdown(wait=True)
            self.assertEqual(len(decisions), 1)
            self.assertEqual(worker.received, [(10, plan), (10, plan)])


if __name__ == '__main__':
    unittest.main()
