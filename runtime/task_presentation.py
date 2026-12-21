"""Read-only business presentation shared by the HUD and Workbench.

Lifecycle, dispatch responsibility and observed execution remain separate facts.
No recovery, supervision scan or schema initialization runs while reading a page.
"""
from contextlib import contextmanager
import json
from ledger_connections import read_snapshot
import time
from types import SimpleNamespace

from task_outputs import output_folder, output_history
from workbench_projects import delivery_plan_parents


# Historical investigations can still own unknown external effects. Keep them
# in the same unresolved subject set consumed by HUD and Workbench readers.
UNRESOLVED_HISTORY_STATES = ('running', 'needs_verification', 'investigating')


LABELS = {
    'running': '执行中', 'completed': '已完成', 'review': '待复核',
    'hud_command': '原会话已排队', 'starting': '启动待确认', 'executable': '能继续',
    'waiting_capacity': '等执行位', 'waiting_resource': '等原操作核验',
    'waiting_dependency': '等前置任务', 'waiting': '等待条件',
    'investigating': '待 Agent 排查', 'need_help': '待 Agent 处理',
    'need_human_action': '需要你处理', 'paused': '已暂停', 'superseded': '已替换',
}

# A single public lifecycle. Legacy codes remain diagnostic metadata and are
# never a second permission gate. Archived revisions are outside active totals.
STATUS_LABELS = {
    'queued': '待推进', 'running': '执行中', 'review': '待复核',
    'human_required': '需要你处理', 'done': '已完成',
}


def public_status(state, code, requires_human):
    if state == 'superseded':
        return None
    if state == 'completed':
        return 'done'
    if requires_human:
        return 'human_required'
    if code == 'running':
        return 'running'
    if code == 'hud_command':
        return 'queued'
    if state in ('needs_verification', 'investigating') or code == 'investigating':
        return 'review'
    return 'queued'


REASONS = {
    'provider_capacity': ('执行位已占用，本项保留在自动推进队列。', '执行位释放后由调度器领取。'),
    'original_revision_inflight': ('原项或其前一版本仍有未核验的执行。', '核对这一原操作的结果，再决定是否续办。'),
    'dependency_pending': ('前置任务尚未完成。', '等待前置任务完成；独立工作可以继续。'),
    'waiting_for_review': ('已有执行结果，仍需核对原始证据。', '由 Agent 核验原任务结果，再决定完成或继续。'),
    'item_needs_verification': ('已有执行结果，仍需核对原始证据。', '由 Agent 核验原任务结果，再决定完成或继续。'),
    'recovery_required': ('先前执行结果或恢复条件尚未核实。', '由 Agent 检查原执行和现有证据，避免重复执行。'),
    'execution_status_unknown': ('执行租约已过期，实际执行是否结束尚未确认。', '由 Agent 核对原执行的真实状态，保留现有资源。'),
    'execution_progress_unobserved': ('当前执行缺少可确认的近期进展，需要检查。', '由 Agent 检查当前执行及工具结果，不重复派发。'),
    'repeated_tool_result': ('同一工具连续多次返回相同结果。', '复核是否为必要轮询；若无新证据，换一个能区分原因的检查，保留原执行。'),
    'dispatch_route_missing': ('原任务尚未绑定自动执行路径。', '由 Agent 核对原任务归属并补齐执行路径。'),
    'intake_unrouted': ('已收到任务，尚未关联具体的下一步执行。', '由 Agent 关联现有执行或安排原任务的下一步。'),
    'missing_decomposition': ('目标已保存，当前没有具体工作项。', '由 Agent 检查已有进展并拆解下一步。'),
    'task_paused': ('原任务已暂停安排新的执行。', '保留已完成的进展，按现有暂停原因处理。'),
    'route_queue_paused': ('原任务绑定的执行队列已暂停。', '由 Agent 核对该队列的暂停原因。'),
    'budget_exhausted': ('本轮执行额度已用完，进展已保留。', '由 Agent 评估后续安排并按现有授权继续。'),
    'automation_boundary': ('已设置的执行额度尚不允许继续。', '核对明确设置的额度，保留已有进展。'),
    'checkpoint_due': ('当前执行需要先保存实际进展。', '由当前执行端保存进展后再安排下一步。'),
    'automation_disabled_no_intent': ('持续自动化未启用，尚无可接单的单次执行安排。', '由 Agent 核对已交办的任务并安排相应执行路径。'),
    'workbench_sibling_unresolved': ('同一目标的相关执行或结果仍待处理。', '由 Agent 核对相关结果后再继续本项。'),
    'revision_changed': ('任务目标或计划版本已变化。', '由 Agent 按当前版本核对下一步。'),
    'generation_changed': ('原任务已经进入新的执行轮次。', '由 Agent 核对当前轮次，不复用旧执行安排。'),
    'project_scope_changed': ('执行路径与当前项目范围不一致。', '由 Agent 核对原任务的项目和工作目录。'),
    'evidence_only': ('此项已有历史证据，需要核验而非重新执行。', '由 Agent 检查已记录的原始证据。'),
    'delivery_already_reviewed': ('该交付已有验收记录，没有待派发的剩余工作。', '由 Agent 核对交付记录与原任务状态。'),
    'auxiliary_plan_step': ('这是原任务的内部计划步骤。', '跟随原任务的现有执行，不独立派工。'),
    'item_waiting': ('正在等待已记录的继续条件。', '由 Agent 按约定条件或复查时间继续检查。'),
    'item_investigating': ('原任务的事实或证据需要进一步查证。', '由 Agent 查明原任务结果及下一步。'),
    'item_blocked': ('原任务尚有未解决的推进条件。', '由 Agent 检查结构化交接并处理下一步。'),
    'claimed_intent_not_reusable': ('本次执行已返回，原安排不能重复使用。', '由 Agent 核验原结果，再决定是否继续原任务。'),
}


