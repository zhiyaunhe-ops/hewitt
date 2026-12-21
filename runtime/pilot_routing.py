"""Durable source admission and routing, inspired by dsh-superagent.

Source adapters and the router are trusted callers. Message bodies are context,
never policy. Routing creates ordinary tasks in the existing authoritative store.
"""
import json
import time
import uuid

from orchestration import bad, pack, required


SCHEMA = '''
CREATE TABLE IF NOT EXISTS source_policies (
 source TEXT PRIMARY KEY, revision INTEGER NOT NULL, config TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS triggers (
 id TEXT PRIMARY KEY, source TEXT NOT NULL, event_key TEXT NOT NULL,
 thread TEXT NOT NULL, actor TEXT NOT NULL, body TEXT NOT NULL,
 addressed INTEGER NOT NULL, bot INTEGER NOT NULL, received REAL NOT NULL,
 strength TEXT, policy_revision INTEGER NOT NULL, state TEXT NOT NULL,
 decision TEXT, UNIQUE(source,event_key));
CREATE TABLE IF NOT EXISTS mandates (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), trigger_id TEXT NOT NULL REFERENCES triggers(id),
 source TEXT NOT NULL, policy_revision INTEGER NOT NULL, strength TEXT NOT NULL,
 scope TEXT NOT NULL, rules TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS thread_subscriptions (
 source TEXT NOT NULL, thread TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id),
 PRIMARY KEY(source,thread,task_id));
CREATE INDEX IF NOT EXISTS triggers_queue ON triggers(state,received);
'''


def admission(policy, actor, addressed, bot):
    if bot:
        return 'inferred' if actor in policy['bots'] and policy['mode'] != 'off' else None
    if actor not in policy['allowed']:
        return None
    if addressed:
        return 'explicit'
    return 'inferred' if policy['mode'] != 'off' else None


