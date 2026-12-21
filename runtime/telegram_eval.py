"""Deliver the owner's dated skill-evaluation reports to Telegram."""
from datetime import datetime, timedelta
from contextlib import closing
from html import escape
import json
import os
import sqlite3
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from telegram_cards import card

DATA = Path.home() / 'src/yonclaw-pm-backend/evaluation/data'
DSH_LEDGER = Path.home() / '.local/share/yonclaw-eval-sync-v1/ledger.sqlite'
DSH_REPORT = run_path(str(Path(__file__).resolve().parents[1] / 'evaluation' / 'dsh_sync.py'))['report']
CACHE_UNKNOWN = '脚本缓存：当日没有可用的缓存观测。'


def cache_lines(path, host, start, end):
    args = SimpleNamespace(db=path, host=host, start=start.isoformat(), until=end.isoformat(), observed_as_of=None)
    try:
        cache = DSH_REPORT(args)['script_cache_eval']
    except (OSError, sqlite3.Error):
        return ['脚本缓存：当日台账暂不可读。']
    if cache['coverage'] != 'observed':
        return [CACHE_UNKNOWN]
    lines = []
    for group in cache['groups']:
        place = ' / '.join(escape(group[k]) for k in ('edition', 'node') if group[k])
        script = escape(group['script_id']) + '@' + escape(group['version']) if group['script_id'] else '未匹配脚本'
        line = (f"脚本缓存 · {place + ' · ' if place else ''}{script}："
                f"匹配 {group['matched']}/{group['opportunities']}，返回指引 {group['guided']}，"
                f"使用 {group['used']}，验证通过 {group['verified']}，验证待定 {group['verification_unknown']}，"
                f"先行探索 {group['explored']}。")
        if group['fallback_reasons']:
            reason, count = max(sorted(group['fallback_reasons'].items()), key=lambda pair: pair[1])
            line += f' 最常见回退：{escape(reason[:60])}（{count}）。'
        lines.append(line)
    return lines


def ledger_version(path):
    stamps = []
    for file in (path, path.with_name(path.name + '-wal')):
        try:
            stat = file.stat()
        except FileNotFoundError:
            stamps.append(None)
        else:
            stamps.append((stat.st_mtime_ns, stat.st_size))
    return tuple(stamps)


def dsh_lines(day, path):
    title = '<b>Windows DSH · browser-ai MCP</b>'
    if not path.is_file():
        return [title, '同步台账尚无观测。', CACHE_UNKNOWN]
    start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo('Asia/Hong_Kong'))
    end = start + timedelta(days=1)
    window = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            db.execute('BEGIN')
            hosts = {r[0]: [] for r in db.execute("SELECT DISTINCT host FROM packets WHERE harness='dsh' ORDER BY host")}
            rows = db.execute("""SELECT host,tool,
                SUM(kind='tool/call'),SUM(kind='tool/result'),
                SUM(CASE WHEN kind='tool/result' AND json_extract(data,'$.is_error')=1 THEN 1 ELSE 0 END)
                FROM events WHERE harness='dsh' AND time>=? AND time<? AND kind IN ('tool/call','tool/result')
                GROUP BY host,tool ORDER BY host,5 DESC,3 DESC,tool""", window)
            for host, tool, calls, results, failures in rows:
                hosts.setdefault(host, []).append((tool, calls, results, failures))
            errors = {}
            samples = db.execute("""WITH failed AS (
                SELECT host,tool,session,seq,call_id,
                       COALESCE(NULLIF(json_extract(data,'$.error_code'),''),'未提供错误码') AS code,
                       json_extract(data,'$.error_message') AS reason
                FROM events WHERE harness='dsh' AND time>=? AND time<? AND kind='tool/result'
                  AND json_extract(data,'$.is_error')=1
            ), ranked AS (
                SELECT *,count(*) OVER (PARTITION BY host,tool,code) AS occurrences,
                       row_number() OVER (PARTITION BY host,tool,code ORDER BY
                           CASE WHEN reason IS NOT NULL AND reason<>'' THEN 0 ELSE 1 END,session,seq) AS example
                FROM failed
            ) SELECT host,tool,code,occurrences,call_id,reason FROM ranked
              WHERE example=1 ORDER BY host,tool,occurrences DESC,code""", window)
            for host, tool, code, count, call_id, reason in samples:
                errors.setdefault((host, tool), (code, count, call_id, reason))
    except sqlite3.Error:
        return [title, '同步台账暂不可读。']
    lines = [title]
    for host, tools in hosts.items():
        label = escape(host)
        if not tools:
            lines.append(f'{label}：当日无观测。')
            lines.extend(cache_lines(path, host, start, end))
            continue
        calls, results, failures = (sum(r[i] for r in tools) for i in (1, 2, 3))
        lines.append(f'{label}：观测到 {calls} 次调用，{results} 份回执，其中 {failures} 份错误回执。')
        for tool, calls, _, failures in tools[:3]:
            lines.append(f'{escape(tool)} · 调用 {calls} 次，错误回执 {failures} 份')
            example = errors.get((host, tool))
            if example:
                code, count, call_id, reason = example
                ref = f' · <code>{escape(call_id[:85])}</code>' if call_id else ''
                lines.append(f'↳ {escape(code[:72])} × {count}{ref}')
                if isinstance(reason, str) and reason.strip():
                    lines.append(escape(reason.strip()[:120]))
        if not any(tool == 'run_finish' and count for tool, count, _, _ in tools):
            lines.append('当日未观测到 run_finish 调用。')
        lines.extend(cache_lines(path, host, start, end))
    if not hosts:
        lines.append('当日无观测。')
        lines.append(CACHE_UNKNOWN)
    return lines