def read_connection(store):
    return read_snapshot(store.db)

def connection_reader(con):
    """Let existing SELECT-only projections share this same read snapshot."""
    @contextmanager
    def tx():
        yield con
    return SimpleNamespace(tx=tx,read_snapshot=tx)


def current_attempts(con, item_id=None):
    result = {}
    for row in con.execute('''SELECT a.* FROM attempts a JOIN items i ON i.id=a.item_id
            WHERE a.generation=i.attempt AND a.claim_token=i.claim_token
            AND (? IS NULL OR i.id=?) ORDER BY a.started,a.id''', (item_id, item_id)):
        result[row['item_id']] = dict(row)
    for row in con.execute('''SELECT s.item_id,s.request_id FROM provider_slots s
            JOIN attempts a ON a.id=s.request_id AND a.provider=s.provider
              AND a.item_id=s.item_id AND a.generation=s.generation AND a.claim_token=s.claim_token
            JOIN items i ON i.id=s.item_id AND i.attempt=s.generation AND i.claim_token=s.claim_token
            WHERE s.state='released' AND (? IS NULL OR i.id=?)''', (item_id, item_id)):
        attempt = result.get(row['item_id'])
        if attempt and attempt['id'] == row['request_id']:
            attempt['slot_released'] = True
    return result


def _text(value):
    return ' '.join(value.split()) if isinstance(value, str) else ''


