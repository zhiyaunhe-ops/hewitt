#!/usr/bin/env python3
"""Queue plain-text results for delivery by the existing private Telegram bridge."""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram_pm_results import collect_pm_ui_results


HKT = ZoneInfo('Asia/Hong_Kong')
FIRST_SLOT = datetime(2026, 11, 25, 21, tzinfo=HKT)
GRACE = timedelta(minutes=30)
SLOT_FORMAT = '%Y-%m-%d-%H'
REVIEWS = Path.home() / '.local/share/yonclaw-eval-sync-v1/reviews'
DEFAULT_DB = Path(os.environ.get('YONCLAW_TASK_DB', Path.home() / 'yonclaw-toolkit/runtime/data/tasks.sqlite3'))


def ensure_schema(con):
    con.execute('''CREATE TABLE IF NOT EXISTS telegram_result_notices (
        source TEXT NOT NULL, key TEXT NOT NULL, text TEXT NOT NULL, kind TEXT NOT NULL,
        delivery TEXT NOT NULL DEFAULT 'queued', message_id INTEGER, error TEXT,
        created REAL NOT NULL, started REAL, PRIMARY KEY(source, key))''')


def enqueue(con, source, key, text, *, kind='manual'):
    if not key or any(char.isspace() for char in key):
        raise ValueError('use a stable key without spaces')
    text = text.strip()
    if not text or len(text.encode('utf-16-le')) // 2 > 4096:
        raise ValueError('supply text that fits one Telegram message')
    con.execute('''INSERT INTO telegram_result_notices (source,key,text,kind,created) VALUES (?,?,?,?,?)
                   ON CONFLICT(source,key) DO NOTHING''', (source, key, text, kind, time.time()))


def status(con, source, key):
    if not has_table(con, 'telegram_result_notices'):
        return None
    row = con.execute('SELECT key,delivery,message_id,error FROM telegram_result_notices WHERE source=? AND key=?',
                      (source, key)).fetchone()
    return dict(zip(('key', 'delivery', 'message_id', 'error'), row)) if row else None


def has_table(con, name):
    return con.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?', ('table', name)).fetchone() is not None


def short(text, limit):
    value = ' '.join(text.split()) if isinstance(text, str) else ''
    return value if len(value) <= limit else value[:limit - 1] + '…'


def review_text(slot, host, report):
    findings, recommendations = report.get('business_findings', []), report['recommendations']
    observations = report.get('observations', [])
    lines = [f'Eval × AI Radar · {slot} HKT · {host}',
             f'已收到验证回执。业务发现 {len(findings)} 项，改进建议 {len(recommendations)} 项。']
    if summary := short(report.get('summary'), 140) or short(report.get('headline'), 140):
        lines.append(summary)
    for finding in findings[:3]:
        if isinstance(finding, dict):
            finding = finding.get('conclusion') or finding.get('summary') or finding.get('finding')
        if text := short(finding, 160):
            lines.append('• 发现 · ' + text)
    for item in recommendations[:3]:
        if isinstance(item, dict):
            title, change = short(item.get('title'), 75), short(item.get('change'), 120)
            if title or change:
                lines.append('• 建议 · ' + ' — '.join(filter(None, (title, change))))
    if isinstance(observations, list):
        for item in observations[:3]:
            if not isinstance(item, dict):
                continue
            finding = short(item.get('finding'), 30)
            affected, eligible = item.get('affected'), item.get('eligible')
            counts = f'受影响 {affected}/{eligible}' if type(affected) is int and type(eligible) is int else ''
            detail = (short(item.get('metric'), 105) or short(item.get('reason'), 105)
                      or short(item.get('evidence'), 105))
            if finding or counts or detail:
                lines.append('• 复验 · ' + ' · '.join(filter(None, (finding, counts, detail))))
    return '\n'.join(lines)


