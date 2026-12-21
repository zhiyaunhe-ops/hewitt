"""Persistent coordinator leases, source cursors and outbound message receipts."""
import json
import time
import uuid

from orchestration import bad, pack


SCHEMA = '''
CREATE TABLE IF NOT EXISTS service_offsets (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS router_jobs (
 trigger_id TEXT PRIMARY KEY REFERENCES triggers(id), token TEXT, lease_until REAL NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0, last_error TEXT);
CREATE TABLE IF NOT EXISTS reply_outbox (
 id TEXT PRIMARY KEY, source TEXT NOT NULL, thread TEXT NOT NULL,
 task_id TEXT NOT NULL REFERENCES tasks(id), body TEXT NOT NULL, created REAL NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending', token TEXT, lease_until REAL NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
 last_error TEXT, remote_id TEXT);
CREATE INDEX IF NOT EXISTS reply_due ON reply_outbox(source,status,next_at);
CREATE TABLE IF NOT EXISTS service_health (lane TEXT PRIMARY KEY, at REAL NOT NULL, error TEXT);
'''


class ControlMixin:
    def source_cursor(self, source, initial):
        with self.tx() as con:
            con.execute('INSERT OR IGNORE INTO service_offsets VALUES(?,?)', ('source:' + source, initial))
            return con.execute('SELECT value FROM service_offsets WHERE key=?', ('source:' + source,)).fetchone()[0]

    def advance_source(self, source, previous, cursor):
        with self.tx() as con:
            # A second poller must not move a newer cursor backwards.
            con.execute('UPDATE service_offsets SET value=? WHERE key=? AND value=?',
                        (cursor, 'source:' + source, previous))

    def claim_routing(self, source, lease_seconds=120):
        with self.tx() as con:
            now = time.time()
            row = con.execute('''SELECT t.* FROM triggers t LEFT JOIN router_jobs j ON j.trigger_id=t.id
                WHERE t.source=? AND t.state='pending' AND COALESCE(j.next_at,0)<=?
                AND COALESCE(j.lease_until,0)<=? ORDER BY t.received,t.id LIMIT 1''', (source, now, now)).fetchone()
            if row is None:
                return None
            token = str(uuid.uuid4())
            con.execute('''INSERT INTO router_jobs(trigger_id,token,lease_until,attempts) VALUES(?,?,?,1)
                ON CONFLICT(trigger_id) DO UPDATE SET token=excluded.token,lease_until=excluded.lease_until,
                attempts=router_jobs.attempts+1''', (row['id'], token, now + lease_seconds))
            revision, policy = self._source_policy(con, source)
            related = []
            for task in con.execute('''SELECT t.id,t.title,t.goal,t.paused FROM tasks t
                    JOIN thread_subscriptions s ON s.task_id=t.id WHERE s.source=? AND s.thread=?
                    ORDER BY t.created DESC LIMIT 8''', (source, row['thread'])):
                states = [r[0] for r in con.execute('SELECT state FROM items WHERE task_id=?', (task['id'],))]
                related.append({**dict(task), 'item_states': sorted(set(states))})
            return {'token': token, 'trigger': self._trigger_view(row),
                    'policy': {'source': source, 'revision': revision, **policy}, 'related_tasks': related}

    def routing_failed(self, trigger_id, token, error):
        with self.tx() as con:
            row = con.execute('SELECT * FROM router_jobs WHERE trigger_id=? AND token=?', (trigger_id, token)).fetchone()
            if row:
                delay = min(300, 2 ** min(row['attempts'], 9))
                con.execute('UPDATE router_jobs SET token=NULL,lease_until=0,next_at=?,last_error=? WHERE trigger_id=? AND token=?',
                            (time.time() + delay, str(error)[:2000], trigger_id, token))

    def _check_routing_lease(self, con, trigger_id, token):
        row = con.execute('SELECT * FROM router_jobs WHERE trigger_id=?', (trigger_id,)).fetchone()
        if not row or row['token'] != token or row['lease_until'] <= time.time():
            bad('Router lease expired; discard this model response')

    @staticmethod
    def _queue_reply(con, ident, source, thread, task_id, body):
        marker = '<!-- yonclaw-reply:' + ident + ' -->'
        con.execute('''INSERT OR IGNORE INTO reply_outbox(id,source,thread,task_id,body,created)
            VALUES(?,?,?,?,?,?)''', (ident, source, thread, task_id, body[:12000] + '\n\n' + marker, time.time()))

    def _queue_accept_reply(self, con, trigger, task_id, title):
        self._queue_reply(con, 'accepted:' + task_id, trigger['source'], trigger['thread'], task_id,
                          '已接单：' + title + '\n\n任务 ID：`' + task_id + '`')

    def collect_replies(self, limit=100):
        """Queue durable result/attention notices, including turns cut off by a crash.

        The scan cursor and receipts commit together. Normal waiting/progress is silent.
        """
        with self.tx() as con:
            key = 'reply-events'
            con.execute('INSERT OR IGNORE INTO service_offsets VALUES(?,?)', (key, '0'))
            cursor = int(con.execute('SELECT value FROM service_offsets WHERE key=?', (key,)).fetchone()[0])
            rows = con.execute('SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?', (cursor, limit)).fetchall()
            queued = 0
            for event in rows:
                if event['action'] not in ('completed', 'provider_finished', 'deferred', 'lease_expired') or not event['item_id']:
                    continue
                mandate = con.execute('SELECT * FROM mandates WHERE task_id=?', (event['task_id'],)).fetchone()
                if not mandate:
                    continue
                item = self.row(con, 'items', event['item_id'])
                # Never label an obsolete generation's finish as a new turn's report.
                data = json.loads(event['data'])
                if data.get('generation') is not None and data['generation'] != item['attempt']:
                    continue
                if event['action'] == 'deferred' and data.get('state') != 'blocked':
                    continue
                if data.get('request_id'):
                    attempt = con.execute('SELECT generation FROM attempts WHERE id=?', (data['request_id'],)).fetchone()
                    if attempt and attempt['generation'] != item['attempt']:
                        continue
                state = item['state']
                if state not in ('completed', 'blocked', 'needs_verification'):
                    continue
                unfinished = con.execute("SELECT 1 FROM items WHERE task_id=? AND state NOT IN ('completed','superseded') LIMIT 1",
                                         (item['task_id'],)).fetchone()
                if state == 'completed' and unfinished:
                    continue
                origin = self.row(con, 'triggers', mandate['trigger_id'])
                title = self.row(con, 'tasks', item['task_id'])['title']
                if state == 'completed':
                    evidence = json.loads(item['evidence'] or '{}')
                    summary = evidence.get('summary', '工作已完成，请查看核验记录。')
                    body = '已完成：' + title + '\n\n' + str(summary)
                    body += '\n\n证据来源：' + str(evidence.get('source', 'Runtime 核验记录'))
                    if item['kind'] == 'manual' and not con.execute('SELECT 1 FROM item_validators WHERE item_id=?', (item['id'],)).fetchone():
                        body += '\n\n核验范围：执行器提交的结果证据；此任务未配置独立验证器。'
                elif state == 'blocked':
                    wait = con.execute('SELECT note FROM item_waits WHERE item_id=?', (item['id'],)).fetchone()
                    body = '需要你处理：' + title + '\n\n' + (wait['note'] if wait else '执行受阻，请查看任务。')
                else:
                    body = '需要核验：' + title + '\n\n执行结果不明，已暂停重试，请检查现有结果。'
                body += '\n\n任务 ID：`' + item['task_id'] + '`'
                ident = ':'.join(('report', item['task_id'], item['id'], str(item['attempt']), state))
                before = con.total_changes
                self._queue_reply(con, ident, origin['source'], origin['thread'], item['task_id'], body)
                queued += con.total_changes - before
            if rows:
                con.execute('UPDATE service_offsets SET value=? WHERE key=?', (str(rows[-1]['seq']), key))
            return {'scanned': len(rows), 'queued': queued}

    def claim_reply(self, source, lease_seconds=600):
        with self.tx() as con:
            now = time.time()
            row = con.execute('''SELECT r.* FROM reply_outbox r WHERE r.source=? AND r.status!='sent'
                AND r.next_at<=? AND r.lease_until<=? AND NOT EXISTS(
                    SELECT 1 FROM reply_outbox p WHERE p.source=r.source AND p.thread=r.thread
                    AND p.rowid<r.rowid AND p.status!='sent') ORDER BY r.rowid LIMIT 1''', (source, now, now)).fetchone()
            if row is None:
                return None
            token = str(uuid.uuid4())
            con.execute("UPDATE reply_outbox SET status='sending',token=?,lease_until=?,attempts=attempts+1 WHERE id=?",
                        (token, now + lease_seconds, row['id']))
            return {**dict(row), 'token': token}

    def finish_reply(self, ident, token, remote_id=None, error=None):
        with self.tx() as con:
            row = con.execute('SELECT * FROM reply_outbox WHERE id=? AND token=? AND lease_until>?',
                              (ident, token, time.time())).fetchone()
            if row is None:
                bad('Reply lease expired; reconcile the platform receipt on retry')
            if error is None:
                con.execute("UPDATE reply_outbox SET status='sent',remote_id=?,last_error=NULL,token=NULL,lease_until=0 WHERE id=?",
                            (str(remote_id), ident))
            else:
                delay = min(300, 5 * 2 ** min(row['attempts'] - 1, 6))
                con.execute("UPDATE reply_outbox SET status='pending',last_error=?,next_at=?,token=NULL,lease_until=0 WHERE id=?",
                            (str(error)[:2000], time.time() + delay, ident))

    def service_status(self):
        with self.tx() as con:
            return {'health': [dict(r) for r in con.execute('SELECT * FROM service_health ORDER BY lane')],
                    'routing_errors': [dict(r) for r in con.execute('''SELECT j.trigger_id,j.attempts,j.next_at,j.last_error
                        FROM router_jobs j JOIN triggers t ON t.id=j.trigger_id
                        WHERE t.state='pending' AND j.last_error IS NOT NULL ORDER BY j.next_at LIMIT 20''')],
                    'outbox': [dict(r) for r in con.execute('''SELECT id,source,thread,task_id,status,attempts,next_at,last_error,remote_id
                        FROM reply_outbox WHERE status!='sent' ORDER BY rowid LIMIT 20''')],
                    'sent': con.execute("SELECT COUNT(*) FROM reply_outbox WHERE status='sent'").fetchone()[0]}

    def record_service_health(self, lane, error=None):
        with self.tx() as con:
            con.execute('INSERT OR REPLACE INTO service_health VALUES(?,?,?)',
                        (lane, time.time(), str(error)[:2000] if error is not None else None))


ACTIONS = {'service_status': ('Read Router errors and persistent outbound message delivery state.', {}, [])}