def relay(bridge, root=None, day=None):
    root = Path(root or os.environ.get('YONCLAW_EVAL_DATA', DATA))
    if day is None:
        yesterday = datetime.now(ZoneInfo('Asia/Hong_Kong')).date() - timedelta(days=1)
        # Recheck the recent week so late reports and corrections reach the same card.
        earliest = (yesterday - timedelta(days=6)).isoformat()
        dsh_version = ledger_version(DSH_LEDGER)
        for offset in range(7):
            report_day = (yesterday - timedelta(days=6 - offset)).isoformat()
            path = root / report_day / 'report.json'
            if not path.is_file():
                continue
            stat = path.stat()
            companion = path.with_name('efficiency.json')
            extra = companion.stat() if companion.is_file() else None
            version = (stat.st_mtime_ns, stat.st_size, (extra.st_mtime_ns, extra.st_size) if extra else None, dsh_version)
            if bridge.eval_files.get(report_day) != version:
                relay(bridge, root, report_day)
                bridge.eval_files[report_day] = version
        bridge.eval_files = {date: version for date, version in bridge.eval_files.items() if date >= earliest}
        return
    path = root / day / 'report.json'
    if not path.is_file():
        return
    report = json.loads(path.read_text(encoding='utf-8-sig'))
    if report['date_hkt'] != day:
        return
    coverage = report['coverage']
    lines = [f'<b>每日工具 Eval · {escape(day)} HKT</b>']
    sessions = coverage['active_sessions']
    lines.append(f"主端 {escape(coverage.get('primary_source') or '汇总')} · {sessions} 个活跃会话")
    if sessions:
        lines.append(f"工具调用 {coverage['total_calls']} 次 · 归属于技能的失败调用 {coverage['unique_failing_calls']} 次")
        active = sorted((s for s in report['skills'] if s['calls']), key=lambda s: -s['calls'])
        for skill in active[:5]:
            lines.append(f"{escape(skill['name'])} · {skill['calls']} 次调用，{skill['failures']} 次失败")
    else:
        lines.append('主端没有会话样本，无法判断工具使用情况。')
    for harness in (report.get('operational') or {}).get('harnesses', [])[:4]:
        tools = sorted(harness['tools'], key=lambda row: (-row['failures'], -row['calls'], row['name']))
        metrics = harness.get('metrics') or {}
        if not tools and 'calls' not in metrics:
            continue
        title = escape(harness['id'])
        if 'calls' in metrics:
            title += f" · 共 {metrics['calls']} 次工具调用"
        lines.append(f"\n<b>{title} · 工具明细</b>（按失败次数、调用量取前 3）")
        for tool in tools[:3]:
            lines.append(f"{escape(tool['name'][:78])} · {tool['calls']} 次，失败 {tool['failures']}，结果未知 {tool['unknown']}")
            failure = next((e for e in tool['evidence'] if e['status'] == 'failures'), None)
            if failure:
                error = escape(str(failure.get('error_type') or '未分类')[:65])
                ref = escape(str(failure.get('call_id') or '无调用编号')[:75])
                lines.append(f"↳ {error} · <code>{ref}</code>")
    lines.extend(['', *dsh_lines(day, DSH_LEDGER)])
    if isinstance(coverage.get('unparsed_rows'), int):
        lines.append(f"未解析日志行：{coverage['unparsed_rows']} 行。")
    companion = path.with_name('efficiency.json')
    if companion.is_file():
        try:
            efficiency = json.loads(companion.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            efficiency = {}
        if isinstance(efficiency, dict) and efficiency.get('date') == day:
            summary = efficiency.get('summary') or {}
            counts = [summary.get(key) for key in ('completed_items', 'accepted_items', 'needs_verification_items')]
            if all(isinstance(n, int) for n in counts):
                completed, accepted, pending = counts
                lines.append(f"工作项：完成 {completed} 项，独立验收 {accepted} 项，待核实 {pending} 项。")
    lines.append(f"原始报告：<code>evaluation/data/{escape(day)}/report.json</code>")
    gaps = [s['id'] for s in coverage.get('sources', []) if not s['exists']]
    if gaps:
        lines.append('缺少日志来源：' + escape('、'.join(gaps)))
    if report['window']['completeness'] != 'complete':
        lines.append('统计窗口尚不完整。')
    publish(bridge, day, '\n'.join(lines))


def publish(bridge, day, text):
    with bridge.store.tx() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS telegram_daily_eval (
            channel TEXT, day TEXT, message_id INTEGER, summary TEXT, PRIMARY KEY(channel, day))''')
        last = db.execute('SELECT message_id,summary FROM telegram_daily_eval WHERE channel=? AND day=?',
                          (bridge.source, day)).fetchone()
    if last and last[1] == text:
        return
    message = bridge.update_reply_card(last[0], card(text), {}) if last else bridge.post(card(text))
    with bridge.store.tx() as db:
        db.execute('INSERT OR REPLACE INTO telegram_daily_eval VALUES(?,?,?,?)', (bridge.source, day, message, text))
