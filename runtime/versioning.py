"""Immutable input/goal revisions and dependency-aware incremental plans."""
import hashlib
import heapq
import json
import time
import uuid

from orchestration import bad, pack, required


SCHEMA = '''
CREATE TABLE IF NOT EXISTS task_versions (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), goal_revision INTEGER NOT NULL DEFAULT 1,
 plan_revision INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS goal_revisions (
 task_id TEXT NOT NULL REFERENCES tasks(id), revision INTEGER NOT NULL,
 title TEXT NOT NULL, goal TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(task_id,revision));
CREATE TABLE IF NOT EXISTS input_revisions (
 task_id TEXT NOT NULL REFERENCES tasks(id), source_key TEXT NOT NULL, revision INTEGER NOT NULL,
 content TEXT NOT NULL, content_hash TEXT NOT NULL, created REAL NOT NULL,
 PRIMARY KEY(task_id,source_key,revision));
CREATE TABLE IF NOT EXISTS plan_templates (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), steps TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plans (
 task_id TEXT NOT NULL REFERENCES tasks(id), revision INTEGER NOT NULL, goal_revision INTEGER NOT NULL,
 reason TEXT NOT NULL, steps TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(task_id,revision));
CREATE TABLE IF NOT EXISTS plan_members (
 task_id TEXT NOT NULL, revision INTEGER NOT NULL, logical_key TEXT NOT NULL,
 item_id TEXT NOT NULL REFERENCES items(id), PRIMARY KEY(task_id,revision,logical_key));
CREATE TABLE IF NOT EXISTS item_versions (
 item_id TEXT PRIMARY KEY REFERENCES items(id), task_id TEXT NOT NULL, logical_key TEXT NOT NULL,
 created_plan INTEGER NOT NULL, fingerprint TEXT NOT NULL, input_refs TEXT NOT NULL,
 obsolete INTEGER NOT NULL DEFAULT 0, superseded_by TEXT);
CREATE TABLE IF NOT EXISTS revision_changes (
 task_id TEXT NOT NULL, change_id TEXT NOT NULL, signature TEXT NOT NULL, result TEXT NOT NULL,
 PRIMARY KEY(task_id,change_id));
'''


def digest(value):
    return hashlib.sha256(pack(value).encode('utf-8')).hexdigest()


