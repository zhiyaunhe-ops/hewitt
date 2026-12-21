"""Recover durable claims and record session ends the model never got to report.

Compaction and quota exhaustion both cut the conversation without a tool call, so the
only durable record of what was in flight is whatever the database already holds. These
two actions let a harness hook, or a session that lost its context, read that record back
and continue instead of re-claiming blind.
"""
import json
import time

SESSION_REASONS = ('compact', 'quota', 'exit', 'stop', 'resume', 'error')
CHECKPOINT_CLIP = 900
EVENT_CLIP = 240
OUTPUT_CAP = 6000
STALE_WINDOW = 86400


def bad(message):
    from runtime import TaskError
    raise TaskError(message)


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def required(value, name, limit=120):
    if not isinstance(value, str) or not value.strip():
        bad(f'{name} must be nonempty text')
    return value.strip()[:limit]


def optional_note(value):
    if value is None:
        return None
    if not isinstance(value, str):
        bad('note must be text')
    return value.strip()[:500] or None


def session_identity(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 200:
        bad('session_id must be nonempty text of at most 200 characters')
    return value.strip()


def clip(value, limit):
    rendered = value if isinstance(value, str) else pack(value)
    return rendered if len(rendered) <= limit else rendered[:limit - 1] + '…'


def token_counts(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {'before', 'after', 'limit'}:
        bad('tokens must be an object with before/after/limit only')
    clean = {}
    for key, count in value.items():
        if type(count) is not int or count < 0:
            bad(f'tokens.{key} must be a non-negative integer')
        clean[key] = count
    return clean or None


class SessionMixin:
    def handoff_status(self, task_id, key):
        """Look up the original work key after a lost acknowledgement or expired wait."""
        from agent_activity import task_activity
        from task_outputs import output_folder
        with self.tx() as con:
            self.row(con, 'tasks', task_id)
            found = con.execute('SELECT * FROM items WHERE task_id=? AND key=?', (task_id, key)).fetchone()
            folder = output_folder(con, task_id)
        if found is None:
            return {'task_id': task_id, 'key': key, 'state': 'not_registered',
                    'next': 'register_same_key'}
        item = self.decode(found)
        task = {'id': task_id, 'items': [item]}
        row = next(iter(task_activity(self, task)['items']), {})
        state = item['state']
        follow = ('read_delivery' if state == 'completed' else 'inspect_attempt' if
                  state == 'needs_verification' or state == 'running' and not row.get('claim_live')
                  else 'follow_existing_item')
        return {'task_id': task_id, 'key': key, 'item_id': item['id'], 'state': state,
                'next': follow, 'activity': row, 'output_folder': folder}

    def sessions_status(self, limit=20):
        """Observe YonBuddy sessions independently of task claims and provider calls."""
        from live_sessions import session_status
        if type(limit) is not int or not 1 <= limit <= 200:
            bad('limit must be an integer between 1 and 200')
        # Observe the full inventory before truncating so claim counts remain accurate.
        view = session_status(limit=None)
        now = time.time()
        with self.read_snapshot() as con:
            claims = {row['session_id']: dict(row) for row in con.execute(
                "SELECT id,task_id,session_id,lease_until FROM items WHERE state='running' "
                "AND session_id IS NOT NULL AND lease_until>?", (now,))}
            valid_count = con.execute("SELECT COUNT(*) FROM items WHERE state='running' AND lease_until>?", (now,)).fetchone()[0]
        unclaimed = 0
        for session in view['sessions']:
            claim = claims.get(session['session_id'])
            session['claim'] = ({'item_id': claim['id'], 'task_id': claim['task_id'],
                                 'lease_until': claim['lease_until']} if claim else None)
            if session['state'] == 'running' and not session['parent_session_id'] and not claim:
                unclaimed += 1
        view['valid_task_claims'] = valid_count
        view['task_database'] = self.db
        view['unclaimed_running_count'] = unclaimed if view['running_count'] is not None else None
        view['returned'] = min(len(view['sessions']), limit)
        view['truncated'] = len(view['sessions']) > limit
        view['sessions'] = view['sessions'][:limit]
        view['claim_enforcement'] = {'runtime_workers': 'required', 'external_yonbuddy_tools': 'not_intercepted',
                                     'guard_action': 'task_require_claim'}
        return view

    def bind_session(self, item_id, claim_token, session_id):
        """Associate an already-owned claim with an actual harness session ID."""
        session_id = session_identity(session_id)
        with self.tx() as con:
            item = self.owned(con, item_id, claim_token)
            if item.get('session_id') and item['session_id'] != session_id:
                bad('Claim is already bound to a different session')
            other = con.execute("SELECT id FROM items WHERE session_id=? AND state='running' AND lease_until>? AND id!=?",
                                (session_id, time.time(), item_id)).fetchone()
            if other:
                bad('Session already has a live claim')
            last = con.execute("SELECT data FROM events WHERE item_id=? AND action='claimed' ORDER BY seq DESC LIMIT 1",
                               (item_id,)).fetchone()
            original = json.loads(last['data']) if last else {}
            receipt = {'task_id': item['task_id'], 'item_id': item_id, 'attempt': item['attempt'],
                       'worker': item['worker'], 'session_id': session_id, 'lease_until': original.get('lease_until'),
                       'output_folder': original.get('output_folder')}
            if not item.get('session_id'):
                con.execute('UPDATE items SET session_id=? WHERE id=?', (session_id, item_id))
                self.event(con, item['task_id'], item_id, 'session_bound', receipt)
            return {'item_id': item_id, 'session_id': session_id, 'lease_until': item['lease_until'],
                    'claim_receipt': receipt}

    def require_claim(self, session_id, item_id=None):
        """Execution adapters call this before work; a stale or absent claim fails."""
        session_id = session_identity(session_id)
        with self.read_snapshot() as con:
            row = con.execute("SELECT id,task_id,lease_until FROM items WHERE session_id=? "
                              "AND state='running' AND lease_until>?", (session_id, time.time())).fetchone()
            if row is None or (item_id is not None and row['id'] != item_id):
                bad('Execution blocked: this session has no valid bound task claim; claim or reattach first')
            return {'allowed': True, 'session_id': session_id, 'item_id': row['id'],
                    'task_id': row['task_id'], 'lease_until': row['lease_until']}

    def _last_session(self, con, task_id):
        """Newest session_* event, so a fresh session learns why the last one stopped."""
        row = con.execute(
            "SELECT action,data,at FROM events WHERE task_id=? AND action LIKE 'session\\_%' ESCAPE '\\' "
            "ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        if row is None:
            return None
        data = json.loads(row['data'])
        return {'reason': row['action'][8:], 'at': row['at'], 'note': data.get('note'),
                'tokens': data.get('tokens')}

    def session_event(self, reason, task_id=None, item_id=None, worker=None, note=None, tokens=None):
        """Record how a session ended, without touching claim state or evidence."""
        if reason not in SESSION_REASONS:
            bad('reason must be one of ' + ', '.join(SESSION_REASONS))
        note, tokens = optional_note(note), token_counts(tokens)
        worker = required(worker, 'worker') if worker is not None else None
        if bool(task_id) == bool(item_id):
            bad('Pass exactly one of task_id or item_id')
        with self.tx() as con:
            if item_id:
                item = self.row(con, 'items', required(item_id, 'item_id', 64))
                task_id = item['task_id']
            else:
                self.row(con, 'tasks', required(task_id, 'task_id', 64))
            running = [row['key'] for row in con.execute(
                "SELECT key FROM items WHERE task_id=? AND state='running' ORDER BY rowid", (task_id,))]
            at = time.time()
            self.event(con, task_id, item_id, 'session_' + reason,
                       {'reason': reason, 'worker': worker, 'note': note, 'tokens': tokens,
                        'running': running[:5], 'running_count': len(running)})
        return {'recorded': True, 'task_id': task_id, 'reason': reason, 'at': at,
                'note': note, 'tokens': tokens, 'running': running[:5]}

    def _live_items(self, con, task_id):
        clause, args = (" AND task_id=?", (task_id,)) if task_id else ("", ())
        return [self.decode(row) for row in con.execute(
            "SELECT * FROM items WHERE state='running'" + clause + " ORDER BY lease_until DESC", args)]

    @staticmethod
    def _item_events(con, item_id, count=3):
        return [{'action': row['action'], 'at': row['at'], 'data': clip(json.loads(row['data']), EVENT_CLIP)}
                for row in con.execute(
                    'SELECT action,data,at FROM events WHERE item_id=? ORDER BY seq DESC LIMIT ?',
                    (item_id, count))]

    def reattach(self, worker, task_id=None, limit=5, session_id=None):
        """Recover live claim tokens and the saved checkpoint after context loss.

        The token is handed back unchanged: a reattach is a read, not a takeover, so a session
        that recovers twice never fences itself. Two live sessions can therefore hold the same
        token; the lease, not the token, is what bounds a duplicate writer.
        """
        worker = required(worker, 'worker')
        session_id = session_identity(session_id) if session_id is not None else None
        if type(limit) is not int or not 1 <= limit <= 20:
            bad('limit must be an integer between 1 and 20')
        task_id = required(task_id, 'task_id', 64) if task_id is not None else None
        now = time.time()
        with self.tx() as con:
            if task_id:
                self.row(con, 'tasks', task_id)
            self.recover_locked(con)
            live = self._live_items(con, task_id)
            stale = self._stale_items(con, task_id, now)
            if session_id is not None:
                live = [item for item in live if item.get('session_id') == session_id]
                stale = [item for item in stale if item.get('session_id') == session_id]
            items, touched = [], {}
            for item, is_stale in [(entry, False) for entry in live] + [(entry, True) for entry in stale]:
                if len(items) >= limit:
                    break
                lease = item['lease_until'] or now
                record = {
                    'item_id': item['id'], 'task_id': item['task_id'], 'key': item['key'],
                    'title': item['title'], 'kind': item['kind'], 'state': item['state'],
                    'attempt': item['attempt'], 'worker': item['worker'],
                    'claim_token': None if is_stale else item['claim_token'],
                    'seconds_left': 0 if is_stale else max(0, int(round(lease - now))),
                    'checkpoint': clip(item['checkpoint'], CHECKPOINT_CLIP),
                    'events': self._item_events(con, item['id']),
                    'stale': is_stale,
                    'next': 'resolve_retry' if is_stale else 'continue',
                }
                items.append(record)
                bucket = touched.setdefault(item['task_id'], {'live': [], 'stale': []})
                bucket['stale' if is_stale else 'live'].append(item['key'])
            for ident, seen in touched.items():
                self.event(con, ident, None, 'reattached',
                           {'worker': worker, 'live': seen['live'], 'stale': seen['stale']})
            tasks = self._reattach_tasks(con, sorted(touched) or ([task_id] if task_id else []))
        for record in items:
            if len(pack(record)) > CHECKPOINT_CLIP + 1200:
                record['events'] = []
                record['checkpoint'] = clip(record['checkpoint'], 300)
        result = {'worker': worker, 'live': sum(1 for i in items if not i['stale']),
                  'stale': sum(1 for i in items if i['stale']), 'items': items, 'tasks': tasks,
                  'next': self._reattach_next(items, tasks)}
        if len(pack(result)) > OUTPUT_CAP:
            for record in items:
                record['events'] = []
            result['truncated'] = True
        result['hint'] = _hint(result)
        return result

    @staticmethod
    def _stale_items(con, task_id, now):
        """Items that expired while nobody was watching, newest first, within one day."""
        clause, args = (" AND i.task_id=?", (task_id,)) if task_id else ("", ())
        rows = con.execute(
            "SELECT i.* FROM items i JOIN events e ON e.item_id=i.id "
            "WHERE i.state='needs_verification' AND e.action='lease_expired' AND e.at>=?" + clause +
            " AND e.seq=(SELECT MAX(seq) FROM events WHERE item_id=i.id) ORDER BY e.at DESC",
            (now - STALE_WINDOW, *args))
        return [dict(row) for row in rows]

    def _reattach_tasks(self, con, ids):
        tasks = []
        for ident in ids[:3]:
            row = con.execute('SELECT id,title,goal,paused FROM tasks WHERE id=?', (ident,)).fetchone()
            if row is None:
                continue
            counts = {state: 0 for state in ('pending', 'running', 'completed', 'needs_verification')}
            for item in con.execute("SELECT state FROM items WHERE task_id=? AND state!='superseded'", (ident,)):
                counts[item['state']] = counts.get(item['state'], 0) + 1
            tasks.append({'id': row['id'], 'title': row['title'], 'goal': clip(row['goal'], 160),
                          'paused': bool(row['paused']), 'done': counts['completed'],
                          'total': sum(counts.values()), 'state': counts})
        return tasks

    @staticmethod
    def _reattach_next(items, tasks):
        for item in items:
            if not item['stale']:
                return {'action': 'continue', 'item_id': item['item_id'], 'item_key': item['key'],
                        'task_id': item['task_id']}
        for item in items:
            if item['stale']:
                return {'action': 'resolve', 'item_id': item['item_id'], 'item_key': item['key'],
                        'task_id': item['task_id'], 'decision': 'retry'}
        return {'action': 'state'}


def _hint(result):
    """One bounded sentence telling the next turn what to do with what it just read."""
    next_step = result['next']
    if next_step['action'] == 'continue':
        return (f"Continue {next_step['item_key']}: the live claim token is in this response; "
                'checkpoint before the next long step.')
    if next_step['action'] == 'resolve':
        return (f"{next_step['item_key']} expired while the session was gone: call task_resolve with decision=retry, "
                'then claim it again; the saved checkpoint is preserved.')
    return 'No live claim. Call task_state, then claim the next ready item.'


ACTIONS = {
    'handoff_status': ('Read the original item by task ID and stable work key after a wait timeout. Reuse its receipt before dispatching.',
                       {'task_id': 'string', 'key': 'string'}, ['task_id', 'key']),
    'sessions_status': ('Count actual running YonBuddy sessions, with source/time and separate task claims. Unknown is not zero.',
                        {'limit': 'integer'}, []),
    'bind_session': ('Bind an owned task claim to its actual harness session ID.',
                     {'item_id': 'string', 'claim_token': 'string', 'session_id': 'string'}, ['item_id', 'claim_token', 'session_id']),
    'require_claim': ('Execution gate for adapters: reject a session without a valid bound task claim. Does not intercept external tools by itself.',
                      {'session_id': 'string', 'item_id': 'string'}, ['session_id']),
    'session_event': ('Record how a session ended (compact/quota/exit/stop) so the next session sees why, without changing claim state.',
                      {'reason': 'string', 'task_id': 'string', 'item_id': 'string', 'worker': 'string',
                       'note': 'string', 'tokens': 'object'}, ['reason']),
    'reattach': ('After compaction or a restart, recover the live claim token and checkpoint instead of claiming again.',
                 {'worker': 'string', 'task_id': 'string', 'limit': 'integer', 'session_id': 'string'}, ['worker']),
}
