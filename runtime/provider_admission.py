"""Durable execution intake. Original items, scope and SQLite claims remain authoritative."""
import json
import time
import uuid
import provider_capacity


SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_intents (
    id TEXT PRIMARY KEY,
    request_key TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    item_id TEXT NOT NULL REFERENCES items(id),
    provider TEXT NOT NULL CHECK(provider='yoncode'),
    expected_generation INTEGER NOT NULL CHECK(expected_generation>=0),
    goal_revision INTEGER NOT NULL,
    plan_revision INTEGER NOT NULL,
    workspace TEXT NOT NULL,
    queue_id TEXT NOT NULL REFERENCES tasks(id),
    project_tag TEXT,
    authorization TEXT NOT NULL,
    authorization_expires REAL NOT NULL,
    permission_mode TEXT NOT NULL DEFAULT 'PLAN',
    route_gate TEXT,
    objective TEXT NOT NULL,
    criteria TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','claiming','claimed','cancelled')),
    created REAL NOT NULL,
    decided_at REAL,
    claimed_generation INTEGER
);
CREATE INDEX IF NOT EXISTS provider_intents_lane
    ON provider_intents(state,provider,created);
CREATE UNIQUE INDEX IF NOT EXISTS provider_intents_active_generation
    ON provider_intents(item_id,expected_generation) WHERE state!='cancelled';
CREATE TABLE IF NOT EXISTS dsh_provider_routes (
    queue_id TEXT PRIMARY KEY REFERENCES tasks(id), scope TEXT NOT NULL, updated REAL NOT NULL
);
-- Keep an already-open older SQLite client from claiming around the named
-- provider. The transitional state never escapes the owning transaction.
CREATE TRIGGER IF NOT EXISTS provider_intents_original_claim_fence
BEFORE UPDATE OF state,attempt ON items
WHEN OLD.state!='running' AND NEW.state='running'
 AND EXISTS(SELECT 1 FROM provider_intents WHERE item_id=OLD.id
            AND expected_generation=OLD.attempt AND state IN ('queued','claiming'))
 AND NOT EXISTS(SELECT 1 FROM provider_intents WHERE item_id=OLD.id
                AND expected_generation=OLD.attempt AND state='claiming'
                AND NEW.worker='DSH / YonCode one-shot' AND NEW.attempt=OLD.attempt+1)
BEGIN
    SELECT RAISE(ABORT,'Original generation is reserved for its authorized provider');
END;
CREATE TRIGGER IF NOT EXISTS provider_intents_attempt_provider_fence
BEFORE INSERT ON attempts
WHEN EXISTS(SELECT 1 FROM provider_intents WHERE item_id=NEW.item_id
            AND claimed_generation=NEW.generation AND state='claimed' AND provider<>NEW.provider)
BEGIN
    SELECT RAISE(ABORT,'Provider does not match the current one-shot claim');
