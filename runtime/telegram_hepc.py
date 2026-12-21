"""Private Telegram chat with the Codex supervisor and WORKER-PC inventory commands."""
import argparse
import json
from html import escape
import os
from pathlib import Path
import re
import sys
import shutil
from tempfile import NamedTemporaryFile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app import DEFAULT_DB
import telegram_cards as views
import telegram_running as registry
import telegram_eval
import telegram_review_cards as reviews
from telegram_results import ResultNotices
from runtime import Store
from telegram_task_intake import TaskRouting, attachment, filename
from telegram_codex import CodexMain, SubmissionUnconfirmed

REPOSITORY = r'D:\work\hewitt'
FILES = ['runtime/superagent.py', 'runtime/pilot_routing.py', 'runtime/control.py',
         'runtime/project_node.py', 'runtime/project_mail.py', 'hooks/yonclaw-runtime-bridge/HOOK.md']
TITLE = '盘点 WORKER-PC 上的 YonClaw Toolkit'
GOAL = '读取指定仓库的 Git HEAD，逐项报告六个文件是否存在。'
MENU_INTRO = '直接说要办的事，可同时更新多项任务。发送文件或照片时可附上用途。'


class CardDeleted(Exception):
    pass


class CardNotEditable(RuntimeError):
    pass


class RetrySend(RuntimeError):
    def __init__(self, seconds):
        self.seconds = seconds


class Telegram:
    def __init__(self, token):
        self.base = 'https://api.telegram.org/bot' + token

    def download(self, file_id, path):
        remote = self.call('getFile', {'file_id': file_id})['file_path']
        file_url = self.base.replace('/bot', '/file/bot', 1) + '/' + remote
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            try:
                with urlopen(file_url, timeout=35) as response:
                    shutil.copyfileobj(response, temp)
                temp.flush()
                temp_path.replace(path)
            finally:
                temp_path.unlink(missing_ok=True)

    def call(self, method, payload):
        req = Request(self.base + '/' + method, data=json.dumps(payload).encode(),
                      headers={'Content-Type': 'application/json'})
        try:
            with urlopen(req, timeout=30) as response:
                return json.load(response)['result']
        except HTTPError as error:
            with error:
                detail = json.load(error)
                description = detail.get('description', '')
            if method == 'sendMessage' and error.code == 429:
                raise RetrySend(max(1, int(detail.get('parameters', {}).get('retry_after', 5)))) from None
            if method == 'editMessageText' and 'message is not modified' in description:
                return {'message_id': payload['message_id']}
            if method == 'editMessageText' and 'message to edit not found' in description:
                raise CardDeleted() from None
            if method == 'editMessageText' and "message can't be edited" in description:
                raise CardNotEditable() from None
            if method == 'answerCallbackQuery' and 'query is too old' in description:
                return False
            raise RuntimeError(f'Telegram {method} HTTP {error.code}') from None
        except URLError:
            raise RuntimeError(f'Telegram {method} connection failed') from None


class Mailbox:
    base = 'http://127.0.0.1:8791/api/'
    address = os.environ.get('HEWITT_INVENTORY_EMAIL', '').strip().lower()

    def send(self, order):
        if not self.address:
            raise ValueError("Set HEWITT_INVENTORY_EMAIL before sending inventory requests")
        body = (GOAL + '只读取下列路径。直接回复本邮件，附 inventory-result.json，包含 request_id、'
                'hostname、repository、git_head 和 files（每项 path、present 布尔值）。\n'
                + json.dumps(order, ensure_ascii=False, indent=2))
        data = urlencode(dict(from_account='yonyou', to=self.address, subject='#command', body=body,
                              client_token=order['request_id'], hold_seconds=0)).encode()
        with urlopen(self.base + 'send', data, timeout=60) as response:
            sent = json.load(response)
        if not sent.get('ok') or not sent.get('message_id'):
            raise RuntimeError('Message Client has no SMTP receipt')
        return sent['message_id']

    def read(self, path, **params):
        query = urlencode({'account': 'yonyou', 'folder': 'INBOX', **params})
        with urlopen(self.base + 'agent/mail' + path + '?' + query, timeout=15) as response:
            return json.load(response)

    def replies(self, request_id, message_id):
        if not self.address:
            raise ValueError("Set HEWITT_INVENTORY_EMAIL before reading inventory replies")
        matches = self.read('', q=request_id, limit=100)['items']
        for record in reversed(matches):
            if record['from_addr'].lower() != self.address or record['message_id'] == message_id:
                continue
            msg = self.read('/' + str(record['uid']))['item']
            if msg.get('in_reply_to') != message_id or request_id not in msg['body_text']:
                continue
            attachment = next((a for a in msg['attachments'] if a['filename'] == 'inventory-result.json'), None)
            report = None
            if attachment:
                report = json.loads(Path(attachment['path']).read_text(encoding='utf-8-sig'))
            else:
                reply_text = msg['body_text'].split('-----Original Message', 1)[0]
                inline = re.search(r'^```json[ \t]*\r?\n(.*?)\r?\n```[ \t]*\r?$', reply_text, re.M | re.S | re.I)
                if inline:
                    try:
                        report = json.loads(inline[1])
                    except ValueError:
                        continue
                    if not isinstance(report, dict) or report.get('request_id') != request_id:
                        continue
                elif not re.search(r'收到|接单|acknowledg', reply_text, re.I):
                    continue
            yield {'uid': msg['uid'], 'message_id': msg['message_id'], 'report': report}


