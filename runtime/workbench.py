"""Business-facing projections and durable human input for the task runtime."""
import threading
import time
import uuid
import os
from pathlib import Path
from types import SimpleNamespace

from runtime import TaskError, packed, text
from ledger_workbench_schema import SCHEMA
from orchestration import budget_exhausted
from versioning import digest
from workbench_runner import WorkbenchRunner
from agent_activity import item_deliveries, task_activity
from task_presentation import read_connection, read_task, connection_reader
from task_archive import archive_detail, archive_presentation, archive_record


HUMAN_EVENT = 'workbench:human'


SEED_INSTRUCTIONS = '''Interpret the user's business goal and the exact saved inputs. Create or maintain
real bounded steps and suitable independent validators through native task MCP/CLI tools when useful;
reuse existing plans and work. Execute the next useful segment, or ask one concrete business question.
Do not ask the user for task IDs, JSON, dependency keys, event IDs, or runtime tuning.
Do not re-run uncertain external effects; inspect recorded evidence and use runtime recovery first.
The scheduler owns this claim and final completion. Return the existing structured provider result.
When human input is needed, save checkpoint.user_question (text or {question, context}), or
checkpoint.questions ([{question, context}]), and return blocked/wait using workbench.human_event as wait_for.
Read the latest workbench-human input snapshot and recent workbench:human events before asking again.
Save real deliverables in checkpoint.deliveries as [{title, summary, path?, url?}]; never invent paths,
verification or completion. Keep any unfinished next action in the checkpoint and return continue.
Only return done once this bounded segment's observed result has appropriate evidence.'''


def _words(value, default=''):
    return value.strip() if isinstance(value, str) and value.strip() else default


def _questions(checkpoint):
    values = checkpoint.get('questions') or checkpoint.get('user_questions') or checkpoint.get('user_question') or []
    values = values if isinstance(values, list) else [values]
    result = []
    for value in values:
        if isinstance(value, str):
            value = {'question': value}
        if isinstance(value, dict) and _words(value.get('question')):
            result.append({'question': value['question'].strip(), 'context': _words(value.get('context'))})
    return result


