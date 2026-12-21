"""Offline checks of the public review interfaces using only temporary databases."""
import os
from contextlib import closing
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime
from pilot_store import PilotStore
import telegram_review_cards as cards


class UnifiedReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = PilotStore(self.root / 'tasks.sqlite3')
        self.env = patch.dict(os.environ, {'REVIEW_DB': str(self.root / 'review.sqlite3'),
                                         'BROWSER_AI_DATA_DIR': str(self.root)})
        self.env.start()
        with self.store.tx() as con:
            con.row_factory = sqlite3.Row
            con.execute('CREATE TABLE telegram_codex_messages (source TEXT, message_id INTEGER, text TEXT, reply_to TEXT, created REAL)')
            cards.ensure_schema(con)
            cards.register_receiver(con, 'fixture')
            memory = cards.normalize_memory(dict(problem_id='shared-problem', context='fixture', rationale='reason',
                prediction='prediction', metric='metric', evidence='evidence'))
            cards.enqueue(con, 'fixture', 'card-1', 'Title', 'Body', None, 'batch', memory=memory)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_cross_source_history_and_browser_followup(self):
        memory = dict(problem_id='shared-problem', context='fixture', rationale='reason',
                      prediction='prediction', metric='metric', evidence='evidence')
        evaluation = dict(runId='run-1', reviewId='review-1', reviewKey='handoff', submittedAt=1767225600000,
                          reviewerModel='reviewer', verdict='insufficient_evidence', criterionResults=[],
                          evidenceIds=[], summary={'result': 'unknown', 'lessons': [], 'limitations': []}, memory=memory)
        with closing(sqlite3.connect(self.root / 'browser-ai.sqlite')) as con, con:
            con.execute('CREATE TABLE fixture_attempts (attempt_id TEXT, run_id TEXT, submitted_at INTEGER, '
                        'title TEXT, criteria TEXT, handoff TEXT, assessment TEXT, preregistered_memory TEXT)')
            con.execute('CREATE TABLE fixture_evidence (id TEXT, run_id TEXT, kind TEXT, '
                        'execution_id TEXT, observed_at TEXT, sequence INTEGER)')
            con.execute('CREATE VIEW browser_review_attempts_v1 AS SELECT * FROM fixture_attempts')
            con.execute('CREATE VIEW browser_review_evidence_v1 AS SELECT * FROM fixture_evidence')
            con.execute('INSERT INTO fixture_attempts VALUES (?,?,?,?,?,?,?,?)',
                        ('review-1', 'run-1', 1767225600000, 'Fixture run', '[]',
                         json.dumps({'requestId': 'handoff'}), json.dumps(evaluation), None))
        history = self.store.call('review_history', {'problem_id': 'shared-problem'})
        attempts = history['problems'][0]['attempts']
        self.assertEqual({item['source'] for item in attempts}, {'browser', 'telegram'})
        observation = dict(day='2026-01-02', evidence='No samples', finding='unknown',
                           eligible=None, affected=None, version=None)
        self.store.call('review_observe', {'source': 'browser', 'attempt_id': 'review-1', 'observation': observation})
        updated = self.store.call('review_history', {'attempt_id': 'review-1'})['problems'][0]['attempts'][0]
        self.assertEqual(updated['assessment']['verdict'], 'insufficient_evidence')
        self.assertEqual(updated['memory']['prediction'], 'prediction')
        self.assertEqual(updated['observations'][0]['finding'], 'unknown')
        self.assertIsNone(updated['observations'][0]['affected'])
        with self.assertRaises(ValueError):
            self.store.call('review_observe', {'source': 'browser', 'attempt_id': 'review-1',
                'observation': dict(observation, finding='improved')})
        self.assertEqual(self.store.call('review_history', {'problem_id': 'other'})['problems'], [])

    def test_old_browser_database_explains_provider_upgrade(self):
        sqlite3.connect(self.root / 'browser-ai.sqlite').close()
        with self.assertRaisesRegex(ValueError, 'updated Browser MCP'):
            self.store.call('review_history', {})

    def test_store_actions_preserve_prediction_and_record_unknown_followup(self):
        history = self.store.call('review_history', {'problem_id': 'shared-problem'})
        attempt = history['problems'][0]['attempts'][0]
        self.assertEqual(attempt['source'], 'telegram')
        self.assertEqual(attempt['memory']['prediction'], 'prediction')
        observation = dict(day='2026-01-01', evidence='No samples', finding='unknown',
                           eligible=None, affected=None, version=None)
        self.store.call('review_observe', {'source': 'telegram', 'attempt_id': attempt['attempt_id'],
                                           'observation': observation})
        updated = self.store.call('review_history', {'problem_id': 'shared-problem'})
        attempt = updated['problems'][0]['attempts'][0]
        self.assertEqual(attempt['memory']['prediction'], 'prediction')
        self.assertEqual(attempt['observations'][0]['finding'], 'unknown')
        self.assertIsNone(attempt['observations'][0]['eligible'])


if __name__ == '__main__':
    unittest.main()