def collect_eval(con, source, root, now):
    now = now.astimezone(HKT)
    last_slot = now.strftime(SLOT_FORMAT)
    known = {row[0] for row in con.execute("SELECT key FROM telegram_result_notices WHERE source=? AND key LIKE 'eval:%'",
                                          (source,))}
    received = {key.rsplit(':', 1)[1] for key in known if key.startswith('eval:review:')}
    for path in sorted(root.glob('*/*.json')):
        host, slot = path.parent.name, path.stem
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}-(09|21)', slot) or not FIRST_SLOT.strftime(SLOT_FORMAT) <= slot <= last_slot:
            continue
        key = f'eval:review:{host}:{slot}'
        if key in known:
            continue
        try:
            report = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            continue
        if not isinstance(report, dict) or report.get('review_slot_hkt', slot) != slot or report.get('source_host', host) != host:
            continue
        findings, recommendations = report.get('business_findings', []), report.get('recommendations')
        if not isinstance(findings, list) or not isinstance(recommendations, list):
            continue
        received.add(slot)
        con.execute('''DELETE FROM telegram_result_notices WHERE source=? AND key=? AND kind='missing'
                       AND delivery='queued' ''', (source, f'eval:missing:{slot}'))
        enqueue(con, source, key, review_text(slot, host, report), kind='review')

    submitted = set()
    if has_table(con, 'scheduled_eval_batches'):
        submitted = {batch.removeprefix('daily-eval-').split('@', 1)[0] for (batch,) in con.execute(
            'SELECT batch FROM scheduled_eval_batches WHERE source=?', (source,))}
    slot_at = FIRST_SLOT
    while slot_at + GRACE <= now:
        slot = slot_at.strftime(SLOT_FORMAT)
        key = f'eval:missing:{slot}'
        if slot not in received and key not in known:
            detail = ('已找到提交记录，仍未收到验证归档。' if slot in submitted else '暂未收到来源主机的验证回执。')
            enqueue(con, source, key, f'Eval × AI Radar · {slot} HKT\n{detail}收到后会补发评审结果。', kind='missing')
        slot_at += timedelta(hours=12)


def collect_jobs(con, source):
    if not has_table(con, 'scheduled_eval_recommendations'):
        return
    jobs = con.execute('''SELECT e.approval_key, e.phase, e.sha, e.detail, e.spec, c.card_text
        FROM telegram_review_execution e JOIN telegram_product_review_cards c USING (approval_key)
        JOIN scheduled_eval_batches b ON b.source=c.source AND b.batch=c.remote_session
        WHERE c.source=? AND c.delivery='not_applicable' AND e.phase IN ('published','blocked','needs_verification')
          AND EXISTS (SELECT 1 FROM scheduled_eval_recommendations r WHERE r.source=b.source AND r.batch=b.batch
                      AND r.approval_key=c.approval_key AND r.scoped=1)
          AND NOT EXISTS (SELECT 1 FROM telegram_result_notices n WHERE n.source=c.source
                          AND n.key='eval:job:' || e.approval_key || ':' || e.phase)
        ORDER BY e.updated, e.approval_key''', (source,))
    labels = {'published': 'CI 通过，已发布', 'blocked': '执行停止', 'needs_verification': '执行待核对'}
    for key, phase, sha, detail, spec, body in jobs:
        target = json.loads(spec)
        if phase == 'blocked' and detail.startswith('GitHub Actions '):
            label = 'CI 未通过'
        else:
            label = labels[phase]
        text = (f'Eval 改进 · {label}\n{short(body.split(chr(10), 1)[0], 150)}\n'
                f'{target["repository"]} · {target["branch"]}\n工单 {key}\n'
                f'CI {target["workflow"]}\n提交 {sha or "尚未生成"}\n{detail}')
        enqueue(con, source, f'eval:job:{key}:{phase}', text, kind='job')


def private_source(source):
    return re.fullmatch(r'telegram:[^:]+:[1-9][0-9]*', source) is not None