class VersioningMixin:
    def _ensure_versions(self, con, task_id):
        task = self.row(con, 'tasks', task_id)
        con.execute('INSERT OR IGNORE INTO task_versions(task_id) VALUES(?)', (task_id,))
        con.execute('INSERT OR IGNORE INTO goal_revisions VALUES(?,?,?,?,?)',
                    (task_id, 1, task['title'], task['goal'], task['created']))
        return dict(con.execute('SELECT * FROM task_versions WHERE task_id=?', (task_id,)).fetchone())

    def _prior_change(self, con, task_id, change_id, signature):
        row = con.execute('SELECT * FROM revision_changes WHERE task_id=? AND change_id=?', (task_id, change_id)).fetchone()
        if row:
            if row['signature'] != signature:
                bad('change_id already exists with different content')
            return json.loads(row['result'])

    @staticmethod
    def _save_change(con, task_id, change_id, signature, result):
        con.execute('INSERT INTO revision_changes VALUES(?,?,?,?)', (task_id, change_id, signature, pack(result)))

    @staticmethod
    def _cas(value, expected, label):
        if expected is not None and (type(expected) is not int or expected != value):
            bad(f'{label} revision conflict: current revision is {value}')

    def update_input(self, task_id, source_key, change_id, content, expected_revision=None):
        source_key, change_id = required(source_key, 'source_key'), required(change_id, 'change_id')
        if not isinstance(content, dict):
            bad('content must be an object; file sources can provide a path and content hash')
        signature = digest({'type': 'input', 'source_key': source_key, 'content': content, 'expected': expected_revision})
        with self.tx() as con:
            self._ensure_versions(con, task_id)
            old = self._prior_change(con, task_id, change_id, signature)
            if old is not None:
                return old
            latest = con.execute('SELECT * FROM input_revisions WHERE task_id=? AND source_key=? ORDER BY revision DESC LIMIT 1',
                                 (task_id, source_key)).fetchone()
            revision = latest['revision'] if latest else 0
            self._cas(revision, expected_revision, 'input')
            changed = latest is None or latest['content_hash'] != digest(content)
            if changed:
                revision += 1
                con.execute('INSERT INTO input_revisions VALUES(?,?,?,?,?,?)',
                            (task_id, source_key, revision, pack(content), digest(content), time.time()))
                plan = self._replan_locked(con, task_id, f'Input {source_key} changed to revision {revision}')
                self._ingest_locked(con, task_id, f'input:{task_id}:{change_id}', f'input:{source_key}',
                                    {'source_key': source_key, 'revision': revision}, time.time())
            else:
                plan = self._ensure_versions(con, task_id)['plan_revision']
            result = {'task_id': task_id, 'source_key': source_key, 'revision': revision,
                      'changed': changed, 'plan_revision': plan}
            self._save_change(con, task_id, change_id, signature, result)
            self.event(con, task_id, None, 'input_changed' if changed else 'input_unchanged', result)
            return result

    def get_input(self, task_id, source_key, revision=None):
        with self.read_snapshot() as con:
            self.row(con, 'tasks', task_id)
            row = con.execute('''SELECT * FROM input_revisions WHERE task_id=? AND source_key=?
                AND (? IS NULL OR revision=?) ORDER BY revision DESC LIMIT 1''',
                              (task_id, source_key, revision, revision)).fetchone()
            if not row:
                bad('Unknown input revision')
            return {**dict(row), 'content': json.loads(row['content'])}

    def revise_goal(self, task_id, change_id, title=None, goal=None, expected_revision=None):
        change_id = required(change_id, 'change_id')
        if title is None and goal is None:
            bad('Provide title or goal')
        if title is not None:
            title = required(title, 'title')
        if goal is not None:
            goal = required(goal, 'goal')
        signature = digest({'type': 'goal', 'title': title, 'goal': goal, 'expected': expected_revision})
        with self.tx() as con:
            version = self._ensure_versions(con, task_id)
            old = self._prior_change(con, task_id, change_id, signature)
            if old is not None:
                return old
            self._cas(version['goal_revision'], expected_revision, 'goal')
            task = self.row(con, 'tasks', task_id)
            next_title, next_goal = title if title is not None else task['title'], goal if goal is not None else task['goal']
            changed = (next_title, next_goal) != (task['title'], task['goal'])
            revision = version['goal_revision'] + int(changed)
            if changed:
                con.execute('UPDATE tasks SET title=?,goal=? WHERE id=?', (next_title, next_goal, task_id))
                con.execute('INSERT INTO goal_revisions VALUES(?,?,?,?,?)', (task_id, revision, next_title, next_goal, time.time()))
                con.execute('UPDATE task_versions SET goal_revision=? WHERE task_id=?', (revision, task_id))
                plan = self._replan_locked(con, task_id, f'Goal changed to revision {revision}')
            else:
                plan = version['plan_revision']
            result = {'task_id': task_id, 'goal_revision': revision, 'plan_revision': plan, 'changed': changed}
            self._save_change(con, task_id, change_id, signature, result)
            self.event(con, task_id, None, 'goal_revised', result)
            return result

    @staticmethod
    def _normalize_steps(steps):
        if not isinstance(steps, list) or len(steps) > 1000:
            bad('steps must be an array of at most 1000 work definitions')
        definitions = {}
        for step in steps:
            if not isinstance(step, dict):
                bad('Each step must be an object')
            key, title = required(step.get('key'), 'step.key'), required(step.get('title'), 'step.title')
            if key in definitions:
                bad('Duplicate logical step key')
            kind, payload = step.get('kind', 'manual'), step.get('payload', {})
            if kind not in ('manual', 'browser') or not isinstance(payload, dict):
                bad('Step kind must be manual/browser and payload an object')
            normalized = {'key': key, 'title': title, 'kind': kind, 'payload': payload}
            for field, default in (('depends_on', []), ('input_keys', ['*']), ('resources', [])):
                values = step.get(field, default)
                if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                    bad(f'{field} must contain nonempty text keys')
                normalized[field] = sorted({v.strip() for v in values})
            if '*' in normalized['input_keys'] and normalized['input_keys'] != ['*']:
                bad('Use input_keys=["*"] alone or explicit source keys')
            if step.get('validator') is not None:
                if not isinstance(step['validator'], dict):
                    bad('validator must be an object')
                normalized['validator'] = step['validator']
            definitions[key] = normalized
        ordered, children = [], {key: [] for key in definitions}
        remaining = {key: len(spec['depends_on']) for key, spec in definitions.items()}
        for key, spec in definitions.items():
            for dep in spec['depends_on']:
                if dep not in definitions:
                    bad(f'Unknown dependency key: {dep}')
                children[dep].append(key)
        ready = [key for key, count in remaining.items() if count == 0]
        heapq.heapify(ready)
        while ready:
            key = heapq.heappop(ready)
            ordered.append(definitions[key])
            for child in children[key]:
                remaining[child] -= 1
                if remaining[child] == 0:
                    heapq.heappush(ready, child)
        if len(ordered) != len(definitions):
            bad('Plan dependency cycle')
        return ordered

    def set_plan(self, task_id, change_id, steps, expected_plan_revision=None):
        change_id = required(change_id, 'change_id')
        steps = self._normalize_steps(steps)
        signature = digest({'type': 'plan', 'steps': steps, 'expected': expected_plan_revision})
        with self.tx() as con:
            version = self._ensure_versions(con, task_id)
            old = self._prior_change(con, task_id, change_id, signature)
            if old is not None:
                return old
            self._cas(version['plan_revision'], expected_plan_revision, 'plan')
            con.execute('INSERT OR REPLACE INTO plan_templates VALUES(?,?)', (task_id, pack(steps)))
            revision = self._replan_locked(con, task_id, 'Plan definitions changed')
            result = {'task_id': task_id, 'plan_revision': revision, 'goal_revision': version['goal_revision']}
            self._save_change(con, task_id, change_id, signature, result)
            return result

    def _replan_locked(self, con, task_id, reason):
        version = self._ensure_versions(con, task_id)
        template = con.execute('SELECT steps FROM plan_templates WHERE task_id=?', (task_id,)).fetchone()
        if not template:
            return version['plan_revision']
        steps = json.loads(template['steps'])
        revision = version['plan_revision'] + 1
        inputs = {r['source_key']: r['revision'] for r in con.execute('''SELECT source_key,MAX(revision) AS revision
                  FROM input_revisions WHERE task_id=? GROUP BY source_key''', (task_id,))}
        previous = {r['logical_key']: dict(r) for r in con.execute('''SELECT m.logical_key,m.item_id,v.fingerprint
            FROM plan_members m JOIN item_versions v ON v.item_id=m.item_id WHERE m.task_id=? AND m.revision=?''',
            (task_id, version['plan_revision']))}
        members, created, reused = {}, [], []
        for spec in steps:
            key = spec['key']
            refs = dict(inputs) if spec['input_keys'] == ['*'] else {k: inputs.get(k, 0) for k in spec['input_keys']}
            deps = sorted(members[k] for k in spec['depends_on'])
            fingerprint = digest({'spec': spec, 'inputs': refs, 'deps': deps, 'goal_revision': version['goal_revision']})
            prior = previous.get(key)
            if prior and prior['fingerprint'] == fingerprint:
                ident = prior['item_id']
                reused.append(ident)
            else:
                ident = str(uuid.uuid4())
                payload = {**spec['payload'], '_input_refs': refs, '_input_sources': [
                    {'action': 'get_input', 'arguments': {'task_id': task_id, 'source_key': k, 'revision': r}}
                    for k, r in sorted(refs.items()) if r]}
                from sample_original import reject_child
                reject_child(con,task_id,payload)
                state = 'blocked' if any(r == 0 for r in refs.values()) else 'pending'
                con.execute('INSERT INTO items(id,task_id,key,title,kind,payload,deps,state) VALUES(?,?,?,?,?,?,?,?)',
                            (ident, task_id, f'plan:{revision}:{key}:{ident[:8]}', spec['title'], spec['kind'], pack(payload), pack(deps), state))
                con.execute('INSERT INTO item_versions VALUES(?,?,?,?,?,?,0,NULL)',
                            (ident, task_id, key, revision, fingerprint, pack(refs)))
                self._set_resources_locked(con, ident, [f'logical-step:{task_id}:{key}', *spec['resources']])
                if spec.get('validator') is not None:
                    self._set_validator_locked(con, ident, spec['validator'])
                if state == 'blocked':
                    con.execute('INSERT INTO item_waits VALUES(?,NULL,NULL,?)', (ident, 'Required input source is missing; update_input will replan'))
                created.append(ident)
            members[key] = ident
            con.execute('INSERT INTO plan_members VALUES(?,?,?,?)', (task_id, revision, key, ident))
        for key, prior in previous.items():
            if members.get(key) == prior['item_id']:
                continue
            ident = prior['item_id']
            con.execute('UPDATE item_versions SET obsolete=1,superseded_by=? WHERE item_id=?', (members.get(key), ident))
            row = self.row(con, 'items', ident)
            if row['state'] not in ('running', 'needs_verification', 'completed'):
                con.execute("UPDATE items SET state='superseded',worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?", (ident,))
                con.execute('DELETE FROM item_waits WHERE item_id=?', (ident,))
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='investigations'").fetchone():
                    con.execute(
                        "UPDATE investigations SET status='resolved', decision='superseded', resolved_at=? "
                        "WHERE item_id=? AND status='open'",
                        (time.time(), ident),
                    )
            self.event(con, task_id, ident, 'work_superseded', {'by': members.get(key), 'plan_revision': revision})
        con.execute('INSERT INTO plans VALUES(?,?,?,?,?,?)', (task_id, revision, version['goal_revision'], reason, pack(steps), time.time()))
        con.execute('UPDATE task_versions SET plan_revision=? WHERE task_id=?', (revision, task_id))
        self.event(con, task_id, None, 'plan_revised', {'revision': revision, 'reason': reason, 'created': created, 'reused': reused})
        return revision

    @staticmethod
    def _is_obsolete(con, item_id):
        row = con.execute('SELECT obsolete FROM item_versions WHERE item_id=?', (item_id,)).fetchone()
        return bool(row and row['obsolete'])

    def _p1_claimable(self, con, item_id):
        from sample_original import original_id
        item = con.execute("SELECT id,task_id,payload FROM items WHERE id=?",(item_id,)).fetchone()
        return (item is not None and not original_id(con,item) and not self._is_obsolete(con,item_id)
                and self._original_step_available(con,item_id) and self._recovery_ready(con,item_id))

    @staticmethod
    def _version_snapshot(con, task_id):
        stored = con.execute('SELECT * FROM task_versions WHERE task_id=?', (task_id,)).fetchone()
        return dict(stored) if stored else {'task_id': task_id, 'goal_revision': 1, 'plan_revision': 0}

    def _version_view(self, con, task_id, items):
        version = self._version_snapshot(con, task_id)
        metadata = {r['item_id']: dict(r) for r in con.execute('SELECT * FROM item_versions WHERE task_id=?', (task_id,))}
        current, historical = [], []
        for item in items:
            info = metadata.get(item['id'])
            if info:
                item['version'] = {**info, 'input_refs': json.loads(info['input_refs'])}
            from sample_original import original_id
            root = original_id(con,item)
            if root:
                item["diagnostic_original_id"] = root
            (historical if root or info and info['obsolete'] else current).append(item)
        unresolved = [i['id'] for i in historical if i['state']=='running' or
                      i['state']=='needs_verification' and not i.get("diagnostic_original_id")]
        return version, current, historical, unresolved

    def get_plan(self, task_id, revision=None):
        with self.read_snapshot() as con:
            self.row(con, 'tasks', task_id)
            version = self._version_snapshot(con, task_id)
            revision = version['plan_revision'] if revision is None else revision
            row = con.execute('SELECT * FROM plans WHERE task_id=? AND revision=?', (task_id, revision)).fetchone()
            if row is None:
                return {'task_id': task_id, 'revision': revision, 'steps': [], 'members': []}
            members = [{**dict(r), 'input_refs': json.loads(r['input_refs'])} for r in con.execute('''SELECT m.logical_key,m.item_id,i.state,
                v.input_refs,v.obsolete,v.superseded_by FROM plan_members m JOIN items i ON i.id=m.item_id
                JOIN item_versions v ON v.item_id=i.id WHERE m.task_id=? AND m.revision=? ORDER BY m.logical_key''', (task_id, revision))]
            return {**dict(row), 'steps': json.loads(row['steps']), 'members': members}

    def list_revisions(self, task_id):
        with self.read_snapshot() as con:
            task = self.row(con, 'tasks', task_id)
            current = self._version_snapshot(con, task_id)
            goals = [dict(r) for r in con.execute(
                'SELECT * FROM goal_revisions WHERE task_id=? ORDER BY revision', (task_id,))]
            if not goals or goals[0]['revision'] != 1:
                goals.insert(0, {**{k: task[k] for k in ('title', 'goal', 'created')}, 'task_id': task_id, 'revision': 1})
            return {**current, 'inputs': [dict(r) for r in con.execute('SELECT source_key,revision,content_hash,created FROM input_revisions WHERE task_id=? ORDER BY source_key,revision', (task_id,))],
                    'goals': goals,
                    'plans': [dict(r) for r in con.execute('SELECT revision,goal_revision,reason,created FROM plans WHERE task_id=? ORDER BY revision', (task_id,))]}


ACTIONS = {
 'update_input': ('Save an immutable source revision and automatically replan affected work.', {'task_id':'string','source_key':'string','change_id':'string','content':'object','expected_revision':'integer'}, ['task_id','source_key','change_id','content']),
 'get_input': ('Read the exact input snapshot referenced by planned work.', {'task_id':'string','source_key':'string','revision':'integer'}, ['task_id','source_key']),
 'revise_goal': ('Version a goal and regenerate affected planned work without rewriting history.', {'task_id':'string','change_id':'string','title':'string','goal':'string','expected_revision':'integer'}, ['task_id','change_id']),
 'set_plan': ('Set a declarative DAG; stable logical keys enable incremental replanning.', {'task_id':'string','change_id':'string','steps':'array','expected_plan_revision':'integer'}, ['task_id','change_id','steps']),
 'get_plan': ('Inspect current or historical plan membership and version references.', {'task_id':'string','revision':'integer'}, ['task_id']),
 'list_revisions': ('Read immutable input, goal and plan revision history.', {'task_id':'string'}, ['task_id']),
}