def present(item, task, view, *, execution_status='inactive'):
    """Translate existing evidence; raw provider replies are never blocker text."""
    state = item.get('state', 'idle')
    independent = view.get('independent', True)
    disposition = view.get('disposition', 'need_help')
    reasons = view.get('reasons') or []
    reason_codes = [r.get('code') for r in reasons]
    details = view.get('human_action') or {}
    requires_human = bool(independent and disposition == 'need_human_action'
                          and view.get('supervisor_state') == 'needs_human'
                          and state not in ('completed', 'superseded'))
    capacity_wait = disposition == 'executable' and view.get('waiting_for_capacity') is True
    # Capacity can coexist with an unresolved original or an owned handoff.
    # Only an executable original may promise pickup after capacity is freed.
    explanations = [r for r in reasons if r.get('code') != 'provider_capacity' or capacity_wait]
    meaningful = [r for r in explanations if r.get('code') not in
                  ('item_pending', 'item_running', 'item_blocked', 'item_waiting', 'item_investigating')]
    first = (meaningful or explanations or [{}])[0]
    reason, next_action = REASONS.get(first.get('code'),
        ('原任务需要 Agent 核对当前推进条件。', '由 Agent 检查现有交接并处理下一步。'))
    code = 'need_help'
    if state in ('completed', 'superseded'):
        code = state
        disposition = state
        reason, next_action = (('该工作项已记录完成结果。', '查看交付和核验证据。') if state == 'completed'
                               else ('该工作项已被后续安排替换。', '查看当前计划，历史记录保留。'))
    elif execution_status == 'running':
        code = 'running'
        if not reasons:
            reason, next_action = '当前账本请求已有启动证据，执行租约有效。', '等待本段返回并核验原任务结果。'
    elif view.get('hud_command_queued'):
        code = 'hud_command'
        reason = '指令已排队，等待原会话续接。'
        next_action = '调度条件满足后自动继续，无需重复发送。'
    elif state == 'needs_verification':
        code = 'review'
        reason, next_action = REASONS['waiting_for_review']
    elif state == 'running':
        code = 'starting'
        reason, next_action = '已有任务认领，尚无可确认的当前执行启动证据。', '由 Agent 核对原执行请求，避免重复启动。'
        if 'execution_status_unknown' in reason_codes:
            code = 'investigating'
            reason, next_action = REASONS['execution_status_unknown']
    elif requires_human:
        code = 'need_human_action'
    elif task.get('paused'):
        code = 'paused'
        reason, next_action = REASONS['task_paused']
    elif state == 'investigating':
        code = 'investigating'
        reason, next_action = REASONS['item_investigating']
    elif 'original_revision_inflight' in reason_codes:
        code = 'waiting_resource'
        reason, next_action = REASONS['original_revision_inflight']
    elif 'dependency_pending' in reason_codes:
        code = 'waiting_dependency'
        reason, next_action = REASONS['dependency_pending']
    elif disposition == 'executable':
        code = 'waiting_capacity' if capacity_wait else 'executable'
        reason, next_action = (REASONS['provider_capacity'] if code == 'waiting_capacity' else
                              ('原任务的自动派工条件已满足。', '由已配置的执行端领取并继续原任务。'))
        if capacity_wait and any(r.get('resource') == 'physical_memory' for r in reasons):
            reason = '可用物理内存不足或暂时无法读取，原项保留在自动推进队列。'
            next_action = '调度器在内存恢复后复查原项并自动领取。'
        if capacity_wait and any(r.get('resource') == 'commit_memory' for r in reasons):
            reason = 'Windows 剩余提交额度不足或无法读取，原项保留在自动推进队列。'
            next_action = '调度器在提交额度恢复后复查原项并自动领取。'
    elif state == 'waiting':
        code = 'waiting'
    if requires_human:
        reason = _text(details.get('problem')) or '监督者已确认此项需要你的具体操作。'
        next_action = _text(details.get('human_action')) or '查看原项要求并填写答复。'
    elif view.get('supervisor_state') == 'claimed' and code == 'need_help':
        reason = '监督者已领取这项交接，正在等待其核查结果。'
        next_action = '保留原任务和证据，由监督者核对下一步。'
    elif view.get('supervisor_state') == 'unknown' and code == 'need_help':
        reason = '监督执行的结束状态尚未确认。'
        next_action = '核对该监督执行的真实状态，不另起重复执行。'
    if view.get("category")=="diagnostic_history":
        reason = "历史诊断归属原单 " + view["original_item_id"][:8] + "。"
    if not independent and state not in ('completed', 'superseded'):
        next_action = '跟随原任务处理；本步骤不独立派工。'
    status = public_status(state, code, requires_human)
    route = view.get('route') or {}
    return {
        'status_code': status, 'status_label': STATUS_LABELS.get(status, '历史归档'),
        # Backlog includes work needing planning, routing, or prerequisites;
        # only a current explicit intent is a persisted one-shot queue entry.
        'one_shot_queued': status == 'queued' and route.get('state') == 'queued',
        'dispatch_ready': (status == 'queued' and disposition == 'executable'
                           and not capacity_wait and bool(route) and not task.get('paused')),
        'code': code, 'label': LABELS[code], 'reason': reason, 'next_action': next_action,
        'disposition': disposition, 'lifecycle_state': state, 'independent': independent,
        'original_item_id': view.get('original_item_id', item.get('id')),
        'requires_human': requires_human,
        'automatic_wait': bool(view.get('automatic_wait')) and not requires_human,
        'requires_agent': (disposition == 'need_help' and not view.get('automatic_wait')
                           and not task.get('paused') and not requires_human),
        'handoff_id': view.get('handoff_id'),
        'human_action': details if requires_human else None,
        'reason_codes': reason_codes, 'next_owner': first.get('next_owner'),
        'supervisor_state': view.get('supervisor_state'),
        'supervisor_owner': view.get('supervisor_owner'), 'retry_at': view.get('retry_at'),
        'historical': bool(item.get('historical')), 'paused': bool(task.get('paused')),
    }


