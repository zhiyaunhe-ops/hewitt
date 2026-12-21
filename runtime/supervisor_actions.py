"""Apply typed supervisor decisions to their exact original in one transaction.

This module is a host API, not a model tool.  The caller supplies the permitted
task IDs and execution configuration.  Models supply observations and a typed
decision; they cannot supply a wider route, a replacement goal, or SQL.
"""
import json
from pathlib import Path
import time

import provider_capacity
from xlsx_range import retry_hold


def _bad(message):
    from runtime import TaskError
    raise TaskError(message)


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        _bad(name + ' must be nonempty text')
    return value.strip()


def _pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _decision(handoff_id, decision):
    if not isinstance(decision, dict) or type(decision.get('version')) is not int or decision['version'] != 1:
        _bad('Supervisor decision must use version 1')
    if decision.get('handoff_id') != handoff_id:
        _bad('Supervisor decision belongs to a different handoff')
    if decision.get('action') not in ('verified', 'retry', 'route', 'decompose', 'stop'):
        _bad('This host apply accepts verified, retry, route, decompose, or stop only')
    note = _text(decision.get('note'), 'decision.note')
    details = decision.get('details', {})
    if not isinstance(details, dict):
        _bad('decision.details must be an object')
    # Route configuration comes only from the host.  Silently ignoring a model
    # override here would make an apparently accepted decision misleading.
    if set(details) & {'workspace', 'queue', 'queue_id', 'project_tag', 'permission_mode',
                       'authorization', 'allowed_task_ids', 'provider_config', 'sql'}:
        _bad('The model cannot change the host execution scope or permissions')
    _pack(decision)
    return decision['action'], note, details


def _authorized(allowed_task_ids, task_id):
    if (not isinstance(allowed_task_ids, (list, tuple, set)) or
            any(not isinstance(value, str) or not value for value in allowed_task_ids) or
            task_id not in allowed_task_ids):
        _bad('The original task is outside this supervisor host scope')


def _route_locked(store, con, task_id, scope, item=None):
    """Register only an exact host-bound route, retaining existing identities."""
    cfg = scope or {}
    if not isinstance(cfg, dict):
        _bad('Supervisor host scope must be an object')
    supervisor = cfg.get('supervisor') or {}
    if not isinstance(supervisor, dict):
        _bad('supervisor configuration must be an object')
    routes = supervisor.get('routes') or {}
    if not isinstance(routes, dict):
        _bad('supervisor.routes must map original task IDs to exact execution routes')
    existing = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?', (task_id,)).fetchone()
    existing_scope = json.loads(existing['scope']) if existing else None
    configured = routes.get(task_id)
    requested = configured
    if requested is None:
        requested = existing_scope
    if not isinstance(requested, dict):
        _bad('No exact host execution route is configured for this original task')
    if requested.get('queue', task_id) != task_id:
        _bad('A supervisor route must execute the original task, without copying it to another queue')
    workspace = Path(_text(requested.get('workspace'), 'route.workspace')).expanduser()
    if not workspace.is_absolute() or not workspace.is_dir():
        _bad('The exact host route workspace must be an existing absolute directory')
    tag = store._classification(con, task_id)['project_tag']
    if requested.get('project_tag') != tag:
        _bad('The host route project label does not match the original task')
    route = {'queue': task_id, 'workspace': str(workspace.resolve()), 'project_tag': tag}
    if requested.get('dispatch_plan'):
        route['dispatch_plan'] = requested['dispatch_plan']
    if isinstance(configured, dict) and cfg.get('queue') != task_id:
        route['supervisor_route'] = True
    if existing_scope:
        identity = (str(Path(existing_scope['workspace']).expanduser().resolve()), existing_scope.get('project_tag'))
        if identity != (route['workspace'], tag):
            _bad('An existing original route has a different workspace; reconcile it explicitly')
        # Keep the registered dispatch plan and other existing route facts. An
        # advanced model's routing decision cannot replace that batch binding.
        if ('dispatch_plan' in route and existing_scope.get('dispatch_plan') != route['dispatch_plan']):
            _bad('The existing dispatch plan differs from the host route')
        route = {**existing_scope, **route}
    issue_table = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_issue_details'").fetchone()
    intake = item is not None and issue_table and con.execute(
        'SELECT 1 FROM dsh_issue_details WHERE item_id=?', (item['id'],)).fetchone()
    explicitly_scoped = isinstance(configured, dict) and 'item_ids' in configured
    previously_scoped = existing_scope is not None and 'supervisor_item_ids' in existing_scope
    if intake or explicitly_scoped or previously_scoped:
        item_ids = configured.get('item_ids') if isinstance(configured, dict) else None
        if (item is None or not isinstance(item_ids, list) or
                any(not isinstance(ident, str) or not ident for ident in item_ids) or
                item['id'] not in item_ids):
            _bad('This original item has no exact host-bound execution authorization')
        plan_table = con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_item_plans'").fetchone()
        if plan_table and con.execute('SELECT 1 FROM dsh_item_plans WHERE plan_id=?', (task_id,)).fetchone():
            _bad('An auxiliary plan step must continue under its original delivery')
        if json.loads(item['payload']).get('non_delivery_followup'):
            _bad('A diagnostic follow-up cannot be admitted as an original delivery')
        if cfg.get('queue') == task_id:
            _bad('Exact historical supply requires a separate queue, not the primary')
        if cfg.get('board_project_tag') and cfg['board_project_tag'] == tag:
            _bad('Exact historical supply requires a project outside the member board')
        reviewed = set((existing_scope or {}).get('supervisor_item_ids', [])) & set(item_ids)
        reviewed.add(item['id'])
        # A task can contain unrelated historical siblings. Only the reviewed
        # original becomes eligible, even when the host lists multiple IDs.
        route['supervisor_item_ids'] = sorted(reviewed)
    con.execute('INSERT INTO dsh_provider_routes(queue_id,scope,updated) VALUES(?,?,?) '
                'ON CONFLICT(queue_id) DO UPDATE SET scope=excluded.scope,updated=excluded.updated',
                (task_id, _pack(route), time.time()))
    return route


