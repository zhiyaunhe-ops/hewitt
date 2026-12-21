"""Read-only HUD inputs: time windows, partial coverage and private source boundaries."""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evaluation_service import EvaluationService, HKT
from hud_insights import HudInsights, OWNER, pull_requests, review_notes
from hud_service import _probe_tailscale
from hud_usage import daily_usage, live_context, usage_day
from runtime import Store


DAY = '2025-01-02'
START = int(datetime.fromisoformat(DAY).replace(tzinfo=HKT).timestamp() * 1000)
PER_DAY = 86_400_000


class HudInsightsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        config = self.root / 'evaluation.json'
        config.write_text('{"output_dir":"reports"}', encoding='utf-8')
        store = Store.bootstrap(self.root / "hud.sqlite3")
        self.evaluation = EvaluationService(store, config_path=config)
        self.hud = HudInsights(self.evaluation)

    def test_settlements_not_fork_replay_and_matching_baseline(self):
        path = self.root / 'usage.db'
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript('''
                CREATE TABLE sessions(session_id TEXT PRIMARY KEY, parent_session_id TEXT);
                CREATE TABLE egress_usage(session_id TEXT, op_seq INTEGER, row_type TEXT, at INTEGER,
                    payload TEXT, PRIMARY KEY(session_id,op_seq));
                INSERT INTO sessions VALUES ('main',NULL),('fork','main');
            ''')
            def event(session, seq, kind, offset, sent=100, cached=70, output=5):
                payload = {"s": {"input": sent, "cached": cached, "output": output, "keyFp": "private"}}
                db.execute('INSERT INTO egress_usage VALUES (?,?,?,?,?)',
                           (session, seq, kind, START + offset, json.dumps(payload)))

            event('main', 1, 'S', -PER_DAY, sent=200)
            event('main', 2, 'S', -PER_DAY + 3_600_000)
            event('main', 3, 'M', 0)
            for session in ('main', 'fork'):
                event(session, 4, 'F', 0)
                event(session, 5, 'S', 0)
            event('main', 6, 'S', 100)
            event('fork', 6, 'S', 100, sent=150)  # same time/op but a distinct settlement
            event('main', 7, 'S', 3_600_000, cached=None, output=None)
            event('main', 8, 'S', 3_600_001, cached=150)
            event('main', 9, 'S', PER_DAY - 1, sent=None)
            event('main', 10, 'S', PER_DAY)
        with patch('hud_usage.stores', return_value={'yoncode': path, 'dsh': self.root / 'absent'}):
            sample = daily_usage(START, START + 3_600_000)
        result = sample['yoncode']
        self.assertEqual(result['total']['input'], 350)
        self.assertEqual(result['total']['output'], 15)
        self.assertEqual(result['total']['cached'], 210)
        self.assertEqual(result['total']['folds'], 1)
        self.assertEqual(result['sessions'], 2)
        self.assertEqual(result['previous_tokens'], 205)
        self.assertEqual(sample['dsh'], {'state': 'missing'})
        self.assertFalse((self.root / 'absent').exists())
        self.assertNotIn('private', json.dumps(result))
        all_day = usage_day(path, START, START + PER_DAY)
        self.assertEqual(all_day['hours'][1]['samples'], 2)
        self.assertEqual(all_day['total']['cache_input'], 350)
        self.assertEqual(all_day['total']['output_samples'], 4)
        self.assertEqual(all_day['invalid'], 1)
        self.assertEqual(usage_day(path, START + 2*PER_DAY, START + 3*PER_DAY)['state'], 'empty')

    def test_context_requires_matching_live_instance_and_only_returns_numeric_stats(self):
        home = self.root / 'billion-context' / 'yoncode-resident'
        home.mkdir(parents=True)
        (home / 'instance.json').write_text('{"port":3456,"instanceId":"local","private":"secret"}')
        state = self.root / 'billion-context' / 'instances'
        state.mkdir()
        (state / 'dsh.json').write_text('{"port":3457,"instanceId":"old","lane":"dsh","pid":9}')
        def get(port, endpoint):
            if endpoint == 'health':
                return {'ok': True, 'instanceId': 'local' if port == 3456 else 'old', 'pid': 8}
            self.assertEqual(port, 3456)
            return {'sessions': [{'id': 'secret', 'title': 'private', 'upstream': 'private',
                                   'contextTokens': 100, 'contextTokensSource': 'estimate', 'contextWindow': 500},
                                  {'contextTokens': 0, 'contextTokensSource': 'unavailable'}]}
        with patch.dict(os.environ, LOCALAPPDATA=str(self.root), XDG_STATE_HOME=str(self.root)), \
                patch('hud_usage._get', side_effect=get):
            result = live_context()
        self.assertEqual(result['dsh'], {'instances': 0, 'unreachable': 1, 'sessions': []})
        samples = result['yoncode']['sessions']
        self.assertTrue(samples[0]['estimate'])
        self.assertEqual(samples[0]['tokens'], 100)
        self.assertIsNone(samples[1]['tokens'])
        self.assertNotRegex(json.dumps(result), 'secret|private|upstream')

    def test_browser_dates_share_one_scan_and_keep_unknown_outcomes_separate(self):
        path = self.root / 'browser.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE entities(kind TEXT, json TEXT)')
            for offset, state in [(-1, 'succeeded'), (0, 'failed'), (100, 'outcome_unknown'), (200, 'queued')]:
                value = {'startedAt': START + offset, 'state': state, 'result': 'private'}
                if offset <= 0:
                    value['finishedAt'] = START + 235
                db.execute("INSERT INTO entities VALUES ('execution',?)", (json.dumps(value),))
            db.execute("INSERT INTO entities VALUES ('evaluation',?)",
                       (json.dumps({'submittedAt': START, 'verdict': 'pass'}),))
        with patch.dict(os.environ, BROWSER_AI_RECORDER_DB=str(path)), \
                patch('hud_insights.sqlite3.connect', wraps=sqlite3.connect) as connect:
            first = self.hud.read('browser', DAY)['data']
            prev = self.hud.read('browser', '2025-01-01')['data']
            self.assertIsNone(self.hud.read('browser', '2024-12-31')['data'])
            self.assertEqual(connect.call_count, 1)
        self.assertEqual(first['states'], {'failed': 1, 'unknown': 1, 'queued': 1})
        self.assertEqual(first['verdicts'], {'pass': 1})
        self.assertEqual((first['total'], first['timed'], first['p95_ms']), (3, 1, 235))
        self.assertEqual(prev['states'], {'succeeded': 1})
        self.assertNotIn('private', json.dumps(first))

    def test_reports_use_the_selected_directory_and_never_return_raw_evidence(self):
        directory = self.root / 'reports' / DAY
        directory.mkdir(parents=True)
        note = {'source': 'test review', 'finding': 'verified', 'next': 'follow up', 'prs': [7]}
        record = {'date_hkt': DAY, 'tools': {'hewitt': {**note, 'evidence': 'private'}, 'other': {}}}
        path = directory / 'tool-reviews.json'
        path.write_text(json.dumps(record))
        self.assertEqual(self.hud.read('review', DAY)['data'], {'hewitt': note})
        self.assertEqual(self.hud.read('review', '2025-01-01')['data'], {})
        record['tools']['hewitt']['prs'] = [True]
        path.write_text(json.dumps(record))
        with self.assertRaises(ValueError):
            review_notes(self.evaluation.output, DAY)
        report = {'date_hkt': DAY, 'generated_at_hkt': DAY + 'T03:00:00+08:00', 'window': {'completeness': 'partial'},
                  'operational': {'harnesses': [{'id': 'codex', 'active_sessions': 2, 'sessions': ['private'],
                      'metrics': {'calls': 12, 'failures': 2, 'unknown': 3}}]},
                  'token_usage': {'by_harness': [{'harness': 'codex', 'coverage_status': 'partial',
                                                  'totals': {'input_tokens': 200, 'cached_input_tokens': 180}}]}}
        (directory / 'report.json').write_text(json.dumps(report))
        snapshot = self.hud.read('report', DAY)['data']
        self.assertNotIn('private', json.dumps(snapshot))
        self.assertIsNone(snapshot['harnesses'][0]['tokens']['output_tokens'])
        self.assertEqual(snapshot['harnesses'][0]['tokens']['input_tokens'], 200)
        self.assertEqual(self.hud.read('report', '2025-01-01')['data'], {'available': False, 'latest': DAY})

    def test_pr_scope_partial_response_and_explicit_stale_state(self):
        node = {'number': 7, 'title': 'fix', 'body': 'private', 'state': 'MERGED',
                'commits': {'nodes': [{'commit': {'statusCheckRollup': {'state': 'FAILURE'}}}]}}
        api = {'viewer': {'login': OWNER}, 'hewitt': {'pullRequests': {'totalCount': 1, 'nodes': [node]}}}
        response = SimpleNamespace(stdout=json.dumps({'data': api}))
        with patch('hud_insights.subprocess.run', return_value=response) as run:
            first = self.hud.read('prs', DAY)
            row = first['data']['projects']['hewitt']['items'][0]
            self.assertEqual((row['state'], row['ci']), ('MERGED', 'FAILURE'))
            self.assertIsNone(first['data']['projects']['browser'])
            self.assertNotIn('private', json.dumps(first))
            self.hud.read('prs', '2025-01-01')
            self.assertEqual(run.call_count, 1)
            api['viewer']['login'] = 'other'
            response.stdout = json.dumps({'data': api})
            with self.assertRaises(ValueError):
                pull_requests()
            with patch('hud_insights.time.monotonic', return_value=float('inf')):
                retry = self.hud.read('prs', DAY)
                self.assertEqual(retry['state'], 'stale')
                self.assertEqual(retry['as_of'], first['as_of'])
                self.assertEqual(HudInsights(self.evaluation).read('prs', DAY)['state'], 'unavailable')

    def test_tailscale_requires_private_https_and_exact_handler(self):
        name = 'demo.example.ts.net'
        host = name + ':443'
        device = {'Self': {'DNSName': name + '.'}, 'BackendState': 'Running'}
        def run(*args, **kwargs):
            data = config if 'serve' in args[0] else device
            return SimpleNamespace(stdout=json.dumps(data), returncode=0)
        with patch('hud_service._find_tailscale_exe', return_value='tailscale'), \
                patch('hud_service.subprocess.run', side_effect=run):
            for port, funnel, expected in [(93410, False, False), (9341, True, False), (9341, False, True)]:
                config = {'TCP': {'443': {'HTTPS': True}}, 'AllowFunnel': {host: funnel},
                          'Web': {host: {'Handlers': {'/': {'Proxy': f'http://127.0.0.1:{port}'}}}}}
                self.assertEqual(_probe_tailscale()['serve_url'], f'https://{name}/hud' if expected else None)
