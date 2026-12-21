"""Focused tests for the manual, deterministic evaluation service."""
import hashlib
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import time
import unittest
import runtime as task_runtime
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evaluation_service import EvaluationService, EVALUATION_ROOT, HKT, TASK_TITLE  # noqa: E402


class Store:
    def __init__(self, root):
        self.db = str(Path(root) / 'tasks.sqlite3')
        self.tasks, self.items = [], []
        self.created = 0
    def list_tasks(self): return list(self.tasks)
    def create_task(self, title, goal, project_tag=None):
        self.created += 1
        task = {'id': 'task1', 'title': title, 'goal': goal, 'project_tag': project_tag}
        self.tasks.append(task)
        return task
    def add_item(self, task_id, key, title, payload=None, **kwargs):
        existing = next((i for i in self.items if i['key'] == key), None)
        if existing: return existing
        item = {'id': 'item' + str(len(self.items) + 1), 'task_id': task_id, 'key': key,
                'title': title, 'payload': payload or {}}
        self.items.append(item)
        return item
    def get_task(self, task_id):
        task = next(t for t in self.tasks if t['id'] == task_id)
        return {**task, 'items': list(self.items), 'output_folder': str(Path(self.db).parent / 'outputs' / task_id)}
    def set_output_folder(self, task_id, path): return path


class Proc:
    _pid = 42000
    def __init__(self, code=0, gate=None):
        Proc._pid += 1
        self.pid, self.code, self.gate = Proc._pid, code, gate
        self.terminated = False
    def wait(self, timeout=None):
        if self.gate:
            if not self.gate.wait(timeout): raise TimeoutError('gate timeout')
        return self.code
    def poll(self): return None if self.gate and not self.gate.is_set() and not self.terminated else self.code
    def terminate(self):
        self.terminated = True
        if self.gate: self.gate.set()
    def kill(self): self.terminated = True


class EvaluationServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.eval_root = self.base / 'eval'
        self.eval_root.mkdir()
        (self.eval_root / 'config.json').write_text(json.dumps({'output_dir': 'out'}), encoding='utf-8')
        (self.eval_root / 'eval_runner.py').write_text('# deterministic fixture', encoding='utf-8')
        self.store = Store(self.base)
        self.service = EvaluationService(self.store, self.eval_root)
    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()

    def put_report(self, date='2026-11-16'):
        out = self.eval_root / 'out' / date
        out.mkdir(parents=True)
        report = {'date_hkt': date, 'schema_version': 2, 'generated_at_hkt': '2026-11-17 00:10:00',
                  'window': {'completeness': 'complete'}, 'coverage': {'sources': [], 'active_sessions': 1},
                  'operational': {'harnesses': [{'id': 'yonclaw', 'skills': [], 'repositories': [], 'components': [],
                      'tools': [{'name': 'mcp__drive::mcp__drive__search', 'failures': 1, 'unknown': 0,
                                 'evidence': [{'status': 'failures', 'call_id': 'c1'}]}]}],
                      'observed_tool_calls': [{'harness': 'yonclaw', 'status': 'failures', 'namespace': 'mcp__drive',
                          'name': 'mcp__drive__search', 'skills': [], 'file': 'session.jsonl', 'line': 4,
                          'call_id': 'c1', 'error_type': 'timeout', 'args_hash': 'same', 'session_key': 's1'}]},
                  'limitations': []}
        path = out / 'report.json'
        path.write_text(json.dumps(report), encoding='utf-8')
        return path

    def test_get_projection_is_cached_dated_and_never_runs_runner(self):
        self.put_report()
        with patch('evaluation_service.subprocess.Popen', side_effect=AssertionError('GET executed runner')) as spawn:
            first = self.service.view('2026-11-16')
            second = self.service.view('2026-11-16')
        self.assertTrue(first['available'])
        self.assertEqual(first['fingerprint'], second['fingerprint'])
        self.assertEqual('idle', first['job']['state'])
        self.assertEqual('yonclaw', first['harnesses'][0]['id'])
        spawn.assert_not_called()

    def test_default_prefers_latest_past_report_but_explicit_today_remains_available(self):
        today = datetime.now(HKT).date()
        yesterday = (today - timedelta(days=1)).isoformat()
        today_text = today.isoformat()
        self.put_report(yesterday)
        current_path = self.put_report(today_text)
        current_report = json.loads(current_path.read_text(encoding='utf-8'))
        current_report['window']['completeness'] = 'partial'
        current_path.write_text(json.dumps(current_report), encoding='utf-8')

        default = self.service.view()
        explicit = self.service.view(today_text)
        self.assertEqual(yesterday, default['date'])
        self.assertEqual(today_text, explicit['date'])
        self.assertEqual('partial', explicit['window']['completeness'])

    def test_missing_optional_component_is_a_readable_unavailable_projection(self):
        (self.eval_root / 'eval_runner.py').unlink()
        service = EvaluationService(self.store, self.eval_root)
        self.addCleanup(service.close)
        result = service.view('2026-11-16')
        self.assertFalse(result['available'])
        self.assertIn('尚未安装', result['message'])

    def test_refresh_is_explicit_singleflight_and_preserves_another_runner_lock(self):
        gate, started = threading.Event(), threading.Event()
        process = Proc(code=1, gate=gate)
        lock = self.eval_root / 'out' / 'run.lock'
        lock.parent.mkdir(parents=True)
        lock.write_text('999999', encoding='utf-8')
        with patch('evaluation_service.subprocess.Popen', side_effect=lambda *a, **k: (started.set() or process)) as spawn:
            initial = self.service.refresh('2026-11-16')
            self.assertEqual('running', initial['state'])
            self.assertTrue(started.wait(2))
            second = self.service.refresh('2026-11-16')
            self.assertTrue(second.get('coalesced'))
            gate.set()
            self.service._thread.join(3)
        self.assertEqual(1, spawn.call_count)
        self.assertEqual('failed', self.service.view('2026-11-16')['job']['state'])
        self.assertEqual('999999', lock.read_text(encoding='utf-8'))

    def test_close_terminates_only_its_owned_process(self):
        gate, started = threading.Event(), threading.Event()
        process = Proc(gate=gate)
        with patch('evaluation_service.subprocess.Popen', side_effect=lambda *a, **k: (started.set() or process)):
            self.service.refresh('2026-11-16')
            self.assertTrue(started.wait(2))
            self.service.close()
        self.assertTrue(process.terminated)
        self.assertTrue(gate.is_set())
        self.assertFalse(self.service._thread.is_alive())

    def test_triage_is_idempotent_evidence_backed_and_rejects_stale_fingerprint(self):
        path = self.put_report()
        current = hashlib.sha256(path.read_bytes()).hexdigest()
        view = self.service.view('2026-11-16')
        with self.assertRaisesRegex(ValueError, '报告已更新'):
            self.service.triage('2026-11-16', 'yonclaw', 'tools', 'mcp__drive::mcp__drive__search', 'old')
        first = self.service.triage('2026-11-16', 'yonclaw', 'tools', 'mcp__drive::mcp__drive__search', current)
        second = self.service.triage('2026-11-16', 'yonclaw', 'tools', 'mcp__drive::mcp__drive__search', current)
        self.assertEqual(first['item_id'], second['item_id'])
        self.assertFalse(first['execution_requested'])
        self.assertEqual(1, self.store.created)
        self.assertEqual([{'file': 'session.jsonl', 'line': 4, 'call_id': 'c1', 'namespace': 'mcp__drive',
                           'name': 'mcp__drive__search', 'error_type': 'timeout', 'args_hash': 'same',
                           'session_key': 's1'}], self.store.items[0]['payload']['evidence'])
        old_snapshot = Path(self.store.items[0]['payload']['report'])
        self.assertTrue(old_snapshot.is_file())
        self.assertEqual(current, hashlib.sha256(old_snapshot.read_bytes()).hexdigest())
        updated = json.loads(path.read_text(encoding='utf-8'))
        updated['operational']['observed_tool_calls'][0].update(call_id='c2', args_hash='changed')
        path.write_text(json.dumps(updated), encoding='utf-8')
        revised = hashlib.sha256(path.read_bytes()).hexdigest()
        third = self.service.triage('2026-11-16', 'yonclaw', 'tools', 'mcp__drive::mcp__drive__search', revised)
        self.assertNotEqual(first['item_id'], third['item_id'])
        self.assertEqual(2, len(self.store.items))
        self.assertEqual(current, hashlib.sha256(old_snapshot.read_bytes()).hexdigest())
        self.assertEqual(revised, hashlib.sha256(Path(self.store.items[1]['payload']['report']).read_bytes()).hexdigest())
        self.assertEqual(view['fingerprint'], current)


class ReviewCatchupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.eval_root = self.base / 'evaluation'
        self.eval_root.mkdir()
        (self.eval_root / 'config.json').write_text(json.dumps({'output_dir': 'out'}), encoding='utf-8')
        (self.eval_root / 'eval_runner.py').write_text('# fixture', encoding='utf-8')
        self.db = self.base / 'tasks.sqlite3'
        self.store = task_runtime.Store(self.db)
        self.task = self.store.create_task('daily review catch-up', 'prepare dated review inputs')
        (self.eval_root / 'daily_review_config.json').write_text(json.dumps({
            'task_id': self.task['id'], 'first_review_date_hkt': '2026-11-18', 'review_hour_hkt': 17,
        }), encoding='utf-8')
        self.service = EvaluationService(self.store, self.eval_root)
        due, report_day = '2026-11-18', '2026-11-17'
        task_folder = Path(self.store.get_task(self.task['id'])['output_folder'])
        evidence_file = task_folder / 'reviews' / due / 'validation.json'
        evidence_file.parent.mkdir(parents=True)
        evidence_file.write_text('{"passed":true}', encoding='utf-8')
        payload = {'review_date_hkt': due, 'report_day_hkt': report_day,
                   'cutoff_hkt': '2026-11-18T17:00:00+08:00',
                   'report': str(self.eval_root / 'out' / report_day / 'report.json')}
        self.completed = self.store.add_item(self.task['id'], 'daily-eval-review:' + due,
            'Eval × AI Radar 复盘 ' + due, payload=payload,
            validator={'type': 'json_file', 'path': str(evidence_file), 'json_path': 'passed', 'expected': True})
        completed_claim = self.store.claim(self.task['id'], 'fixture')
        self.store.checkpoint(self.completed['id'], completed_claim['claim_token'],
                              {'statistics_state': 'human-reviewed', 'keep': 'completed row'})
        self.store.complete(completed_claim['id'], completed_claim['claim_token'], {
            'summary': 'review fixture complete', 'source': 'fixture', 'expected': 'done', 'observed': 'done'})

    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()

    def test_migration_and_catchup_create_each_due_slot_once(self):
        config = {'task_id': self.task['id'], 'first_review_date_hkt': '2026-11-18',
                  'review_hour_hkt': 17, 'first_review_slot_hkt': '2026-11-25-21',
                  'review_hours_hkt': [9, 21]}
        (self.eval_root / 'daily_review_config.json').write_text(json.dumps(config), encoding='utf-8')
        with patch.object(self.service, '_statistics_receipt', return_value={'statistics_state': 'ready'}):
            self.service.reconcile_reviews(datetime(2026, 11, 26, 9, 0, tzinfo=HKT))
            first = self.store.get_task(self.task['id'])['items']
            self.service.reconcile_reviews(datetime(2026, 11, 26, 20, 59, tzinfo=HKT))
            again = self.store.get_task(self.task['id'])['items']
        self.assertEqual([item['id'] for item in first], [item['id'] for item in again])
        keys = [item['key'] for item in first]
        self.assertIn('daily-eval-review:2026-11-24', keys)
        self.assertNotIn('daily-eval-review:2026-11-25', keys)
        self.assertNotIn('daily-eval-review:2026-11-25-09', keys)
        self.assertEqual(keys[-2:], ['daily-eval-review:2026-11-25-21', 'daily-eval-review:2026-11-26-09'])
        self.assertEqual(first[0]['id'], self.completed['id'])
        self.assertEqual(first[0]['state'], 'completed')
        self.assertEqual(first[-1]['payload']['report_day_hkt'], '2026-11-25')
        self.assertEqual(first[-1]['payload']['cutoff_hkt'], '2026-11-26T09:00:00+08:00')

    def test_catchup_is_idempotent_reads_complete_reports_and_preserves_newest_latest(self):
        output = self.eval_root / 'out'
        output.mkdir()
        for day in ('2026-11-17', '2026-11-18', '2026-11-19'):
            folder = output / day
            folder.mkdir()
            report = {'date_hkt': day, 'schema_version': 3,
                      'window': {'completeness': 'complete'}, 'coverage': {'sources': []},
                      'token_usage': {'records': []}, 'operational': {'harnesses': []}}
            (folder / 'report.json').write_text(json.dumps(report), encoding='utf-8')
            (folder / 'report.md').write_text('Complete report ' + day, encoding='utf-8')
        newest = {'date_hkt': '2026-11-19', 'marker': 'latest'}
        latest_json = output / 'latest.json'
        latest_md = output / 'latest.md'
        latest_json.write_text(json.dumps(newest), encoding='utf-8')
        latest_md.write_text('latest report remains newest', encoding='utf-8')

        now = datetime(2026, 11, 20, 18, 0, tzinfo=HKT)
        self.service.reconcile_reviews(now)
        first = self.store.get_task(self.task['id'])['items']
        self.assertEqual(['daily-eval-review:2026-11-18', 'daily-eval-review:2026-11-19',
                          'daily-eval-review:2026-11-20'], [item['key'] for item in first])
        self.assertEqual(['2026-11-17', '2026-11-18', '2026-11-19'],
                         [item['payload']['report_day_hkt'] for item in first])
        self.assertEqual('completed', first[0]['state'])
        self.assertEqual({'statistics_state': 'human-reviewed', 'keep': 'completed row'}, first[0]['checkpoint'])
        self.assertTrue(all(item['checkpoint']['statistics_state'] == 'ready' for item in first[1:]))
        self.assertTrue(all(item['checkpoint']['improvement_history'] == str(output / 'improvement-history.json') for item in first[1:]))
        self.assertTrue(all(item['checkpoint']['review_guide'] == str(self.eval_root / 'daily_review.md') for item in first[1:]))
        self.assertTrue(all(item['state'] == 'pending' for item in first[1:]), 'statistics prep must not claim reviews')
        self.assertEqual(newest, json.loads(latest_json.read_text(encoding='utf-8')))
        self.assertEqual('latest report remains newest', latest_md.read_text(encoding='utf-8'))

        self.service.reconcile_reviews(now)
        again = self.store.get_task(self.task['id'])['items']
        self.assertEqual([item['id'] for item in first], [item['id'] for item in again])
        self.assertEqual(3, len(again), 'rerun must not create duplicate review keys')
        self.assertEqual(newest, json.loads(latest_json.read_text(encoding='utf-8')))

class ExternalEvaluationConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('YONCLAW_EVALUATION_CONFIG', None)
        self.store = task_runtime.Store(self.root / 'ledger.sqlite3')

    def config(self, name):
        folder = self.root / name
        folder.mkdir()
        (folder / 'original-profiles.json').write_text('{}', encoding='utf-8')
        path = folder / 'config.json'
        path.write_text(json.dumps({
            'profiles': 'original-profiles.json', 'registry': 'missing', 'install_root': 'missing',
            'output_dir': 'reports', 'primary_log_source': name,
            'log_search_paths': [], 'log_roots': [{'id': name, 'path': 'original-sessions', 'role': 'primary'}],
        }), encoding='utf-8')
        return path

    def service(self, *args, **kwargs):
        service = EvaluationService(self.store, *args, **kwargs)
        self.addCleanup(service.close)
        return service

    def test_dashboard_config_priority_and_invalid_override_fail_closed(self):
        default, external, explicit = [self.config(name) for name in ('default', 'external', 'explicit')]
        (default.parent / 'eval_runner.py').write_text('# fixture', encoding='utf-8')
        baseline = self.service(default.parent)
        self.assertEqual(default, baseline.config_path)
        self.assertEqual(default.parent / 'reports', baseline.output)
        os.environ['YONCLAW_EVALUATION_CONFIG'] = str(external)
        selected = self.service(default.parent)
        self.assertEqual(external, selected.config_path)
        self.assertEqual(external.parent / 'reports', selected.output)
        override = self.service(default.parent, config_path=explicit)
        self.assertEqual(explicit, override.config_path)
        self.assertEqual(explicit.parent / 'reports', override.output)
        os.environ['YONCLAW_EVALUATION_CONFIG'] = str(self.root / 'missing.json')
        with self.assertRaises(FileNotFoundError):
            EvaluationService(self.store, default.parent)
        self.assertEqual(explicit, self.service(default.parent, config_path=explicit).config_path)
        external.write_text('{broken', encoding='utf-8')
        with self.assertRaises(ValueError):
            EvaluationService(self.store, default.parent, config_path=external)

    def test_dashboard_launches_real_cli_with_same_config_and_reads_external_report(self):
        selected, later_environment = self.config('original-host'), self.config('different-host')
        os.environ['YONCLAW_EVALUATION_CONFIG'] = str(selected)
        service = self.service(EVALUATION_ROOT)
        self.assertTrue(service.installed)
        # A changed inherited environment cannot redirect an existing service's
        # generator away from the configuration used by its report reader.
        os.environ['YONCLAW_EVALUATION_CONFIG'] = str(later_environment)
        with patch('evaluation_service.subprocess.Popen', wraps=subprocess.Popen) as spawn:
            service.refresh('2026-11-16')
            service._thread.join(15)
            self.assertFalse(service._thread.is_alive())
        self.assertEqual('completed', service._job['state'], service._job)
        command = spawn.call_args.args[0]
        self.assertEqual(str(selected.resolve()), command[command.index('--config') + 1])
        path = service.report_path('2026-11-16')
        self.assertEqual(selected.parent / 'reports' / '2026-11-16' / 'report.json', path)
        report = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual('original-host', report['coverage']['primary_source'])
        self.assertEqual(str(selected.parent / 'original-sessions'), report['coverage']['sources'][0]['path'])
        self.assertFalse((later_environment.parent / 'reports').exists())
        view = service.view('2026-11-16')
        self.assertTrue(view['available'])
        self.assertEqual(report['coverage'], view['coverage'])


if __name__ == '__main__':
    unittest.main()
