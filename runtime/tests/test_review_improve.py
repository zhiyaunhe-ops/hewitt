"""Offline tests of review-to-task handoff using a local Browser fixture."""
from contextlib import closing
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime
from pilot_store import PilotStore


class ReviewImproveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {'BROWSER_AI_DATA_DIR': str(root),
                                         'TELEGRAM_REVIEW_DB': str(root / 'telegram.sqlite'),
                                         'REVIEW_DB': str(root / 'review.sqlite')})
        self.env.start()
        self.store = PilotStore(root / 'tasks.sqlite')
        with closing(sqlite3.connect(root / 'browser-ai.sqlite')) as con, con:
            con.execute('CREATE TABLE fixture_attempts (attempt_id TEXT, run_id TEXT, submitted_at INTEGER, '
                        'title TEXT, criteria TEXT, handoff TEXT, assessment TEXT, preregistered_memory TEXT)')
            con.execute('CREATE TABLE fixture_evidence (id TEXT, run_id TEXT, kind TEXT, '
                        'execution_id TEXT, observed_at TEXT, sequence INTEGER)')
            con.execute('CREATE VIEW browser_review_attempts_v1 AS SELECT * FROM fixture_attempts')
            con.execute('CREATE VIEW browser_review_evidence_v1 AS SELECT * FROM fixture_evidence')
            for attempt, tag in [('tagged-review', '超级版和旗舰版'), ('generic-review', None)]:
                review = {'runId': attempt + '-run', 'reviewId': attempt, 'reviewKey': 'handoff',
                          'submittedAt': 1767225600000, 'reviewerModel': 'fixture', 'verdict': 'pass',
                          'criterionResults': [], 'evidenceIds': [], 'domain_tag': tag,
                          'summary': {'result': 'Reviewed', 'lessons': [], 'limitations': []}}
                con.execute('INSERT INTO fixture_attempts VALUES (?,?,?,?,?,?,?,?)',
                            (attempt, review['runId'], review['submittedAt'], 'Fixture', '[]',
                             json.dumps({'requestId': 'handoff'}), json.dumps(review), None))

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_improvement_creates_idempotent_normal_task_with_source_and_domain(self):
        self.assertEqual([], self.store.call('list_tasks', {}))
        args = {'source': 'browser', 'attempt_id': 'tagged-review', 'request_id': 'improve-1',
                'change_type': 'configuration', 'target': 'expense control',
                'change': 'Correct expense configuration', 'acceptance': 'Configuration is verified'}
        result = self.store.call('review_improve', args)
        self.assertEqual(result['domain_tag'], '超级版和旗舰版')
        self.assertEqual(result, self.store.call('review_improve', args))
        task = self.store.call('get_task', {'task_id': result['task_id']})
        self.assertEqual(task['state'], 'pending')
        item = next(item for item in task['items'] if item['id'] == result['item_id'])
        self.assertEqual(item['kind'], 'manual')
        content = json.dumps(task, ensure_ascii=False)
        for expected in ('tagged-review', '超级版和旗舰版', 'expense control', 'Configuration is verified'):
            self.assertIn(expected, content)
        with self.assertRaises((ValueError, runtime.TaskError)):
            self.store.call('review_improve', {**args, 'request_id': 'conflict', 'domain_tag': '其他版本'})
        ordinary = self.store.call('create_task', {'title': 'Ordinary task', 'goal': 'Unrelated work'})
        self.store.call('add_item', {'task_id': ordinary['id'], 'key': 'review_improvement',
            'title': 'Same name', 'payload': {'source': 'browser', 'attempt_id': 'tagged-review'}})
        history = self.store.call('review_history', {'domain_tag': '超级版和旗舰版'})
        attempts = [a for p in history['problems'] for a in p['attempts']]
        tagged = next(a for a in attempts if a['attempt_id'] == 'tagged-review')
        self.assertEqual([i['task_id'] for i in tagged['improvements']], [result['task_id']])
        self.assertFalse(any(a['attempt_id'] == 'generic-review' for a in attempts))

    def test_unlabelled_source_creates_unlabelled_task(self):
        result = self.store.call('review_improve', {'source': 'browser', 'attempt_id': 'generic-review',
            'request_id': 'generic-improve', 'change_type': 'tool', 'target': 'fixture',
            'change': 'Update fixture', 'acceptance': 'Fixture works'})
        self.assertIsNone(result['domain_tag'])


if __name__ == '__main__':
    unittest.main()
