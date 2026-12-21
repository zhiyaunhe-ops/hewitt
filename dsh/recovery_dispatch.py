"""Durable, generation-specific handoff to the existing DSH dispatcher."""
import hashlib
import json
from pathlib import Path
import time
import provider_capacity
from ledger_connections import read_snapshot
from provider_admission import _revisions
from uuid import uuid4

from runtime import TaskError, text


BOUND_COLUMNS = {
    'purpose': "TEXT NOT NULL DEFAULT 'legacy_plan'",
    'permission_mode': "TEXT NOT NULL DEFAULT 'PLAN'",
    'workspace': 'TEXT', 'project_tag': 'TEXT',
    'goal_revision': 'INTEGER', 'plan_revision': 'INTEGER',
    'objective': 'TEXT', 'criteria': 'TEXT', 'evidence': 'TEXT',
    'reviewed_checkpoint': 'TEXT', 'linked_plan': 'TEXT',
}
SUBMISSION_FIELDS = ('purpose', 'permission_mode', 'workspace', 'project_tag',
                     'objective', 'criteria', 'evidence')


def _pack(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise TaskError('Recovery evidence and checkpoint must be finite JSON data') from error


def _workspace(cfg):
    return str(Path(text(cfg.get('workspace'), 'workspace')).expanduser().resolve())


def registry(con):
    con.execute("""CREATE TABLE IF NOT EXISTS dsh_recovery_dispatch (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        item_id TEXT NOT NULL REFERENCES items(id),
        expected_attempt INTEGER NOT NULL,
        previous_request_id TEXT NOT NULL REFERENCES attempts(id),
        note TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('queued', 'claimed', 'rejected')),
        created_at REAL NOT NULL,
        decided_at REAL,
        generation INTEGER,
        session_id TEXT,
        error TEXT,
        revision INTEGER NOT NULL DEFAULT 0,
        UNIQUE(item_id, expected_attempt)
    )""")
    if 'revision' not in {row[1] for row in con.execute('PRAGMA table_info(dsh_recovery_dispatch)')}:
        con.execute('ALTER TABLE dsh_recovery_dispatch ADD COLUMN revision INTEGER NOT NULL DEFAULT 0')
    columns = {row[1] for row in con.execute('PRAGMA table_info(dsh_recovery_dispatch)')}
    for name, definition in BOUND_COLUMNS.items():
        if name not in columns:
            con.execute(f'ALTER TABLE dsh_recovery_dispatch ADD COLUMN {name} {definition}')
    con.execute('''CREATE TABLE IF NOT EXISTS dsh_recovery_request_history (
        request_id TEXT NOT NULL, revision INTEGER NOT NULL, snapshot TEXT NOT NULL,
        replaced_at REAL NOT NULL, PRIMARY KEY(request_id,revision))''')


def _public(row):
    # A review request is visible to its caller, never a copy of the executor lease.
    row = dict(row)
    return {k: row[k] for k in ('id', 'item_id', 'expected_attempt',
            'previous_request_id', 'state', 'generation', 'session_id', 'error')} | {
        'purpose': row.get('purpose', 'legacy_plan'),
        'permission_mode': row.get('permission_mode', 'PLAN'),
        'revision': row.get('revision', 0),
        'objective': row.get('objective'), 'criteria': row.get('criteria'), 'note': row.get('note'),
    }


def status(store, item_id):
    with store.read_snapshot() as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_recovery_dispatch'").fetchone():
            return None
        row = con.execute("""SELECT * FROM dsh_recovery_dispatch WHERE item_id=?
            ORDER BY expected_attempt DESC LIMIT 1""", (item_id,)).fetchone()
        return _public(row) if row else None


def _review_attempt(store, con, current, expected_attempt):
    attempt = store._resume_previous_attempt(con, current, expected_attempt)
    if store._is_obsolete(con, current['id']):
        raise TaskError('Input or plan replaced this item; follow the current plan instead of resuming it')
    if attempt['provider'] != 'yoncode':
        raise TaskError('This DSH review requires a YonCode executor receipt')
    return attempt


def _submission(store, cfg, purpose, objective, criteria, evidence, item_id,
                expected_attempt, request_id):
    if purpose == 'legacy_plan':
        if cfg is not None or any(value is not None for value in (objective, criteria, evidence)):
            raise TaskError('An explicit recovery scope requires purpose verify or continue')
        return dict(purpose=purpose, permission_mode='PLAN', workspace=None,
                    project_tag=None, objective=None, criteria=None, evidence=None)
    if purpose not in ('verify', 'continue') or not isinstance(cfg, dict):
        raise TaskError('Recovery purpose must be verify or continue with the existing DSH scope')
    from execution_policy import execution_permission
    if purpose == 'continue':
        objective, criteria = text(objective, 'objective'), text(criteria, 'criteria')
        proof = store.validate_evidence(evidence)
        if (proof.get('item_id') != item_id or type(proof.get('generation')) is not int
                or proof['generation'] != expected_attempt or proof.get('request_id') != request_id):
            raise TaskError('Continuation evidence must match this original item, generation and request_id')
        evidence = _pack(proof)
    else:
        if evidence is not None:
            raise TaskError('Verification does not accept a continuation verdict; use purpose continue after review')
        objective = text(objective, 'objective') if objective is not None else (
            "Read the original object's current state and reconcile its saved checkpoint without writing.")
        criteria = text(criteria, 'criteria') if criteria is not None else (
            'Return observed facts and exact evidence for this original, distinguishing known and unknown effects.')
    return dict(purpose=purpose, permission_mode=execution_permission(cfg),
                workspace=_workspace(cfg), project_tag=cfg.get('project_tag'),
                objective=objective, criteria=criteria, evidence=evidence)


def _same_submission(prior, submitted, request_id, note):
    if prior['previous_request_id'] != request_id or any(
            prior[name] != submitted[name] for name in SUBMISSION_FIELDS) or (
            submitted['purpose'] != 'legacy_plan' and prior['note'] != note):
        raise TaskError('This generation already has a different recovery request; existing authority cannot be upgraded')


def _linked_plan(con, item_id):
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_item_plans'").fetchone():
        row = con.execute('SELECT plan_id FROM dsh_item_plans WHERE item_id=?', (item_id,)).fetchone()
        if row:
            return {'task_id': row['plan_id'], 'revisions': _revisions(con, row['plan_id'])}
    return None


def _live_route(store, con, cfg, item_id):
    """Read the owning binding and route registry without registering or changing them."""
    from routing import (exact_supervisor_route, read_live_binding,
                         supervisor_configures, supervisor_registered)
    try:
        live = read_live_binding(store, cfg)
    except (OSError, ValueError, TypeError) as error:
        raise TaskError('recovery_route_unavailable: cannot read the existing DSH binding: ' + str(error)) from error
    queue = cfg.get('queue')
    if cfg.get('_supervisor_route') or supervisor_registered(con, queue) or (
            queue != live.get('queue') and supervisor_configures(live, queue)):
        try:
            route = exact_supervisor_route(con, store, live, queue, reviewed_item_id=item_id)
        except (ValueError, KeyError, TypeError) as error:
            raise TaskError('recovery_route_changed: ' + str(error)) from error
        return route['workspace'], route.get('project_tag')
    if queue == live.get('queue'):
        return _workspace(live), store._classification(con, live['queue'])['project_tag']
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_workspace_queues'").fetchone():
        row = con.execute('SELECT workspace,project_tag FROM dsh_workspace_queues WHERE queue=?',
                          (cfg.get('queue'),)).fetchone()
        if row:
            return str(Path(row['workspace']).resolve()), row['project_tag'] or None
    raise TaskError('recovery_route_unavailable: the original workspace queue is no longer registered')


def _check_binding(store, con, cfg, request, current):
    if request['purpose'] == 'legacy_plan':
        return
    from execution_policy import execution_permission
    if (cfg.get('queue') != request['task_id'] or _workspace(cfg) != request['workspace']
            or cfg.get('project_tag') != request['project_tag']
            or store._classification(con, current['task_id'])['project_tag'] != request['project_tag']):
        raise TaskError('recovery_route_changed: the original workspace/project binding changed')
    if _live_route(store, con, cfg, current['id']) != (request['workspace'], request['project_tag']):
        raise TaskError('recovery_route_changed: the current owning binding points to another workspace/project')
    if execution_permission(cfg) != request['permission_mode']:
        raise TaskError('execution_policy_changed: the recorded recovery policy differs from the current binding')
    if (_revisions(con, current['task_id']) != (request['goal_revision'], request['plan_revision'])
            or store._is_obsolete(con, current['id'])):
        raise TaskError('Recovery goal or plan revision changed; review the original again')
    if _pack(_linked_plan(con, current['id'])) != request['linked_plan']:
        raise TaskError('Recovery linked working plan changed; review the original again')
    checkpoint = current['checkpoint']
    if isinstance(checkpoint, str):
        checkpoint = json.loads(checkpoint)
    if _pack(checkpoint) != request['reviewed_checkpoint']:
        raise TaskError('Reviewed checkpoint changed; reconcile the current original before dispatch')


def _fingerprint(request):
    names = ('id', 'task_id', 'item_id', 'expected_attempt', 'previous_request_id', 'note',
             'revision', *BOUND_COLUMNS)
    return hashlib.sha256(_pack({name: request[name] for name in names}).encode('utf-8')).hexdigest()


def _metadata(request):
    return {
        'id': request['id'], 'previous_request_id': request['previous_request_id'],
        'previous_generation': request['expected_attempt'], 'purpose': request['purpose'],
        'mode': request['permission_mode'], 'objective': request['objective'], 'note': request['note'],
        'criteria': request['criteria'],
        'evidence': json.loads(request['evidence']) if request['evidence'] is not None else None,
        'reviewed_checkpoint_sha256': (hashlib.sha256(request['reviewed_checkpoint'].encode('utf-8')).hexdigest()
                                       if request['reviewed_checkpoint'] is not None else None),
        'request_fingerprint': _fingerprint(request),
    }


def _insert_request(store, con, task_id, item_id, generation, previous_id, note, contract, *, routine_original=None):
    request_id = str(uuid4())
    fields = ('id', 'task_id', 'item_id', 'expected_attempt', 'previous_request_id',
              'note', 'state', 'created_at', *contract)
    con.execute(f"INSERT INTO dsh_recovery_dispatch ({','.join(fields)}) "
                f"VALUES ({','.join('?' for _ in fields)})",
                (request_id, task_id, item_id, generation, previous_id, note,
                 'queued', time.time(), *contract.values()))
    store.event(con, task_id, item_id, 'dsh_recovery_queued',
                {'request_id': request_id, 'expected_attempt': generation,
                 'purpose': contract['purpose'], 'permission_mode': contract['permission_mode'],
                 **({'route': 'L1', 'source_return': routine_original} if routine_original else {})})
    return request_id


def queue_hud_command(store, con, binding, job, answer):
    """Consume a current human handoff in the same transaction as its original dispatch."""
    from routing import read_live_binding
    cfg = read_live_binding(store, {'_binding_file': str(binding.resolve())})
    task, ident, generation = job['task_id'], job['item_id'], job['generation']
    item = store.row(con, 'items', ident)
    checkpoint = json.loads(item['checkpoint'])
    waking = item['state'] in ('waiting', 'blocked')
    if waking:
        # A human wait can be recorded one generation after the last SDK turn.
        previous = con.execute('''SELECT * FROM attempts WHERE task_id=? AND item_id=?
            ORDER BY generation DESC, started DESC LIMIT 1''', (task, ident)).fetchone()
        if not previous or previous['provider'] != 'yoncode' or item['kind'] != 'manual':
            raise TaskError('原项没有可续接的 YonCode 会话。')
    else:
        previous = _review_attempt(store, con, item, generation)
    session = previous['provider_session_id']
    if (not session or session != checkpoint.get('yoncode_session')
            or checkpoint.get('request_id', previous['id']) != previous['id']
            or previous['status'] == 'running'):
        raise TaskError('原会话缺失、仍在执行或已变更，指令未发送。')
    scope = dict(cfg, queue=task, _binding_file=str(binding.resolve()))
    workspace, tag = _live_route(store, con, scope, ident)
    scope.update(workspace=workspace, project_tag=tag)
    registry(con)
    if con.execute("SELECT 1 FROM dsh_recovery_dispatch WHERE item_id=? AND expected_attempt=?",
                   (ident, generation)).fetchone():
        raise TaskError('原项已有派工记录，请刷新查看，未重复发送。')
    if waking:
        # Normal claims resume checkpoint.yoncode_session and consume the wake note.
        store._wake_locked(con, ident, 'HUD 用户直接指令（先核对原操作结果，勿重复写入）：' + answer)
        return job['id']
    from execution_policy import execution_permission
    contract = dict(purpose='hud_command', permission_mode=execution_permission(scope),
                    workspace=workspace, project_tag=tag,
                    goal_revision=job['goal_revision'], plan_revision=job['plan_revision'],
                    objective=answer, criteria=None, evidence=None,
                    reviewed_checkpoint=_pack(checkpoint), linked_plan=_pack(_linked_plan(con, ident)))
    _check_binding(store, con, scope, dict(contract, task_id=task), item)
    return _insert_request(store, con, task, ident, generation, previous['id'],
                           'HUD 用户指令：继续原会话', contract)


def schedule_memory_retry(store, con, item, attempt):
    """The resident writer has already proven this exact launch never invoked."""
    from ledger_normal_attempt import MEMORY_ADMISSION_DEFERRED

    task_id, item_id, generation = item['task_id'], item['id'], item['attempt']
    if store._is_obsolete(con, item_id):
        return None
    if attempt['launch_route'] == 'recovery':
        source = store._held_recovery_request(con, attempt)
        if (not source or source['purpose'] not in ('verify', 'hud_command')
                or source['task_id'] != task_id
                or source['reviewed_checkpoint'] != _pack(item['checkpoint'])
                or (source['goal_revision'], source['plan_revision']) != _revisions(con, task_id)
                or source['linked_plan'] != _pack(_linked_plan(con, item_id))
                or con.execute("""SELECT 1 FROM dsh_recovery_dispatch
                    WHERE item_id=? AND expected_attempt=?""", (item_id, generation)).fetchone()):
            return None
    else:
        # Only an ordinary original with no possibly invoked unaccounted earlier
        # generation can go back to ordinary pending. Earlier generations proven
        # either memory-deferred prelaunch OR cleanly terminal/resolved are accounted.
        source = None
        past = con.execute("""SELECT COUNT(DISTINCT a.generation) FROM attempts a
            WHERE a.item_id=? AND a.generation BETWEEN 1 AND ?
              AND NOT EXISTS (SELECT 1 FROM attempts other
                  WHERE other.item_id=a.item_id AND other.generation=a.generation AND other.id<>a.id)
              AND (
                  (a.provider='yoncode'
                   AND EXISTS (SELECT 1 FROM provider_managed_prelaunch m
                               WHERE m.item_id=a.item_id AND m.generation=a.generation
                                 AND m.claim_token=a.claim_token AND m.route='normal')
                   AND EXISTS (SELECT 1 FROM provider_slots s
                               WHERE s.request_id=a.id AND s.state='released')
                   AND EXISTS (SELECT 1 FROM provider_execution_identity e
                               WHERE e.request_id=a.id AND e.invocation_possible=0
                                 AND e.conflict=0 AND e.process_id IS NULL AND e.session_id IS NULL)
                   AND a.provider_session_id IS NULL
                   AND json_extract(a.detail,'$.prelaunch_reason')=?
                   AND json_type(a.detail,'$.provider_invoked')='false'
                   AND json_extract(a.detail,'$.launch_stage')='prelaunch_no_invoke'
                   AND json_extract(a.detail,'$.status')='not_started')
                  OR (a.status IN ('finished','failed','abandoned')
                      AND json_extract(a.detail,'$.status') IN ('finished','failed','not_started'))
              )
            """, (item_id, generation - 1, MEMORY_ADMISSION_DEFERRED)).fetchone()[0]
        if past != generation - 1:
            return None

    retry = store._reserve_recovery_backoff(con, item_id)
    if retry is None:
        store.event(con, task_id, item_id, 'dsh_memory_retry_exhausted',
                    {'request_id': attempt['id'], 'generation': generation})
        return None

    if source:
        intent_id = _insert_request(store, con, task_id, item_id, generation, attempt['id'],
                                    source['note'], {key: source[key] for key in BOUND_COLUMNS})
        retry.update(purpose=source['purpose'], recovery_request_id=intent_id)
    else:
        con.execute("UPDATE items SET state='pending',worker=NULL WHERE id=?", (item_id,))
        retry['purpose'] = 'ordinary'
    store.event(con, task_id, item_id, 'dsh_memory_retry_scheduled',
                {'request_id': attempt['id'], 'generation': generation, **retry})
    return retry


def retire_stale_recovery_dispatches(store):
    """Reject queued recovery rows whose target original is terminal, obsolete, or advanced."""
    now = time.time()
    retired = 0
    with store.tx() as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_recovery_dispatch'").fetchone():
            return 0
        rows = con.execute("""SELECT r.id, r.task_id, r.item_id, r.expected_attempt, i.state AS item_state,
                i.attempt AS current_attempt,
                EXISTS (SELECT 1 FROM item_versions v WHERE v.item_id=i.id AND v.obsolete=1) AS obsolete
            FROM dsh_recovery_dispatch r
            LEFT JOIN items i ON i.id=r.item_id
            WHERE r.state='queued' AND (
                i.id IS NULL OR i.state IN ('completed','superseded')
                OR i.attempt!=r.expected_attempt
                OR EXISTS (SELECT 1 FROM item_versions v WHERE v.item_id=i.id AND v.obsolete=1)
            )""").fetchall()
        for row in rows:
            reason = ('item_missing' if row['item_state'] is None else
                      'item_obsolete' if row['obsolete'] else
                      'item_' + row['item_state'] if row['item_state'] in ('completed', 'superseded') else
                      'generation_advanced')
            updated = con.execute("""UPDATE dsh_recovery_dispatch SET state='rejected', decided_at=?,
                error=? WHERE id=? AND state='queued'""", (now, 'stale_original:' + reason, row['id'])).rowcount
            if updated:
                retired += 1
                store.event(con, row['task_id'], row['item_id'], 'dsh_recovery_retired_stale',
                            {'request_id': row['id'], 'reason': reason,
                             'expected_attempt': row['expected_attempt'], 'current_attempt': row['current_attempt']})
    return retired


def _check_review_witness(store, con, cfg, attempt, witness, objective):
    """Recheck the exact grant and the performed read inside the queue transaction."""
    from sample_return_wake import owned_return
    from routing import read_live_binding
    from workspace_return_review import authorized_members
    from planning import latest_review

    original, target, ref = witness
    live = read_live_binding(store, cfg)
    route = live.get('sample_return_wake', {})
    item_id = attempt['item_id']
    if (route.get('target_id') != target or route != cfg.get('sample_return_wake')
            or item_id in route.get('external_item_ids', ())
            or not authorized_members(live, target, [original])
            or original['request_id'] != attempt['id'] or original['item_id'] != item_id
            or original['task_id'] != attempt['task_id'] or original['generation'] != attempt['generation']
            or owned_return(con, original) or not store._original_step_available(con, item_id)
            or json.loads(store.row(con, 'items', item_id)['checkpoint']).get('reuse_only')):
        raise TaskError('Verification original changed, held or outside live grant')
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_member_reviews'").fetchone():
        review = latest_review(con, item_id)
        if review and review['decision'] == 'accept':
            raise TaskError('Original already accepted')
    if not con.execute("""SELECT 1 FROM attempt_evidence WHERE id=? AND task_id=? AND item_id=?
            AND attempt=? AND session_id=? AND trace_status='captured' AND tool_call_count>0""",
            (ref, attempt['task_id'], item_id, attempt['generation'], attempt['provider_session_id'])).fetchone():
        raise TaskError('Missing exact verification evidence')
    if con.execute("""SELECT 1 FROM dsh_recovery_dispatch WHERE item_id=? AND generation=?
            AND purpose='verify' AND objective=?""", (item_id, attempt['generation'], objective)).fetchone():
        raise TaskError('Repeated verification requires a different check')


def enqueue(store, task_id, item_id, expected_attempt, note, *, cfg=None,
            purpose='legacy_plan', objective=None, criteria=None, evidence=None,
            expected_request_id=None, replace_request_id=None, expected_request_revision=None,
            technical_return=None, review_witness=None, routine_original=None, idle_original=None,
            yoncode_decision=None, interruption_kind=None, screen_decision=None):
    """Explicitly submit or recheck a rejected review without claiming its item."""
    if type(expected_attempt) is not int or expected_attempt < 1:
        raise TaskError('expected_attempt must be a positive integer from the inspected item')
    note = text(note, 'note')
    replacing = replace_request_id is not None or expected_request_revision is not None
    if replacing:
        replace_request_id = text(replace_request_id, 'replace_request_id')
        if type(expected_request_revision) is not int or expected_request_revision < 0:
            raise TaskError('expected_request_revision must be the inspected nonnegative request revision')
    if purpose == 'continue':
        expected_request_id = text(expected_request_id, 'expected_request_id')
    elif expected_request_id is not None:
        expected_request_id = text(expected_request_id, 'expected_request_id')
    with store.tx() as con:
        registry(con)
        current = store.row(con, 'items', item_id)
        if current['task_id'] != task_id:
            raise TaskError('Recovery item is not in this DSH queue')
        from business_acceptance import readback_only
        if purpose != "verify" and readback_only(con, current):
            raise TaskError("Corrected acceptance requires review resume (readback only)")
        prior = con.execute("""SELECT * FROM dsh_recovery_dispatch
            WHERE item_id=? AND expected_attempt=?""", (item_id, expected_attempt)).fetchone()
        prior = dict(prior) if prior else None
        if replacing and (prior is None or prior['id'] != replace_request_id
                          or prior['revision'] != expected_request_revision or prior['state'] != 'rejected'):
            raise TaskError('Replacement requires the exact rejected recovery request id and revision')
        request_id = (expected_request_id or prior['previous_request_id']) if prior else expected_request_id
        if prior:
            submitted = _submission(store, cfg, purpose, objective, criteria, evidence,
                                    item_id, expected_attempt, request_id)
            if not replacing:
                _same_submission(prior, submitted, request_id, note)
        if prior and prior['state'] != 'rejected':
            return _public(prior)  # queued and claimed requests are always idempotent
        attempt = _review_attempt(store, con, current, expected_attempt)
        if expected_request_id is not None and expected_request_id != attempt['id']:
            raise TaskError('expected_request_id does not match the current generation provider request')
        if prior and prior['previous_request_id'] != attempt['id']:
            raise TaskError('The reviewed provider attempt changed; inspect it again')
        submitted = _submission(store, cfg, purpose, objective, criteria, evidence,
                                item_id, expected_attempt, attempt['id'])
        goal_revision, plan_revision = _revisions(con, task_id)
        contract = {**submitted, 'goal_revision': goal_revision, 'plan_revision': plan_revision,
                    'reviewed_checkpoint': _pack(json.loads(current['checkpoint'])),
                    'linked_plan': _pack(_linked_plan(con, item_id))}
        if prior and not replacing:
            # Rejected intents can be retried with unchanged evidence and scope;
            # a new observation must not silently replace the old reviewed one.
            _same_submission(prior, submitted, attempt['id'], note)
            if purpose != 'legacy_plan' and any(prior[k] != contract[k] for k in (
                    'goal_revision', 'plan_revision', 'reviewed_checkpoint', 'linked_plan')):
                raise TaskError('Rejected recovery observation changed; inspect the original request')
        _check_binding(store, con, cfg, {**contract, 'task_id': task_id}, current)
    inspection, _ = store._review_execution(attempt, purpose)

    with store.tx() as con:
        latest = con.execute("""SELECT * FROM dsh_recovery_dispatch
            WHERE item_id=? AND expected_attempt=?""", (item_id, expected_attempt)).fetchone()
        if replacing and (latest is None or dict(latest) != prior):
            raise TaskError('Recovery request changed; inspect it before replacing the rejected revision')
        if not replacing and latest and (latest['state'] != 'rejected' or prior is None):
            _same_submission(dict(latest), submitted, attempt['id'], note)
            return _public(latest)
        if screen_decision is not None:
            import screen_dispatch
            original, data = screen_decision
            if (replacing or purpose not in ("verify","continue") or original["request_id"]!=attempt["id"]
                    or original["item_id"]!=item_id or original["task_id"]!=task_id
                    or original!=screen_dispatch.validate(store,con,cfg,data,prior)):
                raise TaskError("YonCode screen order lost its source or owner")
        if interruption_kind is not None:
            from review_gaps import check_gap, NOTE, OBJECTIVE, CRITERIA
            if (interruption_kind not in ("memory", "interrupted") or prior or replacing
                    or purpose != "verify" or expected_request_id != attempt["id"]
                    or (note, objective, criteria) != (NOTE, OBJECTIVE, CRITERIA)):
                raise TaskError("Interrupted original requires an exact read-only verification")
            check_gap(store, con, cfg, attempt, interruption_kind)
        if idle_original is not None:
            from idle_review import eligible, available
            from routing import read_live_binding
            if (purpose != 'verify' or prior or replacing or idle_original['request_id'] != attempt['id']
                    or idle_original['item_id'] != item_id or idle_original['task_id'] != task_id
                    or not eligible(store, con, cfg, idle_original)
                    or not available(store, con, read_live_binding(store, cfg))):
                raise TaskError('Idle review lost its original or spare capacity')
        if yoncode_decision is not None:
            from yoncode_verdict import snapshot
            original, before = yoncode_decision
            if (purpose != 'continue' or prior or replacing or original["request_id"] != attempt["id"]
                    or snapshot(store, con, cfg, original) != before):
                raise TaskError('YonCode continuation original changed')
        if technical_return is not None:
            from technical_returns import check_original
            if purpose != 'verify' or prior or technical_return['request_id'] != attempt['id']:
                raise TaskError('Technical recovery cannot replace a reviewed request')
            check_original(store, con, technical_return)
        if review_witness is not None:
            if purpose != 'verify' or prior or replacing or technical_return is not None:
                raise TaskError('Bound reviews can only request a fresh verification')
            _check_review_witness(store, con, cfg, attempt, review_witness, submitted['objective'])
        if routine_original is not None:
            from routine_continuation import decision
            if (purpose != 'continue' or prior or replacing
                    or routine_original['request_id'] != attempt['id']
                    or routine_original['item_id'] != item_id or routine_original['task_id'] != task_id
                    or routine_original['generation'] != expected_attempt):
                raise TaskError('Routine continuation is not the current original')
            authorized = decision(store, con, cfg, routine_original)
            if not authorized or _pack(authorized) != _pack(dict(objective=objective, criteria=criteria, evidence=evidence)):
                raise TaskError('Routine condition changed; require supervisor review')
        if prior and (latest is None or dict(latest) != prior):
            raise TaskError('Recovery request changed; inspect it before resubmitting')
        current = store.row(con, 'items', item_id)
        if current['task_id'] != task_id:
            raise TaskError('Recovery item is not in this DSH queue')
        if _review_attempt(store, con, current, expected_attempt) != attempt:
            raise TaskError('Recovery observation is stale; inspect the current attempt again')
        store._assert_recovery_chain_current(con, inspection)
        _check_binding(store, con, cfg, {**contract, 'task_id': task_id}, current)
        if prior:
            # Reuse this generation's intent, but fence consumers that observed
            # an earlier submission before it was rejected and explicitly retried.
            if replacing:
                con.execute('INSERT INTO dsh_recovery_request_history VALUES(?,?,?,?)',
                            (prior['id'], prior['revision'], _pack(prior), time.time()))
                updated = con.execute(f"""UPDATE dsh_recovery_dispatch SET state='queued',
                    note=?,decided_at=NULL,generation=NULL,session_id=NULL,error=NULL,revision=revision+1,
                    {','.join(name+'=?' for name in contract)}
                    WHERE id=? AND state='rejected' AND revision=?""",
                    (note, *contract.values(), prior['id'], prior['revision']))
            else:
                updated = con.execute("""UPDATE dsh_recovery_dispatch SET state='queued',
                note=?,decided_at=NULL,generation=NULL,session_id=NULL,error=NULL,revision=revision+1
                WHERE id=? AND state='rejected' AND revision=?""",
                (note, prior['id'], prior['revision']))
            if updated.rowcount != 1:
                raise TaskError('Recovery request changed; inspect it before resubmitting')
            store.event(con, task_id, item_id, 'dsh_recovery_replaced' if replacing else 'dsh_recovery_requeued',
                        {'request_id': prior['id'], 'expected_attempt': expected_attempt,
                         'previous_request_id': attempt['id'], 'revision': prior['revision'] + 1,
                         'previous_error': prior['error']})
            if screen_decision is not None:
                screen_dispatch.record(store,con,original,data,prior["id"],note,objective)
            return _public(con.execute('SELECT * FROM dsh_recovery_dispatch WHERE id=?',
                                       (prior['id'],)).fetchone())
        request_id = _insert_request(store, con, task_id, item_id, expected_attempt, attempt['id'], note, contract,
                                     routine_original=routine_original)
        if screen_decision is not None:
            screen_dispatch.record(store,con,original,data,request_id,note,objective)
        if idle_original is not None:
            store.event(con, task_id, item_id, 'yoncode_review_bound',
                        dict(source_return=idle_original, review_id=request_id))
        if yoncode_decision is not None:
            from receipt_disposition import ACTION, classify
            label = classify(con, original, {}, None)
            if not label or label.get("queue_request") != request_id:
                raise TaskError("YonCode continuation did not bind the original")
            store.event(con,task_id,item_id,ACTION,dict(label,source_return=original,
                        reviewer="yoncode",note=note,next_action=objective))
        return _public(con.execute('SELECT * FROM dsh_recovery_dispatch WHERE id=?',
                                   (request_id,)).fetchone())


def temporarily_held(store, con, request):
    item = store.row(con, 'items', request['item_id'])
    if (item['state'] != 'needs_verification' or item['attempt'] != request['expected_attempt']
            or store._is_obsolete(con, item['id'])):
        return False
    done = {row[0] for row in con.execute(
        "SELECT id FROM items WHERE task_id=? AND state='completed'", (item['task_id'],))}
    # Preserve explicit review's existing pause rejection. Only a host-owned
    # delayed retry waits out a pause without losing its original intent.
    paused_retry = store.row(con, 'tasks', item['task_id'])['paused'] and con.execute(
        """SELECT 1 FROM events WHERE item_id=? AND action='dsh_memory_retry_scheduled'
           AND json_extract(data,'$.recovery_request_id')=?""", (item['id'], request['id'])).fetchone()
    return (bool(paused_retry) or not set(json.loads(item['deps'])) <= done
            or not store._original_step_available(con, item['id'])
            or not store._recovery_ready(con, item['id'])
            or store._supervision_dispatch_hold(con, item))


def next_request(store, cfg, *, ready_only=False, resident_scope=False):
    with store.read_snapshot() as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_recovery_dispatch'").fetchone():
            return None
        for row in con.execute("""SELECT r.* FROM dsh_recovery_dispatch r
                WHERE r.task_id=? AND r.state='queued' ORDER BY r.rowid""", (cfg['queue'],)):
            if ready_only:
                # One original waiting on a writer, a timer or an older lease
                # cannot mask another original's ready recovery in this queue.
                if (resident_scope and 'supervisor_item_ids' in cfg
                        and row['item_id'] not in cfg['supervisor_item_ids']):
                    continue
                if temporarily_held(store, con, row):
                    continue
                prev = con.execute('SELECT status FROM attempts WHERE id=?',
                                   (row['previous_request_id'],)).fetchone()
                if prev and prev['status'] == 'running':
                    continue
            return dict(row)
        return None


def recovery_admission(store, cfg, request, eligible):
    def accept_claim(con, claimed, previous, run):
        latest = con.execute('SELECT * FROM dsh_recovery_dispatch WHERE id=?',
                             (request['id'],)).fetchone()
        if latest is None or dict(latest) != request:
            raise TaskError('This recovery request changed before its dispatcher decision')
        if previous['id'] != request['previous_request_id']:
            raise TaskError('The reviewed provider attempt changed; inspect it again')
        _check_binding(store, con, cfg, request, claimed)
        if not eligible(con, claimed):
            raise TaskError('DSH admission requires a live delivery that is not evidence-only')
        updated = con.execute("""UPDATE dsh_recovery_dispatch SET state='claimed',
            decided_at=?,generation=?,session_id=? WHERE id=? AND state='queued' AND revision=?""",
            (time.time(), claimed['attempt'], claimed['session_id'], request['id'], request['revision']))
        if updated.rowcount != 1:
            raise TaskError('This recovery request already has a dispatcher decision')
        provider_capacity.mark_managed_prelaunch(con,claimed,"recovery")
        store.event(con, claimed['task_id'], claimed['id'], 'dsh_recovery_claimed',
                    {'request_id': request['id'], 'actual_generation': claimed['attempt'],
                     'session_id': claimed['session_id'], 'purpose': request['purpose'],
                     'mode': request['permission_mode'],
                     'revision': request['revision']})

    return accept_claim


def claim_requested(store, cfg, *, eligible, snapshot_only=False):
    """Consume one request in the same transaction as its held-resource lease."""
    request = next_request(store, cfg, ready_only=True)
    if request is None:
        return None
    accept_claim = recovery_admission(store, cfg, request, eligible)
    try:
        claim = store._resume_item(
            request['item_id'], 'DSH / YonCode', request['note'], request['expected_attempt'],
            session_id=str(uuid4()), accept_claim=accept_claim, review_purpose=request['purpose'],
        )
    except ValueError as error:
        if provider_capacity.is_capacity_error(error) or str(error) in (
                'Item dependencies are not completed',
                'Another item still holds a required resource',
                'Item recovery backoff has not elapsed'):
            # Conditions may change between preflight and the atomic claim.
            # Preserve the request and continue scanning independent candidates.
            return None
        with store.tx() as con:
            reject_request(store, con, request, error)
        return None
    # Metadata on the in-process dispatch packet cannot come from an item payload
    # or an arbitrary checkpoint. The business checkpoint itself stays intact.
    claim['_dsh_recovery_request'] = _metadata(request)
    return claim


def reject_request(store, con, request, error):
    rejected = con.execute("""UPDATE dsh_recovery_dispatch SET state='rejected',
        decided_at=?,error=? WHERE id=? AND state='queued' AND revision=?""",
        (time.time(), str(error), request['id'], request['revision']))
    if rejected.rowcount:
        store.event(con, request['task_id'], request['item_id'], 'dsh_recovery_rejected',
                    {'request_id': request['id'], 'error': str(error),
                     'revision': request['revision']})


def _launch_observation(store, con, cfg, item):
    metadata = item.get('_dsh_recovery_request') or {}
    row = con.execute('SELECT * FROM dsh_recovery_dispatch WHERE id=?',
                      (metadata.get('id'),)).fetchone()
    if row is None:
        raise TaskError('Recovery launch has no durable dispatcher request')
    request = dict(row)
    current = store.owned(con, item['id'], item.get('claim_token'))
    if (request['state'] != 'claimed' or request['item_id'] != item['id']
            or request['generation'] != current['attempt']
            or request['session_id'] != current.get('session_id')
            or _pack(_metadata(request)) != _pack(metadata)):
        raise TaskError('Recovery launch does not match the exact claimed request and generation')
    _check_binding(store, con, cfg, request, current)
    if _pack(item.get('checkpoint')) != _pack(json.loads(current['checkpoint'])):
        raise TaskError('Recovery launch packet checkpoint differs from the reviewed original')
    if store.row(con, 'tasks', current['task_id'])['paused'] or store._is_obsolete(con, current['id']):
        raise TaskError('Task is paused or obsolete; recovery cannot start its provider')
    if not store._original_step_available(con, current['id']):
        raise TaskError('This original already has an unresolved execution or revision')
    previous = con.execute('SELECT * FROM attempts WHERE id=?',
                           (request['previous_request_id'],)).fetchone()
    if previous is None:
        raise TaskError('Recovery launch lost its previous provider evidence')
    return request, dict(previous)


def validate_launch(store, cfg, item, invocation=None):
    """Validate preflight, or atomically authorize and record one provider invocation."""
    # This worker already owns a lease. Give its reads the same lock budget as
    # the launch transaction, not the scheduler's short discovery timeout.
    # Wait before opening the snapshot; never hold it across artifact inspection.
    with read_snapshot(store.db, timeout=15) as con:
        request, previous = _launch_observation(store, con, cfg, item)
    inspection, _ = store._review_execution(previous, request['purpose'])
    resident = cfg.get('_resident_owner')
    owner = resident.normal if resident is not None else None
    if invocation is not None and owner is not None and owner.handles(cfg):
        owner.invoke_recovery(item, request, previous, inspection, invocation)
    else:
        transaction = store.tx() if invocation is not None else read_snapshot(store.db, timeout=15)
        with transaction as con:
            check_launch_locked(store, con, cfg, item, request, previous, inspection, invocation)
    return item['_dsh_recovery_request']


def check_launch_locked(store, con, cfg, item, request, previous, inspection, invocation):
    current_request, current_previous = _launch_observation(store, con, cfg, item)
    if current_request != request or current_previous != previous:
        raise TaskError('Recovery launch observation is stale; inspect the current request again')
    store._assert_recovery_chain_current(con, inspection)
    if invocation is not None:
        if (invocation.get('item_id') != item['id']
                or invocation.get('generation') != current_request['generation']
                or invocation.get('launch_stage') != 'invoke_committed'
                or invocation.get('provider_invoked') is not True):
            raise TaskError('Invocation intent does not match the current recovery handoff')
        store._attempt_event_locked(con, invocation['request_id'], invocation)
