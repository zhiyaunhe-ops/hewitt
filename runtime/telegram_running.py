"""Read the Oracle Toolkit registrations without claiming or recovering work."""
from contextlib import closing
from hashlib import sha256
from html import escape
from pathlib import Path
import json
import sqlite3
import subprocess
import time

from telegram_cards import button, card, when
from telegram_eval import DSH_LEDGER


NAMES = {'tk': 'Toolkit', 'pm': 'DSH / PM', 'hub': '跨机共享工单',
         'chat': 'Telegram 主控', 'review': '审批执行', 'route': '任务路由', 'send': '结果回传'}
STATES = {'queued': '排队中', 'confirming': '等待收件确认', 'forwarded': '已交主控',
          'answered': '已回复', 'running': '执行中', 'completed': '已完成', 'expired': '租约已过期',
          'coding': '开发中', 'staging': '准备提交', 'testing': '等待 CI', 'dispatched': '已请求 CI',
          'published': '已发布', 'blocked': '受阻', 'needs_verification': '待核实',
          'routing': '路由中', 'sending': '发送中', 'sent': '已发送', 'acknowledged': '已接单'}

# All projections expose a durable record identifier and a separate compact callback key.
ITEM = """SELECT i.id AS ref, i.title AS title, i.lease_until AS lease_until,
    CASE WHEN i.state='running' AND i.lease_until<=:now THEN 'expired'
         WHEN i.state='running' THEN coalesce(json_extract(i.checkpoint,'$.phase'),i.state)
         ELSE i.state END AS state,
    coalesce((SELECT max(at) FROM events WHERE item_id=i.id),t.created) AS stamp,
    coalesce(i.worker,'') AS owner, t.title || char(10) || '工单 ' || t.id ||
    coalesce(char(10) || '会话 ' || i.session_id,'') AS note
    FROM items i JOIN tasks t ON t.id=i.task_id WHERE 1=1"""
QUERIES = {
    'chat': ("""SELECT '消息 #'||message_id AS ref, text AS title, state, created AS stamp,
                    'Codex' AS owner, coalesce('Codex turn ' || turn_id,'') || char(10) || progress_text AS note
                    FROM telegram_codex_messages WHERE source=:source""", "state!='answered'"),
    'review': ("""SELECT e.approval_key AS ref, c.card_text AS title, e.phase AS state,
                    e.updated AS stamp, 'Oracle worker' AS owner,
                    trim(coalesce(json_extract(e.spec,'$.repository'),'') || char(10) || e.detail ||
                    char(10) || coalesce(e.sha,'')) AS note
                    FROM telegram_review_execution e JOIN telegram_product_review_cards c USING(approval_key)
                    WHERE c.source=:source""", "e.phase IN ('coding','staging','testing','dispatched')"),
    'route': ("""SELECT t.id AS ref,t.body AS title,
                    CASE WHEN t.state='pending' AND j.lease_until>:now THEN 'routing' ELSE t.state END AS state,
                    t.received AS stamp,t.source AS owner,t.thread AS note
                    FROM router_jobs j JOIN triggers t ON t.id=j.trigger_id WHERE 1=1""",
              "t.state='pending' AND j.token IS NOT NULL AND j.lease_until>:now"),
    'send': ("""SELECT id AS ref,body AS title,status AS state,created AS stamp,
                    source AS owner,task_id AS note FROM reply_outbox WHERE 1=1""",
             "status='sending' AND lease_until>:now"),
}
ITEM_ACTIVE = "i.state='running' AND i.lease_until>:now"
PAGE_SIZE = 6


def trace_key(ref):
    # Telegram callback data is limited to 64 bytes, including the source and action.
    return sha256(ref.encode()).hexdigest()[:32]


