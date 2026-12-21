"""Functional contracts for important result notifications."""
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

import runtime
from pilot_store import PilotStore
import telegram_pm_results
import telegram_results


class PMResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.state = self.root / 'state'
        self.state.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.test')
        self.git('config', 'user.name', 'Test')
        self.commit('dist/index.html', 'initial', 'Initial')
        self.notices = []

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args], text=True).strip()

    def commit(self, path, content, subject):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding='utf-8')
        self.git('add', path)
        self.git('commit', '-qm', subject)
        return self.git('rev-parse', 'HEAD')

    def collect(self, enqueue=None):
        telegram_pm_results.collect_pm_ui_results(self.state, enqueue or (lambda key, text: self.notices.append((key, text))), repo=self.repo)

    def test_only_deployed_presentation_changes_notify_once(self):
        self.collect()
        self.assertEqual([], self.notices)
        self.commit('dist/client/documents.json', '{}', 'Refresh data')
        self.collect()
        self.assertEqual([], self.notices)
        head = self.commit('dist/index.html', 'updated', 'Improve PM page')
        self.collect()
        self.assertEqual(1, len(self.notices))
        key, text = self.notices[0]
        self.assertEqual('pm-ui:' + head, key)
        self.assertIn('Improve PM page', text)
        self.assertIn(head[:7], text)
        self.collect()
        self.assertEqual(1, len(self.notices))

    def test_dirty_ui_defers_and_failed_enqueue_retries(self):
        self.collect()
        self.commit('dist/index.html', 'updated', 'Improve PM page')
        (self.repo / 'dist/index.html').write_text('uncommitted', encoding='utf-8')
        self.collect()
        self.assertEqual([], self.notices)
        self.git('checkout', '--', 'dist/index.html')
        def fail(key, text):
            raise RuntimeError('delivery unavailable')
        with self.assertRaises(RuntimeError):
            self.collect(fail)
        self.collect()
        self.assertEqual(1, len(self.notices))


class EvalResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        telegram_results.ensure_schema(self.db)
        self.source = 'private'
        self.slot = '2026-11-25-21'
        self.now = datetime(2026, 11, 25, 21, 31, tzinfo=ZoneInfo('Asia/Hong_Kong'))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def collect(self):
        telegram_results.collect_eval(self.db, self.source, self.root, self.now)

    def archive(self, recommendations):
        folder = self.root / 'oracle'
        folder.mkdir(exist_ok=True)
        (folder / (self.slot + '.json')).write_text(json.dumps({
            'source_host': 'oracle', 'review_slot_hkt': self.slot,
            'business_findings': [], 'recommendations': recommendations,
        }), encoding='utf-8')

    def test_missing_then_late_zero_recommendation_and_dedup(self):
        self.collect()
        key = 'eval:missing:' + self.slot
        self.assertEqual('queued', telegram_results.status(self.db, self.source, key)['delivery'])
        # Simulate a notice already delivered before the validated report arrives.
        self.db.execute("UPDATE telegram_result_notices SET delivery='sent', message_id=1 WHERE source=? AND key=?", (self.source, key))
        self.archive([])
        self.collect()
        actual = 'eval:review:oracle:' + self.slot
        self.assertEqual('queued', telegram_results.status(self.db, self.source, actual)['delivery'])
        text = self.db.execute('SELECT text FROM telegram_result_notices WHERE source=? AND key=?', (self.source, actual)).fetchone()[0]
        self.assertIn('改进建议 0 项', text)
        before = self.db.total_changes
        self.collect()
        self.assertEqual(before, self.db.total_changes)

    def test_late_report_suppresses_unsent_missing_notice(self):
        self.collect()
        self.archive([])
        self.collect()
        self.assertIsNone(telegram_results.status(self.db, self.source, 'eval:missing:' + self.slot))
        self.assertIsNotNone(telegram_results.status(self.db, self.source, 'eval:review:oracle:' + self.slot))

    def test_terminal_scheduled_job_reports_once(self):
        self.db.executescript("""
            CREATE TABLE telegram_review_execution (approval_key TEXT, phase TEXT, sha TEXT, detail TEXT, spec TEXT, updated REAL);
            CREATE TABLE telegram_product_review_cards (approval_key TEXT, source TEXT, card_text TEXT, delivery TEXT, remote_session TEXT);
            CREATE TABLE scheduled_eval_batches (source TEXT, batch TEXT);
            CREATE TABLE scheduled_eval_recommendations (source TEXT, batch TEXT, approval_key TEXT, scoped INTEGER);
        """)
        batch = 'daily-eval-' + self.slot
        spec = json.dumps({'repository': 'owner/repo', 'branch': 'main', 'workflow': 'ci.yml'})
        self.db.execute('INSERT INTO telegram_review_execution VALUES (?,?,?,?,?,?)',
                        ('job1', 'published', 'abc123', 'CI passed', spec, 1))
        self.db.execute('INSERT INTO telegram_product_review_cards VALUES (?,?,?,?,?)',
                        ('job1', self.source, 'Improve feature', 'not_applicable', batch))
        self.db.execute('INSERT INTO scheduled_eval_batches VALUES (?,?)', (self.source, batch))
        self.db.execute('INSERT INTO scheduled_eval_recommendations VALUES (?,?,?,?)',
                        (self.source, batch, 'job1', 1))
        telegram_results.collect_jobs(self.db, self.source)
        telegram_results.collect_jobs(self.db, self.source)
        rows = self.db.execute('SELECT text FROM telegram_result_notices WHERE key=?', ('eval:job:job1:published',)).fetchall()
        self.assertEqual(1, len(rows))
        for value in ('CI 通过', 'owner/repo', 'abc123', 'ci.yml'):
            self.assertIn(value, rows[0][0])

    def test_same_key_keeps_original_payload(self):
        telegram_results.enqueue(self.db, self.source, 'event', 'first')
        telegram_results.enqueue(self.db, self.source, 'event', 'second')
        rows = self.db.execute("SELECT text FROM telegram_result_notices WHERE source=? AND key=?", (self.source, 'event')).fetchall()
        self.assertEqual(['first'], [row[0] for row in rows])


class DeliveryTests(unittest.TestCase):
    def test_receipt_is_recorded_and_delivery_is_not_repeated(self):
        class RetrySend(Exception):
            pass

        with tempfile.TemporaryDirectory() as folder:
            store = PilotStore(Path(folder) / 'state.sqlite')
            class Bridge:
                source = 'telegram:bot:123'
                def __init__(self):
                    self.store = store
                    self.sent = []
                def post(self, payload):
                    self.sent.append(payload)
                    return 17
            bridge = Bridge()
            notices = telegram_results.ResultNotices(bridge)
            with store.tx() as con:
                telegram_results.enqueue(con, bridge.source, 'result:1', 'Important result')
            notices.deliver(RetrySend)
            notices.next_send = 0
            notices.deliver(RetrySend)
            self.assertEqual(['Important result'], [message['text'] for message in bridge.sent])
            with store.tx() as con:
                receipt = telegram_results.status(con, bridge.source, 'result:1')
            self.assertEqual(('sent', 17), (receipt['delivery'], receipt['message_id']))


if __name__ == '__main__':
    unittest.main()
