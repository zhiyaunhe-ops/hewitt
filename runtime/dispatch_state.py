"""Explain automatic dispatch separately from generic manual claimability."""
import json
from pathlib import Path
import sys

import provider_capacity


def _table(con, name):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _reason(code, owner, message):
    return {'code': code, 'next_owner': owner, 'message': message}


def _scope(con, task_id):
    row = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?', (task_id,)).fetchone()
    if row:
        return json.loads(row[0])
    if _table(con, 'dsh_workspace_queues'):
        row = con.execute('SELECT * FROM dsh_workspace_queues WHERE queue=?', (task_id,)).fetchone()
        if row:
            return {'queue':task_id, 'workspace':row['workspace'], 'project_tag':row['project_tag'] or None}
    return None


def common_issues(store, con, task, item):
    reasons = []
    if item['state'] != 'pending':
        state = item['state']
        code = 'waiting_for_review' if state == 'needs_verification' else 'item_' + state
        owner = 'reviewer' if state == 'needs_verification' else (item.get('worker') or 'task_owner')
        reasons.append(_reason(code, owner, 'Review the returned evidence.' if state == 'needs_verification'
                               else 'The original item is ' + state + '.'))
    if task['paused']:
        reasons.append(_reason('task_paused', 'task_owner', 'The original task is paused.'))
    if not store._budget_available(con, task['id']):
        reasons.append(_reason('budget_exhausted', 'task_owner', 'The configured execution budget is exhausted.'))
    deps = item['deps'] if isinstance(item['deps'], list) else json.loads(item['deps'])
    completed = {r[0] for r in con.execute("SELECT id FROM items WHERE task_id=? AND state='completed'", (task['id'],))}
    if set(deps) - completed:
        reasons.append(_reason('dependency_pending', 'predecessor_owner', 'Finish the named prerequisite items.'))
    if store._is_obsolete(con, item['id']):
        reasons.append(_reason('revision_changed', 'task_owner', 'Follow the current task or plan revision.'))
    if not store._original_step_available(con, item['id']):
        reasons.append(_reason('original_revision_inflight', 'original_revision', 'This original already has an unresolved execution or revision.'))
    if not store._recovery_ready(con, item['id']):
        reasons.append(_reason('recovery_required', 'reviewer', 'Reconcile the prior execution or wait for its retry time.'))
    return reasons


def ordinary_admission(store, con, task, item, result):
    """Use the owning route's selection checks; never create a route while reading."""
    reasons = common_issues(store, con, task, item)
    result['category'] = 'original'
    scope = _scope(con, task['id'])
    bound_intake = bool(scope and item['id'] in scope.get('supervisor_item_ids', []))
    parent = None
    if _table(con, 'dsh_item_plans'):
        parent = con.execute('SELECT item_id FROM dsh_item_plans WHERE plan_id=?', (task['id'],)).fetchone()
    if parent:
        result.update(category='plan_step', original_item_id=parent[0])
        reasons.append(_reason('auxiliary_plan_step', 'original_task_owner',
                               'This step belongs to the original delivery; continue or review its current owner.'))
    elif not bound_intake and _table(con, 'dsh_issue_details') and con.execute(
            'SELECT 1 FROM dsh_issue_details WHERE item_id=?', (item['id'],)).fetchone():
        result['category'] = 'issue_intake'
        reasons.append(_reason('intake_unrouted', 'task_owner',
                               'Link the issue to its existing execution, or assign its missing next action.'))
    else:
        managed = _table(con, 'workbench_managed') and con.execute(
            'SELECT 1 FROM workbench_managed WHERE task_id=?', (task['id'],)).fetchone()
        if scope:
            if 'supervisor_item_ids' in scope and not bound_intake:
                reasons.append(_reason('intake_unrouted', 'advanced_supervisor',
                    'This original has not yet received its scoped supervisor execution route.'))
            result['route'] = {'kind':'dsh', 'provider':'yoncode', 'state':'configured',
                               'workspace':scope['workspace'], 'queue_id':task['id']}
            if store._classification(con, task['id'])['project_tag'] != scope.get('project_tag'):
                reasons.append(_reason('project_scope_changed', 'task_owner', 'Reconcile this workspace route with its current project.'))
            checkpoint = item['checkpoint'] if isinstance(item['checkpoint'], dict) else json.loads(item['checkpoint'])
            if checkpoint.get('reuse_only'):
                reasons.append(_reason('evidence_only', 'reviewer', 'Review the existing evidence instead of rerunning this historical item.'))
            else:
                # This is the same eligibility function used by claim_work,
                # including accepted packets and their remaining deliveries.
                try:
                    dsh_path = str(Path(__file__).resolve().parents[1] / 'dsh')
                    if dsh_path not in sys.path:
                        sys.path.insert(0, dsh_path)
                    from work_handoff import remaining
                    decoded = store.decode(item) if isinstance(item['payload'], str) else item
                    if not remaining(con, store, scope, decoded, readonly=True)[2]:
                        reasons.append(_reason('delivery_already_reviewed', 'reviewer', 'This delivery has no unaccepted work to dispatch.'))
                except (OSError, ValueError, KeyError) as exc:
                    reasons.append(_reason('dispatch_packet_invalid', 'dispatcher_maintainer', str(exc)))
            capacity = provider_capacity.status(con)
            result['capacity'] = capacity
            if not capacity["can_start"]:
                reasons.append(provider_capacity.waiting_reason(capacity))
        elif managed:
            policy = store._policy(con, task['id']) or {}
            if not policy.get('enabled'):
                reasons.append(_reason('automation_disabled_no_intent', 'dispatcher',
                    'Continuous automation is off. Submit the already-requested one-shot through the bound YonCode route.'))
            else:
                result['route'] = {'kind':'workbench', 'provider':'configured_workbench', 'state':'configured'}
        else:
            reasons.append(_reason('dispatch_route_missing', 'dispatcher',
                                   'This item is manually claimable only; assign an execution route for automatic dispatch.'))
    result['reasons'] = reasons
    result['ready'] = bool(result['route']) and not reasons
    result['next_owner'] = reasons[0]['next_owner'] if reasons else 'dispatcher'
    result['display_state'] = ('ready' if result['ready'] else
                               'waiting_for_review' if item['state']=='needs_verification' else
                               'running' if item['state']=='running' else 'blocked')
    return result
