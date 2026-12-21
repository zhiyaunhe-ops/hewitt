"""Read-only operations, delivery history and improvement measurements for the HUD."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta
import ctypes
import json
from pathlib import Path
import sqlite3
import statistics
import sys
import time
from uuid import UUID

from task_efficiency import HKT, build_report


def memory():
    if sys.platform != 'win32':
        return None
    class Status(ctypes.Structure):
        _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32)] + [
            (key, ctypes.c_uint64) for key in ('physical', 'available', 'limit', 'commit',
                                             'virtual', 'free_virtual', 'extended')]
    status = Status()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return {'available': status.available >> 20, 'commit': status.commit >> 20, 'load': status.load}


def connect(db):
    return sqlite3.connect(Path(db).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)


def output_rate(sessions, now):
    """Same minimum response length and five-minute window as the local start gate."""
    rates = []
    for session in sessions:
        try:
            ident = str(UUID(session))
        except (TypeError, ValueError, AttributeError):
            continue
        root = Path.home() / '.yoncode' / 'projects'
        path = next(root.glob(f'*/transcripts/{ident}.jsonl'), None)
        if not path:
            continue
        try:
            with path.open('rb') as stream:
                offset = max(0, stream.seek(0, 2) - 2**22)
                stream.seek(offset)
                if offset:
                    stream.readline()
                for line in stream:
                    if b'inference_ended' not in line:
                        continue
                    try:
                        event = json.loads(line)
                        if event['type'] != 'inference_ended' or event['sessionId'] != ident:
                            continue
                        age = now - datetime.fromisoformat(event['timestamp']).timestamp()
                        meta = event['metadata']
                        tokens, ms = meta['usage']['outputTokens'], meta['durationMs']
                        if 0 <= age < 300 and tokens >= 128 and ms > 0:
                            rates.append(tokens * 1000 / ms)
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            continue
    return {'tps': round(statistics.median(rates), 1) if rates else None, 'samples': len(rates)}


def pulse(db, binding):
    now = time.time()
    with closing(connect(db)) as con:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        slots = dict(con.execute("""SELECT state,count(*) FROM provider_slots
            WHERE provider='yoncode' AND released_at IS NULL GROUP BY state""")) if 'provider_slots' in tables else {}
        progress = con.execute("""SELECT count(DISTINCT item_id),count(*),max(at) FROM events
            WHERE action='progress_observed' AND at BETWEEN ? AND ?""", (now - 300, now)).fetchone()
        sessions = [r[0] for r in con.execute("""SELECT DISTINCT provider_session_id FROM attempts
            WHERE provider='yoncode' AND provider_session_id IS NOT NULL AND (finished IS NULL OR finished>=?)""",
            (now-300,))] if 'attempts' in tables and binding else []
    return {'memory': memory(), 'login_pause': binding.with_suffix('.login-required').exists() if binding else None,
            'slots': slots, 'progress_items': progress[0], 'progress_events': progress[1],
            'last_progress': progress[2], 'rate': output_rate(sessions, now), 'at': now}


def trail(con, item_id):
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    def rows(sql):
        return [dict(r) for r in con.execute(sql, (item_id,))]
    attempts = rows("""SELECT generation,provider,status,started,finished,provider_session_id AS session
        FROM attempts WHERE item_id=? ORDER BY started DESC""") if 'attempts' in tables else []
    evidence = rows("""SELECT attempt,adapter,trace_status,tool_call_count,error_count,created
        FROM attempt_evidence WHERE item_id=? ORDER BY created DESC""") if 'attempt_evidence' in tables else []
    reviews = rows("SELECT verdict,updated FROM dsh_delivery_reviews WHERE item_id=?") if 'dsh_delivery_reviews' in tables else []
    return {'attempts': attempts, 'evidence': evidence, 'reviews': reviews}


def evaluation_overview(report):
    result = {key: report.get(key) for key in
              ('date', 'available', 'window', 'route_metrics', 'message', 'job', 'warnings')}
    result['scope'] = 'overview'
    result['efficiency'] = {'summary': (report.get('efficiency') or {}).get('summary')}
    result['harnesses'] = [
        {key: row.get(key) for key in ('id', 'role', 'active_sessions', 'metrics')}
        for row in report.get('harnesses', [])
    ]
    return result


def _strategy(output, dates):
    by_day = {}
    rolling = output / 'strategy' / 'latest.json'
    if rolling.is_file():
        report = json.loads(rolling.read_text(encoding='utf-8-sig'))
        for day in dates:
            if report['start'] <= day <= report['end']:
                by_day[day] = [r for r in report['rows'] if r['day'] == day]
    usage = defaultdict(list)
    calls = Counter()
    report_days = 0
    for day in dates:
        path = output / day / 'report.json'
        if not path.is_file():
            continue
        report = json.loads(path.read_text(encoding='utf-8-sig'))
        if report['date_hkt'] != day:
            raise ValueError('评估日期不一致')
        if 'yoncode_strategy' in report:
            by_day[day] = report['yoncode_strategy']['rows']
        for field in ('records', 'claim_receipts'):
            usage[field].extend((report.get('token_usage') or {}).get(field) or [])
        harnesses = (report.get('operational') or {}).get('harnesses', [])
        for harness in harnesses:
            metrics = harness.get('metrics') or {}
            calls.update({key: metrics.get(key) or 0 for key in ('calls','failures','exact_repeat_calls')})
        report_days += bool(harnesses)
    rows = [r for group in by_day.values() for r in group if r['complete']]
    searched = [r for r in rows if r['searches']]
    routes = Counter()
    hits = Counter()
    for row in rows:
        for route in row['routes']:
            if route in row['hits']:
                hits[route] += 1
            elif row['invalid'] or (route == 'kit' and row['opaque']) or (
                    route in ('ui','workflow','script') and any(c['denial'] for c in row['lane_calls'])):
                continue
            routes[route] += 1
    return usage, {'days': len(by_day), 'reports': report_days, 'calls': calls,
                   'searches': len(searched), 'repeats': sum(bool(r['repeated']) for r in searched),
                   'routes': sum(routes.values()), 'hits': sum(hits.values()),
                   'missed': (routes - hits).most_common(3)}


def daily_point(date, report, summary):
    """Match the selected Eval's tool, route and acceptance denominators."""
    tokens = summary.get('tokens', {})
    unit = tokens.get('tokens_per_accepted_item')
    strategy = report.get('yoncode_strategy') or {}
    routes = strategy.get('metrics', {})
    searches = [r for r in strategy.get('rows', []) if r['complete'] and r['searches']]
    tools = {}
    for harness in (report.get('operational') or {}).get('harnesses', []):
        metrics = harness.get('metrics') or {}
        tools[harness['id']] = {key: metrics.get(key) for key in (
            'calls', 'failures', 'tool_failure_rate', 'unknown', 'exact_repeat_calls', 'p95_call_to_output_ms')}
    return {
        'date': date, 'available': bool(report),
        'partial': (report.get('window') or {}).get('completeness') == 'partial',
        'tools': tools, 'completed': summary.get('completed_items'),
        'accepted': summary.get('accepted_items'), 'pending': summary.get('needs_verification_items'),
        'first': summary.get('first_claim_acceptance_rate'),
        'median': summary.get('time', {}).get('lifetime_seconds', {}).get('p50'),
        'unit': unit, 'covered': tokens.get('covered_items'),
        'yield': 1_000_000 / unit if unit and tokens.get('covered_items') == summary.get('accepted_items') else None,
        'strategy': {
            'searches': len(searches), 'repeats': sum(bool(row['repeated']) for row in searches),
            'hits': sum(r['used'] for r in routes.values()),
            'routes': sum(r['used'] + r['missed'] for r in routes.values()),
            'paths': {key: [r['used'], r['used'] + r['missed']] for key, r in routes.items()},
        }
    }


def period(db, output, end):
    dates = [(end - timedelta(days=i)).isoformat() for i in reversed(range(7))]
    usage, strategy = _strategy(output, dates)
    report = build_report(db, dates[-1], usage, window_days=7)
    summary = report['summary']
    delivered = [row for row in report['items'] if row['in_completion_cohort']]
    durations = [row['time']['lifetime_seconds'] for row in delivered if row['time']['lifetime_seconds'] is not None]
    unit = summary['tokens']['tokens_per_accepted_item']
    return {'start': dates[0], 'end': dates[-1], 'completed': summary['completed_items'],
            'accepted': summary['accepted_items'], 'first': summary['first_claim_acceptance_rate'],
            'median': statistics.median(durations) if durations else None,
            'unit': unit, 'covered': summary['tokens']['covered_items'],
            'yield': 1_000_000 / unit if unit and summary['accepted_items'] == summary['tokens']['covered_items'] else None,
            'strategy': strategy}


def comparison(db, output, end):
    day = datetime.fromisoformat(end).date()
    return [period(db, output, day - timedelta(days=7)), period(db, output, day)]
