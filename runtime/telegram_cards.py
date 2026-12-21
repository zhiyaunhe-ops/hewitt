"""Telegram views for the supervisor menu and WORKER-PC work receipts."""
from datetime import datetime
from hashlib import sha256
from html import escape
import json
import re
from zoneinfo import ZoneInfo

COMMANDS = [
    ('running', '查看 Toolkit 在办登记与执行记录'),
    ('settings', '设置 Model、Effort 和 Permission'),
    ('tasks', '查看最近的设备盘点工单'),
    ('inventory', '派 WORKER-PC 检查 Toolkit 版本和六个文件'),
    ('status', '查看所有回报设备，或按主机名、盘点单号查询'),
    ('help', '打开菜单和使用说明'),
]
PHASES = {
    'pending': ('⚪ 待派发', '等待派单。'),
    'running': ('🟡 派发中', '正在向 WORKER-PC 发送盘点要求。'),
    'sent': ('📨 已派发', '已向 WORKER-PC 发出盘点邮件，等待接单。'),
    'acknowledged': ('🛠 已接单', 'WORKER-PC 已回复接单，等待文件清单。'),
    'completed': ('✅ 已完成', '已收到并核对 WORKER-PC 的盘点报告。'),
    'needs_verification': ('🔎 待核对', '工单需要核对执行结果。'),
}

def button(text, action):
    return {'text': text, 'callback_data': action}

def card(text, *rows):
    return {'text': text, 'parse_mode': 'HTML', 'reply_markup': {'inline_keyboard': list(rows)}}

def menu(intro):
    return card('<b>YonClaw 工作台</b>\n' + intro +
                '\n\n<b>最近任务</b>　查看设备工单的进度和结果。'
                '\n<b>盘点 WORKER-PC</b>　读取 Toolkit 的 Git 版本，检查六个指定文件。'
                '\n\n/tasks 盘点工单　/status 设备状态\n/inventory 派盘点　/help 打开菜单',
                [button('设备状态 · /status', 'devices:0'), button('在办登记 · /running', 'running:0')],
                [button('📋 最近任务', 'tasks'), button('🔍 盘点 WORKER-PC', 'inventory')],
                [button('⚙ 主控设置', 'settings')])

def phase(item):
    value = item['state']
    if value == 'running':
        value = item['checkpoint'].get('phase', value)
    return PHASES.get(value, (escape(value), '请查看工单状态。'))

def when(created, *, seconds=False):
    pattern = '%m-%d %H:%M:%S' if seconds else '%m-%d %H:%M'
    return datetime.fromtimestamp(created, ZoneInfo('Asia/Bangkok')).strftime(pattern)

def recent(tasks):
    lines = ['<b>最近任务</b>']
    rows = []
    for task in tasks:
        item = task['items'][0]
        label = phase(item)[0]
        stamp = when(task['created'])
        report = (item.get('evidence') or {}).get('report')
        summary = (f"{sum(f['present'] for f in report['files'])}/{len(report['files'])} 个文件存在"
                   if report else phase(item)[1])
        lines.append(f"{label} · {escape(task['title'])}\n{stamp} 曼谷时间 · {summary}")
        rows.append([button(f"{stamp} · {task['title']} · {task['id'][:8]}", 'detail:' + task['id'])])
    if not tasks:
        lines.append('还没有工单。点下方按钮可以派第一单。')
    return card('\n\n'.join(lines), *rows, [button('🔍 盘点 WORKER-PC', 'inventory')])

def inventory_card(task, details=False):
    item = task['items'][0]
    label, note = phase(item)
    ident = task['id']
    lines = [f"<b>{escape(task['title'])}</b>　{label}", '',
             '执行设备　WORKER-PC', '检查内容　Toolkit 仓库的 Git 版本及六个文件', note]
    report = (item.get('evidence') or {}).get('report')
    if report:
        files = report['files']
        count = sum(f['present'] for f in files)
        lines += ['', f"<b>结果</b>　{count}/{len(files)} 个文件存在 · 版本 <code>{escape(report['git_head'][:8])}</code>"]
        if details:
            lines.append(f"<code>{escape(report['repository'])}</code>")
            lines.extend(('存在' if f['present'] else '缺失') + '　<code>' +
                         escape(f['path']) + '</code>' for f in files)
    if details:
        steps = {'sent': '盘点要求已发出', 'acknowledged': 'WORKER-PC 回复接单', 'completed': '盘点报告已核对'}
        timeline = []
        for event in reversed(task['events']):
            step = event['data'].get('phase') if event['action'] == 'checkpoint' else event['action']
            if step in steps:
                timeline.append(f"{when(event['at'])}　{steps[step]}")
        if timeline:
            lines.extend(['', '<b>执行记录</b> · 曼谷时间', *timeline])
    lines += ['', f"{when(task['created'])} 曼谷时间 · 工单 <code>{escape(ident)}</code>"]
    rows = []
    if report and not details:
        rows.append([button('查看六个文件', 'detail:' + ident)])
    rows.append([button('📋 最近任务', 'tasks')])
    return card('\n'.join(lines), *rows)