def _last_attempt(con, item):
    row = con.execute('SELECT * FROM attempts WHERE item_id=? AND generation=? '
                      'ORDER BY started DESC,rowid DESC LIMIT 1', (item['id'], item['attempt'])).fetchone()
    return dict(row) if row else None


def _original_snapshot(store, con, job):
    return store.row(con, 'items', job['item_id']) if job.get('item_id') else None


def _investigation_snapshot(store, con, item):
    """Fence the reflection basis as well as the execution generation."""
    if item is None or item['state'] != 'investigating':
        return None
    if not callable(getattr(store, '_resolve_investigation_locked', None)):
        _bad('This installation requires its guarded investigation continuation adapter before retry')
    return {
        'open': [dict(row) for row in con.execute(
            "SELECT * FROM investigations WHERE item_id=? AND status='open' ORDER BY opened_at,rowid",
            (item['id'],))],
        'frontier': store._exploration_frontier_locked(con, item['id']),
    }


def _terminal_observation(store, attempt):
    if attempt is None:
        return None, None
    # This existing recovery check binds the artifact to the exact request,
    # generation, provider session and PID. A model's assertion of exit is never
    # accepted as proof, nor is an expired lease treated as process termination.
    return store._resume_terminal_provider(attempt)


def _admission(store, con, item):
    return store._provider_admission(con, store.row(con, 'tasks', item['task_id']), item,
                                     ignore_supervision=True)


def _finish(store, con, job, note, details):
    items = ([store.row(con, 'items', job['item_id'])] if job.get('item_id') else
             [dict(row) for row in con.execute("SELECT * FROM items WHERE task_id=? AND state<>'superseded'",
                                              (job['task_id'],))])
    bases = [store._supervision_base_locked(con, item) for item in items]
    if bases and all(base['disposition'] == 'need_help' for base in bases):
        reasons = [reason for base in bases for reason in base['reasons']]
        details = {**details, 'remaining_reasons': reasons,
                   'next_action': '; '.join(reason.get('message', reason['code']) for reason in reasons)}
        return store._finish_supervision_locked(con, job, 'need_help', note, details, validated=True)
    return store._finish_supervision_locked(con, job, 'resolved', note, details, validated=True)


