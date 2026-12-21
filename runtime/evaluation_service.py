"""Deterministic evaluation jobs, daily review catch-up and cached projections."""
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from task_efficiency import build_report as build_efficiency_report, daily_summaries
from task_outputs import output_folder

EVALUATION_ROOT = Path(__file__).resolve().parent.parent / 'evaluation'
sys.path.insert(0, str(EVALUATION_ROOT))
from evaluation_config import load_config, output_dir, path_value
from codex_turns import CodexTurns
from hud_activity import AgentActivity
from hud_worklog import WorkLog

HKT = timezone(timedelta(hours=8))
TASK_TITLE = '每日 skill 评估机制（skill-evaluation）'


class EvaluationService:
    def __init__(self, store, evaluation_root=None, *, config_path=None):
        self.store = store
        self.root = Path(evaluation_root or EVALUATION_ROOT).resolve()
        self.config_path, config = load_config(config_path, default_root=self.root, optional_default=True)
        self.installed = self.config_path.is_file() and (self.root / 'eval_runner.py').is_file()
        self.output = output_dir(config)
        logs = [(source['id'].removesuffix('-archived'), path_value(source['path'], self.config_path.parent))
                for source in config.get('log_roots', [])]
        self.codex_turns = CodexTurns([path for key, path in logs if key == 'codex'])
        self.worklog = WorkLog(store.db, self.codex_turns.roots or None)
        self.agents = AgentActivity(store.db, self.codex_turns,
                                    [(key, path) for key, path in logs if key in ('claude', 'yonbuddy')])
        self._lock = threading.RLock()
        self._job = {'state': 'idle', 'message': '查看报告只读取已保存的统计。'}
        self._process = None
        self._thread = None
        self._closing = False
        self._cache = {}
        self._statistics_cache = {}
        self._daily_points = {}
        self._stop = threading.Event()
        self._monitor = None

    def start_catchup(self):
        if not self.installed or not (self.root / 'daily_review_config.json').is_file():
            return
        with self._lock:
            if not self._closing and self._monitor is None:
                self._monitor = threading.Thread(target=self._catchup_loop, name='daily-review-catchup', daemon=True)
                self._monitor.start()

    def _catchup_loop(self):
        while not self._stop.is_set():
            try:
                self.reconcile_reviews()
            except Exception:
                logging.exception('Daily evaluation catch-up will retry')
            self._stop.wait(60)

    @staticmethod
    def _due_reviews(config, clock):
        first = datetime.strptime(config['first_review_date_hkt'], '%Y-%m-%d').date()
        first_slot = config.get('first_review_slot_hkt')
        if first_slot:
            first_slot = datetime.strptime(first_slot, '%Y-%m-%d-%H').replace(tzinfo=HKT)
        for offset in range((clock.date() - first).days + 1):
            due = first + timedelta(days=offset)
            legacy = first_slot is None or due < first_slot.date()
            hours = [config['review_hour_hkt']] if legacy else config['review_hours_hkt']
            for hour in hours:
                cutoff = datetime(due.year, due.month, due.day, hour, tzinfo=HKT)
                if cutoff > clock or (not legacy and cutoff < first_slot):
                    continue
                yield due.isoformat() if legacy else cutoff.strftime('%Y-%m-%d-%H'), cutoff

    def reconcile_reviews(self, now=None):
        """Queue every due HKT review first, then prepare its deterministic inputs."""
        config = json.loads((self.root / 'daily_review_config.json').read_text(encoding='utf-8-sig'))
        clock = (now or datetime.now(HKT)).astimezone(HKT)
        task_id = config['task_id']
        with self.store.read_snapshot() as con:
            task = con.execute('SELECT paused FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not task or task['paused']:
                return
            folder = output_folder(con, task_id)
            if not folder:
                return
            known = {r['key']: dict(r) for r in con.execute(
                "SELECT id,key,state,checkpoint FROM items WHERE task_id=? AND key LIKE 'daily-eval-review:%'", (task_id,))}

        pending = []
        for slot, cutoff in self._due_reviews(config, clock):
            due = cutoff.date()
            review_date = due.isoformat()
            key = 'daily-eval-review:' + slot
            item = known.get(key)
            day = (due - timedelta(days=1)).isoformat()
            if item is None:
                payload = {'review_date_hkt': review_date, 'report_day_hkt': day,
                           'cutoff_hkt': cutoff.isoformat(), 'report': str(self.output / day / 'report.json')}
                if slot != review_date:
                    payload['review_slot_hkt'] = slot
                    payload['business_review_source'] = config.get('business_review_source', 'local_session_log')
                    payload['log_root_config'] = str(self.config_path)
                validator = {'type': 'json_file', 'path': str(Path(folder) / 'reviews' / slot / 'validation.json'),
                             'json_path': 'passed', 'expected': True}
                item = self.store.add_item(task_id, key, 'Eval × AI Radar 复盘 ' + slot,
                                           payload=payload, validator=validator)
            if item['state'] == 'pending':
                checkpoint = item['checkpoint']
                if isinstance(checkpoint, str):
                    checkpoint = json.loads(checkpoint)
                pending.append((item['id'], day, checkpoint))
        for item_id, day, checkpoint in pending:
            if self._stop.is_set():
                break
            ready = self._statistics_receipt(day)
            if ready and all(checkpoint.get(key) == value for key, value in ready.items()):
                continue
            if ready is None:
                if clock.timestamp() < checkpoint.get('statistics_retry_at', 0):
                    continue
                if not self._record_statistics(item_id, {'statistics_state': 'pending'}):
                    continue
                with self._lock:
                    if self._job['state'] == 'running' or self._closing:
                        break
                    self.refresh(day, reuse_complete=True)
                    job = self._job
                    thread = self._thread
                thread.join()
                ready = self._statistics_receipt(day)
                if ready is None:
                    if self._stop.is_set():
                        break
                    with self._lock:
                        status = {k: job[k] for k in ('message', 'log') if k in job}
                        if job['state'] == 'completed':
                            status['message'] = '统计进程已退出，但未读到该日期完整的评估报告。'
                    self._record_statistics(item_id, {'statistics_state': 'pending', 'statistics_error': status,
                                                      'statistics_retry_at': clock.timestamp() + 900})
                    continue
            self._record_statistics(item_id, ready)

    def _statistics_receipt(self, day):
        try:
            folder = self.output / day
            if not (folder / 'report.md').is_file():
                return None
            with self._lock:
                stat = (folder / 'report.json').stat()
                version = (stat.st_mtime_ns, stat.st_size)
                cached = self._statistics_cache.get(day)
                if cached and cached[0] == version:
                    return cached[1]
                report, digest = self._report(day)
                if (report.get('schema_version', 0) >= 3 and report.get('window', {}).get('completeness') == 'complete'
                        and isinstance(report.get('coverage', {}).get('sources'), list)
                        and isinstance(report.get('token_usage'), dict) and isinstance(report.get('operational'), dict)):
                    receipt = {'statistics_state': 'ready', 'report_sha256': digest,
                               'review_guide': str(self.root / 'daily_review.md'),
                               'improvement_history': str(self.output / 'improvement-history.json')}
                    self._statistics_cache[day] = (self._cache[day][0], receipt)
                    return receipt
        except (ValueError, OSError, TypeError, AttributeError):
            pass
        return None

    def _record_statistics(self, item_id, statistics):
        """Only update unclaimed work. A claim or completion owns its checkpoint."""
        with self.store.tx() as con:
            item = self.store.row(con, 'items', item_id)
            if item['state'] != 'pending':
                return False
            old = json.loads(item['checkpoint'])
            checkpoint = dict(old)
            for key in ('statistics_error', 'statistics_retry_at', 'report_sha256'):
                checkpoint.pop(key, None)
            checkpoint.update(statistics)
            if checkpoint != old:
                con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                            (json.dumps(checkpoint, ensure_ascii=False), item_id))
                self.store.event(con, item['task_id'], item_id, 'review_statistics', statistics)
            return True

    @staticmethod
    def day(value):
        if not isinstance(value, str):
            raise ValueError('请选择一个 HKT 日期。')
        try:
            parsed = datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError:
            raise ValueError('日期格式应为 YYYY-MM-DD。')
        if parsed.isoformat() != value or parsed > datetime.now(HKT).date():
            raise ValueError('请选择今天或更早的 HKT 日期。')
        return value

    def dates(self):
        result = []
        if self.output.is_dir():
            for path in self.output.glob('????-??-??/report.json'):
                try:
                    result.append(self.day(path.parent.name))
                except ValueError:
                    continue
        return sorted(set(result), reverse=True)

    def report_path(self, date, format='json'):
        date = self.day(date)
        if format not in ('json', 'md'):
            raise ValueError('报告格式不可用。')
        path = self.output / date / ('report.' + format)
        if not path.is_file():
            raise ValueError('该日期还没有报告，请先更新统计。')
        return path

    def _report(self, date):
        path = self.report_path(date)
        stat = path.stat()
        key = (stat.st_mtime_ns, stat.st_size)
        cached = self._cache.get(date)
        if cached and cached[0] == key:
            return cached[1], cached[2]
        raw = path.read_bytes()
        report = json.loads(raw.decode('utf-8-sig'))
        if report.get('date_hkt') != date:
            raise ValueError('报告内日期与所选日期不一致，需要重新生成。')
        fingerprint = hashlib.sha256(raw).hexdigest()
        self._cache[date] = (key, report, fingerprint, raw)
        if len(self._cache) > 3:
            del self._cache[next(iter(self._cache))]
        return report, fingerprint

    def daily_comparison(self, end):
        """Consecutive HKT dates; a missing report never shifts the baseline."""
        from hud_operations import daily_point

        end_day = datetime.fromisoformat(self.day(end)).date()
        dates = [(end_day - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
        points, missing = {}, {}
        with self._lock:
            now = time.monotonic()
            for date in dates:
                path = self.output / date / 'report.json'
                stat = path.stat() if self.installed and path.is_file() else None
                key = (stat.st_mtime_ns, stat.st_size) if stat else None
                cached = self._daily_points.get(date)
                if cached and cached[0] == key and now < cached[1]:
                    points[date] = cached[2]
                else:
                    missing[date] = (key, self._report(date)[0] if stat else {})
            if missing:
                usage = {date: report.get('token_usage') for date, (_, report) in missing.items()}
                try:
                    summaries = daily_summaries(self.store.db, usage)
                except (OSError, ValueError, sqlite3.Error):
                    # The independent log report is still useful. Leave ledger
                    # metrics unknown and try a fresh read on the next visit.
                    summaries = {}
                for date, (key, report) in missing.items():
                    point = daily_point(date, report, summaries.get(date, {}))
                    points[date] = point
                    if date in summaries:
                        self._daily_points[date] = (key, now + 120, point)
                while len(self._daily_points) > 32:
                    del self._daily_points[next(iter(self._daily_points))]
        return [points[date] for date in dates]

    def hud_report(self, date):
        """Compact local log coverage for the HUD; exclude evidence, paths and session IDs."""
        day = self.day(date)
        with self._lock:
            dates = self.dates()
            if day not in dates:
                return {'available': False, 'latest': dates[0] if dates else None}
            report, _ = self._report(day)
            usage = {u['harness']: u for u in (report.get('token_usage') or {}).get('by_harness', [])}
            harnesses = []
            for row in (report.get('operational') or {}).get('harnesses', []):
                metrics = row['metrics']
                tokens = usage.get(row['id'], {})
                harnesses.append({
                    'id': row['id'], 'sessions': row['active_sessions'],
                    'calls': metrics['calls'], 'failures': metrics['failures'], 'unknown': metrics['unknown'],
                    'coverage': tokens.get('coverage_status'),
                    'tokens': {field: (tokens.get('totals') or {}).get(field)
                               for field in ('input_tokens', 'output_tokens', 'cached_input_tokens')},
                })
            return {'available': True, 'harnesses': harnesses,
                    'generated': report.get('generated_at_hkt'),
                    'window': (report.get('window') or {}).get('completeness')}

    def view(self, date=None):
        with self._lock:
            dates = self.dates()
            today = datetime.now(HKT).date()
            default = next((day for day in dates if day < today.isoformat()),
                           dates[0] if dates else (today - timedelta(days=1)).isoformat())
            selected = self.day(date) if date else default
            result = {'date': selected, 'dates': dates, 'job': dict(self._job), 'available': False,
                      'message': '当日暂无报告，点击「更新此日统计」生成。'}
            if not self.installed:
                return {**result, 'efficiency': self.efficiency(selected),
                        'message': '评估组件尚未安装，任务工作台仍可照常使用。'}
            if not (self.output / selected / 'report.json').is_file():
                return {**result, 'efficiency': self.efficiency(selected)}
            report, fingerprint = self._report(selected)
            token_usage = report.get('token_usage')
            # The downloadable report retains the full record/session ledger.
            # The page needs summaries, not thousands of duplicated log locators.
            usage_view = {key: token_usage.get(key) for key in
                          ('schema_version', 'source', 'semantics', 'coverage', 'by_harness', 'implementation_sha256')} if token_usage else None
            result.update(token_usage=usage_view,
                          efficiency=self.efficiency(selected, token_usage))
            coverage = report.get('coverage') or {}
            warnings = []
            for source in coverage.get('sources', []):
                if not source.get('exists'):
                    warnings.append(f"{source['id']} 日志目录缺失。")
                elif source.get('role') == 'primary' and not source.get('files_scanned'):
                    warnings.append(f"{source['id']} 在所选日期没有扫描样本，请核对日志来源。")
            if coverage.get('parse_errors') or coverage.get('read_errors') or coverage.get('timestamp_gaps') or coverage.get('unparsed_rows'):
                warnings.append('部分日志记录未能完整解析，统计覆盖存在缺口。')
            routes = (report.get('yoncode_strategy') or {}).get('metrics', {})
            result['route_metrics'] = {
                route: {key: counts[key] for key in ('used', 'missed', 'blocked', 'unknown')}
                for route, counts in routes.items()
            }
            operational = report.get('operational')
            if not operational:
                warnings.append('这是旧版报告，尚无分运行端的工具组统计；更新该日期后可补齐。')
            return {**result, 'available': True, 'schema_version': report.get('schema_version'),
                    'coordination_receipt_version': (operational or {}).get('coordination_receipt_version'),
                    'generated_at_hkt': report.get('generated_at_hkt'), 'window': report.get('window'),
                    'coverage': coverage, 'warnings': warnings, 'fingerprint': fingerprint,
                    'harnesses': (operational or {}).get('harnesses', []),
                    'legacy_skills': [{k: row.get(k) for k in ('name', 'invoked_sessions', 'usage_share', 'calls', 'failures', 'unknown', 'observation_status')}
                                      for row in report.get('skills', [])] if not operational else [],
                    'limitations': report.get('limitations', []),
                    'message': '报告已生成。'}

    def efficiency(self, date, token_usage=None):
        """Read task events even when the dated log report is unavailable."""
        date = self.day(date)
        try:
            return build_efficiency_report(self.store.db, date, token_usage=token_usage)
        except (OSError, ValueError, sqlite3.Error) as error:
            return {'available': False, 'date': date, 'message': '任务效率记录暂不可读：' + str(error)}

    def efficiency_export(self, date):
        date = self.day(date)
        with self._lock:
            usage = None
            if (self.output / date / 'report.json').is_file():
                report, _ = self._report(date)
                usage = report.get('token_usage')
            return self.efficiency(date, usage)

    def refresh(self, date=None, *, reuse_complete=False):
        if not self.installed:
            raise ValueError('评估组件尚未安装，无法生成报告。')
        date = self.day(date or (datetime.now(HKT).date() - timedelta(days=1)).isoformat())
        with self._lock:
            if self._closing:
                raise ValueError('服务正在停止，请稍后重试。')
            if self._job['state'] == 'running':
                return {**self._job, 'coalesced': True}
            self._job = {'state': 'running', 'date': date, 'started_at': time.time(), 'message': '正在读取日志并计算统计；没有调用模型。'}
            self._thread = threading.Thread(target=self._run, args=(date, reuse_complete), name='deterministic-evaluation', daemon=True)
            self._thread.start()
            return dict(self._job)

    def _run(self, date, reuse_complete=False):
        process = None
        try:
            logs = Path(self.store.db).parent / 'evaluation-runs'
            logs.mkdir(parents=True, exist_ok=True)
            log = logs / (date + '-' + str(time.time_ns()) + '.log')
            with log.open('wb') as stream:
                with self._lock:
                    if self._closing:
                        raise RuntimeError('服务已停止，本次统计未启动。')
                    command = [sys.executable, '-X', 'utf8', str(self.root / 'eval_runner.py'),
                               '--config', str(self.config_path), '--date', date]
                    if reuse_complete:
                        command.append('--reuse-complete')
                    process = subprocess.Popen(command,
                        cwd=self.root, stdout=stream, stderr=subprocess.STDOUT,
                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    self._process = process
                    self._job.update(pid=process.pid, log=str(log))
                try:
                    code = process.wait(timeout=900)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=10)
                    raise RuntimeError('本次统计耗时过长，已停止；原报告和日志保留。')
            if code:
                raise RuntimeError('统计未完成，请查看运行记录；已有报告会保留。其他评估正在运行时也会出现此状态。')
            with self._lock:
                self._job.update(state='completed', finished_at=time.time(), message='统计已更新。')
        except Exception as error:
            with self._lock:
                self._job.update(state='failed', finished_at=time.time(), message=str(error))
        finally:
            with self._lock:
                if self._process is process:
                    self._process = None

    def triage(self, date, harness, kind, name, fingerprint):
        """A user explicitly files one observed group; never enable execution."""
        with self._lock:
            report, current = self._report(self.day(date))
            if fingerprint != current:
                raise ValueError('报告已更新，请刷新后根据新报告登记。')
            if kind not in ('skills', 'repositories', 'components', 'tools'):
                raise ValueError('请选择需要排查的统计项。')
            rows = (report.get('operational') or {}).get('harnesses', [])
            view = next((r for r in rows if r['id'] == harness), None)
            metric = next((r for r in (view or {}).get(kind, []) if r['name'] == name), None)
            if not metric or not metric.get('failures'):
                raise ValueError('该项没有已确认的工具失败，不登记失败排查。')
            tasks = self.store.list_tasks()
            task = next((t for t in tasks if t['title'] == TASK_TITLE), None)
            if not task:
                task = self.store.create_task(TASK_TITLE, '按原始调用证据排查失败，记录可复现用例或明确排除理由；不重放业务写入。', project_tag='skill-evaluation')
            calls = [c for c in (report.get('operational') or {}).get('observed_tool_calls', [])
                     if c['harness'] == harness and c['status'] == 'failures']
            if kind == 'skills':
                calls = [c for c in calls if name in c['skills']]
            elif kind == 'repositories':
                names = {s['name'] for s in view['skills'] if s['repository'] == name}
                calls = [c for c in calls if names.intersection(c['skills'])]
            elif kind == 'tools':
                calls = [c for c in calls if (c.get('namespace') + '::' if c.get('namespace') else '') + c['name'] == name]
            else:
                def component(c):
                    namespace, tool = c.get('namespace') or '', c['name']
                    if namespace.startswith('mcp__'):
                        return namespace
                    if tool.startswith('mcp__') and '__' in tool[5:]:
                        return 'mcp__' + tool[5:].rsplit('__', 1)[0]
                    return namespace or 'native'
                calls = [c for c in calls if component(c) == name]
            if not calls:
                raise ValueError('报告缺少可追溯的失败调用，请更新统计后再登记。')
            if len(calls) != metric['failures']:
                raise ValueError('失败计数与明细不一致，请更新统计后再登记。')
            failures = sorted([{k: c.get(k) for k in ('file', 'line', 'call_id', 'namespace', 'name', 'error_type', 'args_hash', 'session_key')}
                               for c in calls], key=lambda c: (c['file'], c['line'], c['call_id']))
            stable = json.dumps([date, harness, kind, name, failures], ensure_ascii=False, sort_keys=True)
            signature = hashlib.sha256(stable.encode()).hexdigest()[:24]
            known = self.store.get_task(task['id'])
            existing = next((i for i in known['items'] if i['key'] == 'eval:' + signature), None)
            if existing:
                return {'task_id': task['id'], 'item_id': existing['id'], 'key': existing['key'], 'execution_requested': False, 'existing': True}
            folder = known.get('output_folder')
            if not folder:
                folder = str(Path(self.store.db).parent / 'outputs' / task['id'])
                self.store.set_output_folder(task['id'], folder)
            snapshot = Path(folder) / 'triage-sources' / (current + '.json')
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            if not snapshot.exists():
                snapshot.write_bytes(self._cache[date][3])
            elif hashlib.sha256(snapshot.read_bytes()).hexdigest() != current:
                raise ValueError('已有证据快照内容不符，请核对后再登记。')
            item = self.store.add_item(task['id'], 'eval:' + signature,
                f"排查 {name}（{harness}，{date}）的 {metric['failures']} 次工具失败",
                payload={'date': date, 'harness': harness, 'kind': kind, 'name': name,
                         'report': str(snapshot), 'report_sha256': current,
                         'failures': metric['failures'], 'unknown': metric['unknown'],
                         'evidence': failures[:20], 'evidence_count': len(failures),
                         'instruction': 'Read full report evidence. Record regression cases or explicit exclusions; do not replay business mutations.'})
            return {'task_id': task['id'], 'item_id': item['id'], 'key': item['key'], 'execution_requested': False}

    def close(self):
        self._stop.set()
        with self._lock:
            self._closing = True
            process, thread = self._process, self._thread
            if process and process.poll() is None:
                process.terminate()
        if thread:
            thread.join(timeout=12)
        if self._monitor:
            self._monitor.join(timeout=12)