def answer_parts(text):
    part = []
    size = 0
    for char in text:
        width = 2 if ord(char) > 0xffff else 1
        if size + width > 3900:
            yield ''.join(part)
            part, size = [], 0
        part.append(char)
        size += width
    if part:
        yield ''.join(part)


def progress_text(updates):
    return '\n\n'.join('• ' + (line[:319] + '…' if len(line) > 320 else line) for line in updates[-5:])


def progress_card(progress, live=False):
    heading = 'Codex 主控 · 正在处理' if live else 'Codex 主控 · 最近进展'
    return card('<b>' + heading + '</b>\n\n' + escape(progress))


def live_card(progress, activity, draft):
    if draft:
        excerpt = draft if len(draft) <= 1600 else '…' + draft[-1599:]
        return card('<b>✍ Codex · 正在回复</b>\n\n' + escape(excerpt))
    title = '<b>◉ Codex · ' + escape(activity or '正在处理') + '</b>'
    return card(title + ('\n\n' + escape(progress) if progress else ''))


def supervisor_card(answer, progress_id=None):
    if answer is None:
        text = '已收到，正在等主控回复。'
    else:
        def inline(match):
            if match[1] is not None:
                return '<code>' + match[1] + '</code>'
            return '<b>' + match[2] + '</b>'
        text = re.sub(r'`([^`\n]+)`|\*\*([^*\n]+)\*\*', inline, escape(answer))
    rows = []
    if progress_id is not None:
        rows.append([button('查看进展', f'progress:{progress_id}')])
    return card('<b>Codex 主控</b>\n' + text, *rows)


SETTINGS = {'model': 'Model', 'effort': 'Effort', 'permission': 'Permission'}

def permission_label(preset):
    return {'full_access': 'full', 'request_approval': '请求批准', 'auto_review': '自动审查'}.get(preset, preset)

def setting_choices(settings, field):
    provider, model = settings['provider'], settings['model']
    if field == 'permission':
        return [(permission_label(p), {'permission': p}, p == settings['permission']) for p in settings['permissions']]
    if field == 'model':
        return [(row['provider'] + ' / ' + row['model'], {'provider': row['provider'], 'model': row['model']},
                 (provider, model) == (row['provider'], row['model'])) for row in settings['models']]
    current = next((r for r in settings['models'] if (r['provider'], r['model']) == (provider, model)), None)
    if not current or not current['efforts']:
        return []
    return [(effort or '模型默认', {'provider': provider, 'model': model, 'effort': effort}, effort == settings['effort'])
            for effort in [None, *current['efforts']]]

def pick_id(field, change):
    value = json.dumps(change, sort_keys=True).encode()
    return 'pick:' + field + ':' + sha256(value).hexdigest()[:16]

def settings_card(settings, field='settings', note=''):
    text = ('<b>Codex 主控设置</b>\n'
            f"Model　<code>{escape(settings['provider'])} / {escape(settings['model'])}</code>\n"
            f"Effort　<code>{escape(settings['effort'] or '模型默认')}</code>\n"
            f"Permission　<code>{escape(permission_label(settings['permission']))}</code>　（默认 full）")
    if note:
        text += '\n\n' + escape(note)
    if field == 'settings':
        return card(text, [button(label, 'cfg:' + key) for key, label in SETTINGS.items()])
    choices = setting_choices(settings, field)
    text += '\n\n' + ('选择 ' + SETTINGS[field] if choices else '这个模型没有公布可选的推理强度。')
    rows = [[button(('✓ ' if active else '') + label, pick_id(field, change))] for label, change, active in choices]
    return card(text, *rows, [button('返回设置', 'cfg:settings')])