class Bridge:
    def __init__(self, store, telegram, mailbox, chat_id, bot_id, supervisor=None, router=None):
        self.store, self.telegram, self.mailbox = store, telegram, mailbox
        self.router = router
        self.supervisor = supervisor
        self.chat_id = int(chat_id)
        self.source = f'telegram:{bot_id}:{chat_id}'
        self.next_review_send = 0
        self.next_eval_send = 0
        self.next_status_refresh = 0
        self.registry_paths = {'tk': Path(store.db),
                               'pm': Path.home() / '.dsh/state/superagent/workforce/tasks.sqlite3',
                               'hub': Path.home() / '.local/share/yonclaw-shared-v1/data/pilot.sqlite3'}
        self.live_cards = {}
        self.eval_files = {}

        with store.tx() as con:
            con.execute('''CREATE TABLE IF NOT EXISTS telegram_codex_messages (
                source TEXT NOT NULL, message_id INTEGER NOT NULL, text TEXT NOT NULL, reply_to TEXT,
                state TEXT NOT NULL DEFAULT 'queued', card_id INTEGER, turn_id TEXT, answer TEXT, delivered_parts INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
                PRIMARY KEY(source, message_id))''')
            if 'progress_text' not in {col[1] for col in con.execute('PRAGMA table_info(telegram_codex_messages)')}:
                con.execute("ALTER TABLE telegram_codex_messages ADD COLUMN progress_text TEXT NOT NULL DEFAULT ''")
            con.execute('CREATE TABLE IF NOT EXISTS telegram_cards (task_id TEXT PRIMARY KEY, message_id INTEGER NOT NULL)')
            con.execute("""CREATE TABLE IF NOT EXISTS telegram_device_watch (
                source TEXT PRIMARY KEY,message_id INTEGER NOT NULL,host TEXT NOT NULL,
                page INTEGER NOT NULL,payload TEXT NOT NULL)""")
            reviews.ensure_schema(con)
            reviews.register_receiver(con, self.source)

    def post(self, card):
        return self.telegram.call('sendMessage', {'chat_id': self.chat_id, **card})['message_id']

    def update_reply_card(self, card_id, card, reply_to):
        try:
            self.telegram.call('editMessageText', {'chat_id': self.chat_id, 'message_id': card_id, **card})
            return card_id
        except (CardDeleted, CardNotEditable):
            return self.post({**card, **({'reply_parameters': reply_to} if reply_to else {})})

    def task_card(self, task_id):
        task = self.store.get_task(task_id)
        card = views.inventory_card(task)
        with self.store.tx() as con:
            row = con.execute('SELECT message_id FROM telegram_cards WHERE task_id=?', (task_id,)).fetchone()
        if row:
            try:
                self.telegram.call('editMessageText', {'chat_id': self.chat_id, 'message_id': row[0], **card})
                return row[0]
            except CardDeleted:
                pass
        remote = self.post(card)
        with self.store.tx() as con:
            con.execute('INSERT OR REPLACE INTO telegram_cards VALUES(?,?)', (task_id, remote))
        return remote

    def dispatch(self, message_id):
        key = f'{self.source}/{message_id}'
        task = self.store.create_task(TITLE, GOAL, request_id=key)
        task_id = task['id']
        order = {'request_id': 'WORKER-TK-' + task_id, 'repository': REPOSITORY, 'files': FILES, 'node': 'WORKER-PC'}
        item = self.store.add_item(task_id, self.source, TITLE, payload=order)
        if not item['checkpoint'].get('mail_message_id') and item['state'] in ('pending', 'running'):
            if item['state'] == 'pending':
                item = self.store.claim(task_id, 'hepc-mail', lease_seconds=86400)
            if item is not None:
                sent = self.mailbox.send(order)
                self.store.checkpoint(item['id'], item['claim_token'], {
                    'phase': 'sent', 'mail_message_id': sent, 'request_id': order['request_id']}, lease_seconds=86400)
        return self.task_card(task_id)

    def tasks(self, task_id='', limit=6):
        with self.store.tx() as con:
            ids = con.execute("SELECT task_id FROM items WHERE key=? AND (?='' OR task_id=?) "
                              'ORDER BY rowid DESC LIMIT ?', (self.source, task_id, task_id, limit)).fetchall()
        return [self.store.get_task(row[0]) for row in ids]

    def show_device_status(self, host='', page=0, message_id=None):
        card = registry.device_status(self, host, page)
        remote = self.post(card) if message_id is None else self.update_reply_card(message_id, card, {})
        with self.store.tx() as db:
            db.execute('INSERT OR REPLACE INTO telegram_device_watch VALUES(?,?,?,?,?)',
                       (self.source, remote, host, page, json.dumps(card)))
        return remote

    def refresh_status(self):
        with self.store.tx() as db:
            watch = db.execute('SELECT * FROM telegram_device_watch WHERE source=?', (self.source,)).fetchone()
        if watch is None:
            return
        card = registry.device_status(self, watch['host'], watch['page'])
        payload = json.dumps(card)
        if payload == watch['payload']:
            return
        target = (self.source, watch['message_id'])
        try:
            self.telegram.call('editMessageText', {'chat_id': self.chat_id, 'message_id': watch['message_id'], **card})
        except (CardDeleted, CardNotEditable):
            with self.store.tx() as db:
                db.execute('DELETE FROM telegram_device_watch WHERE source=? AND message_id=?', target)
        else:
            with self.store.tx() as db:
                db.execute('UPDATE telegram_device_watch SET payload=? WHERE source=? AND message_id=?', (payload, *target))

    def refresh_due_status(self):
        if time.monotonic() >= self.next_status_refresh:
            self.next_status_refresh = time.monotonic() + 30
            self.refresh_status()

    def status(self, task_id='', details=False):
        if re.fullmatch(r'[a-fA-F0-9]{8}', task_id):
            with self.store.tx() as con:
                rows = con.execute('SELECT task_id FROM items WHERE key=? AND substr(task_id,1,8)=? LIMIT 2',
                                   (self.source, task_id.lower())).fetchall()
            if len(rows) == 1:
                task_id = rows[0][0]
            elif len(rows) == 2:
                return views.card('这两张工单的短号相同，请从最近任务里点选或输入完整工单号。',
                                  [views.button('📋 最近任务', 'tasks')])
        matches = self.tasks(task_id, 1)
        if matches:
            return views.inventory_card(matches[0], details)
        return views.card('没有找到这张工单。' if task_id else '还没有工单。',
                          [views.button('📋 最近任务', 'tasks'), views.button('🔍 盘点 WORKER-PC', 'inventory')])

    def is_private(self, msg):
        chat = msg.get('chat', {})
        return chat.get('id') == self.chat_id and chat.get('type') == 'private'

    def on_message(self, msg):
        if not self.is_private(msg):
            return
        asset = attachment(msg) if self.router else None
        text = (msg.get('text') or msg.get('caption') or '').strip()
        if asset and not text:
            text = '收到附件 ' + filename(asset)
        if not text:
            return
        command, *args = text.split(maxsplit=1)
        if asset:
            command = ''
        if command in ('/hepc', '/inventory') and not args:
            self.dispatch(msg['message_id'])
        elif command == '/running':
            self.post(registry.running(self))
        elif command == '/tasks' and not args:
            self.post(views.recent(self.tasks()))
        elif command == '/status':
            query = args[0].strip() if args else ''
            if re.fullmatch(r'[0-9a-fA-F]{8}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', query):
                self.post(self.status(query.lower(), details=True))
            else:
                self.show_device_status(query)
        elif command in ('/settings', '/settin'):
            self.show_settings('settings')
        elif command in ('/model', '/effort', '/permission'):
            self.show_settings(command[1:], argument=args[0].strip() if args else None)
        elif command in ('/help', '/start'):
            self.post(views.menu(MENU_INTRO))
        elif command.startswith('/'):
            self.post(views.menu('这个指令无法识别。直接发文字可联系 Codex 主控。'))
        else:
            parent = msg.get('reply_to_message') or {}
            quoted = parent.get('text') or parent.get('caption')
            received = msg.get('date', time.time())
            with self.store.tx() as con:
                review = reviews.text_vote_card(con, self.source, parent.get('message_id'), text)
                if review:
                    received = time.time()
                    quoted = review['card_text']
                inserted = con.execute('INSERT OR IGNORE INTO telegram_codex_messages(source,message_id,text,reply_to,created) '
                                       'VALUES(?,?,?,?,?)', (self.source, msg['message_id'], text, quoted, received))
                if inserted.rowcount and self.router and not review:
                    self.router.enqueue(con, msg, asset)

    def collect_eval(self):
        if time.monotonic() >= self.next_eval_send:
            try:
                self.next_eval_send = time.monotonic() + 60
                telegram_eval.relay(self)
            except RetrySend as error:
                self.next_eval_send = time.monotonic() + error.seconds

    def collect_supervisor(self):
        with self.store.tx() as con:
            pending = con.execute("SELECT * FROM telegram_codex_messages WHERE source=? AND state!='answered' "
                                  "ORDER BY message_id", (self.source,)).fetchall()
        for msg in pending:
            try:
                self.deliver_supervisor(msg)
            except (OSError, RuntimeError, ValueError) as error:
                print(f"Codex message {msg['message_id']}: {error}", file=sys.stderr, flush=True)

    def deliver_supervisor(self, msg):
        ident = msg['message_id']
        request_id = f'{self.source}/{ident}'
        target = (self.source, ident)
        reply_to = {'message_id': ident, 'allow_sending_without_reply': True}
        card_id = msg['card_id']
        routed = self.router and self.router.owns(ident)
        if not card_id:
            card = views.card('已收到，正在匹配相关事项。') if routed else views.supervisor_card(None)
            card_id = self.post({**card, 'reply_parameters': reply_to})
            with self.store.tx() as con:
                con.execute('UPDATE telegram_codex_messages SET card_id=? WHERE source=? AND message_id=?', (card_id, *target))
        answer = msg['answer']
        progress = msg['progress_text']
        if answer is None:
            if routed:
                result = self.router.poll(msg)
            elif msg['state'] == 'queued':
                try:
                    result = self.supervisor.submit(request_id, msg['text'], msg['reply_to'])
                except SubmissionUnconfirmed:
                    with self.store.tx() as con:
                        con.execute("UPDATE telegram_codex_messages SET state='confirming' WHERE source=? AND message_id=?", target)
                    return
            else:
                result = self.supervisor.read(request_id, msg['turn_id'])
            answer = result['answer']
            if result.get('progress'):
                latest = views.progress_text(result['progress'])
                if latest != progress:
                    with self.store.tx() as con:
                        con.execute('UPDATE telegram_codex_messages SET progress_text=?,card_id=? WHERE source=? AND message_id=?',
                                    (latest, card_id, *target))
                    progress = latest
            if answer is None and (progress or result.get('activity') or result.get('draft')):
                live = views.live_card(progress, result.get('activity'), result.get('draft'))
                if self.live_cards.get(ident) != live['text']:
                    card_id = self.update_reply_card(card_id, live, reply_to)
                    self.live_cards[ident] = live['text']
                    with self.store.tx() as con:
                        con.execute('UPDATE telegram_codex_messages SET card_id=? WHERE source=? AND message_id=?',
                                    (card_id, *target))
            if result.get('turn_id'):
                with self.store.tx() as con:
                    con.execute("UPDATE telegram_codex_messages SET state='forwarded',turn_id=?,answer=? WHERE source=? AND message_id=?",
                                (result['turn_id'], answer, *target))
            if answer is None:
                return
            if routed:
                with self.store.tx() as con:
                    con.execute('UPDATE telegram_codex_messages SET answer=? WHERE source=? AND message_id=?',
                                (answer, *target))

        self.live_cards.pop(ident, None)
        for index, part in enumerate(views.answer_parts(answer)):
            if index < msg['delivered_parts']:
                continue
            card = views.supervisor_card(part, ident if progress and index == 0 else None)
            if routed:
                card['text'] = card['text'].replace('<b>Codex 主控</b>', '<b>Oracle 回执</b>', 1)
                if index == 0:
                    rows = card['reply_markup']['inline_keyboard']
                    rows.extend([views.button('查看 · ' + task['title'][:32], 'ticket:' + task['id'])]
                                for task in self.router.task_links(ident))
            if index == 0:
                card_id = self.update_reply_card(card_id, card, reply_to)
            else:
                self.post({**card, 'reply_parameters': reply_to})
            with self.store.tx() as con:
                con.execute('UPDATE telegram_codex_messages SET delivered_parts=?,card_id=? WHERE source=? AND message_id=?',
                            (index + 1, card_id, *target))
        with self.store.tx() as con:
            con.execute("UPDATE telegram_codex_messages SET state='answered',answer=? WHERE source=? AND message_id=?", (answer, *target))

    def show_settings(self, field, *, choice=None, argument=None, message_id=None):
        try:
            settings = self.supervisor.settings()
            note = ''
            if field != 'settings' and (choice or argument):
                options = views.setting_choices(settings, field)
                def matches(label, change):
                    if choice:
                        return views.pick_id(field, change) == choice
                    if field == 'model':
                        return argument in (label, change['model'], change['provider'] + '/' + change['model'])
                    if field == 'permission':
                        return argument in (label, change['permission'])
                    return argument == (change['effort'] or 'default')
                selected = [change for label, change, _ in options if matches(label, change)]
                if len(selected) == 1:
                    settings = self.supervisor.settings(selected[0])
                    field, note = 'settings', '已应用到 Codex 主控。'
                else:
                    note = '请从当前可用选项中选择。'
            card = views.settings_card(settings, field, note)
        except (OSError, ValueError, RuntimeError):
            card = views.card('Codex 未能确认当前设置，请重新打开查看。',
                              [views.button('重新打开设置', 'cfg:settings')])
        if message_id is None:
            return self.post(card)
        try:
            return self.telegram.call('editMessageText', {'chat_id': self.chat_id, 'message_id': message_id, **card})
        except CardDeleted:
            return self.post(card)

    def on_callback(self, callback):
        if not self.is_private(callback.get('message', {})) or callback.get('from', {}).get('id') != self.chat_id:
            return
        action = callback.get('data', '')
        if action.startswith('review:'):
            with self.store.tx() as con:
                choice = reviews.record_click(con, self.source, callback['message']['message_id'], callback['id'], action)
            self.telegram.call('answerCallbackQuery', {'callback_query_id': callback['id'],
                               'text': f'已登记：{choice}' if choice else '未找到对应的审批选项'})
            return
        self.telegram.call('answerCallbackQuery', {'callback_query_id': callback['id']})
        if self.router and re.fullmatch(r'ticket:(?:(?:tk|pm|hub):)?[0-9a-f-]{36}', action):
            tid = action.partition(':')[2]
            task = self.router.worker.detail(tid)
            if not task:
                return
            from telegram_task_worker import STATES
            body = '<b>' + escape(task['title']) + '</b> · ' + escape(STATES.get(task['state'], task['state']))
            if task.get('context'):
                body += '\n\n' + escape(task['context'][:2800])
            single = views.card(body, [views.button('刷新任务', action)])
            original = callback['message']
            if (original.get('reply_markup') or {}).get('inline_keyboard') == single['reply_markup']['inline_keyboard']:
                remote = self.update_reply_card(original['message_id'], single, {})
            else:
                remote = self.post(single)
            self.router.remember_card(remote, tid)
        elif action == 'inventory':
            self.dispatch('button:' + callback['id'])
        elif re.fullmatch(r'devices:[0-9]+', action):
            self.show_device_status(page=int(action.split(':')[1]), message_id=callback['message']['message_id'])
        elif action.startswith(('running:', 'trace:')):
            if action == 'running:sources':
                view = registry.sources(self)
            elif re.fullmatch(r'running:[0-9]+', action):
                view = registry.running(self, int(action.split(':')[1]))
            else:
                match = re.fullmatch(r'trace:([a-z]+):([0-9a-f]{32})', action)
                if not match or match[1] not in registry.NAMES:
                    return
                view = registry.trace(self, match[1], match[2])
            self.update_reply_card(callback['message']['message_id'], view, {})
        elif action == 'tasks':
            self.post(views.recent(self.tasks()))
        elif action.startswith('progress:'):
            ident = int(action.split(':', 1)[1])
            with self.store.tx() as con:
                row = con.execute('SELECT progress_text FROM telegram_codex_messages WHERE source=? AND message_id=?',
                                  (self.source, ident)).fetchone()
            if row and row[0]:
                self.post({**views.progress_card(row[0]), 'reply_parameters': {
                    'message_id': ident, 'allow_sending_without_reply': True}})
        elif action == 'settings':
            self.show_settings('settings')
        elif action.startswith(('cfg:', 'pick:')):
            kind, _, value = action.partition(':')
            field = value.split(':', 1)[0]
            if field in ('settings', *views.SETTINGS):
                self.show_settings(field, choice=action if kind == 'pick' else None,
                                   message_id=callback['message']['message_id'])
        elif action.startswith('detail:'):
            self.post(self.status(action[7:], details=True))

    def poll(self):
        offset = self.store.source_cursor(self.source, '0')
        updates = self.telegram.call('getUpdates', {'offset': int(offset), 'timeout': 5,
                                                     'allowed_updates': ['message', 'callback_query']})
        for update in updates:
            if 'callback_query' in update:
                self.on_callback(update['callback_query'])
            elif 'message' in update:
                self.on_message(update['message'])
            next_offset = str(update['update_id'] + 1)
            self.store.advance_source(self.source, offset, next_offset)
            offset = next_offset

    def refresh_review_cards(self):
        with self.store.tx() as con:
            cards = reviews.pending_cards(con, self.source)
        for row in cards:
            labels = json.loads(row['labels']) if row['labels'] else None
            card = reviews.render_card(row['approval_key'], row['card_text'], row['decision'], labels)
            try:
                response = self.telegram.call('editMessageText', {
                    'chat_id': self.chat_id, 'message_id': row['message_id'], **card})
            except CardDeleted:
                response = {'message_id': row['message_id'], 'deleted': True}
            except CardNotEditable:
                with self.store.tx() as con:
                    reviews.queue_replacement(con, row['approval_key'], row['message_id'])
                continue
            with self.store.tx() as con:
                reviews.mark_rendered(con, self.source, row['message_id'], row['decision'], response)

    def send_review_cards(self):
        if time.monotonic() < self.next_review_send:
            return
        with self.store.tx() as con:
            row = reviews.claim_outgoing(con, self.source)
        if not row:
            return
        key = row['approval_key']
        labels = json.loads(row['labels']) if row['labels'] else None
        card = reviews.render_card(key, row['card_text'], row['decision'], labels)
        try:
            response = self.telegram.call('sendMessage', {'chat_id': self.chat_id, **card})
        except RetrySend as error:
            self.next_review_send = time.monotonic() + error.seconds
            with self.store.tx() as con:
                con.execute("UPDATE telegram_product_review_cards SET delivery='queued' WHERE approval_key=? AND delivery='sending'", (key,))
            return
        except (ValueError, RuntimeError, OSError):
            with self.store.tx() as con:
                con.execute("UPDATE telegram_product_review_cards SET delivery='uncertain' WHERE approval_key=? AND delivery='sending'", (key,))
            raise
        self.next_review_send = time.monotonic() + 1.1
        with self.store.tx() as con:
            reviews.save_delivery(con, self.source, key, row['decision'], response)

    def collect(self):
        with self.store.tx() as con:
            ids = [r[0] for r in con.execute(
                "SELECT task_id FROM items WHERE key=? AND NOT EXISTS (SELECT 1 FROM reply_outbox r "
                "WHERE r.id='telegram:completed:'||items.task_id AND r.status='sent')", (self.source,))]
        for task_id in ids:
            item = self.store.get_task(task_id)['items'][0]
            cp = item['checkpoint']
            if 'mail_message_id' not in cp:
                continue
            if item['state'] != 'completed':
                for reply in self.mailbox.replies(cp['request_id'], cp['mail_message_id']):
                    report = reply['report']
                    if report is None:
                        if cp['phase'] == 'sent' and item['state'] == 'running':
                            cp = {**cp, 'phase': 'acknowledged', 'ack_message_id': reply['message_id']}
                            self.store.checkpoint(item['id'], item['claim_token'], cp, lease_seconds=86400)
                        continue
                    expected = {'request_id': cp['request_id'], 'hostname': 'WORKER-PC',
                                'repository': REPOSITORY, 'files': sorted(FILES)}
                    observed = {k: report.get(k) for k in ('request_id', 'hostname', 'repository')}
                    files = report.get('files', [])
                    observed['files'] = sorted(f['path'] for f in files)
                    if (observed != expected or not all(type(f.get('present')) is bool for f in files)
                            or not re.fullmatch(r'[0-9a-fA-F]{40,64}', report.get('git_head', ''))):
                        continue
                    evidence = {'expected': expected, 'observed': observed, 'report': report,
                                'source': 'yonyou/INBOX/' + str(reply['uid']), 'summary': 'WORKER-PC 已交付文件盘点。'}
                    if item['state'] == 'needs_verification':
                        item = self.store.resolve(item['id'], 'verified', '已核对原邮件回执与报告', evidence)
                    else:
                        item = self.store.complete(item['id'], item['claim_token'], evidence)
                    break
            if cp.get('phase') == 'acknowledged':
                self.notice(task_id, 'acknowledged', 'WORKER-PC 已接单')
            if item['state'] == 'completed':
                report = item['evidence']['report']
                present = sum(f['present'] for f in report['files'])
                self.notice(task_id, 'completed', f"WORKER-PC 已交付，版本 {report['git_head'][:8]}，六个文件中有 {present} 个存在。")
        while reply := self.store.claim_reply(self.source):
            try:
                remote = self.task_card(reply['task_id'])
            except Exception as error:
                self.store.finish_reply(reply['id'], reply['token'], error=str(error))
                raise
            self.store.finish_reply(reply['id'], reply['token'], remote_id=remote)

    def notice(self, task_id, phase, text):
        with self.store.tx() as con:
            self.store._queue_reply(con, f'telegram:{phase}:{task_id}', self.source, str(self.chat_id),
                                    task_id, text + '\n任务号 ' + task_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, help='Dedicated Telegram source-pilot ledger')
    parser.add_argument('--chat-id', default=os.getenv('TELEGRAM_CHAT_ID'), type=int)
    args = parser.parse_args()
    token = os.getenv('TELEGRAM_BOT_TOKEN')
    if not token or not args.chat_id:
        parser.error('Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID for the private chat')
    from pilot_store import PilotStore
    store = PilotStore(args.db)
    telegram = Telegram(token)
    supervisor = CodexMain(os.environ.get('YONCLAW_TELEGRAM_CODEX_THREAD'))
    bridge = Bridge(store, telegram, Mailbox(), args.chat_id, telegram.call('getMe', {})['id'], supervisor)
    from telegram_task_router import decide
    from telegram_task_worker import Worker
    bridge.router = TaskRouting(bridge.store, bridge.source, telegram,
                                Worker(bridge.store, bridge.source, supervisor, bridge.registry_paths), decide)
    telegram.call('setMyCommands', {'commands': [{'command': name, 'description': description}
                                                  for name, description in views.COMMANDS]})
    results = ResultNotices(bridge)

    def collect_results():
        results.tick(RetrySend)

    while True:
        for step in (bridge.poll, bridge.refresh_review_cards, bridge.send_review_cards, bridge.collect_supervisor,
                     bridge.collect, bridge.collect_eval, collect_results, bridge.refresh_due_status):
            try:
                step()
            except (ValueError, RuntimeError, OSError, KeyError) as error:
                print(f'{step.__name__}: {error}', file=sys.stderr, flush=True)
                time.sleep(3)


if __name__ == '__main__':
    main()