def apply_supervision_decision(store, handoff_id, claim_token, decision,
                               allowed_task_ids, scope=None):
    """Fence observations, apply a typed result, and finish ownership atomically.

External verifier and terminal-artifact reads happen outside the SQLite write
transaction.  The original row, generation, revisions, validator, and attempt
are compared again inside the transaction that changes the original.  Failure
rolls back the original mutation, route/plan changes, and handoff completion.
"""
    action, note, details = _decision(handoff_id, decision)
    with store.tx() as con:
        job, _ = store._validate_supervision_locked(con, handoff_id, claim_token)
        if job["packet"].get("host_settle_only") and action != "verified":
            _bad("A host-only return settlement may not retry, reroute or dispatch")
        _authorized(allowed_task_ids, job['task_id'])
        task = store.row(con, 'tasks', job['task_id'])
        if task['paused']:
            _bad('The original task is paused; supervisor cannot resume it implicitly')
        before = _original_snapshot(store, con, job)
        before_attempt = _last_attempt(con, before) if before else None
        before_investigation = None
        forbidden = (claim_token, (before or {}).get('claim_token'),
                     (before_attempt or {}).get('claim_token'))
        if action in ('verified', 'retry', 'stop'):
            permitted = ('investigating',) if action == 'stop' else ('needs_verification', 'investigating')
            if before is None or before['state'] not in permitted:
                _bad('Verification, retry or stop requires an original returned execution in its supported review state')
            if before['kind'] == 'browser' and action != 'stop':
                _bad('Browser work retains the Recorder import/recovery path; a supervisor receipt cannot replace it')
            if before['state'] == 'investigating' and action in ('retry', 'stop'):
                before_investigation = _investigation_snapshot(store, con, before)
                if not isinstance(details.get('reflection'), dict):
                    _bad('Investigating resolution requires the structured reflection from the original investigation')
                if action == 'retry':
                    _text(details.get('adjusted_plan'), 'details.adjusted_plan')
                    _text(details.get('next_hypothesis'), 'details.next_hypothesis')
                else:
                    if details.get('decision') not in ('execution_stop', 'goal_failure'):
                        _bad('Stop action on investigating requires decision execution_stop or goal_failure')
        elif action == 'route':
            if before is None or before['state'] != 'pending':
                _bad('Route requires an existing pending original item')
        elif before is not None:
            _bad('Decompose requires a task-level handoff with no executable original items')

    verification = retry_spec = None
    retry_checks = []
    inspection = terminal_run = None
    if action in ('verified', 'retry', 'stop'):
        if before_attempt is not None:
            inspection, terminal_run = _terminal_observation(store, before_attempt)
        if action == 'verified':
            verification = store.verify_item(before['id'])
            if verification['configured'] and not verification['verified']:
                _bad('Independent business verification failed: ' + verification['note'])
            proof = verification['evidence'] if verification['configured'] else decision.get('evidence')
            proof = store.validate_evidence(proof)
        elif action == 'retry':
            if before_attempt is None:
                # Allow retrying pre-attempt uninvoked generations proven never started.
                with store.read_snapshot() as con:
                    active_bound = con.execute(
                        "SELECT 1 FROM provider_slots WHERE item_id=? AND generation=? AND request_id IS NOT NULL AND state<>'released' LIMIT 1",
                        (before['id'], before['attempt']),
                    ).fetchone()
                    has_prelaunch_proof = con.execute(
                        "SELECT 1 FROM provider_managed_prelaunch WHERE item_id=? AND generation=? LIMIT 1",
                        (before['id'], before['attempt']),
                    ).fetchone()
                if active_bound or not has_prelaunch_proof:
                    _bad('Retry requires a persisted provider attempt and exact termination proof')
            elif details.get('previous_request_id') != before_attempt['id']:
                _bad('Retry must name the exact inspected previous provider request')
            store.validate_observation(decision.get('evidence'))
            store.validate_evidence(details.get('readback'))
            _text(details.get('reason'), 'details.reason')
            _text(details.get('next_action'), 'details.next_action')
            retry_spec = store._configured_validator(before['id'])
            retry_checks = store._workbook_retry_checks(retry_spec)
    elif action == 'decompose':
        steps = store._normalize_steps(details.get('steps'))
        if not steps:
            _bad('A decomposed executable plan must contain at least one work item')
        _text(details.get('reason'), 'details.reason')
        for step in steps:
            _text(step['payload'].get('brief'), 'step.payload.brief')
            _text(step['payload'].get('criteria'), 'step.payload.criteria')

    with store.tx() as con:
        job, _ = store._validate_supervision_locked(con, handoff_id, claim_token)
        _authorized(allowed_task_ids, job['task_id'])
        task = store.row(con, 'tasks', job['task_id'])
        if task['paused']:
            _bad('The original task was paused during supervisor observation')
        item = _original_snapshot(store, con, job)
        if item != before or (item is not None and _last_attempt(con, item) != before_attempt):
            _bad('The original execution changed during supervisor observation; inspect the current generation')
        if before_investigation != _investigation_snapshot(store, con, item):
            _bad('The original investigation changed during supervisor observation; inspect its current evidence')
        obsolete = item is not None and store._is_obsolete(con, item['id'])
        if obsolete and action not in ('verified', 'retry'):
            _bad('The original was superseded; do not apply an old supervisor decision')

        result = {}
        if action == 'verified':
            store._assert_validator_current(con, item['id'], verification.get('validator'))
            store._require_managed_verification(con, item['task_id'], verification)
            from supervisor_state import _safe
            result['item'] = store.completed(con, item, _safe(proof, forbidden), effect_verified=True)
            if before_attempt and terminal_run:
                provider_capacity.reconcile_attempt(con, before_attempt['id'], terminal_run)
        elif action == 'stop':
            if before_attempt and terminal_run:
                provider_capacity.reconcile_attempt(con, before_attempt['id'], terminal_run)
            result['item'] = store._resolve_investigation_locked(
                con, item['id'], details['decision'], details['reflection'],
                failure_receipt=details.get('failure_receipt'),
                wake_at=details.get('wake_at'), wait_for=details.get('wait_for'),
                note=note, guarded_provider_recovery=True)
        elif action == 'retry':
            from business_acceptance import readback_only
            if readback_only(con, item):
                _bad('Corrected acceptance requires original readback; do not retry')
            store._assert_validator_current(con, item['id'], retry_spec)
            hold = retry_hold(retry_checks) if not obsolete else None
            if hold:
                _bad(hold)
            if not store._recovery_ready(con, item['id']):
                _bad('The original recovery wait has not elapsed')
            if before_attempt and terminal_run:
                provider_capacity.reconcile_attempt(con, before_attempt['id'], terminal_run)
            if obsolete:
                # Obsolete needs_verification prior verified/read back -> supersede it so
                # the waiting replacement plan version is unblocked from _original_step_available.
                con.execute("UPDATE items SET state='superseded',worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?",
                            (item['id'],))
                con.execute('DELETE FROM item_waits WHERE item_id=?', (item['id'],))
                result['item'] = store.decode(store.row(con, 'items', item['id']))
            elif item['state'] == 'investigating':
                # R2's original harness validates the reflection and rejects a
                # ruled-out hypothesis. Run that exact path inside this same
                # transaction; never clear investigating with a bare update.
                result['item'] = store._resolve_investigation_locked(
                    con, item['id'], 'redispatch', details['reflection'],
                    adjusted_plan=details['adjusted_plan'],
                    next_hypothesis=details['next_hypothesis'], note=note,
                    guarded_provider_recovery=True)
            else:
                con.execute("UPDATE items SET state='pending',worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?",
                            (item['id'],))
                con.execute('DELETE FROM item_waits WHERE item_id=?', (item['id'],))
                result['item'] = store.decode(store.row(con, 'items', item['id']))
        elif action == 'route':
            result['route'] = _route_locked(store, con, job['task_id'], scope, item)
            admission = _admission(store, con, item)
            if not admission.get('route'):
                _bad('The original requires intake/parent mapping before an execution route can apply')
            result['admission'] = admission
        else:
            if con.execute("SELECT 1 FROM items WHERE task_id=? AND state<>'superseded' LIMIT 1",
                           (job['task_id'],)).fetchone():
                _bad('Decompose cannot replace existing original items or their evidence')
            version = store._ensure_versions(con, job['task_id'])
            result['route'] = _route_locked(store, con, job['task_id'], scope)
            con.execute('INSERT OR REPLACE INTO plan_templates VALUES(?,?)', (job['task_id'], _pack(steps)))
            revision = store._replan_locked(con, job['task_id'], details['reason'])
            result['plan'] = {'task_id': job['task_id'], 'goal_revision': version['goal_revision'],
                              'plan_revision': revision}
        # The original event carries the full handoff decision and evidence.
        # Redaction is centralized with the handoff store, not implemented by
        # each provider or derived from a claimed success string.
        from supervisor_state import _safe
        saved_details = _safe({'action': action, 'evidence': decision.get('evidence'),
                                'details': details, 'provider_terminal': inspection,
                                'result': result}, forbidden)
        note = _safe(note, forbidden)
        store.event(con, job['task_id'], job.get('item_id'), 'supervisor_decision_applied',
                    {'handoff_id': handoff_id, 'action': action, 'note': note, **saved_details})
        if action in ('verified', 'retry'):
            store.event(con, job['task_id'], job.get('item_id'), 'resolved',
                        {'decision': action, 'note': note, 'supervisor_handoff_id': handoff_id,
                         **({'checks': retry_checks} if retry_checks else {})})
        finished = _finish(store, con, job, note, saved_details)
        return _safe({'handoff_id': handoff_id, 'disposition': finished['disposition'],
                      'handoff': finished, **result}, forbidden)
