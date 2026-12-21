"""Persistent scheduler state and bounded continuation packets for Store."""
import json
import math
import time
import uuid
import provider_capacity
from task_outputs import output_folder, OUTPUT_INSTRUCTIONS


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def bad(message):
    from runtime import TaskError
    raise TaskError(message)


def required(value, name):
    if not isinstance(value, str) or not value.strip():
        bad(f'{name} must be nonempty text')
    return value.strip()


def number(value, name, low=0):
    if type(value) not in (int, float) or not math.isfinite(value) or value < low:
        bad(f'{name} must be a finite number >= {low}')
    return value


SCHEMA = '''
CREATE TABLE IF NOT EXISTS automation (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), enabled INTEGER NOT NULL,
 max_turns INTEGER NOT NULL, max_seconds REAL NOT NULL, context_chars INTEGER NOT NULL,
 used_turns INTEGER NOT NULL DEFAULT 0, used_seconds REAL NOT NULL DEFAULT 0,
 checkpoint_every INTEGER NOT NULL DEFAULT 0, checkpoint_turns INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS item_waits (
 item_id TEXT PRIMARY KEY REFERENCES items(id), wake_at REAL, wait_for TEXT, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS claim_inputs (
 item_id TEXT PRIMARY KEY REFERENCES items(id), claim_token TEXT NOT NULL, inbox_cursor INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS inbox (
 event_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), event_type TEXT NOT NULL,
 payload TEXT NOT NULL, received REAL NOT NULL, consumed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS schedules (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), key TEXT NOT NULL,
 run_at REAL NOT NULL, interval_seconds REAL, event_type TEXT NOT NULL, payload TEXT NOT NULL,
 next_at REAL, last_tick INTEGER NOT NULL DEFAULT -1, enabled INTEGER NOT NULL DEFAULT 1,
 UNIQUE(task_id,key));
CREATE TABLE IF NOT EXISTS attempts (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), item_id TEXT NOT NULL REFERENCES items(id),
 claim_token TEXT NOT NULL, generation INTEGER NOT NULL, provider TEXT NOT NULL, status TEXT NOT NULL,
 started REAL NOT NULL, finished REAL, duration REAL, provider_session_id TEXT,
 detail TEXT NOT NULL DEFAULT '{}', usage TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS inbox_by_task ON inbox(task_id,received);
CREATE INDEX IF NOT EXISTS attempts_by_item ON attempts(item_id,status);
'''


def budget_exhausted(policy):
    """Zero means no cumulative limit; retain actual usage for telemetry."""
    return bool(policy and (
        (policy['max_turns'] > 0 and policy['used_turns'] >= policy['max_turns'])
        or (policy['max_seconds'] > 0 and policy['used_seconds'] >= policy['max_seconds'])))