class Workbench:
    def __init__(self, store, provider_config=None):
        self.store = store
        self._guard = threading.RLock()
        self.runner = WorkbenchRunner(store, provider_config, prepare=self._prepare)

    def start(self):
        self.runner.start()
        return self

    def close(self):
        return self.runner.close()

    def _update(self, task_id, message):
        with self.store.tx() as con:
            con.execute('INSERT INTO workbench_updates(task_id,text,at) VALUES(?,?,?)',
                        (task_id, message, time.time()))

    def _enable(self, task_id):
        with self.store.tx() as con:
            self.store.row(con, 'tasks', task_id)
            policy = self.store._policy(con, task_id)
            con.execute('INSERT OR IGNORE INTO workbench_managed(task_id,created) VALUES(?,?)',
                        (task_id, time.time()))
            self.store._ensure_output_folder(con, task_id)
        if policy:
            self.store.configure_task(task_id, enabled=True, max_turns=policy['max_turns'],
                max_seconds=policy['max_seconds'], context_chars=policy['context_chars'],
                checkpoint_every=policy['checkpoint_every'])
        else:
            self.store.configure_task(task_id, enabled=True)
        self.store.resume_task(task_id)
        self._seed(task_id)

    def _continue(self, task_id):
        """A human may authorize one more bounded segment, never erase usage."""
        with self.store.tx() as con:
            self.store.row(con, 'tasks', task_id)
            policy = self.store._policy(con, task_id)
            exhausted = budget_exhausted(policy)
            if exhausted:
                new_turns = policy['max_turns'] + 50 if policy['max_turns'] else 0
                new_seconds = policy['max_seconds'] + 3600 if policy['max_seconds'] else 0
                con.execute('UPDATE automation SET max_turns=?,max_seconds=? WHERE task_id=?',
                            (new_turns, new_seconds, task_id))
                self.store.event(con, task_id, None, 'workbench_continuation_authorized', {
                    'previous_max_turns': policy['max_turns'], 'previous_max_seconds': policy['max_seconds'],
                    'max_turns': new_turns, 'max_seconds': new_seconds,
                    'used_turns': policy['used_turns'], 'used_seconds': policy['used_seconds']})
                message = '已确认继续一轮，之前的用量和进展会保留。'
            else:
                message = '已安排继续推进，将使用本轮剩余的执行额度。'
        self._enable(task_id)
        self._update(task_id, message)

    def _seed(self, task_id):
        """Create an interpretation segment only where it cannot duplicate active work."""
        with self.store.tx() as con:
            managed = con.execute('SELECT * FROM workbench_managed WHERE task_id=?', (task_id,)).fetchone()
            if not managed:
                return
            items = [dict(row) for row in con.execute('''SELECT i.* FROM items i
                LEFT JOIN item_versions v ON v.item_id=i.id WHERE i.task_id=?
                AND COALESCE(v.obsolete,0)=0 AND i.state!='superseded' ''', (task_id,))]
            # Historical uncertainty also blocks new interpretation/execution work.
            if con.execute("SELECT 1 FROM items WHERE task_id=? AND state IN ('running','needs_verification')", (task_id,)).fetchone():
                return
            if any(item['state'] != 'completed' for item in items):
                if managed['seed_requested']:
                    con.execute('UPDATE workbench_managed SET seed_requested=0 WHERE task_id=?', (task_id,))
                return
            if items and not managed['seed_requested']:
                return
            ident = str(uuid.uuid4())
            payload = {'instructions': SEED_INSTRUCTIONS, 'human_input_source': 'workbench-human',
                       'human_event': HUMAN_EVENT}
            con.execute('INSERT INTO items(id,task_id,key,title,kind,payload,deps) VALUES(?,?,?,?,?,?,?)',
                        (ident, task_id, 'workbench-goal:' + ident, '推进目标并整理下一步', 'manual', packed(payload), '[]'))
            con.execute('UPDATE workbench_managed SET seed_requested=0 WHERE task_id=?', (task_id,))
            self.store.event(con, task_id, ident, 'item_added', {'key': 'workbench-goal:' + ident})

    def _sync_attention(self, task):
        live_ids = {item['id'] for item in task['items']}
        with self.store.tx() as con:
            for item in task['items']:
                if item['state'] not in ('waiting', 'blocked', 'running'):
                    continue
                if item['state'] == 'running':
                    claimed = con.execute("SELECT MAX(seq) FROM events WHERE item_id=? AND action='claimed'", (item['id'],)).fetchone()[0] or 0
                    saved = con.execute("SELECT MAX(seq) FROM events WHERE item_id=? AND action='checkpoint'", (item['id'],)).fetchone()[0] or 0
                    if saved < claimed:
                        continue
                from human_decision_gate import is_technical_question
                for question in _questions(item.get('checkpoint') or {}):
                    if is_technical_question(question['question']):
                        continue
                    signature = packed([item['id'], item['attempt'], question['question']])
                    ident = str(uuid.uuid5(uuid.NAMESPACE_URL, signature))
                    con.execute('''INSERT OR IGNORE INTO workbench_attention
                        (id,task_id,item_id,generation,question,context,status,created)
                        VALUES(?,?,?,?,?,?,'open',?)''',
                        (ident, task['id'], item['id'], item['attempt'], question['question'], question['context'], time.time()))
            rows = con.execute("SELECT id,item_id,generation,question FROM workbench_attention WHERE task_id=? AND status='open'", (task['id'],)).fetchall()
            versions = {item['id']: item for item in task['items']}
            for row in rows:
                item = versions.get(row['item_id'])
                present = item and any(question['question'] == row['question'] for question in _questions(item.get('checkpoint') or {}))
                if row['item_id'] not in live_ids or not item or item['state'] in ('completed', 'superseded') or item['attempt'] != row['generation'] or not present:
                    con.execute("UPDATE workbench_attention SET status='closed' WHERE id=?", (row['id'],))

    def _wake_answered(self, task_id):
        """Handle an answer that arrived between checkpoint and provider defer."""
        with self.store.tx() as con:
            rows = con.execute('''SELECT DISTINCT i.id,i.state,i.task_id FROM workbench_attention a
                JOIN items i ON i.id=a.item_id WHERE a.task_id=? AND a.status='answered'
                AND a.generation=i.attempt AND i.state IN ('waiting','blocked')
                AND a.answered IS NOT NULL''', (task_id,)).fetchall()
            for row in rows:
                if self.store._is_obsolete(con, row['id']):
                    continue
                # Never resolve needs_verification; only a known human request is woken.
                con.execute("UPDATE items SET state='pending' WHERE id=?", (row['id'],))
                con.execute('DELETE FROM item_waits WHERE item_id=?', (row['id'],))
                self.store.event(con, task_id, row['id'], 'event_woke_item', {'event_type': HUMAN_EVENT})
            # Older providers may still wait on the generic human event. Match
            # only this item's post-claim event, never every waiter in the goal.
            waiting = con.execute('''SELECT i.id,i.attempt,w.wait_for,c.inbox_cursor FROM items i
                JOIN item_waits w ON w.item_id=i.id JOIN claim_inputs c ON c.item_id=i.id
                WHERE i.task_id=? AND i.state IN ('waiting','blocked')''', (task_id,)).fetchall()
            for row in waiting:
                own_event = HUMAN_EVENT + ':' + row['id']
                if row['wait_for'] not in (HUMAN_EVENT, own_event) or self.store._is_obsolete(con, row['id']):
                    continue
                arrived = con.execute('''SELECT event_id,received,payload FROM inbox WHERE task_id=?
                    AND event_type=? AND rowid>? ORDER BY rowid DESC LIMIT 1''',
                    (task_id, own_event, row['inbox_cursor'])).fetchone()
                if not arrived:
                    continue
                con.execute("UPDATE items SET state='pending' WHERE id=?", (row['id'],))
                con.execute('DELETE FROM item_waits WHERE item_id=?', (row['id'],))
                con.execute("UPDATE workbench_attention SET status='answered',answered=? WHERE item_id=? AND generation=? AND status='open'",
                            (arrived['received'], row['id'], row['attempt']))
                self.store.event(con, task_id, row['id'], 'event_woke_item', {'event_id': arrived['event_id'], 'event_type': own_event})

    def _prepare(self):
        with self._guard:
            with self.store.tx() as con:
                ids = [row[0] for row in con.execute('SELECT task_id FROM workbench_managed')]
            for ident in ids:
                task = self.store.get_task(ident)
                self._sync_attention(task)
                self._wake_answered(ident)
                self._seed(ident)

    def act(self, action, arguments=None):
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            raise TaskError('请填写本次操作的内容。')
        with self._guard:
            if action == 'submit' and args.get('handoff_id'):
                with read_connection(self.store) as con:
                    job = self.store.row(con, 'supervisor_handoffs', args['handoff_id'])
                    if args.get('task_id') and args['task_id'] != job['task_id']:
                        raise TaskError('这条监督交接不属于当前任务。')
                self.store.answer_supervision(args['handoff_id'], text(args.get('text'), '补充内容'))
                return self.view(job['task_id'])
            if action == 'create':
                task = self.store.create_task(text(args.get('title'), '标题'), text(args.get('goal'), '目标'),
                    project_tag=args.get('project_tag'), for_fun=args.get('for_fun', False))
                ident = task['id']
                self._enable(ident)
                self._update(ident, '目标已交办，将根据现有资料推进。')
            else:
                ident = text(args.get('task_id'), '任务')
                task = self.store.get_task(ident)
                if action == 'open_output':
                    folder = args.get('path') or task.get('output_folder')
                    linked = [entry['path'] for entry in (task.get('output_history') or {}).get('directories', [])]
                    allowed = [value for value in [task.get('output_folder'), *linked] if value]
                    if folder and not any(Path(folder).resolve() == Path(value).resolve() for value in allowed):
                        raise TaskError('这个目录尚未关联到本任务。')
                    if not folder or not Path(folder).is_dir():
                        raise TaskError('产出文件夹尚未建立，任务开始后会自动建立。')
                    if not hasattr(os, 'startfile'):
                        raise TaskError('请按页面上的目录路径打开产出文件夹。')
                    os.startfile(folder)
                elif action == 'continue':
                    self._continue(ident)
                elif action in ('start', 'resume'):
                    self._enable(ident)
                    self._update(ident, '已安排继续推进；不确定的执行结果会先核实。')
                elif action == 'pause':
                    self.store.pause_task(ident)
                    self._update(ident, '已暂停安排下一步；正在执行的工作会保留到本段结束。')
                elif action == 'update_goal':
                    goal = text(args.get('goal'), '目标')
                    result = self.store.revise_goal(ident, str(uuid.uuid4()), goal=goal,
                        expected_revision=task['versions']['goal_revision'])
                    if result['changed']:
                        with self.store.tx() as con:
                            con.execute('UPDATE workbench_managed SET seed_requested=1 WHERE task_id=?', (ident,))
                        self._seed(ident)
                    self._update(ident, '目标已更新，后续工作会使用新的要求。')
                elif action == 'submit':
                    self._submit(task, args)
                else:
                    raise TaskError('无法识别这项操作。')
            return self.view(ident)

    def _submit(self, task, args):
        ident, answer = task['id'], text(args.get('text'), '补充内容')
        self._sync_attention(task)
        submission = str(uuid.uuid4())
        attention_id = args.get('attention_id')
        with self.store.tx() as con:
            requested = None
            if attention_id:
                requested = con.execute('SELECT * FROM workbench_attention WHERE id=? AND task_id=?',
                                        (attention_id, ident)).fetchone()
                if not requested or requested['status'] != 'open':
                    raise TaskError('这条问题已处理，请刷新后补充新的内容。')
            else:
                open_rows = con.execute("SELECT * FROM workbench_attention WHERE task_id=? AND status='open'", (ident,)).fetchall()
                if len(open_rows) == 1:
                    requested = open_rows[0]
                    attention_id = requested['id']
            now = time.time()
            con.execute('INSERT INTO workbench_submissions VALUES(?,?,?,?,?)',
                        (submission, ident, attention_id, answer, now))
            if requested:
                con.execute("UPDATE workbench_attention SET status='answered',answered=?,response_id=? WHERE id=?",
                            (now, submission, requested['id']))
            responses = [dict(row) for row in con.execute('''SELECT s.id,s.text,s.created,a.question FROM workbench_submissions s
                LEFT JOIN workbench_attention a ON a.id=s.attention_id WHERE s.task_id=? ORDER BY s.created''', (ident,))]
            # Commit the answer, immutable source revision and wake event together.
            # Concurrent HTTP hosts cannot overwrite a newer response snapshot or
            # crash between saving an answer and announcing its availability.
            self.store._ensure_versions(con, ident)
            latest = con.execute('''SELECT revision FROM input_revisions WHERE task_id=? AND source_key=?
                ORDER BY revision DESC LIMIT 1''', (ident, 'workbench-human')).fetchone()
            revision = (latest['revision'] if latest else 0) + 1
            content = {'responses': responses, 'latest': answer}
            con.execute('INSERT INTO input_revisions VALUES(?,?,?,?,?,?)',
                        (ident, 'workbench-human', revision, packed(content), digest(content), now))
            plan_revision = self.store._replan_locked(con, ident, 'Human information was supplied')
            self.store._ingest_locked(con, ident, 'input:' + ident + ':' + submission, 'input:workbench-human',
                                      {'source_key': 'workbench-human', 'revision': revision}, now)
            result = {'task_id': ident, 'source_key': 'workbench-human', 'revision': revision,
                      'changed': True, 'plan_revision': plan_revision}
            signature = digest({'type': 'input', 'source_key': 'workbench-human', 'content': content, 'expected': None})
            self.store._save_change(con, ident, submission, signature, result)
            self.store.event(con, ident, None, 'input_changed', result)
            running = con.execute("SELECT id FROM items WHERE task_id=? AND state='running'", (ident,)).fetchall()
            target = requested['item_id'] if requested else running[0]['id'] if len(running) == 1 else None
            event_type = HUMAN_EVENT + ':' + target if target else HUMAN_EVENT
            self.store._ingest_locked(con, ident, 'workbench-human:' + submission, event_type,
                                      {'submission_id': submission, 'text': answer, 'attention_id': attention_id}, now)
        self._wake_answered(ident)
        with self.store.tx() as con:
            con.execute('UPDATE workbench_managed SET seed_requested=1 WHERE task_id=?', (ident,))
        self._seed(ident)
        self._update(ident, '补充内容已保存，后续工作会使用这些信息。')

    def _attention_view(self, con, task):
        # Checkpoint questions remain readable for older clients, but a GET
        # neither creates/closes their durable records nor declares them human.
        saved = {row['id']: dict(row) for row in con.execute(
            "SELECT * FROM workbench_attention WHERE task_id=? ORDER BY created DESC", (task['id'],))}
        items = {item['id']: item for item in task['items']}
        result = []
        for row in saved.values():
            item = items.get(row['item_id'])
            current = (item and item['state'] not in ('completed', 'superseded')
                       and item['attempt'] == row['generation']
                       and any(q['question'] == row['question'] for q in _questions(item.get('checkpoint') or {})))
            if row['status'] == 'answered' or row['status'] == 'open' and current:
                if row['status'] == 'open' and item['presentation']['requires_human']:
                    continue
                result.append({**row, 'legacy': True, 'requires_human': False, 'handoff_id': None,
                               'presentation': item['presentation'] if item else None})
        for item in task['items']:
            if item['state'] not in ('waiting', 'blocked', 'running') or item['presentation']['requires_human']:
                continue
            if item['state'] == 'running':
                claimed = con.execute("SELECT MAX(seq) FROM events WHERE item_id=? AND action='claimed'", (item['id'],)).fetchone()[0] or 0
                checkpoint = con.execute("SELECT MAX(seq) FROM events WHERE item_id=? AND action='checkpoint'", (item['id'],)).fetchone()[0] or 0
                if checkpoint < claimed:
                    continue
            for question in _questions(item.get('checkpoint') or {}):
                ident = str(uuid.uuid5(uuid.NAMESPACE_URL, packed([item['id'], item['attempt'], question['question']])))
                if ident not in saved:
                    result.append({'id': ident, 'task_id': task['id'], 'item_id': item['id'],
                                   'generation': item['attempt'], **question, 'status': 'open',
                                   'legacy': True, 'requires_human': False, 'handoff_id': None,
                                   'presentation': item['presentation']})
        subjects = [i for i in task['items'] if i['state'] != 'superseded']
        subjects += [i for i in task['historical_items'] if i['id'] in task['unresolved_history']]
        if not subjects:
            subjects = [{'id': None, 'presentation': task['presentation']}]
        seen = set()
        for item in subjects:
            presentation = item['presentation']
            ident = presentation.get('handoff_id')
            if not presentation['requires_human'] or not ident or ident in seen:
                continue
            seen.add(ident)
            details = presentation.get('human_action') or {}
            result.append({'id': 'supervision:' + ident, 'handoff_id': ident,
                           'task_id': task['id'], 'item_id': item['id'], 'status': 'open',
                           'question': details.get('human_action') or presentation['next_action'],
                           'context': details.get('problem') or presentation['reason'],
                           'human_action': details, 'presentation': presentation, 'requires_human': True})
        return result

    @staticmethod
    def _read_executor(con):
        # Reuse the runner's SELECT-only status logic without its normal writer
        # transaction. No provider or runner lifecycle method is invoked.
        return WorkbenchRunner.status(SimpleNamespace(store=connection_reader(con)))

    def overview(self):
        with self._guard, read_connection(self.store) as con:
            archive = archive_record(con)
            archive_id = archive['id'] if archive else None
            ids = [row[0] for row in con.execute('SELECT id FROM tasks ORDER BY created DESC')]
            tasks = []
            for ident in ids:
                if ident == archive_id:
                    continue
                view = self._view(ident, con)
                tasks.append({**view['task'], 'execution': view['execution'], 'managed': view['managed'],
                              'provider_admission': view['provider_admission'], 'activity': view['activity'],
                              'attention_count': sum(entry['status'] == 'open' and entry.get('requires_human')
                                                     for entry in view['attention'])})
            return {'executor': self._read_executor(con), 'tasks': tasks}

    def archives(self):
        with self._guard, read_connection(self.store) as con:
            archive = archive_record(con)
            return [archive] if archive else []

    def archived_task(self, task_id):
        with self._guard, read_connection(self.store) as con:
            archive = archive_record(con, task_id)
            return archive_detail(con, archive) if archive else None

    def view(self, task_id):
        with self._guard, read_connection(self.store) as con:
            return self._view(task_id, con)

    def _view(self, task_id, con):
        archive = archive_record(con, task_id)
        if archive:
            return {'task': {**archive, 'presentation': archive_presentation(task_id, 'task')},
                    'archive': archive_detail(con, archive), 'execution': {'state': 'archived'},
                    'progress': [], 'deliveries': [], 'attention': [], 'provider_admission': []}
        task = read_task(self.store, con, task_id)
        managed = con.execute('SELECT 1 FROM workbench_managed WHERE task_id=?', (task_id,)).fetchone() is not None
        attention = self._attention_view(con, task)
        updates = [dict(row) for row in con.execute(
            'SELECT text,at FROM workbench_updates WHERE task_id=? ORDER BY seq DESC LIMIT 30', (task_id,))]
        independently_checked = {row[0] for row in con.execute("""SELECT i.id FROM items i
            WHERE i.task_id=? AND i.state='completed' AND
            (EXISTS(SELECT 1 FROM item_validators v WHERE v.item_id=i.id)
            OR EXISTS(SELECT 1 FROM runs r WHERE r.item_id=i.id))""", (task_id,))}
        admissions = [self.store._provider_admission(con, task, item) for item in task['items']
                      if item['state'] not in ('completed', 'superseded')]
        import provider_capacity
        capacity = provider_capacity.status(con)
        executor = self._read_executor(con)
        execution = self._execution(task, managed, executor, attention)
        named = next((a for a in admissions if (a.get('route') or {}).get('state') in ('queued', 'claimed')), None)
        if named:
            current = (named.get('claim') or {}).get('current')
            state = ('running' if current else 'needs_verification' if named.get('claim') else
                     'queued' if named['ready'] else 'blocked')
            label = {'running': 'YonCode 正在执行', 'needs_verification': '待复核',
                     'queued': '等待 YonCode 领取', 'blocked': '等待派发条件'}[state]
            execution = {**execution, 'state': state, 'label': label, 'one_shot': True,
                         'message': '本次按原任务执行一次，持续自动化设置保持不变。'}
        execution['presentation'] = task['presentation']
        fields = ('id', 'title', 'goal', 'project_tag', 'for_fun', 'paused', 'state', 'done', 'total',
                  'output_folder', 'output_history', 'presentation', 'status_counts', 'one_shot_queued', 'dispatch_ready',
                  'display_counts', 'dispatch_counts',
                  'independent_total', 'auxiliary_total', 'requires_human', 'unresolved_history',
                  'unresolved_history_count', 'parent_delivery')
        result = {'task': {key: task.get(key) for key in fields}, 'execution': execution,
                  'progress': self._progress(task), 'deliveries': self._deliveries(task, independently_checked),
                  'attention': attention, 'updates': updates, 'managed': managed,
                  'provider_admission': admissions, 'provider_capacity': capacity,
                  'activity': task_activity(connection_reader(con), task)}
        result['task']['paused'] = bool(task['paused'])
        if task.get('project'):
            result['task']['project'] = task['project']
        result['updates'] = sorted(updates + self._event_updates(task), key=lambda update: update['at'], reverse=True)[:30]
        return result

    @staticmethod
    def _execution(task, managed, executor, attention):
        current = [item for item in task['items'] if item['state'] != 'superseded']
        states = {item['state'] for item in current}
        historical = task.get('historical_items', [])
        running = 'running' in states
        active = running or any(item['state'] == 'running' for item in historical)
        def state(code, label, message, active=False):
            return {'state': code, 'label': label, 'message': message, 'active': active}
        if task['paused']:
            return state('paused', '已暂停', '已暂停安排下一步；当前执行段结束后停止继续。' if active else '已暂停，可在准备好后继续。', active)
        if ('needs_verification' in states or task.get('state') == 'needs_verification'
                or any(item['state'] in ('running', 'needs_verification') for item in historical)):
            return state('verifying', '结果待核对', '有工作项的执行结果尚待核实；无依赖且资源不冲突的其他工作项仍可继续。', active)
        if running:
            return state('running', '正在推进', '正在处理当前工作，完成本段后会保存进展。', True)
        if task.get('state') == 'superseded':
            return state('superseded', '已调整安排', '此记录下的工作项已被后续安排替代，请查看关联任务和历史记录。')
        if current and all(item['state'] == 'completed' for item in current):
            return state('completed', '本次工作已完成', '已记录本次工作结果；可查看下方交付和核实情况。')
        # Preserve the task's progress state, but expose managed execution gates
        # first so idle/investigating work still offers the correct control.
        if managed:
            policy = task.get('automation') or {}
            if not policy.get('enabled'):
                return state('disabled', '自动推进未启用', '目标和进展已保留，后续步骤不会自动执行；启用自动推进后才能安排继续。')
            if budget_exhausted(policy):
                return state('limit_reached', '本轮额度已用完', '当前进展已保留，确认继续一轮后会安排下一步。')
        if not current:
            return state('idle', '尚无工作项／待拆解', '此记录下尚无工作项，需补齐或关联执行安排；相关业务进展请查看原任务和历史记录。')
        if 'investigating' in states:
            return state('investigating', '待查证', '此项需继续查证或补齐证据；当前没有正在执行的工作项。')
        if not managed:
            return state('not_started', '未启用工作台自动推进', '现有目标和进展已保留；开始后才会由工作台安排自动推进。')
        if any(item['status'] == 'open' for item in attention):
            return state('needs_input', '等你补充', '请回答下方问题，补充内容保存后会安排继续。')
        if not executor.get('available'):
            return state('waiting_executor', '等待执行服务', executor['message'])
        if 'blocked' in states:
            return state('blocked', '需要补充或处理', '当前工作暂时无法继续，请查看问题或补充相关资料。')
        if 'waiting' in states:
            return state('waiting', '等待条件就绪', '正在等待约定时间或所需资料，条件满足后会继续。')
        return state('queued', '已安排', '目标已交办，执行服务会在轮到本项工作时继续。')

    @staticmethod
    def _progress(task):
        project = task.get('project')
        if project:
            return [{'title': phase.get('name', '项目阶段'), 'status': phase.get('status', 'planned'),
                     'message': _words(phase.get('note'))} for phase in project.get('states', [])]
        labels = {'pending': '待推进', 'running': '正在处理', 'waiting': '等待条件就绪',
                  'investigating': '待查证，当前未在执行',
                  'blocked': '需要补充或处理', 'completed': '已完成', 'needs_verification': '结果待核对'}
        return [{'item_id': item['id'], 'title': item['title'], 'status': item['state'],
                 'message': labels.get(item['state'], '已保存进展'), 'presentation': item['presentation']}
                for item in task['items'] if item['state'] != 'superseded']

    @staticmethod
    def _deliveries(task, independently_checked):
        result, seen = [], set()
        for item in task['items']:
            evidence = item.get('evidence') or {}
            entries = list(item_deliveries(item))
            if item['state'] == 'completed' and not entries and _words(evidence.get('summary')):
                entries = [{'title': item['title'], 'summary': evidence['summary']}]
            checks = evidence.get('checks')
            independent = bool(item['id'] in independently_checked and (
                (isinstance(checks, list) and checks and all(isinstance(c, dict) and c.get('passed') is True for c in checks))
                or evidence.get('memory_run')))
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                title, summary = _words(entry.get('title')), _words(entry.get('summary'))
                if not title and not summary:
                    continue
                path = _words(entry.get('path'))
                if path and not Path(path).is_absolute() and task.get('output_folder'):
                    path = str(Path(task['output_folder']) / path)
                matched_path = bool(path and isinstance(checks, list) and any(
                    isinstance(check, dict) and check.get('passed') is True
                    and _words(check.get('source') or check.get('path'))
                    and check.get('type') in ('file_sha256', 'json_file', 'xlsx_range')
                    and Path(check.get('source') or check['path']).resolve() == Path(path).resolve() for check in checks))
                verified = independent and (matched_path or not path and not entry.get('url'))
                delivery = {'title': title or item['title'], 'summary': summary, 'verified': verified,
                            'verification_label': '已独立核实' if verified else '已记录结果，尚未独立核实'}
                for key in ('path', 'url'):
                    if _words(entry.get(key)):
                        delivery[key] = path if key == 'path' else entry[key].strip()
                signature = packed(delivery)
                if signature not in seen:
                    seen.add(signature)
                    result.append(delivery)
        return result

    @staticmethod
    def _event_updates(task):
        texts = {'created': '已保存目标。', 'claimed': '已开始处理下一步工作。',
                 'completed': '已记录一项工作结果。', 'input_changed': '已收到更新的资料。',
                 'goal_revised': '已更新目标要求。', 'paused': '已暂停安排下一步。',
                 'resumed': '已安排继续推进。', 'lease_expired': '上次执行中断，需先核实实际结果。'}
        return [{'text': texts[event['action']], 'at': event['at']} for event in task['events']
                if event['action'] in texts][:20]