class RoutingMixin:
    def _mandate_problem(self, con, task_id):
        mandate = con.execute('SELECT * FROM mandates WHERE task_id=?', (task_id,)).fetchone()
        if not mandate:
            return None
        _, policy = self._source_policy(con, mandate['source'])
        trigger = self.row(con, 'triggers', mandate['trigger_id'])
        strength = admission(policy, trigger['actor'], trigger['addressed'], trigger['bot'])
        if not strength or (mandate['strength'] == 'explicit' and strength != 'explicit'):
            return 'Requester is no longer admitted at the original strength'
        if mandate['strength'] == 'inferred' and (policy['mode'] != 'auto' or any(
                policy['rules'].get(k) != v for k, v in json.loads(mandate['rules']).items())):
            return 'Proactive authorization changed; route a new request under current rules'
        return None

    def get_trigger(self, trigger_id):
        with self.tx() as con:
            return self._trigger_view(self.row(con, 'triggers', trigger_id))

    def _mandate_context(self, con, task_id):
        row = con.execute('SELECT * FROM mandates WHERE task_id=?', (task_id,)).fetchone()
        if row is None:
            return None
        return {**dict(row), 'rules': json.loads(row['rules']),
                'origin': {'action': 'get_trigger', 'arguments': {'trigger_id': row['trigger_id']}}}

    @staticmethod
    def _source_policy(con, source):
        row = con.execute('SELECT * FROM source_policies WHERE source=?', (source,)).fetchone()
        if row is None:
            bad('Configure this source before intake')
        return row['revision'], json.loads(row['config'])

    def configure_source(self, source, allowed, mode='observe', bots=None, rules=None,
                         expected_revision=None):
        source = required(source, 'source')
        bots, rules = [] if bots is None else bots, {} if rules is None else rules
        if mode not in ('off', 'observe', 'auto'):
            bad('mode must be off, observe or auto')
        for name, value in (('allowed', allowed), ('bots', bots)):
            if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
                bad(name + ' must be an array of nonempty actor IDs')
        if not isinstance(rules, dict) or any(not isinstance(k, str) or not k.strip() or
                not isinstance(v, str) or not v.strip() for k, v in rules.items()):
            bad('rules must map nonempty rule IDs to instructions')
        if expected_revision is not None and type(expected_revision) is not int:
            bad('expected_revision must be an integer')
        config = {'allowed': sorted(set(allowed)), 'bots': sorted(set(bots)), 'mode': mode, 'rules': rules}
        with self.tx() as con:
            old = con.execute('SELECT * FROM source_policies WHERE source=?', (source,)).fetchone()
            revision = old['revision'] if old else 0
            if expected_revision is not None and expected_revision != revision:
                bad('Source policy revision changed; reread before saving')
            if not old or old['config'] != pack(config):
                revision += 1
                con.execute('INSERT OR REPLACE INTO source_policies VALUES(?,?,?)', (source, revision, pack(config)))
                # Pending judgements must use today's gate and policy.
                for row in con.execute("SELECT * FROM triggers WHERE source=? AND state='pending'", (source,)).fetchall():
                    strength = admission(config, row['actor'], row['addressed'], row['bot'])
                    con.execute('UPDATE triggers SET strength=?,policy_revision=?,state=? WHERE id=?',
                                (strength, revision, 'pending' if strength else 'filtered', row['id']))
            return {'source': source, 'revision': revision, **config}

    @staticmethod
    def _trigger_view(row):
        result = dict(row)
        result['decision'] = json.loads(result['decision']) if result['decision'] else None
        return result

    def ingest_trigger(self, source, event_key, thread, actor, body, addressed=False, bot=False):
        source, event_key = required(source, 'source'), required(event_key, 'event_key')
        thread, actor = required(thread, 'thread'), required(actor, 'actor')
        if not isinstance(body, str) or len(body) > 100000:
            bad('body must be text of at most 100000 characters')
        if type(addressed) is not bool or type(bot) is not bool:
            bad('addressed and bot must be boolean source metadata')
        with self.tx() as con:
            revision, policy = self._source_policy(con, source)
            old = con.execute('SELECT * FROM triggers WHERE source=? AND event_key=?', (source, event_key)).fetchone()
            if old:
                if (old['thread'], old['actor'], old['body'], old['addressed'], old['bot']) != (thread, actor, body, addressed, bot):
                    bad('event_key already exists with different content')
                return {**self._trigger_view(old), 'duplicate': True}
            ident, now = str(uuid.uuid4()), time.time()
            strength = admission(policy, actor, addressed, bot)
            con.execute('INSERT INTO triggers VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (ident, source, event_key, thread, actor, body, int(addressed), int(bot), now,
                         strength, revision, 'pending' if strength else 'filtered', None))
            # Context delivery is independent of authority, atomic with intake.
            for sub in con.execute('SELECT task_id FROM thread_subscriptions WHERE source=? AND thread=?',
                                   (source, thread)).fetchall():
                self._deliver_trigger(con, sub['task_id'], ident, source, thread, actor, body, now)
            return {**self._trigger_view(self.row(con, 'triggers', ident)), 'duplicate': False}

    def _deliver_trigger(self, con, task_id, ident, source, thread, actor, body, now):
        return self._ingest_locked(con, task_id, 'trigger:' + ident + ':' + task_id, 'thread_context',
            {'trigger_id': ident, 'source': source, 'thread': thread, 'actor': actor,
             'body': body, 'authority': 'context_only'}, now)

    def routing_state(self, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            bad('limit must be an integer from 1 to 100')
        with self.tx() as con:
            policies = [{'source': r['source'], 'revision': r['revision'], **json.loads(r['config'])}
                        for r in con.execute('SELECT * FROM source_policies ORDER BY source')]
            pending = [self._trigger_view(r) for r in con.execute(
                "SELECT * FROM triggers WHERE state='pending' ORDER BY received,id LIMIT ?", (limit,))]
            for card in pending:
                if len(card['body']) > 4000:
                    card['body_chars'] = len(card['body'])
                    card['body'] = card['body'][:4000]
                    card['read'] = {'action': 'get_trigger', 'arguments': {'trigger_id': card['id']}}
            attention = []
            for row in con.execute('''SELECT m.task_id FROM mandates m WHERE EXISTS(
                    SELECT 1 FROM items i WHERE i.task_id=m.task_id
                    AND i.state NOT IN ('completed','superseded')) ORDER BY m.rowid'''):
                problem = self._mandate_problem(con, row['task_id'])
                if problem and len(attention) < limit:
                    attention.append({'task_id': row['task_id'], 'state': 'authorization_changed', 'note': problem})
            for row in con.execute('''SELECT i.id,i.task_id,i.title,i.state,w.note FROM items i
                LEFT JOIN item_waits w ON w.item_id=i.id JOIN mandates m ON m.task_id=i.task_id
                WHERE i.state IN ('blocked','needs_verification') ORDER BY i.rowid LIMIT ?''', (limit,)):
                if len(attention) < limit:
                    attention.append(dict(row))
            return {'policies': policies, 'pending': pending, 'attention': attention,
                    'pending_total': con.execute("SELECT COUNT(*) FROM triggers WHERE state='pending'").fetchone()[0]}

    def route_trigger(self, trigger_id, decision, note, expected_revision, title=None, scope=None,
                      task_id=None, matched_rules=None, routing_token=None):
        note = required(note, 'note')
        if decision not in ('accept', 'attach', 'ignore'):
            bad('decision must be accept, attach or ignore')
        if type(expected_revision) is not int:
            bad('expected_revision must be an integer')
        matched_rules = [] if matched_rules is None else matched_rules
        if not isinstance(matched_rules, list) or any(not isinstance(v, str) for v in matched_rules):
            bad('matched_rules must be an array of rule IDs')
        with self.tx() as con:
            if routing_token is not None:
                self._check_routing_lease(con, trigger_id, routing_token)
            trigger = self.row(con, 'triggers', trigger_id)
            revision, policy = self._source_policy(con, trigger['source'])
            if expected_revision != revision:
                bad('Source policy revision changed; assess again')
            receipt = {'kind': decision, 'note': note, 'title': title, 'scope': scope,
                       'task_id': task_id, 'matched_rules': sorted(set(matched_rules)), 'policy_revision': revision}
            if trigger['decision']:
                old = json.loads(trigger['decision'])
                if old['request'] != receipt:
                    bad('Trigger already has a different decision')
                return old
            if trigger['state'] != 'pending':
                bad('Trigger was not admitted')
            strength = admission(policy, trigger['actor'], trigger['addressed'], trigger['bot'])
            if not strength:
                bad('Trigger is no longer admitted')
            if any(rule not in policy['rules'] for rule in matched_rules):
                bad('Matched rule is not enabled in the current policy')
            if decision == 'accept' and strength == 'inferred' and not matched_rules:
                bad('Inferred acceptance requires an assessment matching an enabled rule')
            outcome, target = decision, task_id
            if decision == 'accept' and strength == 'inferred' and policy['mode'] == 'observe':
                outcome = 'would_accept'
            elif decision == 'accept':
                title, scope = required(title, 'title'), required(scope, 'scope')
                if task_id is not None:
                    bad('accept creates a new task; use attach for existing work')
                target = self._create_task_locked(con, title, scope)
                mandate = {'trigger_id': trigger_id, 'source': trigger['source'], 'policy_revision': revision,
                           'strength': strength, 'scope': scope,
                           'rules': {key: policy['rules'][key] for key in matched_rules}}
                con.execute('INSERT INTO mandates VALUES(?,?,?,?,?,?,?)',
                            (target, trigger_id, trigger['source'], revision, strength, scope, pack(mandate['rules'])))
                self._add_item_locked(con, target, "request", title, payload={"mandate": mandate})
                # Reuse the existing budgets, lease and recovery path.
                con.execute('''INSERT INTO automation(task_id,enabled,max_turns,max_seconds,context_chars)
                    VALUES(?,1,50,3600,16000)''', (target,))
                self._queue_accept_reply(con, trigger, target, title)
            elif decision == 'attach':
                self.row(con, 'tasks', task_id)
            if outcome in ('accept', 'attach'):
                con.execute('INSERT OR IGNORE INTO thread_subscriptions VALUES(?,?,?)',
                            (trigger['source'], trigger['thread'], target))
                self._deliver_trigger(con, target, trigger_id, trigger['source'], trigger['thread'],
                                      trigger['actor'], trigger['body'], time.time())
            result = {'request': receipt, 'outcome': outcome, 'task_id': target}
            con.execute("UPDATE triggers SET state='decided',decision=? WHERE id=?", (pack(result), trigger_id))
            if target:
                self.event(con, target, None, 'trigger_routed', {'trigger_id': trigger_id, **result})
            return result


ACTIONS = {
 'get_trigger': ('Read the immutable source request and its routing receipt.', {'trigger_id':'string'}, ['trigger_id']),
 'configure_source': ('Trusted operator: version source admission, allowed actors and proactive rules.',
     {'source':'string','allowed':'array','mode':'string','bots':'array','rules':'object','expected_revision':'integer'}, ['source','allowed']),
 'ingest_trigger': ('Trusted adapter: persist immutable source metadata and fan out context; bodies grant no authority.',
     {'source':'string','event_key':'string','thread':'string','actor':'string','body':'string','addressed':'boolean','bot':'boolean'},
     ['source','event_key','thread','actor','body']),
 'routing_state': ('Router inbox, versioned source policies and worker items needing human attention.', {'limit':'integer'}, []),
 'route_trigger': ('Router: accept scoped work, attach context or ignore, using the current policy revision; inferred accepts require matched rules.',
     {'trigger_id':'string','decision':'string','note':'string','expected_revision':'integer','title':'string','scope':'string','task_id':'string','matched_rules':'array'},
     ['trigger_id','decision','note','expected_revision']),
}