def read_rows(bridge, kind, slot=None):
    if kind in bridge.registry_paths:
        path = bridge.registry_paths[kind]
        sql, active = ITEM, ITEM_ACTIVE
    else:
        path = bridge.store.db
        sql, active = QUERIES[kind]
    condition = active if slot is None else 'trace_key(ref)=:slot'
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.create_function('trace_key', 1, trace_key)
        return db.execute(sql + ' AND ' + condition,
                          {'source': bridge.source, 'now': time.time(), 'slot': slot}).fetchall()


def heading(text):
    lines = text.strip().splitlines()
    return lines[0][:100] if lines else '未命名记录'


def running(bridge, page=0):
    entries, missing = [], []
    for kind in (*bridge.registry_paths, *QUERIES):
        try:
            entries.extend((kind, row) for row in read_rows(bridge, kind))
        except sqlite3.Error:
            missing.append(NAMES[kind])
    entries.sort(key=lambda entry: (-entry[1]['stamp'], entry[0], entry[1]['ref']))
    pages = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    lines = [f'<b>在办登记 · {len(entries)} 条</b>']
    buttons = []
    for kind, row in entries[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        title = heading(row['title'])
        state = STATES.get(row['state'], row['state'])
        lines.append(f"{escape(title)}\n{NAMES[kind]} · {escape(state)} · {escape(row['ref'][:48])}")
        buttons.append([button(f"查看 · {title[:32]}", f"trace:{kind}:{trace_key(row['ref'])}")])
    if not entries:
        lines.append('已读登记中暂无在办条目。')
    if missing:
        lines.append('暂不可用：' + '、'.join(missing))
    nav = []
    if page:
        nav.append(button('‹ 上一页', f'running:{page-1}'))
    nav.append(button(f'刷新 {page+1}/{pages}', f'running:{page}'))
    if page + 1 < pages:
        nav.append(button('下一页 ›', f'running:{page+1}'))
    return card('\n\n'.join(lines), *buttons, nav, [button('登记与同步来源', 'running:sources')])


def trace(bridge, kind, slot):
    back = [button('返回在办登记', 'running:0')]
    try:
        records = read_rows(bridge, kind, slot)
    except sqlite3.Error:
        return card(f'{NAMES[kind]} 暂不可用。', back)
    if not records:
        return card('原登记已移除。', back)
    row = records[0]
    lines = [f"<b>{escape(heading(row['title']))}</b>", NAMES[kind] + ' · ' + escape(STATES.get(row['state'], row['state'])),
             f"编号 <code>{escape(row['ref'])}</code>"]
    if row['owner']:
        lines.append('执行方 ' + escape(row['owner'][:100]))
    if row['stamp']:
        lines.append('记录时间 ' + when(row['stamp']) + ' 曼谷时间')
    if kind in bridge.registry_paths and row['lease_until']:
        lines.append('租约到期 ' + when(row['lease_until']) + ' 曼谷时间')
    if row['note'].strip():
        lines.append(escape(row['note'].strip()[:1000]))
    return card('\n\n'.join(lines), [button('刷新记录', f'trace:{kind}:{slot}')], back)


def node_presence():
    """Read the existing tailnet's view of peer connectivity."""
    try:
        proc = subprocess.run(['tailscale', 'status', '--json'], capture_output=True,
                              timeout=2, check=True)
        status = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    if status.get('BackendState') != 'Running':
        return {}
    return {peer['HostName'].casefold(): peer.get('Online')
            for peer in (status.get('Peer') or {}).values() if peer.get('HostName')}


def device_status(bridge, hostname='', page=0):
    devices = {}

    def add(host, stamp, line):
        key = host.casefold()
        entry = devices.setdefault(key, {'host': host, 'latest': 0, 'signals': []})
        entry['latest'] = max(entry['latest'], stamp)
        entry['signals'].append(line)

    # The intake ledger contains a latest SSH receipt for each host and signal type.
    missing = False
    try:
        with closing(sqlite3.connect(DSH_LEDGER.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            db.execute("BEGIN")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            pulses = []
            if 'ssh_heartbeats' in tables:
                pulses = db.execute("SELECT host,received,destination,source FROM ssh_heartbeats ORDER BY host,source").fetchall()
            hosts = db.execute("""WITH arrivals AS (
                SELECT host,harness,captured,received,
                       row_number() OVER (PARTITION BY host ORDER BY received DESC,rowid DESC) AS n
                  FROM packets WHERE harness='dsh')
                SELECT p.host,p.captured,p.received,
                       (SELECT count(DISTINCT e.session) FROM events e WHERE e.host=p.host AND e.harness=p.harness)
                  FROM arrivals p WHERE p.n=1 ORDER BY p.host""").fetchall() if 'packets' in tables else []
        for host, captured, received, sessions in hosts:
            add(host, received, f'DSH · 累计 {sessions} 个会话\n源端采集 {when(captured / 1000, seconds=True)}'
                                f' · Oracle 收包 {when(received / 1000, seconds=True)}')
        for host, received, destination, source in pulses:
            via = {'heartbeat': '独立心跳', 'ingest': '同步命令'}.get(source, source)
            add(host, received, f'SSH {escape(via)} · SSH 抵达 {when(received / 1000, seconds=True)}'
                                f' · 入口 <code>{escape(destination)}</code>')
    except sqlite3.Error:
        missing = True

    with bridge.store.tx() as db:
        inventories = db.execute("""WITH reports AS (
            SELECT json_extract(i.evidence,'$.report.hostname') AS host,i.task_id,
                   (SELECT max(at) FROM events WHERE item_id=i.id AND action='completed') AS at
              FROM items i WHERE i.key=? AND i.state='completed'),
            ranked AS (SELECT *, row_number() OVER (PARTITION BY lower(host) ORDER BY at DESC, task_id) AS n
              FROM reports WHERE host IS NOT NULL AND at IS NOT NULL)
            SELECT host,task_id,at FROM ranked WHERE n=1""", (bridge.source,)).fetchall()
    for host, task_id, stamp in inventories:
        add(host, stamp * 1000, f'已交付盘点 · {when(stamp)} · 工单 <code>{escape(task_id[:8])}</code>')

    items = sorted(devices.values(), key=lambda d: (-d['latest'], d['host']))
    if hostname:
        items = [d for d in items if d['host'].casefold() == hostname.casefold()]
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    visible = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    presence = node_presence() if visible else {}
    lines = ['<b>设备状态</b> · 曼谷时间']
    for d in visible:
        host = d['host']
        node = {True: '在线', False: '离线'}.get(presence.get(host.casefold()), '状态未知')
        lines.append('\n'.join([f'<b>{escape(host)}</b>', *d['signals'], f'Tailscale 节点{node}']))
    if not items:
        lines.append(f'尚未收到 {escape(hostname[:100])} 的设备回报。' if hostname else '尚未收到设备回报。')
    if missing:
        lines.append('同步台账暂不可用。')
    nav = []
    if hostname:
        nav.append(button('全部设备', 'devices:0'))
    else:
        if page:
            nav.append(button('‹ 上一页', f'devices:{page-1}'))
        nav.append(button(f'刷新 {page+1}/{pages}', f'devices:{page}'))
        if page+1 < pages:
            nav.append(button('下一页 ›', f'devices:{page+1}'))
    return card('\n\n'.join(lines), nav)


def sources(bridge):
    lines = ['<b>在办登记来源</b>']
    for kind in bridge.registry_paths:
        try:
            count = len(read_rows(bridge, kind))
            lines.append(f'{NAMES[kind]} · {count} 条执行中')
        except sqlite3.Error:
            lines.append(f'{NAMES[kind]} · 暂不可用')
    devices = device_status(bridge)
    return card('\n\n'.join([*lines, devices['text']]), [button('全部设备与实时更新', 'devices:0')],
                [button('返回在办登记', 'running:0')])