class OrchestrationMixin:
    def configure_task(self, task_id, enabled=True, max_turns=None, max_seconds=None, context_chars=16000,
                       checkpoint_every=0):
        if type(enabled) is not bool:
            bad('enabled must be boolean')
        if max_turns is not None and (type(max_turns) is not int or max_turns < 0):
            bad('max_turns must be a nonnegative integer (0 = unlimited)')
        if max_seconds is not None:
            number(max_seconds, 'max_seconds', 0)
            if 0 < max_seconds < 1:
                bad('max_seconds must be 0 (unlimited) or >= 1')
        if type(context_chars) is not int or context_chars < 1000:
            bad('context_chars must be an integer >= 1000')
        if type(checkpoint_every) is not int or checkpoint_every < 0:
            bad('checkpoint_every must be a nonnegative integer')
        with self.tx() as con:
            self.row(con, 'tasks', task_id)
            previous = self._policy(con, task_id) or {}
            # Omitted limits preserve existing policy; new tasks have no
            # implicit cumulative stop.
            max_turns = previous.get('max_turns', 0) if max_turns is None else max_turns
            max_seconds = previous.get('max_seconds', 0) if max_seconds is None else max_seconds
            con.execute('''INSERT INTO automation(task_id,enabled,max_turns,max_seconds,context_chars,checkpoint_every)
                VALUES(?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET enabled=excluded.enabled,
                max_turns=excluded.max_turns,max_seconds=excluded.max_seconds,
                context_chars=excluded.context_chars,checkpoint_every=excluded.checkpoint_every''',
                        (task_id, int(enabled), max_turns, max_seconds, context_chars, checkpoint_every))
            self.event(con, task_id, None, 'automation_configured', {'enabled': enabled,
                'max_turns': max_turns, 'max_seconds': max_seconds, 'context_chars': context_chars,
                'checkpoint_every': checkpoint_every})
            return dict(con.execute('SELECT * FROM automation WHERE task_id=?', (task_id,)).fetchone())

    @staticmethod
    def _policy(con, task_id):
        row = con.execute('SELECT * FROM automation WHERE task_id=?', (task_id,)).fetchone()
        return dict(row) if row else None

    def _budget_available(self, con, task_id):
        policy = self._policy(con, task_id)
        return not policy or not policy['enabled'] or not budget_exhausted(policy)

    def _checkpoint_due(self, con, task_id):
        """Advisory checkpoint cadence; never a reason to deny another claim."""
        policy = self._policy(con, task_id)
        return bool(policy and policy['enabled'] and policy['checkpoint_every'] > 0 and
                    policy['used_turns'] - policy['checkpoint_turns'] >= policy['checkpoint_every'])

    def _reserve_turn(self, con, task_id):
        already_due = self._checkpoint_due(con, task_id)
        con.execute('UPDATE automation SET used_turns=used_turns+1 WHERE task_id=? AND enabled=1', (task_id,))
        if not already_due and self._checkpoint_due(con, task_id):
            self.event(con, task_id, None, 'checkpoint_due',
                       {'used_turns': self._policy(con, task_id)['used_turns'],
                        'checkpoint_every': self._policy(con, task_id)['checkpoint_every']})

    def _mark_checkpoint(self, con, task_id):
        """Record a real persisted checkpoint; the cadence is telemetry only."""
        policy = self._policy(con, task_id)
        if not policy:
            return
        con.execute('UPDATE automation SET checkpoint_turns=used_turns WHERE task_id=?', (task_id,))

    def _capture_inputs(self, con, item_id, claim_token):
        cursor = con.execute('SELECT COALESCE(MAX(rowid),0) FROM inbox').fetchone()[0]
        con.execute('INSERT OR REPLACE INTO claim_inputs VALUES(?,?,?)', (item_id, claim_token, cursor))

    def _ingest_locked(self, con, task_id, event_id, event_type, payload, now):
        existing = con.execute('SELECT * FROM inbox WHERE event_id=?', (event_id,)).fetchone()
        encoded = pack(payload)
        if existing:
            if (existing['task_id'], existing['event_type'], existing['payload']) != (task_id, event_type, encoded):
                bad('event_id already exists with different content')
            return {**dict(existing), 'payload': json.loads(existing['payload']), 'duplicate': True}
        con.execute('INSERT INTO inbox VALUES(?,?,?,?,?,?)', (event_id, task_id, event_type, encoded, now, now))
        has_inv = bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='investigations'").fetchone())
        goal_fail_clause = (
            " AND NOT (i.state='blocked' AND EXISTS (SELECT 1 FROM investigations inv "
            "WHERE inv.item_id=i.id AND inv.status='resolved' AND inv.decision='goal_failure'))"
            if has_inv else ""
        )
        waiting = con.execute(f'''SELECT i.id FROM items i JOIN item_waits w ON w.item_id=i.id
            WHERE i.task_id=? AND i.state IN ('waiting','blocked') AND w.wait_for=?{goal_fail_clause}''', (task_id, event_type)).fetchall()
        for row in waiting:
            con.execute("UPDATE items SET state='pending' WHERE id=?", (row['id'],))
            con.execute('DELETE FROM item_waits WHERE item_id=?', (row['id'],))
            self.event(con, task_id, row['id'], 'event_woke_item', {'event_id': event_id, 'event_type': event_type})
        self.event(con, task_id, None, 'event_received', {'event_id': event_id, 'event_type': event_type, 'woken': len(waiting)})
        return {'event_id': event_id, 'task_id': task_id, 'event_type': event_type,
                'payload': payload, 'received': now, 'consumed': now, 'duplicate': False}

    def ingest_event(self, task_id, event_id, event_type, payload=None):
        event_id, event_type = required(event_id, 'event_id'), required(event_type, 'event_type')
        payload = {} if payload is None else payload
        if not isinstance(payload, dict):
            bad('payload must be an object')
        with self.tx() as con:
            self.row(con, 'tasks', task_id)
            return self._ingest_locked(con, task_id, event_id, event_type, payload, time.time())

    def get_event(self, event_id):
        with self.read_snapshot() as con:
            row = con.execute('SELECT * FROM inbox WHERE event_id=?', (event_id,)).fetchone()
            if not row:
                bad('Unknown event_id')
            return {**dict(row), 'payload': json.loads(row['payload'])}

    def set_schedule(self, task_id, key, run_at, interval_seconds=None, event_type='wake', payload=None):
        key, event_type = required(key, 'key'), required(event_type, 'event_type')
        number(run_at, 'run_at')
        if interval_seconds is not None:
            number(interval_seconds, 'interval_seconds', 1)
        payload = {} if payload is None else payload
        if not isinstance(payload, dict):
            bad('payload must be an object')
        with self.tx() as con:
            self.row(con, 'tasks', task_id)
            old = con.execute('SELECT * FROM schedules WHERE task_id=? AND key=?', (task_id, key)).fetchone()
            if old:
                if (old['run_at'], old['interval_seconds'], old['event_type'], old['payload']) != (run_at, interval_seconds, event_type, pack(payload)):
                    bad('Schedule key already exists with different content; cancel it and use a new key')
                return dict(old)
            ident = str(uuid.uuid4())
            con.execute('INSERT INTO schedules(id,task_id,key,run_at,interval_seconds,event_type,payload,next_at) VALUES(?,?,?,?,?,?,?,?)',
                        (ident, task_id, key, run_at, interval_seconds, event_type, pack(payload), run_at))
            self.event(con, task_id, None, 'schedule_created', {'schedule_id': ident, 'key': key})
            return dict(con.execute('SELECT * FROM schedules WHERE id=?', (ident,)).fetchone())

    def cancel_schedule(self, schedule_id):
        with self.tx() as con:
            row = con.execute('SELECT * FROM schedules WHERE id=?', (schedule_id,)).fetchone()
            if not row:
                bad('Unknown schedule_id')
            if row['enabled']:
                con.execute('UPDATE schedules SET enabled=0 WHERE id=?', (schedule_id,))
                self.event(con, row['task_id'], None, 'schedule_cancelled', {'schedule_id': schedule_id})
            return {'schedule_id': schedule_id, 'enabled': False}

    def _tick_locked(self, con, now, *, task_id=None, limit=None):
        ticks = 0
        has_inv = bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='investigations'").fetchone())
        goal_fail_clause = (
            " AND NOT (i.state='blocked' AND EXISTS (SELECT 1 FROM investigations inv "
            "WHERE inv.item_id=i.id AND inv.status='resolved' AND inv.decision='goal_failure'))"
            if has_inv else ""
        )
        schedules_sql='SELECT * FROM schedules WHERE enabled=1 AND next_at<=?'
        waits_sql=f'''SELECT i.id,i.task_id FROM item_waits w JOIN items i ON i.id=w.item_id
                    WHERE w.wake_at<=? AND i.state IN ('waiting','blocked'){goal_fail_clause}'''
        args=[now]
        if task_id is not None:
            schedules_sql+=' AND task_id=?'
            waits_sql+=' AND i.task_id=?'
            args.append(task_id)
        schedules_sql+=' ORDER BY next_at'
        if limit is not None:
            schedules_sql+=' LIMIT ?'
            waits_sql+=' ORDER BY w.wake_at,i.rowid LIMIT ?'
            args.append(limit)
        for schedule in con.execute(schedules_sql,args).fetchall():
            interval = schedule['interval_seconds']
            tick = max(0, int((now - schedule['run_at']) // interval)) if interval else 0
            self._ingest_locked(con, schedule['task_id'], f"schedule:{schedule['id']}:{tick}",
                                schedule['event_type'], json.loads(schedule['payload']), now)
            con.execute('UPDATE schedules SET last_tick=?,next_at=?,enabled=? WHERE id=?',
                        (tick, schedule['run_at'] + (tick + 1) * interval if interval else None, int(interval is not None), schedule['id']))
            ticks += 1
        for row in con.execute(waits_sql,args).fetchall():
            con.execute("UPDATE items SET state='pending' WHERE id=?", (row['id'],))
            con.execute('DELETE FROM item_waits WHERE item_id=?', (row['id'],))
            self.event(con, row['task_id'], row['id'], 'timer_woke_item', {})
        # Wake waiting items whose yoncode-followup:<producer> already finished or became superseded,
        # preventing permanent waits when a producer completed out-of-order or was replaced.
        followup_sql = """SELECT i.id, i.task_id, w.wait_for FROM item_waits w JOIN items i ON i.id=w.item_id
                          WHERE i.state='waiting' AND w.wait_for LIKE 'yoncode-followup:%'"""
        f_args = []
        if task_id is not None:
            followup_sql += ' AND i.task_id=?'
            f_args.append(task_id)
        if limit is not None:
            followup_sql += ' LIMIT ?'
            f_args.append(limit)
        for row in con.execute(followup_sql, f_args).fetchall():
            prod_id = row['wait_for'].split(':', 1)[1]
            prod = con.execute('SELECT state FROM items WHERE id=?', (prod_id,)).fetchone()
            if prod is None or prod['state'] in ('completed', 'superseded'):
                con.execute("UPDATE items SET state='pending' WHERE id=?", (row['id'],))
                con.execute('DELETE FROM item_waits WHERE item_id=?', (row['id'],))
                self.event(con, row['task_id'], row['id'], 'dependency_woke_item',
                           {'producer_id': prod_id, 'producer_state': prod['state'] if prod else 'missing'})
        return ticks

    def scheduler_tick(self):
        now = time.time()
        with self.read_snapshot() as con:
            due = con.execute("""SELECT 1 WHERE
                EXISTS (SELECT 1 FROM schedules WHERE enabled=1 AND next_at<=?)
                OR EXISTS (SELECT 1 FROM item_waits w JOIN items i ON i.id=w.item_id
                           WHERE w.wake_at<=? AND i.state IN ('waiting','blocked'))
                OR EXISTS (SELECT 1 FROM items WHERE state='running' AND (lease_until IS NULL OR lease_until<=?))
                OR EXISTS (SELECT 1 FROM attempts a JOIN items i ON i.id=a.item_id
                           WHERE a.status='running' AND i.state!='running')
                OR EXISTS (SELECT 1 FROM item_waits w JOIN items i ON i.id=w.item_id
                           LEFT JOIN items p ON p.id=substr(w.wait_for, 18)
                           WHERE i.state='waiting' AND w.wait_for LIKE 'yoncode-followup:%'
                             AND (p.id IS NULL OR p.state IN ('completed','superseded')))""", (now, now, now)).fetchone()
        if not due:
            return {'schedule_events': 0}
        with self.tx() as con:
            self.recover_locked(con)
            ticks = self._tick_locked(con, time.time())
            return {'schedule_events': ticks}

    def claim_any(self, worker, lease_seconds=300):
        required(worker, 'worker')
        number(lease_seconds, 'lease_seconds', 1)
        if lease_seconds > 86400:
            bad('lease_seconds must be <= 86400')
        with self.tx() as con:
            self.recover_locked(con)
            self._tick_locked(con, time.time())
            tasks = con.execute('''SELECT t.id FROM tasks t JOIN automation a ON a.task_id=t.id
                WHERE a.enabled=1 AND t.paused=0
                AND (a.max_turns=0 OR a.used_turns<a.max_turns)
                AND (a.max_seconds=0 OR a.used_seconds<a.max_seconds)
                ORDER BY (SELECT MAX(at) FROM events e WHERE e.task_id=t.id AND e.action='claimed'),t.created''').fetchall()
            for task in tasks:
                item = self._claim_locked(con, task['id'], worker, lease_seconds)
                if item:
                    return item
        return None

    def defer(self, item_id, claim_token, checkpoint, note, wake_at=None, wait_for=None, blocked=False,
              failure_receipt=None, investigating=False, trigger_reason=None):
        required(note, 'note')
        if not isinstance(checkpoint, dict) or type(blocked) is not bool or type(investigating) is not bool:
            bad('checkpoint must be an object; blocked and investigating must be booleans')
        if blocked and investigating:
            bad('defer cannot set both blocked=True and investigating=True')
        if wake_at is not None:
            number(wake_at, 'wake_at')
        if wait_for is not None:
            wait_for = required(wait_for, 'wait_for')
        state = ('investigating' if investigating else 'blocked' if blocked
                 else 'waiting' if wake_at is not None or wait_for else 'pending')
        with self.tx() as con:
            item = self.owned(con, item_id, claim_token)
            recorded_failure = None
            reason = trigger_reason
            if failure_receipt is not None:
                recorded_failure = self._record_failure_receipt_locked(con, item, failure_receipt)
                if state == 'pending' and recorded_failure['frontier']['stalled']:
                    state = 'investigating'
                    reason = reason or 'exploration_stalled'
                    note = (
                        f'Exploration stalled after {recorded_failure["frontier"]["stall_count"]} consecutive attempts '
                        'without novel hypotheses; entered investigating (待调查) for Harness-triggered reflection.'
                    )
                elif state == 'blocked' and recorded_failure['receipt']['failure_level'] == 'path_failure':
                    state = 'investigating'
                    reason = reason or 'path_failure_requires_reflection'
            if wait_for and state in ('waiting', 'blocked'):
                captured = con.execute('SELECT inbox_cursor FROM claim_inputs WHERE item_id=? AND claim_token=?',
                                       (item_id, claim_token)).fetchone()
                arrived = captured and con.execute('SELECT 1 FROM inbox WHERE task_id=? AND event_type=? AND rowid>?',
                                                    (item['task_id'], wait_for, captured['inbox_cursor'])).fetchone()
                if arrived:
                    state, wake_at, wait_for = 'pending', None, None
            if self._is_obsolete(con, item_id):
                state, wake_at, wait_for = 'superseded', None, None
            saved_cp = dict(checkpoint)
            opened_investigation = None
            if state == 'investigating':
                wake_at, wait_for = None, None
                opened_investigation = self._open_investigation_locked(
                    con, item, reason or note,
                    latest_receipt=recorded_failure['receipt'] if recorded_failure else None,
                    lifecycle_state='investigating',
                )
                saved_cp['reflection_packet'] = opened_investigation['reflection_packet']
            event_data = {'state': state, 'note': note, 'wake_at': wake_at, 'wait_for': wait_for}
            if recorded_failure is not None:
                event_data['failure_receipt_id'] = recorded_failure['receipt_id']
                event_data['failure_level'] = recorded_failure['receipt']['failure_level']
                event_data['failure_category'] = recorded_failure['receipt']['category']
                event_data['stall_count'] = recorded_failure['frontier']['stall_count']
            if opened_investigation is not None:
                event_data['investigation_id'] = opened_investigation['id']
            return self._defer_locked(con, item, saved_cp, event_data)

    def _defer_locked(self, con, item, checkpoint, event_data):
        """Caller owns the claim or has fenced an unclaimed returned generation."""
        item_id, state = item['id'], event_data['state']
        con.execute('UPDATE items SET state=?,checkpoint=?,worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?',
                    (state, pack(checkpoint), item_id))
        con.execute('DELETE FROM item_waits WHERE item_id=?', (item_id,))
        if state in ('waiting', 'blocked', 'investigating'):
            con.execute('INSERT INTO item_waits VALUES(?,?,?,?)',
                        (item_id, event_data['wake_at'], event_data['wait_for'], event_data['note']))
        self._mark_checkpoint(con, item['task_id'])
        self.event(con, item['task_id'], item_id, 'deferred', event_data)
        return self.decode(self.row(con, 'items', item_id))

    def wake_item(self, item_id, note):
        required(note, 'note')
        with self.tx() as con:
            return self._wake_locked(con, item_id, note)

    def _wake_locked(self, con, item_id, note):
        item = self.row(con, 'items', item_id)
        if item['state'] == 'investigating':
            bad("Item is in 'investigating' (待调查); complete the Harness-triggered reflection via resolve_investigation instead of wake_item")
        if item['state'] not in ('waiting', 'blocked'):
            bad('Only known waiting/blocked work can be woken; inspect unknown effects with resolve')
        if self._is_obsolete(con, item_id):
            bad('Historical work cannot be woken; read the current plan')
        con.execute("UPDATE items SET state='pending' WHERE id=?", (item_id,))
        con.execute('DELETE FROM item_waits WHERE item_id=?', (item_id,))
        self.event(con, item['task_id'], item_id, 'manually_woken', {'note': note})
        return self.decode(self.row(con, 'items', item_id))

    def resume_packet(self, item_id, claim_token, max_chars=None):
        with self.tx() as con:
            item = self.decode(self.owned(con, item_id, claim_token))
            task = self.row(con, 'tasks', item['task_id'])
            policy = self._policy(con, task['id'])
            limit = max_chars if max_chars is not None else (policy['context_chars'] if policy else 16000)
            if type(limit) is not int or limit < 1000:
                bad('max_chars must be an integer >= 1000')
            budget = dict(policy) if policy else None
            if budget:
                budget['turns_since_checkpoint'] = budget['used_turns'] - budget['checkpoint_turns']
                budget['checkpoint_due'] = bool(budget['checkpoint_every'] and
                                                budget['turns_since_checkpoint'] >= budget['checkpoint_every'])
                budget['final_turn'] = bool(budget['max_turns'] and budget['used_turns'] >= budget['max_turns'])
            packet = {'protocol': 'yonclaw-task/2', 'database': self.db,
                'output_folder': output_folder(con, task['id']), 'output_instructions': OUTPUT_INSTRUCTIONS,
                'task': {'id': task['id'], 'title': task['title'], 'goal': task['goal']}, 'item': item,
                'sources': {'task': {'action': 'get_task', 'arguments': {'task_id': task['id']}},
                            'history': {'action': 'get_history', 'arguments': {'task_id': task['id']}}},
                'budget': budget, 'recent_events': [], 'relevant_input': [],
                'omitted': {'older_history': 'Retrieve by sources; prior work is preserved in SQLite.'}}
            packet['versions'] = self._ensure_versions(con, task['id'])
            version = con.execute('SELECT * FROM item_versions WHERE item_id=?', (item_id,)).fetchone()
            if version:
                packet['item_version'] = {**dict(version), 'input_refs': json.loads(version['input_refs'])}
                planned_goal = con.execute('''SELECT g.title,g.goal,g.revision FROM goal_revisions g JOIN plans p
                    ON p.task_id=g.task_id AND p.goal_revision=g.revision WHERE p.task_id=? AND p.revision=?''',
                    (task['id'], version['created_plan'])).fetchone()
                packet['task'].update(dict(planned_goal))
            if len(pack(packet)) > limit:
                bad('Required goal/item/checkpoint exceeds context budget; reduce inputs or raise context_chars')
            frontier = self._exploration_frontier_locked(con, item_id)
            if frontier['attempts_recorded']:
                packet['exploration_frontier'] = frontier
                if len(pack(packet)) > limit:
                    packet['exploration_frontier'] = {
                        'attempts_recorded': frontier['attempts_recorded'],
                        'latest_category': frontier['latest_category'],
                        'latest_continuable': frontier['latest_continuable'],
                        'latest_unblock_condition': frontier['latest_unblock_condition'],
                        'stall_count': frontier['stall_count'],
                        'stalled': frontier['stalled'],
                        'dead_ends': [{'hypothesis': d['hypothesis'], 'observed': d['observed'][:160]}
                                      for d in frontier['dead_ends'][-5:]],
                        'remaining_hypotheses': frontier['remaining_hypotheses'][:5],
                    }
                if len(pack(packet)) > limit:
                    packet.pop('exploration_frontier', None)
                    packet['omitted']['exploration_frontier'] = 'Retrieve via exploration_frontier(item_id).'
            guidance = (item.get('checkpoint') or {}).get('investigation_guidance')
            if isinstance(guidance, dict) and guidance:
                packet['investigation_guidance'] = guidance
                if len(pack(packet)) > limit:
                    packet.pop('investigation_guidance', None)
                    packet['omitted']['investigation_guidance'] = 'Retrieve via get_investigation(item_id).'
            for event in con.execute('SELECT * FROM inbox WHERE task_id=? ORDER BY received DESC,event_id DESC LIMIT 3', (task['id'],)):
                entry = {'event_id': event['event_id'], 'event_type': event['event_type'],
                         'source': {'action': 'get_event', 'arguments': {'event_id': event['event_id']}}}
                packet['relevant_input'].append({**entry, 'payload': json.loads(event['payload'])})
                if len(pack(packet)) > limit:
                    packet['relevant_input'][-1] = entry
                if len(pack(packet)) > limit:
                    packet['relevant_input'].pop()
                    break
            for event in con.execute('SELECT seq,item_id,action,data FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 5', (task['id'],)):
                packet['recent_events'].append({**dict(event), 'data': json.loads(event['data'])})
                if len(pack(packet)) > limit:
                    packet['recent_events'].pop()
                    break
            return packet

    def get_history(self, task_id, before_seq=None, limit=50):
        if type(limit) is not int or not 1 <= limit <= 100:
            bad('limit must be an integer from 1 to 100')
        if before_seq is not None and (type(before_seq) is not int or before_seq < 1):
            bad('before_seq must be a positive integer')
        with self.read_snapshot() as con:
            self.row(con, 'tasks', task_id)
            rows = con.execute('''SELECT * FROM events WHERE task_id=? AND (? IS NULL OR seq<?)
                ORDER BY seq DESC LIMIT ?''', (task_id, before_seq, before_seq, limit)).fetchall()
            return {'events': [{**dict(r), 'data': json.loads(r['data'])} for r in rows],
                    'next_before_seq': rows[-1]['seq'] if len(rows) == limit else None}

    def attempt_start(self, item_id, claim_token, provider):
        with self.tx() as con:
            return self._attempt_start_locked(con, item_id, claim_token, provider)

    def _attempt_start_locked(self, con, item_id, claim_token, provider):
        provider = required(provider, 'provider')
        item = self.owned(con, item_id, claim_token)
        self._one_shot_attempt_guard(con,item,provider)
        if self._is_obsolete(con, item_id):
            bad('Input or plan changed before provider admission; follow the current plan')
        if con.execute("SELECT 1 FROM attempts WHERE item_id=? AND claim_token=?", (item_id, claim_token)).fetchone():
            bad('This claim already admitted a provider attempt; inspect its status before resubmitting')
        ident = str(uuid.uuid4())
        con.execute('''INSERT INTO attempts(id,task_id,item_id,claim_token,generation,provider,status,started)
            VALUES(?,?,?,?,?,?,?,?)''', (ident, item['task_id'], item_id, claim_token, item['attempt'], provider, 'running', time.time()))
        self.event(con, item['task_id'], item_id, 'provider_started', {'request_id': ident, 'provider': provider})
        return dict(con.execute('SELECT * FROM attempts WHERE id=?', (ident,)).fetchone())

    def attempt_event(self, request_id, event):
        with self.tx() as con:
            self._attempt_event_locked(con, request_id, event)

    def _attempt_event_locked(self, con, request_id, event):
        if not isinstance(event, dict):
            bad('event must be an object')
        row = con.execute('SELECT * FROM attempts WHERE id=?', (request_id,)).fetchone()
        if not row or row['status'] != 'running':
            bad('Provider attempt is not running')
        item = self.owned(con, row['item_id'], row['claim_token'])
        if item['attempt'] != row['generation']:
            bad('Provider attempt generation changed')
        if (event.get('record_stage') == 'prelaunch_policy_metadata'
                or event.get('launch_stage') == 'invoke_committed') and (
                event.get('request_id') != request_id or event.get('item_id') != row['item_id']
                or type(event.get('generation')) is not int or event['generation'] != row['generation']
                or event.get('provider') != row['provider']):
            bad('Prelaunch policy recording does not match the exact provider request')
        usage = event.get('usage')
        saved_usage = pack({**usage, '_observed_at': time.time()}) if isinstance(usage, dict) and usage else row['usage']
        con.execute('UPDATE attempts SET provider_session_id=COALESCE(?,provider_session_id),detail=?,usage=? WHERE id=?',
                    (event.get('provider_session_id'), pack(event), saved_usage, request_id))

    def _finish_attempt_locked(self, con, row, status, detail, usage, now):
        if row['status'] != 'running':
            return
        duration = max(0, now - row['started'])
        merged = {**json.loads(row['detail']), **detail}
        usage = usage or json.loads(row['usage'])
        con.execute('UPDATE attempts SET status=?,finished=?,duration=?,detail=?,usage=?,provider_session_id=COALESCE(?,provider_session_id) WHERE id=?',
                    (status, now, duration, pack(merged), pack(usage), merged.get('provider_session_id'), row['id']))
        con.execute('UPDATE automation SET used_seconds=used_seconds+? WHERE task_id=?', (duration, row['task_id']))
        self.event(con, row['task_id'], row['item_id'], 'provider_finished', {'request_id': row['id'], 'status': status, 'seconds': duration})

    def attempt_finish(self, request_id, status, detail=None, usage=None):
        if status not in ('done', 'continue', 'wait', 'blocked', 'investigating', 'unknown', 'context_blocked'):
            bad('Invalid provider attempt status')
        with self.tx() as con:
            return self._attempt_finish_request_locked(con,request_id,status,detail,usage)

    def _attempt_finish_request_locked(self, con, request_id, status, detail=None, usage=None):
        row = con.execute('SELECT * FROM attempts WHERE id=?', (request_id,)).fetchone()
        if not row:
            bad('Unknown provider request_id')
        # Executor cleanup can finish after business or lease reconciliation.
        # Its exact terminal receipt releases only execution capacity; this
        # must precede every early return for the old attempt's business state.
        if row['provider'] == 'yoncode' and detail:
            provider_capacity.reconcile_attempt(con,request_id,detail)
        if row['status'] == 'reconciled':
            # Settle the recorded generation even if a new owner has already
            # claimed the item. This only updates old attempt metadata.
            prior_state = json.loads(row['detail']).get('recovered_item_state')
            expected = {'completed': 'done', 'pending': 'continue', 'waiting': 'wait',
                        'blocked': 'blocked', 'investigating': 'investigating'}.get(prior_state)
            if status == expected or (prior_state == 'superseded' and status in ('continue', 'wait', 'blocked', 'investigating')):
                con.execute('UPDATE attempts SET status=?,detail=?,usage=? WHERE id=?',
                            (status, pack({**json.loads(row['detail']), **(detail or {})}), pack(usage or json.loads(row['usage'])), request_id))
            return dict(con.execute('SELECT * FROM attempts WHERE id=?', (request_id,)).fetchone())
        if row['status'] != 'running':
            return dict(row)
        item = self.row(con, 'items', row['item_id'])
        if item['attempt'] != row['generation']:
            bad('Provider attempt was superseded')
        if item['state'] == 'running':
            self.owned(con, row['item_id'], row['claim_token'])
        self._finish_attempt_locked(con, row, status, detail or {}, usage or {}, time.time())
        return dict(con.execute('SELECT * FROM attempts WHERE id=?', (request_id,)).fetchone())

    def _reconcile_attempts(self, con, *, task_id=None, limit=None):
        sql='''SELECT a.*,i.state AS item_state FROM attempts a JOIN items i ON i.id=a.item_id
               WHERE a.status='running' AND i.state!='running' '''
        args=[]
        if task_id is not None:
            sql+=' AND a.task_id=? AND i.task_id=a.task_id'
            args.append(task_id)
        if limit is not None:
            sql+=' ORDER BY a.started,a.id LIMIT ?'
            args.append(limit)
        for row in con.execute(sql,args).fetchall():
            action = con.execute('SELECT at FROM events WHERE item_id=? AND at>=? ORDER BY seq DESC LIMIT 1',
                                 (row['item_id'], row['started'])).fetchone()
            self._finish_attempt_locked(con, row, 'unknown' if row['item_state'] == 'needs_verification' else 'reconciled',
                                        {'recovered_item_state': row['item_state']}, {}, action['at'] if action else time.time())

    def list_attempts(self, task_id):
        with self.read_snapshot() as con:
            self.row(con, 'tasks', task_id)
            return [{**dict(row), 'detail': json.loads(row['detail']), 'usage': json.loads(row['usage'])}
                    for row in con.execute('SELECT * FROM attempts WHERE task_id=? ORDER BY started DESC LIMIT 50', (task_id,))]

    def automation_status(self):
        with self.read_snapshot() as con:
            return {'tasks': [dict(r) for r in con.execute('SELECT * FROM automation')],
                    'schedules': [dict(r) for r in con.execute('SELECT * FROM schedules')],
                    'provider_calls': con.execute('SELECT COUNT(*) FROM attempts').fetchone()[0],
                    'inbox_events': con.execute('SELECT COUNT(*) FROM inbox').fetchone()[0]}


ACTIONS = {
 'configure_task': ('Enable autonomous scheduling; cumulative limits are opt-in (0 = unlimited), usage counters are never reset; checkpoint_every is advisory.', {'task_id':'string','enabled':'boolean','max_turns':'integer','max_seconds':'number','context_chars':'integer','checkpoint_every':'integer'}, ['task_id']),
 'ingest_event': ('Durably deduplicate an external event and wake matching known waiters.', {'task_id':'string','event_id':'string','event_type':'string','payload':'object'}, ['task_id','event_id','event_type']),
 'get_event': ('Retrieve a full event referenced by a bounded continuation packet.', {'event_id':'string'}, ['event_id']),
 'set_schedule': ('Persist a one-shot or interval event schedule; missed interval ticks coalesce.', {'task_id':'string','key':'string','run_at':'number','interval_seconds':'number','event_type':'string','payload':'object'}, ['task_id','key','run_at']),
 'cancel_schedule': ('Disable a schedule while keeping its history.', {'schedule_id':'string'}, ['schedule_id']),
 'scheduler_tick': ('Reconcile expired claims and due timers without calling a model.', {}, []),
 'claim_any': ('Claim globally ready automated work with a persistent turn reservation.', {'worker':'string','lease_seconds':'number'}, ['worker']),
 'defer': ('Persist continuation/wait/blocked/investigating context (and optional toolkit.failure.v1 receipt) and release this claim.', {'item_id':'string','claim_token':'string','checkpoint':'object','note':'string','wake_at':'number','wait_for':'string','blocked':'boolean','investigating':'boolean','trigger_reason':'string','failure_receipt':'object'}, ['item_id','claim_token','checkpoint','note']),
 'wake_item': ('Explicitly wake known waiting/blocked work; never bypass unknown effects.', {'item_id':'string','note':'string'}, ['item_id','note']),
 'resume_packet': ('Compile bounded context; preserve required goal, inputs and checkpoint.', {'item_id':'string','claim_token':'string','max_chars':'integer'}, ['item_id','claim_token']),
 'get_history': ('Page durable audit history beyond the task view recent-100 limit.', {'task_id':'string','before_seq':'integer','limit':'integer'}, ['task_id']),
 'list_attempts': ('Read durable provider identities, usage and attempt outcomes.', {'task_id':'string'}, ['task_id']),
 'automation_status': ('Inspect autonomous policies, schedules and provider/inbox counts.', {}, []),
}