class ResultNotices:
    def __init__(self, bridge, root=REVIEWS, pm_state_dir=None):
        self.bridge = bridge
        self.root = root
        self.pm_state_dir = pm_state_dir or Path(bridge.store.db).parent
        self.next_collect = 0
        self.next_send = 0
        if private_source(bridge.source):
            with bridge.store.tx() as con:
                ensure_schema(con)

    def collect(self, now=None):
        if not private_source(self.bridge.source):
            return
        with self.bridge.store.tx() as con:
            collect_eval(con, self.bridge.source, self.root, now or datetime.now(HKT))
            collect_jobs(con, self.bridge.source)

        def queue(key, text):
            with self.bridge.store.tx() as con:
                enqueue(con, self.bridge.source, key, text, kind='pm')

        collect_pm_ui_results(self.pm_state_dir, queue)

    def deliver(self, retry_send):
        if not private_source(self.bridge.source) or time.monotonic() < self.next_send:
            return
        with self.bridge.store.tx() as con:
            now = time.time()
            con.execute('''UPDATE telegram_result_notices SET delivery='uncertain',error=?
                           WHERE source=? AND delivery='sending' AND started<?''',
                        ('Bridge stopped before saving a Telegram receipt', self.bridge.source, now - 120))
            row = con.execute('''SELECT key,text FROM telegram_result_notices WHERE source=? AND delivery='queued'
                                 ORDER BY created,rowid LIMIT 1''', (self.bridge.source,)).fetchone()
            if not row:
                return
            target = (self.bridge.source, row['key'])
            con.execute("UPDATE telegram_result_notices SET delivery='sending',started=? WHERE source=? AND key=?",
                        (now, *target))
        try:
            remote = self.bridge.post({'text': row['text'], 'link_preview_options': {'is_disabled': True}})
        except retry_send as error:
            self.next_send = time.monotonic() + error.seconds
            with self.bridge.store.tx() as con:
                con.execute("UPDATE telegram_result_notices SET delivery='queued',started=NULL WHERE source=? AND key=?", target)
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            # Telegram offers no way to look up an outbound attempt without a message ID.
            with self.bridge.store.tx() as con:
                con.execute("UPDATE telegram_result_notices SET delivery='uncertain',error=? WHERE source=? AND key=?",
                            (str(error), *target))
        else:
            self.next_send = time.monotonic() + 1.1
            with self.bridge.store.tx() as con:
                con.execute("UPDATE telegram_result_notices SET delivery='sent',message_id=? WHERE source=? AND key=?",
                            (remote, *target))

    def tick(self, retry_send):
        try:
            if time.monotonic() >= self.next_collect:
                self.next_collect = time.monotonic() + 60
                self.collect()
        finally:
            self.deliver(retry_send)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--source', help='registered private route when several exist')
    commands = parser.add_subparsers(dest='command', required=True)
    notify = commands.add_parser('notify', help='queue one result, reusing the key on retry')
    notify.add_argument('--key', required=True)
    notify.add_argument('--file', required=True, type=Path)
    receipt = commands.add_parser('status', help='read the Telegram delivery state and message ID')
    receipt.add_argument('--key', required=True)
    args = parser.parse_args()
    read_only = args.command == 'status'
    mode = 'ro' if read_only else 'rw'
    with closing(sqlite3.connect(args.db.resolve().as_uri() + '?mode=' + mode, uri=True, timeout=30)) as con, con:
        con.execute('BEGIN' if read_only else 'BEGIN IMMEDIATE')
        routes = [source for (source,) in con.execute('SELECT source FROM telegram_review_channels') if private_source(source)]
        source = args.source or (routes[0] if len(routes) == 1 else None)
        if source not in routes:
            parser.error('select a registered private Telegram route with --source')
        if not read_only:
            ensure_schema(con)
            enqueue(con, source, args.key, args.file.read_text(encoding='utf-8-sig'))
        result = status(con, source, args.key)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(str(error))