def decorate_item(store, con, item, task, attempts, now=None):
    # Import lazily to keep the existing exact execution evidence rule in one place.
    from hud_service import _execution_identity
    result = store.decode(item) if isinstance(item.get('payload'), str) else dict(item)
    result['provider_attempt'] = attempts.get(result['id'])
    identity = _execution_identity(result, result.get('checkpoint') or {}, time.time() if now is None else now)
    view = store._supervision_view_locked(con, result)
    result.update(identity, supervision=view, dispatch_disposition=view['disposition'])
    result['presentation'] = present(result, task, view, execution_status=identity['execution_status'])
    return result


def empty_supervision(store, con, task):
    snapshot = store._supervision_snapshot_locked(con, task['id'])
    result = {**snapshot, 'original_item_id': None, 'independent': True,
              'disposition': 'need_help', 'reasons': [{'code': 'missing_decomposition',
              'next_owner': 'advanced_supervisor'}], 'handoff_id': None}
    parent = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_item_plans'").fetchone()
    if parent:
        parent = con.execute('SELECT item_id FROM dsh_item_plans WHERE plan_id=?', (task['id'],)).fetchone()
        if parent:
            view = store._supervision_view_locked(con, store.row(con, 'items', parent['item_id']))
            return {**view, 'independent': False, 'original_item_id': parent['item_id']}
    for row in con.execute('''SELECT * FROM supervisor_handoffs WHERE task_id=? AND item_id IS NULL
            ORDER BY created DESC,rowid DESC''', (task['id'],)):
        job = store._public_supervision_job(row)
        if not store._supervision_identity_matches(job, snapshot):
            continue
        result.update(handoff_id=job['id'], supervisor_state=job['state'],
                      supervisor_owner=job['worker'] or 'advanced_supervisor',
                      retry_at=job['retry_at'])
        if job['state'] == 'needs_human':
            result.update(disposition='need_human_action', human_action=job['details'])
        break
    return result


def counts(presentations):
    independent = [p for p in presentations if p.get('independent', True)]
    display = {code: 0 for code in LABELS}
    dispatch = {code: 0 for code in ('executable', 'need_help', 'need_human_action', 'running', 'completed', 'superseded')}
    for p in independent:
        display[p['code']] = display.get(p['code'], 0) + 1
        dispatch[p['disposition']] = dispatch.get(p['disposition'], 0) + 1
    status_counts = dict.fromkeys(STATUS_LABELS, 0)
    for p in independent:
        status = p.get('status_code')
        if status in status_counts:
            status_counts[status] += 1
    return {'status_counts': status_counts,
            'one_shot_queued': sum(bool(p.get('one_shot_queued')) for p in independent),
            'dispatch_ready': sum(bool(p.get('dispatch_ready')) for p in independent),
            'archived_total': sum(p.get('status_code') is None for p in independent),
            'display_counts': display, 'dispatch_counts': dispatch,
            'independent_total': len(independent),
            'requires_human': sum(bool(p.get('requires_human')) for p in independent),
            'requires_agent': sum(bool(p.get('requires_agent')) for p in independent),
            'auxiliary_total': len(presentations) - len(independent)}