END;
"""


def migrate(con):
    """Keep cancelled receipts while allowing a corrected request at the same generation."""
    columns = {r[1] for r in con.execute('PRAGMA table_info(provider_intents)')}
    if 'permission_mode' not in columns:
        con.execute("ALTER TABLE provider_intents ADD COLUMN permission_mode TEXT NOT NULL DEFAULT 'PLAN'")
    old_unique = any(
        r[3] == 'u' and [c[2] for c in con.execute('PRAGMA index_info(' + r[1] + ')')]
        == ['item_id', 'expected_generation']
        for r in con.execute('PRAGMA index_list(provider_intents)').fetchall()
    )
    if not old_unique:
        return
    # This was an unmerged candidate schema, but preserve it if a local preview
    # already created it. No item, evidence, claim, or execution is rewritten.
    table_sql = SCHEMA.split(';', 1)[0].replace('provider_intents (', 'provider_intents_new (')
    con.execute(table_sql)
    names = [r[1] for r in con.execute('PRAGMA table_info(provider_intents_new)')]
    fields = ','.join(names)
    con.execute(f'INSERT INTO provider_intents_new ({fields}) SELECT {fields} FROM provider_intents')
    for name in ('provider_intents_original_claim_fence', 'provider_intents_attempt_provider_fence'):
        con.execute('DROP TRIGGER IF EXISTS ' + name)
    con.execute('DROP TABLE provider_intents')
    con.execute('ALTER TABLE provider_intents_new RENAME TO provider_intents')
    con.execute('CREATE INDEX provider_intents_lane ON provider_intents(state,provider,created)')
    con.execute("CREATE UNIQUE INDEX provider_intents_active_generation ON provider_intents(item_id,expected_generation) WHERE state!='cancelled'")
    # Each trigger is a single SQL statement, including its BEGIN/END body.
    for trigger in SCHEMA.split('CREATE TRIGGER IF NOT EXISTS ')[1:]:
        con.execute('CREATE TRIGGER IF NOT EXISTS ' + trigger.split('END;', 1)[0] + 'END;')


def _reason(code, owner, message):
    return {'code': code, 'next_owner': owner, 'message': message}


def _managed(con, task_id):
    return bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE name='workbench_managed'"
    ).fetchone() and con.execute(
        'SELECT 1 FROM workbench_managed WHERE task_id=?', (task_id,)
    ).fetchone())


def _intent(con, item_id):
    return con.execute(
        """SELECT * FROM provider_intents WHERE item_id=?
           ORDER BY expected_generation DESC,created DESC,rowid DESC LIMIT 1""", (item_id,)
    ).fetchone()


def _revisions(con, task_id):
    row = con.execute(
        'SELECT goal_revision,plan_revision FROM task_versions WHERE task_id=?', (task_id,)
    ).fetchone()
    return tuple(row) if row is not None else (1, 0)


def _route_public(intent):
    if not intent:
        return None
    return {key: intent[key] for key in (
        'id','request_key','provider','expected_generation','workspace','queue_id','project_tag',
        'state','created','decided_at','claimed_generation','goal_revision','plan_revision'
    )} | {'permission_mode':intent['permission_mode'],'authority':'existing_task_authorization'}


def _one_shot_supported(store, con, task, item, intent):
    """An explicit request may use an already authorized original, not invent a route.

    Workbench goals retain their existing bound-project contract. Native DSH
    assignments must belong to the exact registered workspace queue. Do not
    promote plan steps, imported issues, historical packets or diagnostic
    follow-ups into independent execution authority.
    """
    from sample_original import original_id
    if item['kind'] != 'manual' or original_id(con,item):
        return False
    if _managed(con, task['id']) and item['key'].startswith('workbench-goal:'):
        return True
    if task['id'] != intent['queue_id']:
        return False
    row = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?',
                      (task['id'],)).fetchone()
    if not row:
        return False
    scope = json.loads(row['scope'])
    if (scope.get('queue'), scope.get('workspace'), scope.get('project_tag')) != (
            task['id'], intent['workspace'], intent['project_tag']):
        return False
    if scope.get('supervisor_route') or 'supervisor_item_ids' in scope:
        return False
    decoded = store.decode(item) if isinstance(item['payload'], str) else dict(item)
    if decoded['payload'].get('source_task') or decoded['payload'].get('non_delivery_followup'):
        return False
    from dispatch_state import ordinary_admission
    admission = ordinary_admission(store, con, task, item, {'route': None})
    forbidden = {'auxiliary_plan_step', 'intake_unrouted', 'evidence_only',
                 'delivery_already_reviewed', 'dispatch_packet_invalid',
                 'project_scope_changed'}
    return (admission.get('category') == 'original' and
            bool(admission.get('route')) and
            not any(r['code'] in forbidden for r in admission['reasons']))


class ProviderAdmissionMixin:
    @staticmethod
    def _reserved_provider(con, item, intent_id=None):
        # Never let generic claims or the Workbench scheduler take this same
        # generation once the user reserved it for a named provider.
        row = con.execute(
            """SELECT id FROM provider_intents WHERE item_id=? AND expected_generation=?
               AND state IN ('queued','claiming')""", (item['id'], item['attempt'])
        ).fetchone()
        return bool(row and row['id'] != intent_id)

    def _one_shot_issues(self, con, task, item, intent):
        item_id, task_id = item['id'], task['id']
        issues = []
        if item['attempt'] != intent['expected_generation']:
            issues.append(_reason('generation_changed','reviewer','Inspect the new generation; this authorization cannot be reused.'))
        if (self._is_obsolete(con,item_id) or
                _revisions(con,task_id) != (intent['goal_revision'],intent['plan_revision'])):
            issues.append(_reason('revision_changed','reviewer','Review the current goal and plan before authorizing any new run.'))
        if not _one_shot_supported(self, con, task, item, intent):
            issues.append(_reason('unsupported_item','project_owner',
                'The item is not an original Workbench goal or an ordinary assignment in this exact registered workspace.'))
        if intent['authorization_expires'] and intent['authorization_expires'] <= time.time():
            issues.append(_reason('authorization_expired','workspace_operator','The exact operator permit expired.'))
        if dict(intent).get('route_gate'):
            gate = intent['route_gate']
            issues.append(_reason(gate,'workspace_operator','Restore only the exact permitted workspace route or cancel.'))
        if item['state'] != 'pending':
            issues.append(_reason('item_'+item['state'],'reviewer','The exact original is not pending; no provider run is allowed.'))
        if task['paused']:
            issues.append(_reason('task_paused','project_owner','Keep the existing pause until its explicit reason is cleared.'))
        if self.row(con,'tasks',intent['queue_id'])['paused']:
            issues.append(_reason('route_queue_paused','project_owner','The configured execution queue is paused. Resume that queue before dispatch.'))
        # The reservation and SQLite claim fence arbitrate explicit and recurring
        # execution on the same original generation. Automation being enabled
        # is not a second authorization requirement.
        if not self._budget_available(con,task_id):
            issues.append(_reason('automation_boundary','project_owner','The configured execution budget is exhausted.'))
        deps = item['deps']
        if isinstance(deps,str):
            deps = json.loads(deps)
        if deps:
            completed = {r[0] for r in con.execute("SELECT id FROM items WHERE task_id=? AND state='completed'", (task_id,))}
            if set(deps) - completed:
                issues.append(_reason('dependency_pending','predecessor_owner','Complete the original dependency; do not dispatch around it.'))
        if not self._original_step_available(con,item_id):
            issues.append(_reason('original_revision_inflight','original_revision','This original already has an unresolved execution or revision.'))
        if not self._recovery_ready(con,item_id):
            issues.append(_reason('recovery_required','reviewer','Keep the existing outcome-unknown and recovery checks.'))
        capacity = provider_capacity.status(con)
        if not capacity["can_start"]:
            issues.append(provider_capacity.waiting_reason(capacity))
        if (self._classification(con,task_id)['project_tag'] != intent['project_tag'] or
                self._classification(con,intent['queue_id'])['project_tag'] != intent['project_tag']):
            issues.append(_reason('project_scope_changed','project_owner','Recheck the approved workspace and project binding.'))
        return issues

    def _provider_admission(self, con, task, item, *, ignore_supervision=False):
        result = self._provider_admission_base(con, task, item)
        hold = None if ignore_supervision else self._supervision_dispatch_hold(con, item)
        if hold:
            result['ready'] = False
            result['reasons'].append(_reason(
                hold.get('code', 'supervisor_owns_original'),
                hold.get('next_owner') or hold.get('owner') or 'advanced_supervisor',
                hold.get('message') or ('The original needs the recorded human action.'
                    if hold.get('disposition') == 'need_human_action'
                    else 'The original has an active supervisor handoff.')))
            result['next_owner'] = result['reasons'][-1]['next_owner']
            result['display_state'] = 'blocked'
        return result

    def _provider_admission_base(self, con, task, item):
        intent = _intent(con,item['id'])
        result = {'task_id':task['id'],'item_id':item['id'],'generation':item['attempt'],
                  'item_state':item['state'],'route':None,'ready':False,'reasons':[],
                  'next_owner':None,'claim':None,'provider_attempt':None,'category':'original',
                  'display_state':'waiting_for_review' if item['state']=='needs_verification' else item['state']}
        from sample_original import original_id
        root = original_id(con,item)
        if root:
            return dict(result,category="diagnostic_history",original_item_id=root,
                        next_owner="original_task_owner",display_state="history",
                        reasons=[_reason("diagnostic_history","original_task_owner",
                                         "Read the historical evidence on the SAMPLE original.")])
        if (intent and intent['state'] == 'claimed' and item['attempt'] == intent['claimed_generation']
                and item['state'] in ('running','needs_verification')):
            result['route'] = _route_public(intent)
            gen = intent['claimed_generation']
            result['claim'] = {'generation':gen,'worker':'DSH / YonCode one-shot',
                               'current':item['attempt']==gen and item['state']=='running'}
            attempt = con.execute("""SELECT id,provider_session_id,provider,status,started,finished,detail
                FROM attempts WHERE item_id=? AND generation=? AND provider='yoncode'
                ORDER BY started LIMIT 1""",(item['id'],gen)).fetchone()
            if attempt:
                detail = json.loads(attempt['detail'])
                # An attempt record is allocated before calling the provider.
                result['provider_attempt'] = {'request_id':attempt['id'],'session_id':attempt['provider_session_id'],
                    'provider':attempt['provider'],'ledger_status':attempt['status'],
                    'provider_status':detail.get('status'),'returncode':detail.get('returncode')}
            result['next_owner'] = ('yoncode_dispatcher' if result['claim']['current'] else 'reviewer')
            result['reasons'] = ([] if result['claim']['current'] else [
                _reason('claimed_intent_not_reusable','reviewer','Inspect the original result; this one-shot is never replayed.')])
            return result
        if intent and intent['state'] == 'queued' and item['attempt'] == intent['expected_generation']:
            result['route'] = _route_public(intent)
            result['reasons'] = self._one_shot_issues(con,task,item,intent)
            result['ready'] = not result['reasons']
            result['display_state'] = 'ready' if result['ready'] else 'blocked'
            result['next_owner'] = result['reasons'][0]['next_owner'] if result['reasons'] else 'yoncode_dispatcher'
            return result
        from dispatch_state import ordinary_admission
        return ordinary_admission(self,con,task,item,result)

    def get_provider_admission(self, item_id):
        with self.read_snapshot() as con:
            item = self.row(con,'items',item_id)
            return self._provider_admission(con,self.row(con,'tasks',item['task_id']),item)

    def _queue_provider_intent(self, *, request_key, item_id, provider, expected_generation,
                               workspace, queue_id, project_tag, authorization, objective, criteria,
                               authorization_expires=None, permission_mode='BYPASS_PERMISSIONS'):
        from runtime import TaskError, text
        if provider != 'yoncode':
            raise TaskError('Unsupported one-shot provider; this binding only supports YonCode, without fallback')
        if type(expected_generation) is not int or expected_generation < 0:
            raise TaskError('expected_generation must be the current nonnegative integer attempt')
        if permission_mode not in ('ASK','PLAN','BYPASS_PERMISSIONS'):
            raise TaskError('Unsupported YonCode permission mode')
        authorization_expires = 0 if authorization_expires is None else authorization_expires
        fields = tuple(text(value,name) for value,name in ((request_key,'request_key'),
                       (authorization,'authorization'),(objective,'objective'),(criteria,'criteria')))
        request_key,authorization,objective,criteria = fields
        if any(len(s)>limit for s,limit in zip(fields,(160,300,3000,1500))):
            raise TaskError('One-shot request exceeds the bounded authorization or scope length')
        with self.tx() as con:
            item = self.row(con,'items',item_id)
            task = self.row(con,'tasks',item['task_id'])
            self.row(con,'tasks',queue_id)
            args = dict(task_id=task['id'], item_id=item_id, provider=provider, expected_generation=expected_generation,
                        workspace=workspace,queue_id=queue_id,project_tag=project_tag,authorization=authorization,authorization_expires=authorization_expires,
                        objective=objective,criteria=criteria,permission_mode=permission_mode)
            bound = con.execute('SELECT * FROM provider_intents WHERE request_key=?',(request_key,)).fetchone()
            if bound:
                if any(bound[k]!=v for k,v in args.items()):
                    raise TaskError('One-shot request key was already bound to another request')
                result = self._provider_admission(con,task,item)
                # Same key returns the originally bound receipt even if a later
                # generation now owns the item.
                if not result['route'] or result['route'].get('id') != bound['id']:
                    return {'route':_route_public(bound),'item_id':item_id,'superseded_by_newer_intent':True}
                return result
            prior = con.execute("SELECT id FROM provider_intents WHERE item_id=? AND expected_generation=? AND state!='cancelled'",
                                (item_id,expected_generation)).fetchone()
            if prior:
                raise TaskError('This original and generation already have a one-shot; inspect its receipt')
            args['goal_revision'],args['plan_revision'] = _revisions(con,task['id'])
            issues = self._one_shot_issues(con,task,item,args)
            # Persist a valid request even while a known prerequisite, pause,
            # capacity limit or recorded wait prevents dispatch. Unknown effects,
            # active executions and terminal/obsolete originals are not replayed.
            fatal = {'generation_changed','revision_changed','unsupported_item','project_scope_changed','authorization_expired'}
            if (item['state'] not in ('pending','waiting','blocked') or
                    any(issue['code'] in fatal for issue in issues)):
                raise TaskError('One-shot not admitted: '+', '.join(i['code'] for i in issues))
            ident = str(uuid.uuid4())
            columns = ('id','request_key','state','created',*args.keys())
            con.execute(f"INSERT INTO provider_intents ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                        (ident,request_key,'queued',time.time(),*args.values()))
            self.event(con,task['id'],item_id,'one_shot_authorized',
                       {'intent_id':ident,'provider':provider,'expected_generation':expected_generation,'permission_mode':permission_mode})
            return self._provider_admission(con,task,item)

    def _cancel_provider_intent(self, item_id, request_key, queue_id):
        from runtime import TaskError
        with self.tx() as con:
            item = self.row(con,'items',item_id)
            task = self.row(con,'tasks',item['task_id'])
            intent = con.execute('SELECT * FROM provider_intents WHERE request_key=? AND item_id=? AND queue_id=?',
                                 (request_key,item_id,queue_id)).fetchone()
            if not intent or intent['state'] not in ('queued','cancelled'):
                raise TaskError('Only an exact, unclaimed one-shot can be cancelled within its bound scope')
            if intent['state'] == 'queued':
                con.execute("UPDATE provider_intents SET state='cancelled',decided_at=? WHERE id=?",(time.time(),intent['id']))
                self.event(con,task['id'],item_id,'one_shot_cancelled',{'intent_id':intent['id']})
            return _route_public(con.execute('SELECT * FROM provider_intents WHERE id=?',(intent['id'],)).fetchone())

    def _retire_stale_intents_locked(self, con, *, task_id=None, now=None):
        """Retire requests whose exact original contract is permanently stale or expired.

        A temporary pause, resource hold, policy/permission change or missing
        workspace is not permission to switch provider or cancel an authorized
        request. Claimed executions and their evidence are never touched.
        """
        now = time.time() if now is None else float(now)
        sql = "SELECT * FROM provider_intents WHERE state='queued'"
        args = ()
        if task_id is not None:
            sql += " AND task_id=?"
            args = (task_id,)
        for row in con.execute(sql, args).fetchall():
            intent = dict(row)
            item = self.row(con, 'items', intent['item_id'])
            stale = ('generation_changed' if item['attempt'] != intent['expected_generation'] else
                     'revision_changed' if (self._is_obsolete(con, item['id']) or
                         _revisions(con, item['task_id']) != (intent['goal_revision'], intent['plan_revision'])) else
                     'original_terminal' if item['state'] in ('completed', 'superseded') else
                     'authorization_expired' if (intent['authorization_expires'] and intent['authorization_expires'] <= now) else None)
            if not stale:
                continue
            if con.execute("UPDATE provider_intents SET state='cancelled',decided_at=?,route_gate=? WHERE id=? AND state='queued'",
                           (now, stale, intent['id'])).rowcount:
                self.event(con, item['task_id'], item['id'], 'one_shot_cancelled',
                           {'intent_id': intent['id'], 'reason': stale, 'source': 'stale_contract_reconcile'})

    def _claim_queued_provider_intent(self, route_scopes, permit_gates):
        """Only the existing DSH dispatcher invokes this atomic consume-and-claim."""
        with self.tx() as con:
            self.recover_locked(con)
            self._retire_stale_intents_locked(con)
            for ident,gate in permit_gates.items():
                con.execute("""UPDATE provider_intents SET route_gate=? WHERE id=? AND state='queued'
                               AND route_gate IS NOT ?""",(gate,ident,gate))
            if not provider_capacity.can_reserve(con):
                return None
            for route in con.execute("SELECT * FROM provider_intents WHERE state='queued' ORDER BY created,rowid").fetchall():
                if route['id'] not in permit_gates or permit_gates[route['id']] is not None:
                    continue
                scope = route_scopes.get(route['queue_id'])
                if not scope or (route['workspace'],route['project_tag']) != (scope['workspace'],scope.get('project_tag')):
                    continue  # Scope must still be current in the owning dispatcher.
                claim = self._claim_exact_one_shot_locked(con, route)
                if claim is not None:
                    return scope,claim
        return None

    def _claim_exact_one_shot_locked(self, con, route, *, prepared_output=None):
        """Native consume/lease/reservation shared by both existing owner paths."""
        item = self.row(con,'items',route['item_id'])
        task = self.row(con,'tasks',route['task_id'])
        result = self._provider_admission(con,task,item)
        if not result['ready'] or result['route']['id'] != route['id']:
            return None
        updated = con.execute("UPDATE provider_intents SET state='claiming' WHERE id=? AND state='queued'",(route['id'],))
        if updated.rowcount != 1:
            return None
        kwargs = {'prepared_output': prepared_output} if prepared_output is not None else {}
        claim = self._claim_locked(con,task['id'],'DSH / YonCode one-shot',300,
                                   item_key=item['key'],provider_intent_id=route['id'],**kwargs)
        if claim is None:
            con.execute("UPDATE provider_intents SET state='queued' WHERE id=? AND state='claiming'",(route['id'],))
            return None
        updated = con.execute("""UPDATE provider_intents SET state='claimed',decided_at=?,claimed_generation=?
                     WHERE id=? AND state='claiming'""",(time.time(),claim['attempt'],route['id']))
        if updated.rowcount != 1:
            from runtime import TaskError
            raise TaskError('Provider intent lost its atomic claim fence')
        provider_capacity.mark_managed_prelaunch(con,claim,"one_shot")
        self.event(con,task['id'],item['id'],'one_shot_claimed',
                   {'intent_id':route['id'],'provider':'yoncode','claimed_generation':claim['attempt']})
        claim['_one_shot_intent'] = self._worker_intent(route)
        return claim

    @staticmethod
    def _worker_intent(route):
        return {k:route[k] for k in (
            'id','request_key','item_id','provider','expected_generation','authorization',
            'authorization_expires','objective','criteria','workspace','project_tag','permission_mode'
        )}

    def _one_shot_attempt_guard(self, con, item, provider):
        intent = con.execute("""SELECT * FROM provider_intents WHERE item_id=? AND claimed_generation=?
                                AND state='claimed'""",(item['id'],item['attempt'])).fetchone()
        if not intent:
            return
        from runtime import TaskError
        if provider != intent['provider'] or item['worker'] != 'DSH / YonCode one-shot':
            raise TaskError('The exact claim is reserved for the authorized one-shot provider')
        if _revisions(con,item['task_id']) != (intent['goal_revision'],intent['plan_revision']):
            raise TaskError('The authorized goal or plan changed before the one-shot provider could start')
        task = self.row(con,'tasks',item['task_id'])
        if ((intent['authorization_expires'] and intent['authorization_expires'] <= time.time()) or task['paused']
                or self.row(con,'tasks',intent['queue_id'])['paused']
                or not _one_shot_supported(self, con, task, item, intent)
                or self._classification(con,task['id'])['project_tag'] != intent['project_tag']
                or self._classification(con,intent['queue_id'])['project_tag'] != intent['project_tag']
                or not self._original_step_available(con,item['id'])):
            raise TaskError('The one-shot pause, original scope, project scope or resource gate changed before provider start')
