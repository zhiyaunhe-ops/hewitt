"""Durable Telegram tickets and isolated execution of their routed actions."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
from threading import Event
import time
from uuid import NAMESPACE_URL, uuid5


STATES = {
    'queued': '排队中', 'working': '执行中', 'completed': '已完成',
    'paused': '已暂停', 'pausing': '正在停止', 'blocked': '受阻',
    'needs_verification': '待核实', 'deferred': '已登记，等待恢复',
    'pending': '待办', 'waiting': '等待中', 'done': '已回执',
}
REGISTRIES = {'tk': 'Toolkit', 'pm': 'DSH / PM', 'hub': '跨机共享工单'}
ACTIVE = ('queued', 'working', 'pausing')
SCHEMA = '''
    CREATE TABLE IF NOT EXISTS telegram_task_tickets (
        id TEXT PRIMARY KEY REFERENCES tasks(id), source TEXT NOT NULL,
        state TEXT NOT NULL, updated REAL NOT NULL, handoff TEXT NOT NULL DEFAULT '');
    CREATE INDEX IF NOT EXISTS telegram_task_tickets_source ON telegram_task_tickets(source, updated);
    CREATE TABLE IF NOT EXISTS telegram_task_actions (
        seq INTEGER PRIMARY KEY, source TEXT NOT NULL, event_id TEXT NOT NULL,
        position INTEGER NOT NULL, kind TEXT NOT NULL, task_id TEXT REFERENCES tasks(id),
        instruction TEXT NOT NULL, state TEXT NOT NULL, answer TEXT, outcome TEXT,
        external_target TEXT,
        UNIQUE(source, event_id, position));
    CREATE INDEX IF NOT EXISTS telegram_task_actions_target ON telegram_task_actions(task_id, seq);
'''
RESULT = {
    'type': 'object', 'additionalProperties': False, 'required': ['state', 'answer', 'handoff'],
    'properties': {
        'state': {'type': 'string', 'enum': ['completed', 'blocked']},
        'answer': {'type': 'string'},
        'handoff': {'type': 'string'},
    },
}


class Worker:
    def __init__(self, store, source, supervisor=None, registry_paths=None, *, runner=None, registry_apps=None):
        self.store, self.source, self.supervisor = store, source, supervisor
        self.registry_paths = {'tk': Path(store.db)} if registry_paths is None else registry_paths
        self.registry_apps = ({'pm': Path.home() / 'src/yonclaw-pm-backend/runtime/app.py'}
                              if registry_apps is None else registry_apps)
        self.runner = runner
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='telegram-task')
        self.running = {}
        database = Path(store.db)
        self.root = database.with_name(database.name + '.telegram-task-runs')
        with store.tx() as con:
            con.executescript(SCHEMA)
            con.execute('BEGIN IMMEDIATE')
            for action in con.execute(
                "SELECT * FROM telegram_task_actions WHERE source=? AND state='working'", (source,),
            ).fetchall():
                result_path = self._run_dir(action['seq']) / 'result.json'
                if not result_path.is_file() and (action['kind'] == 'ask' or action['external_target'] and action['kind'] == 'update'):
                    con.execute("UPDATE telegram_task_actions SET state='queued' WHERE seq=?", (action['seq'],))
                    continue
                result = json.loads(result_path.read_text(encoding='utf-8')) if result_path.is_file() else {
                    'state': 'needs_verification',
                    'answer': '服务重启时结果尚未确认。请核实已发生的操作，再发送明确的继续指令。',
                }
                self._finish(con, action, result)

    def _run_dir(self, seq):
        return self.root / str(seq)

    @staticmethod
    def _ticket(con, source, target):
        return con.execute(
            '''SELECT r.*,t.title,t.goal,t.paused FROM telegram_task_tickets r
               JOIN tasks t USING(id) WHERE r.source=? AND r.id=?''', (source, target),
        ).fetchone()

    def _managed(self, con, target=None, match=None):
        con.create_function('route_match', 3, match or (lambda *_: 0))
        return con.execute(
            '''SELECT r.id,t.title,t.goal,r.state,t.paused,r.handoff,
                      route_match(r.id,t.title,t.goal) AS rank,
                      (SELECT a.answer FROM telegram_task_actions a WHERE a.task_id=r.id
                         AND a.outcome IS NOT NULL ORDER BY a.seq DESC LIMIT 1) AS latest
                 FROM telegram_task_tickets r JOIN tasks t USING(id)
                WHERE r.source=? AND (? IS NULL OR r.id=?)
                  AND (?=0 OR route_match(r.id,t.title,t.goal)>0)
                ORDER BY rank DESC,r.state IN ('queued','working','paused','pausing','blocked','needs_verification') DESC,
                         r.updated DESC LIMIT 30''', (self.source, target, target, bool(match)),
        ).fetchall()

    def _external(self, target=None, match=None):
        entries, missing = [], []
        for namespace, path in self.registry_paths.items():
            if target is not None and not target.startswith(namespace + ':'):
                continue
            label = REGISTRIES.get(namespace, namespace)
            ident = target.split(':', 1)[1] if target else None
            try:
                with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=0.2)) as db:
                    db.row_factory = sqlite3.Row
                    db.create_function('route_match', 3, match or (lambda *_: 0))
                    local_filter = ('AND t.id NOT IN (SELECT id FROM telegram_task_tickets)'
                                    if Path(path).resolve() == Path(self.store.db) else '')
                    rows = db.execute('''
                        SELECT t.id,t.title,t.goal,route_match(t.id,t.title,t.goal) AS rank,
                           CASE WHEN t.paused THEN 'paused'
                                WHEN sum(i.state='running' AND i.lease_until>?)>0 THEN 'working'
                                WHEN sum(i.state='running' OR i.state='needs_verification')>0 THEN 'needs_verification'
                                WHEN sum(i.state='pending')>0 THEN 'pending'
                                WHEN sum(i.state='waiting')>0 THEN 'waiting'
                                WHEN sum(i.state='blocked')>0 THEN 'blocked'
                                WHEN count(i.id)>0 AND sum(i.state='completed')=count(i.id) THEN 'completed'
                                ELSE 'pending' END AS state
                        FROM tasks t LEFT JOIN items i ON t.id=i.task_id
                        WHERE (? IS NULL OR t.id=?) AND (?=0 OR route_match(t.id,t.title,t.goal)>0) ''' + local_filter + '''
                        GROUP BY t.id ORDER BY rank DESC,state='working' DESC,t.created DESC LIMIT 10
                    ''', (time.time(), ident, ident, bool(match))).fetchall()
            except sqlite3.Error:
                missing.append(label)
                continue
            entries.extend({
                'id': f"{namespace}:{row['id']}", 'title': row['title'][:120],
                'state': row['state'], 'context': row['goal'][:320],
                'managed': False, 'registry': label, 'rank': row['rank'],
            } for row in rows)
        return entries, missing

    @staticmethod
    def _target(row):
        return {
            'id': row['id'], 'title': row['title'][:120], 'state': 'paused' if row['paused'] and row['state'] != 'pausing'
            else row['state'], 'context': '\n'.join(part for part in (row['goal'][:320], row['handoff'][:700], (row['latest'] or '')[:400]) if part),
            'managed': True, 'rank': row['rank'],
        }

    def targets(self):
        with self.store.tx() as con:
            managed = [self._target(row) for row in self._managed(con)]
        external, _ = self._external()
        return [{key: value for key, value in row.items() if key != 'rank'} for row in managed + external]

    def detail(self, target):
        if not target:
            return None
        with self.store.tx() as con:
            managed = self._managed(con, target=target)
        if managed:
            result = self._target(managed[0])
        else:
            external, _ = self._external(target=target)
            if not external:
                return None
            result = external[0]
        result.pop('rank')
        return result

    def search(self, message):
        words = set(re.findall(r'[a-z0-9][a-z0-9_-]{2,}', message.casefold()))
        id_terms = set(re.findall(r'[a-f0-9-]{8,}', message.casefold()))
        chars = re.findall(r'[\u3400-\u9fff]+', message.casefold())
        fragments = {segment[i:i+3] for segment in chars for i in range(len(segment) - 2)}
        fragments.update(segment for segment in chars if len(segment) == 2)
        common = {'project', 'please', 'status', 'pause', 'update', 'resume', 'task', 'about', 'the', 'now'}
        words -= common
        normalized = ' '.join(message.casefold().split())

        def match(ident, title, goal):
            if any(ident.startswith(term) for term in id_terms):
                return 1000
            title, goal = ' '.join(title.casefold().split()), goal[:1800].casefold()
            exact = len(title) >= 2 and title in normalized
            title_terms = sum(term in title for term in words | fragments)
            goal_terms = sum(term in goal for term in words | fragments)
            return (100 + min(len(title), 100) if exact else 0) + min(title_terms, 10) * 10 + min(goal_terms, 8)

        with self.store.tx() as con:
            managed = [self._target(row) for row in self._managed(con, match=match)]
        external, _ = self._external(match=match)
        recent = self.targets()
        matches = sorted(managed + external, key=lambda row: -row['rank'])[:20]
        by_id = {row['id']: row for row in matches}
        for row in recent:
            by_id.setdefault(row['id'], row)
        return [{key: value for key, value in row.items() if key != 'rank'} for row in by_id.values()][:35]

    def _status(self, con, task, target, external):
        entries, missing = external
        if task:
            latest = con.execute(
                '''SELECT a.answer FROM telegram_task_actions a WHERE a.task_id=? AND a.outcome IS NOT NULL
                    ORDER BY a.seq DESC LIMIT 1''', (task['id'],),
            ).fetchone()
            state = STATES.get(task['state'], task['state'])
            suffix = '\n' + latest['answer'][:600] if latest and latest['answer'] else ''
            return f"{task['title']} · {state}{suffix}"
        if target:
            if not entries:
                return '未找到该任务。' if not missing else f"暂时无法读取登记：{'、'.join(missing)}。"
            row = entries[0]
            namespace = target.split(':', 1)[0]
            scope = '' if namespace == 'tk' or namespace in self.registry_apps else '，只读登记'
            return f"{row['title']} · {STATES[row['state']]}（{row['registry']}{scope}）"
        managed = self._managed(con)
        lines = [f"Telegram 工单 · 显示最近 {min(10, len(managed))} 条"] + [
            f"{row['title']} · {STATES[row['state']]}" for row in managed[:10]
        ]
        if entries:
            lines.extend(['其他登记 · 各来源最多显示 10 条', *(
                f"{row['title']} · {STATES[row['state']]}（{row['registry']}）" for row in entries
            )])
        if missing:
            lines.append('暂时无法读取：' + '、'.join(missing))
        lines.append('状态范围限于以上登记。')
        return '\n'.join(lines)

    def _ticket_state(self, con, target, state, *, paused=None):
        con.execute('UPDATE telegram_task_tickets SET state=?,updated=? WHERE id=?', (state, time.time(), target))
        if paused is not None:
            con.execute('UPDATE tasks SET paused=? WHERE id=?', (int(paused), target))
            self.store.event(con, target, None, 'paused' if paused else 'resumed', {})

    def _admit(self, con, event_id, pos, action, external):
        kind, target = action['kind'], action.get('target')
        instruction = action.get('text', '').strip()
        title = (action.get('title') or 'Telegram 任务').strip()[:120]
        task = self._ticket(con, self.source, target)
        state, answer, external_target = 'done', None, None
        if kind == 'new':
            target = str(uuid5(NAMESPACE_URL, f'{self.source}/{event_id}/task/{pos}'))
            now = time.time()
            con.execute('INSERT INTO tasks(id,title,goal,created) VALUES(?,?,?,?)', (target, title, instruction, now))
            con.execute('INSERT INTO telegram_task_tickets(id,source,state,updated) VALUES(?,?,?,?)', (target, self.source, 'queued', now))
            self.store.event(con, target, None, 'created', {'source': self.source, 'event_id': event_id})
            state = 'queued'
        elif kind == 'status':
            answer = self._status(con, task, target, external)
            if target and external[0]:
                external_target = target
        elif kind == 'clarify':
            answer = instruction
        elif target and not task:
            if external[0]:
                row = external[0][0]
                namespace, ident = target.split(':', 1)
                if kind in ('pause', 'resume', 'update') and namespace == 'tk' and (
                        Path(self.registry_paths[namespace]).resolve() == Path(self.store.db)):
                    answer = self._local_control(con, event_id, pos, kind, ident, row['title'], instruction)
                    external_target = target
                elif kind in ('pause', 'resume', 'update') and namespace in self.registry_apps:
                    state, external_target = 'queued', target
                elif kind == 'ask':
                    state, external_target = 'queued', target
                else:
                    answer = f"{row['title']} 由 {row['registry']} 管理。当前 Telegram 路由可读取该登记。"
            else:
                answer = '未找到可操作的任务。请回复对应任务的消息或提供任务名。'
        elif kind == 'ask':
            state = 'queued'
        elif not task:
            answer = '请注明要操作的任务。'
        elif kind == 'pause':
            running = con.execute(
                "SELECT 1 FROM telegram_task_actions WHERE task_id=? AND state='working' AND kind!='ask'", (target,),
            ).fetchone()
            self._ticket_state(con, target, 'pausing' if running else 'paused', paused=True)
            con.execute(
                """UPDATE telegram_task_actions SET state='deferred',answer=?
                   WHERE task_id=? AND state='queued' AND kind IN ('new','update','resume')""",
                (f"{task['title']} · 指令已保留，等待明确恢复。", target),
            )
            if running:
                state = 'pausing'
            else:
                answer = f"{task['title']} · 已暂停，排队指令已保留。"
        elif kind == 'resume' and (task['paused'] or task['state'] in ('blocked', 'needs_verification')):
            self._ticket_state(con, target, 'queued', paused=False)
            state = 'queued'
        elif kind == 'resume':
            answer = f"{task['title']} · {STATES[task['state']]}。"
        elif kind == 'update' and (task['paused'] or task['state'] == 'needs_verification'):
            reason = '任务保持暂停' if task['paused'] else '请核实上一轮结果，再明确继续'
            answer = f"{task['title']} · 已登记补充，{reason}。"
            state = 'deferred'
        elif kind == 'update':
            if task['state'] != 'working':
                self._ticket_state(con, target, 'queued')
            state = 'queued'
        else:
            raise ValueError(f'Unknown Telegram task action: {kind}')
        con.execute(
            '''INSERT INTO telegram_task_actions
                   (source,event_id,position,kind,task_id,instruction,state,answer,external_target)
               VALUES(?,?,?,?,?,?,?,?,?)''',
            (self.source, event_id, pos, kind, target if task or kind == 'new' else None,
             instruction, state, answer, external_target),
        )

    def _context_event(self, event_id, position, instruction):
        return {
            'event_id': str(uuid5(NAMESPACE_URL, f'{self.source}/{event_id}/update/{position}')),
            'event_type': 'thread_context',
            'payload': {'source': self.source, 'body': instruction, 'authority': 'context_only'},
        }

    @staticmethod
    def _control_receipt(kind, title, paused=False):
        if kind == 'update':
            return f'{title} · 已写入工单上下文。执行方可在后续领取时读取。' + (' 工单保持暂停。' if paused else '')
        if kind == 'pause':
            return f'{title} · 已暂停领取新步骤。当前已领取的步骤仍可能运行。'
        return f'{title} · 已允许领取新步骤。'

    def _local_control(self, con, event_id, position, kind, target, title, instruction):
        task = self.store.row(con, 'tasks', target)
        if kind == 'update':
            event = self._context_event(event_id, position, instruction)
            self.store._ingest_locked(con, target, event['event_id'], event['event_type'], event['payload'], time.time())
        elif bool(task['paused']) != (kind == 'pause'):
            con.execute('UPDATE tasks SET paused=? WHERE id=?', (int(kind == 'pause'), target))
            self.store.event(con, target, None, 'paused' if kind == 'pause' else 'resumed', {})
        return self._control_receipt(kind, title, bool(task['paused']))

    def _native_action(self, action):
        namespace, target = action['external_target'].split(':', 1)
        command = [sys.executable, str(self.registry_apps[namespace]), '--db', str(self.registry_paths[namespace]), 'call']

        def call(name, **arguments):
            request = json.dumps({'task_id': target, **arguments}, ensure_ascii=False)
            proc = subprocess.run(command + [name], input=request, capture_output=True, text=True,
                                  encoding='utf-8', timeout=30)
            if proc.returncode:
                raise RuntimeError(proc.stderr.strip())
            return json.loads(proc.stdout)['data']

        kind = action['kind']
        task = call('get_task')
        if kind == 'update':
            call('ingest_event', **self._context_event(action['event_id'], action['position'], action['instruction']))
        elif bool(task['paused']) != (kind == 'pause'):
            call('pause_task' if kind == 'pause' else 'resume_task')
        return {'state': 'completed', 'answer': self._control_receipt(kind, task['title'], bool(task['paused']))}

    def _finish(self, con, action, result):
        target, state = action['task_id'], result['state']
        task = self._ticket(con, self.source, target)
        answer = result['answer'].strip() or '执行器未返回可读结果。'
        if task:
            label = '问答' if action['kind'] == 'ask' and state == 'completed' else STATES[state]
            answer = task['title'] + ' · ' + label + '\n' + answer
        con.execute(
            "UPDATE telegram_task_actions SET state='done',answer=?,outcome=? WHERE seq=?",
            (answer, state, action['seq']),
        )
        if task and action['kind'] != 'ask':
            if result.get('handoff'):
                con.execute('UPDATE telegram_task_tickets SET handoff=? WHERE id=?', (result['handoff'][:4000], target))
            con.execute(
                """UPDATE telegram_task_actions SET state='done',answer=?
                   WHERE task_id=? AND state='pausing'""",
                (f"{task['title']} · 已暂停。执行器已停止，已发生的操作仍需核实。"
                 if state != 'completed' else f"{task['title']} · 已暂停。上一条指令在停止前已返回。", target),
            )
            if state == 'needs_verification':
                con.execute('''
                    UPDATE telegram_task_actions SET state='deferred',answer=?
                     WHERE task_id=? AND state='queued' AND kind='update'
                       AND seq < coalesce((SELECT min(seq) FROM telegram_task_actions
                             WHERE task_id=? AND state='queued' AND kind='resume'),9223372036854775807)
                ''', (f"{task['title']} · 补充已登记。请核实上一轮结果，再明确继续。", target, target))
            queued = con.execute(
                "SELECT 1 FROM telegram_task_actions WHERE task_id=? AND state='queued' AND kind!='ask'", (target,),
            ).fetchone()
            self._ticket_state(con, target, 'paused' if task['paused'] else 'queued' if queued else state)
            self.store.event(con, target, None, 'telegram_worker_receipt',
                             {'action': action['kind'], 'event_id': action['event_id'], 'state': state})

    def _external_context(self, reference):
        namespace, target = reference.split(':', 1)
        path = Path(self.registry_paths[namespace]).resolve()
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.5)) as con:
            con.row_factory = sqlite3.Row
            task = con.execute('SELECT title,substr(goal,1,2200) AS goal,paused FROM tasks WHERE id=?',
                               (target,)).fetchone()
            if not task:
                return {'id': reference, 'read_error': '工单无法找到'}
            items = con.execute('''
                SELECT title,state,substr(checkpoint,1,900) AS checkpoint,substr(evidence,1,900) AS evidence
                  FROM items WHERE task_id=? ORDER BY rowid DESC LIMIT 6''', (target,)).fetchall()
            events = con.execute('''
                SELECT action,at,substr(data,1,800) AS data FROM events WHERE task_id=?
                 ORDER BY seq DESC LIMIT 8''', (target,)).fetchall()
            return {'id': reference, **dict(task), 'items': [dict(row) for row in items],
                    'recent_events': [dict(row) for row in events]}

    def _prompt(self, con, action):
        target, kind = action['task_id'], action['kind']
        task = self._ticket(con, self.source, target)
        scope = {'instruction': action['instruction']}
        deferred = []
        if task:
            scope['task'] = {'id': target, 'title': task['title'], 'original_goal': task['goal'][:5000],
                             'workspace': str(self.root / 'workspaces' / target)}
            if kind != 'new':
                scope['handoff'] = task['handoff']
                if kind == 'resume':
                    deferred = [row['instruction'] for row in con.execute(
                        '''SELECT instruction FROM telegram_task_actions WHERE task_id=? AND state='deferred'
                           AND seq > coalesce((SELECT max(seq) FROM telegram_task_actions
                                WHERE task_id=? AND kind='resume' AND outcome='completed'),0)
                           AND seq<? ORDER BY seq''', (target, target, action['seq']),
                    )]
                    if deferred:
                        scope['deferred_preview'] = [item[:600] for item in deferred[:5]]
                        scope['all_deferred_instructions_file'] = str(self._run_dir(action['seq']) / 'deferred.json')
                history = con.execute('''
                    SELECT kind,instruction,answer,state,outcome FROM telegram_task_actions
                     WHERE task_id=? AND seq<? AND kind IN ('new','update','resume')
                     ORDER BY seq DESC LIMIT 8''', (target, action['seq']),
                ).fetchall()
                scope['recent'] = [{
                    'kind': row['kind'], 'instruction': row['instruction'][:1600],
                    'receipt': (row['answer'] or '')[:900], 'state': row['outcome'] or row['state'],
                } for row in reversed(history)]
        if action['external_target']:
            scope['registry_target'] = action['external_target']
        operation = ('Answer only the current question, using the ticket evidence if provided. If further evidence '
                     'is needed, use read-only operations. Keep the task and external state unchanged.' if kind == 'ask' else
                     'Carry out only the current task and instruction. Use prior receipts to check for effects before '
                     'repeating interrupted work. On explicit resume, read all deferred instructions from the provided '
                     'file when present, and continue from the recorded task state.')
        return (
            f'{operation} Follow project instructions and installed skills. Use the language of the instruction. '
            'Report what actually happened, verification and remaining blockers. Report blocked when human input, '
            'approval or further verification is required. The handoff must be a compact running record of '
            'active constraints, outstanding decisions, verification, and absolute artifact paths. Carry forward '
            'still-relevant facts from the previous handoff and incorporate the current instruction. '
            'Return the requested JSON result.\n\n'
            + json.dumps(scope, ensure_ascii=False)
        ), deferred

    def _run(self, action, context, cancel):
        prompt, deferred = context
        directory = self._run_dir(action['seq'])
        directory.mkdir(parents=True, exist_ok=True)
        if deferred:
            (directory / 'deferred.json').write_text(json.dumps(deferred, ensure_ascii=False), encoding='utf-8')
        try:
            if cancel.is_set():
                result = self._cancelled()
            elif action['external_target'] and action['kind'] != 'ask':
                result = self._native_action(action)
            else:
                ask = action['kind'] == 'ask'
                workspace = self.root / 'workspaces' / action['task_id'] if action['task_id'] and not ask else directory
                workspace.mkdir(parents=True, exist_ok=True)
                if ask and action['external_target']:
                    try:
                        evidence = self._external_context(action['external_target'])
                    except (sqlite3.Error, OSError) as error:
                        evidence = {'id': action['external_target'], 'read_error': str(error)}
                    prompt += '\n\nTicket registry evidence:\n' + json.dumps(evidence, ensure_ascii=False)
                if self.runner:
                    answer = self.runner(prompt, cancel)
                    result = self._cancelled() if cancel.is_set() else {'state': 'completed', 'answer': answer}
                else:
                    result = self._codex(directory, workspace, prompt, cancel, read_only=ask)
        except Exception as error:
            state = 'needs_verification' if action['external_target'] else 'blocked'
            result = {'state': state, 'answer': f'执行器停止：{error}'}
        temp = directory / 'result.tmp'
        temp.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
        temp.replace(directory / 'result.json')
        return result

    @staticmethod
    def _cancelled():
        return {'state': 'needs_verification', 'answer': '已停止执行。停止前发生的操作需要核实。'}

    def _codex(self, directory, workspace, prompt, cancel, *, read_only=False):
        command = ['codex']
        if self.supervisor is not None:
            from connector.runtimes.codex.domain.catalogs import codex_permission_catalog_items

            settings = self.supervisor.settings()
            profiles = {profile['id']: profile['nativeSettings'] for profile in codex_permission_catalog_items()}
            permission = profiles.get(settings['permission'])
            if not permission and not read_only:
                return {'state': 'blocked', 'answer': '当前 Telegram 自定义权限无法由独立执行器继承。'}
            command.extend(['-m', settings['model']])
            if not read_only:
                command.extend(['-s', permission['sandbox'], '-a', permission['approvalPolicy']])
            command.extend(['-c', 'model_provider=' + json.dumps(settings['provider'])])
            if settings.get('effort'):
                command.extend(['-c', 'model_reasoning_effort=' + json.dumps(settings['effort'])])
            if not read_only and permission.get('approvalsReviewer'):
                command.extend(['-c', 'approvals_reviewer=' + json.dumps(permission['approvalsReviewer'])])
        if read_only:
            command.extend(['-s', 'read-only', '-a', 'never'])
        if cancel.is_set():
            return self._cancelled()
        schema, final = directory / 'schema.json', directory / 'final.json'
        schema.write_text(json.dumps(RESULT), encoding='utf-8')
        command.extend(['exec', '--skip-git-repo-check', '--cd', str(workspace), '--output-schema', str(schema), '--output-last-message', str(final), '-'])
        with (directory / 'input.txt').open('w+', encoding='utf-8') as request, (directory / 'stderr.log').open('wb') as errors:
            request.write(prompt)
            request.seek(0)
            process = subprocess.Popen(command, stdin=request, stdout=subprocess.DEVNULL, stderr=errors,
                                       cwd=workspace, start_new_session=True)
            while process.poll() is None:
                if cancel.wait(0.25):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                    return self._cancelled()
            if process.returncode or not final.is_file():
                return {'state': 'needs_verification',
                        'answer': f'Codex 退出（代码 {process.returncode}），没有确认执行结果。'}
        return json.loads(final.read_text(encoding='utf-8'))

    def _collect(self):
        for seq, (future, _) in list(self.running.items()):
            if not future.done():
                continue
            with self.store.tx() as con:
                action = con.execute('SELECT * FROM telegram_task_actions WHERE seq=?', (seq,)).fetchone()
                try:
                    result = future.result()
                except Exception as error:
                    result = {'state': 'needs_verification', 'answer': f'结果未写入：{error}'}
                self._finish(con, action, result)
            del self.running[seq]

    def _schedule(self):
        with self.store.tx() as con:
            for seq, (_, cancel) in self.running.items():
                paused = con.execute('''
                    SELECT 1 FROM telegram_task_actions a JOIN telegram_task_actions p ON p.task_id=a.task_id
                     WHERE a.seq=? AND a.kind!='ask' AND p.state='pausing' ''', (seq,),
                ).fetchone()
                if paused:
                    cancel.set()
            actions = con.execute('''
                SELECT a.* FROM telegram_task_actions a
                 LEFT JOIN tasks t ON t.id=a.task_id
                 WHERE a.source=? AND a.state='queued'
                   AND (t.paused IS NULL OR t.paused=0 OR a.kind='ask')
                   AND NOT EXISTS (
                       SELECT 1 FROM telegram_task_actions b
                        WHERE (b.task_id=a.task_id OR b.external_target=a.external_target) AND b.seq!=a.seq
                          AND (b.state='working' OR (b.state='queued' AND b.seq<a.seq))
                   )
                   ORDER BY a.seq LIMIT ?
            ''', (self.source, 4 - len(self.running))).fetchall()
            launches = [(dict(action), self._prompt(con, action)) for action in actions]
            for action in actions:
                con.execute("UPDATE telegram_task_actions SET state='working' WHERE seq=?", (action['seq'],))
                if action['task_id'] and action['kind'] != 'ask':
                    self._ticket_state(con, action['task_id'], 'working')
        for action, prompt in launches:
            cancel = Event()
            self.running[action['seq']] = (self.pool.submit(self._run, action, prompt, cancel), cancel)

    def apply(self, event_id, actions):
        """Admit the event exactly once, then poll for its combined reply."""
        event_id = str(event_id)
        self._collect()
        with self.store.tx() as con:
            exists = con.execute('SELECT 1 FROM telegram_task_actions WHERE source=? AND event_id=?',
                                 (self.source, event_id)).fetchone()
        if not exists:
            scopes = []
            for action in actions:
                target = action.get('target')
                if (target and ':' in target) or (action['kind'] == 'status' and not target):
                    scopes.append(self._external(target=target))
                else:
                    scopes.append(([], []))
            with self.store.tx() as con:
                if not con.execute('SELECT 1 FROM telegram_task_actions WHERE source=? AND event_id=?',
                                   (self.source, event_id)).fetchone():
                    for pos, (action, external) in enumerate(zip(actions, scopes)):
                        self._admit(con, event_id, pos, action, external)
        self._schedule()
        with self.store.tx() as con:
            rows = con.execute(
                'SELECT state,answer FROM telegram_task_actions WHERE source=? AND event_id=? ORDER BY position',
                (self.source, event_id),
            ).fetchall()
        if not rows or any(row['state'] in ACTIVE for row in rows):
            return None
        return '\n\n'.join(row['answer'] for row in rows if row['answer'])

    def event_targets(self, event_id):
        with self.store.tx() as con:
            rows = con.execute(
                '''SELECT coalesce(task_id,external_target) AS target FROM telegram_task_actions
                   WHERE source=? AND event_id=? ORDER BY position''', (self.source, str(event_id)),
            ).fetchall()
        return list(dict.fromkeys(row['target'] for row in rows if row['target']))

    def progress(self, event_id):
        with self.store.tx() as con:
            rows = con.execute(
                '''SELECT a.kind,a.state,a.answer,a.external_target,t.title,t.id FROM telegram_task_actions a LEFT JOIN tasks t ON t.id=a.task_id
                   WHERE a.source=? AND a.event_id=? ORDER BY a.position''', (self.source, str(event_id)),
            ).fetchall()
        return '\n'.join(
            (row['answer'][:220] if row['answer'] else
             (row['title'] or row['external_target'] or '请求') + ' · ' + STATES[row['state']]
             + (f" · {row['id'][:8]}" if row['id'] else ''))
            for row in rows
        ) or None
