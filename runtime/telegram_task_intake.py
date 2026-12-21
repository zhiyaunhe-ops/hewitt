"""Durable intake of private Telegram events, with bounded asynchronous admission."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import logging
import re
import time


def attachment(message):
    if message.get('document'):
        return message['document']
    photos = message.get('photo') or []
    if photos:
        return {**photos[-1], 'file_name': 'photo-%s.jpg' % message['message_id']}


def filename(asset):
    name = (asset.get('file_name') or 'document').replace('\\', '/').split('/')[-1]
    return re.sub(r'[\x00-\x1f\x7f]', '_', name).strip(' .')[:140] or 'document'


class TaskRouting:
    def __init__(self, store, source, telegram, worker, decide):
        self.store, self.source, self.telegram = store, source, telegram
        self.worker, self.decide = worker, decide
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='telegram-router')
        self.current = None
        with store.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS telegram_task_intake(
                source TEXT NOT NULL, message_id INTEGER NOT NULL, parent_id INTEGER, asset TEXT,
                plan TEXT, admitted INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(source,message_id))""")

            db.execute('''CREATE TABLE IF NOT EXISTS telegram_routed_cards(
                source TEXT NOT NULL,message_id INTEGER NOT NULL,task_id TEXT NOT NULL,
                PRIMARY KEY(source,message_id))''')

    def remember_card(self, message_id, task_id):
        with self.store.tx() as db:
            db.execute('INSERT OR IGNORE INTO telegram_routed_cards VALUES(?,?,?)',
                       (self.source, message_id, task_id))

    def task_links(self, event_id):
        return [task for tid in self.worker.event_targets(event_id)
                if (task := self.worker.detail(tid))]

    def enqueue(self, con, msg, asset=None):
        parent = (msg.get('reply_to_message') or {}).get('message_id')
        con.execute("""INSERT OR IGNORE INTO telegram_task_intake(source,message_id,parent_id,asset)
                    VALUES(?,?,?,?)""", (self.source, msg['message_id'], parent,
                    json.dumps(asset, ensure_ascii=False) if asset else None))

    def owns(self, ident):
        with self.store.tx() as db:
            return db.execute('SELECT 1 FROM telegram_task_intake WHERE source=? AND message_id=?',
                              (self.source, ident)).fetchone() is not None

    def related(self, msg, row):
        with self.store.tx() as db:
            prior = db.execute("""SELECT m.text,m.answer,r.plan,r.asset,m.message_id,m.card_id
                FROM telegram_task_intake r JOIN telegram_codex_messages m USING(source,message_id)
                WHERE r.source=? AND m.message_id<? AND r.plan IS NOT NULL
                ORDER BY (m.message_id=? OR m.card_id=?) DESC,m.message_id DESC LIMIT 1""",
                (self.source, msg['message_id'], row['parent_id'], row['parent_id'])).fetchone()
        if prior:
            parent = row['parent_id']
            linked = parent is not None and parent in (prior['message_id'], prior['card_id'])
            if linked or parent is None:
                return prior

    def file_path(self, asset, ident):
        directory = Path(self.store.db).parent / 'telegram-files' / self.source.replace(':', '-') / str(ident)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / filename(asset)
        if not path.exists():
            self.telegram.download(asset['file_id'], path)
        return path

    def classify(self, msg, row):
        text = msg['text']
        asset = json.loads(row['asset']) if row['asset'] else None
        prior = self.related(msg, row)
        context = (msg['reply_to'] or '')[:1500]
        prior_asset = None
        ids = []
        with self.store.tx() as db:
            card = db.execute('SELECT task_id FROM telegram_routed_cards WHERE source=? AND message_id=?',
                              (self.source, row['parent_id'])).fetchone()
        if card:
            ids.append(card['task_id'])
            context += '\n直接回复的任务卡：' + card['task_id']
        if prior:
            ids.extend(self.worker.event_targets(prior['message_id']))
            hint = ('回复所指的消息' if row['parent_id'] is not None else
                    '邻近消息，仅在当前文字明确承接时使用；时间相邻不足以证明属于同一任务')
            context += '\n' + hint + '：' + prior['text'][:1500] + '\n回执：' + (prior['answer'] or '')[:1800]
            if ids:
                context += '\n涉及工单：' + ', '.join(ids)
            prior_plan = json.loads(prior['plan'])
            questions = [a['text'] for a in prior_plan if a['kind'] == 'clarify']
            dispatched = [a['title'] for a in prior_plan if a['kind'] != 'clarify']
            if dispatched:
                context += '\n此前已分派：' + '；'.join(dispatched)
            if questions:
                context += '\n待澄清：' + '；'.join(questions)
                if prior['asset']:
                    prior_asset = json.loads(prior['asset'])
                    context += '\n上次的附件名：' + filename(prior_asset)
        if asset:
            name = filename(asset)
            if asset.get('file_size', 0) > 20 * 1024 * 1024:
                return [dict(kind='clarify', target=None, title='附件', text='附件超过 Telegram Bot 的下载上限。请提供文件链接或拆分文件，并附上原要求。')]
            text += '\n随消息上传的附件名：' + name
        candidates = self.worker.search(text + '\n' + context)
        known = {t['id'] for t in candidates}
        for tid in ids:
            if tid not in known and (entry := self.worker.detail(tid)):
                candidates.append(entry)
                known.add(tid)
        actions = self.decide(text, context, candidates)
        if asset:
            uses = [a for a in actions if a['kind'] in ('ask','new','update') and name in a['text']]
            if not uses and len(actions) == 1 and actions[0]['kind'] in ('new','update','ask'):
                uses = actions
            if uses:
                path = self.file_path(asset, msg['message_id'])
                for action in uses:
                    action['text'] += '\nTelegram 附件：' + str(path)
            elif not any(a['kind'] == 'clarify' for a in actions):
                actions.append(dict(kind='clarify', target=None, title='附件', text='已收到附件 ' + name + '。请说明它用于哪件事。'))
        if prior_asset and not asset and prior_asset.get('file_size', 0) <= 20 * 1024 * 1024:
            for action in actions:
                if action['kind'] in ('ask','new','update') and filename(prior_asset) in action['text']:
                    path = self.file_path(prior_asset, prior['message_id'])
                    action['text'] += '\nTelegram 附件：' + str(path)
        return actions

    def poll(self, msg):
        ident = msg['message_id']
        key = self.source, ident
        with self.store.tx() as db:
            row = db.execute('SELECT * FROM telegram_task_intake WHERE source=? AND message_id=?', key).fetchone()
            earlier = db.execute("""SELECT 1 FROM telegram_task_intake WHERE source=? AND
                message_id<? AND admitted=0 LIMIT 1""", (self.source, ident)).fetchone()
        if row['plan'] is None:
            if row['retry_at'] > time.time():
                return dict(answer=None, activity='路由暂不可用，已保存，稍后重试')
            if self.current is None and not earlier:
                self.current = (ident, self.pool.submit(self.classify, dict(msg), dict(row)))
            if not self.current or self.current[0] != ident or not self.current[1].done():
                return dict(answer=None, activity='正在匹配相关事项')
            _, job = self.current
            self.current = None
            try:
                actions = job.result()
            except Exception as error:
                logging.warning('Telegram route %s failed (%s)', ident, type(error).__name__)
                if row['failures'] >= 2:
                    notice = '消息已保存。三次尝试后仍未能完成分派，这条消息没有派给执行方。请回复本条并说“重试”。'
                    actions = [dict(kind='clarify', target=None, title='分派失败', text=notice)]
                    with self.store.tx() as db:
                        db.execute('UPDATE telegram_task_intake SET plan=?,failures=failures+1 WHERE source=? AND message_id=?',
                                   (json.dumps(actions, ensure_ascii=False), *key))
                    return dict(answer=None, activity='正在保存分派失败回执')
                delay = 5 * 2 ** row['failures']
                with self.store.tx() as db:
                    db.execute("""UPDATE telegram_task_intake SET failures=failures+1,retry_at=?
                               WHERE source=? AND message_id=?""", (time.time()+delay, *key))
                return dict(answer=None, activity='路由暂不可用，已保存，稍后重试')
            with self.store.tx() as db:
                db.execute('UPDATE telegram_task_intake SET plan=? WHERE source=? AND message_id=?',
                           (json.dumps(actions, ensure_ascii=False), *key))
        else:
            actions = json.loads(row['plan'])
        answer = self.worker.apply(ident, actions) if actions else '收到。'
        if not row['admitted']:
            with self.store.tx() as db:
                db.execute('UPDATE telegram_task_intake SET admitted=1 WHERE source=? AND message_id=?', key)
        if answer is not None:
            return dict(answer=answer)
        return dict(answer=None, progress=[self.worker.progress(ident) or '已交给对应事项处理。'])