def task_presentation(store, con, task):
    items = [i for i in task['items'] if i['state'] != 'superseded']
    items += [i for i in task['historical_items'] if i['id'] in task['unresolved_history']]
    if items:
        priorities = {'running': 0, 'review': 1, 'starting': 2, 'investigating': 3,
                      'need_human_action': 4, 'need_help': 5, 'waiting_resource': 6,
                      'waiting_dependency': 7, 'waiting': 8, 'paused': 9,
                      'waiting_capacity': 10, 'executable': 11, 'completed': 12, 'superseded': 13}
        chosen = min(items, key=lambda i: (not i['presentation']['requires_human'],
                                          priorities.get(i['presentation']['code'], 5)))
        return {**chosen['presentation'], 'subject_type': 'task', 'subject_id': task['id']}
    view = empty_supervision(store, con, task)
    state = 'superseded' if task['state'] == 'superseded' else 'idle'
    return {**present({'state': state}, task, view), 'subject_type': 'task', 'subject_id': task['id']}


def read_task(store, con, task_id, *, attempts=None, include_details=True):
    """The public task read shape, without recover_locked or _ensure_versions."""
    task = store.row(con, 'tasks', task_id)
    if include_details:
        task['output_folder'], task['output_history'] = output_folder(con, task_id), output_history(con, task_id)
        version = con.execute('SELECT * FROM task_versions WHERE task_id=?', (task_id,)).fetchone()
        task['versions'] = dict(version) if version else {'task_id': task_id, 'goal_revision': 1, 'plan_revision': 0}
        task['waits'] = [dict(r) for r in con.execute('SELECT w.* FROM item_waits w JOIN items i ON i.id=w.item_id WHERE i.task_id=?', (task_id,))]
        task['events'] = [{**dict(r), 'data': json.loads(r['data'])} for r in con.execute(
            'SELECT * FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 100', (task_id,))]
    metadata = {r['item_id']: dict(r) for r in con.execute('SELECT * FROM item_versions WHERE task_id=?', (task_id,))}
    task['automation'] = store._policy(con, task_id)
    task.update(store._classification(con, task_id))
    parent = delivery_plan_parents(con, task_id).get(task_id)
    if parent:
        task.update(project_tag=parent['project_tag'], for_fun=parent['for_fun'], parent_delivery=parent['delivery'])
    attempts = current_attempts(con) if attempts is None else attempts
    current, historical = [], []
    for row in con.execute('SELECT * FROM items WHERE task_id=? ORDER BY rowid', (task_id,)):
        item = store.decode(row)
        info = metadata.get(item['id'])
        item['historical'] = bool(info and (info['obsolete'] or info.get('superseded_by')))
        if info:
            item['version'] = {**info, 'input_refs': json.loads(info['input_refs'])}
        item = decorate_item(store, con, item, task, attempts)
        if item["supervision"]["category"]=="diagnostic_history":
            item.update(historical=True,diagnostic_original_id=item["supervision"]["original_item_id"])
        (historical if item['historical'] else current).append(item)
    task.update(items=current, historical_items=historical,
                unresolved_history=[i['id'] for i in historical if i['state'] in UNRESOLVED_HISTORY_STATES
                                    and (not i.get("diagnostic_original_id") or i["state"]=="running")])
    task['unresolved_history_count'] = len(task['unresolved_history'])
    states = [i['state'] for i in current if i['state'] != 'superseded']
    task['done'], task['total'] = states.count('completed'), len(states)
    if task['paused']:
        task['state'] = 'paused'
    elif task['unresolved_history']:
        task['state'] = 'needs_verification'
    elif states and task['done'] == len(states):
        task['state'] = 'completed'
    elif states:
        task['state'] = next((s for s in ('needs_verification', 'running', 'investigating', 'pending', 'waiting', 'blocked') if s in states), states[0])
    else:
        records = current or historical
        task['state'] = 'superseded' if records and all(i['state'] == 'superseded' for i in records) else 'idle'
    policy = task['automation']
    if task['state'] == 'pending' and policy and policy['enabled'] and not store._budget_available(con, task_id):
        task['state'] = 'budget_exhausted'
    task['presentation'] = task_presentation(store, con, task)
    visible = [i['presentation'] for i in current if i['state'] != 'superseded']
    visible += [i['presentation'] for i in historical if i['id'] in task['unresolved_history']]
    task.update(counts(visible or [task['presentation']]))
    return task
