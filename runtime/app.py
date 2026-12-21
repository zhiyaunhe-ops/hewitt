"""Run the task board, newline-JSON CLI, or stdio MCP server."""
import argparse
import hashlib
from html import escape
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

from browser_eval_local import BrowserReviewError
from ledger_pause_route import PauseRouteError, operation_uuid
from ledger_writer_fence import WriterFenceError, writer_fence_present
from runtime import ACTIONS, Store, TaskError
from task_archive import SAMPLE_HISTORY_TASK
from version import VERSION
from provider_capacity import capacity_text

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = os.environ.get('YONCLAW_TASK_DB', str(ROOT / 'data' / 'tasks.sqlite3'))
BASE_INSTRUCTIONS = ('Read task state, claim a ready item, checkpoint progress, verify business results, '
                     'then complete/import_run. After compaction or a restart call task_reattach before '
                     'claiming again: it returns the live claim token and checkpoint. Expired claims need '
                     'inspection and resolve before retry. '
                     'For actual running YonBuddy session counts call task_sessions_status; task running lists '
                     'and provider_calls are not session counts. Report unavailable observations as unknown. '
                     'Bind claims with the actual session_id; external execution adapters must call task_require_claim '
                     'before work. Use task_eval_submit, task_eval_improve, task_eval_apply and task_eval_improvements '
                     'for local Browser improvements. Bind the applied version and criterion in a fresh Browser run_begin. '
                     'This MCP alone cannot intercept other tools.')

BASE_INSTRUCTIONS += (
    ' Unfinished work has three dispatch dispositions: executable, need_help '
    '(including verification), and need_human_action. Preserve the recorded '
    'running/completed lifecycle; do not bulk rewrite existing task states. '
    'Use get_supervision/get_supervisor_handoff to inspect the detailed original-task '
    'handoff. Advanced-model takeover must explain actions tried, evidence, current '
    'state, blocker, why escalation is needed and the next concrete check. '
    'Only a justified supervisor decision may request human action; ordinary '
    'missing routes or verification are supervisor work, not new user approvals.'
)


def _ledger_read_error(error):
    sqlite_code = (getattr(error, 'sqlite_errorcode', 0) or 0) & 0xff
    code = ('ledger_contended' if sqlite_code == sqlite3.SQLITE_BUSY else
            'ledger_locked' if sqlite_code == sqlite3.SQLITE_LOCKED else
            'ledger_unavailable')
    return {'ok': False, 'code': code, 'error': str(error), 'freshness': 'unavailable'}


def state_brief(store, limit=2, width=1200):
    """One-line live digest so a fresh session learns that work exists without being asked."""
    if store is None:
        return ''
    try:
        view = store.state(limit=limit)
    except (sqlite3.Error, OSError):
        return ' Ledger snapshot unavailable; retry before inferring readiness.'
    except Exception:
        return ''
    if not view['tasks']:
        return ' No open tasks; create one with task_create_task when a goal must survive this session.'
    parts = []
    for task in view['tasks']:
        label = f"{task['title']} {task['done']}/{task['total']}"
        label += ' paused' if task['paused'] else ''
        last = task.get('last_session')
        if last and time.time() - last['at'] <= 86400:
            label += f" (last {last['reason']} {time.strftime('%H:%M', time.localtime(last['at']))})"
        bits = []
        if task.get('queued_recovery'):
            bits.append('queued recovery ' + ','.join(list(task['queued_recovery'])[:3]))
        if task.get('provider_ready'):
            bits.append('dispatch ready ' + ','.join(task['provider_ready'][:3]))
        if task['ready']:
            bits.append('manually claimable ' + ','.join(task['ready'][:3]))
        if task['needs_verification']:
            bits.append('verify ' + ','.join(task['needs_verification'][:2]))
        if task.get('investigating'):
            bits.append('investigate ' + ','.join(task['investigating'][:2]))
        if task['running']:
            bits.append('running ' + task['running'][0])
        parts.append(f"{label} [{'; '.join(bits) or 'no ready work'}] id {task['id'][:8]}")
    inv_part = f", {view['investigating']} investigating" if view.get('investigating') else ''
    if view.get('routes_configured') or view.get('yoncode_one_shot_ready'):
        capacity = view['provider_capacity']
        detail = (f" {view['open_tasks']} open, {view['provider_ready']} dispatch ready, "
                  f"{view.get('queued_recovery',0)} queued recovery, "
                  f"{view['generic_claimable']} manually claimable, {view['verify']} awaiting review{inv_part}; "
                  f"YonCode slots {capacity_text(capacity)}: " + ' | '.join(parts))
        step = view.get('next_dispatch')
        if step is None:
            step = next(({'action':'resolve','task_id':task['id'],'item_key':task['needs_verification'][0]}
                         for task in view['tasks'] if task['needs_verification']),None)
        if step is None:
            step = next(({'action':'resolve_investigation','task_id':task['id'],'item_key':task['investigating'][0]}
                         for task in view['tasks'] if task.get('investigating')),None)
    else:
        detail = (f" {view['open_tasks']} open, {view['ready']} ready for manual claim, "
                  f"{view['verify']} need verification{inv_part}: " + ' | '.join(parts))
        step = view['next']
    if step:
        detail += f". Next {step['action']} {step['task_id'][:8]}/{step['item_key']}"
    detail += '. Call task_state before acting.'
    return detail[:width]


def instructions(store):
    return BASE_INSTRUCTIONS + state_brief(store)


COMPACT_ACTIONS = (
    'state', 'list_tasks', 'get_task', 'create_task', 'add_item',
    'claim', 'checkpoint', 'complete',
)
OWNER_IPC_ACTIONS = ('pause_status', 'pause_task', 'resume_task', 'add_item')
OWNER_IPC_REQUIRED = {
    'pause_task': ('transition_id', 'expected_pause_seq'),
    'resume_task': ('transition_id', 'expected_pause_seq'),
    'add_item': ('operation_id', 'expected_goal_revision', 'expected_plan_revision'),
}


def _owner_ipc_tools():
    result=[]
    for action in OWNER_IPC_ACTIONS:
        spec=_action_tool_def(action)
        spec['inputSchema']['required']=[*spec['inputSchema']['required'],*OWNER_IPC_REQUIRED.get(action,())]
        if action in ('pause_task','resume_task'):
            # This profile always gives the compact durable receipt, not a
            # full task projection or anything from a worker's current claim.
            spec['inputSchema']['properties'].pop('receipt_only',None)
        result.append(spec)
    result.append({'name':'task_owner_revisions','description':'Read existing exact intake revisions without changing the task.',
                   'inputSchema':{'type':'object','properties':{'task_id':{'type':'string'}},
                                  'required':['task_id'],'additionalProperties':False}})
    return result


def _owner_ipc_call(store, name, arguments):
    if name=='task_owner_revisions':
        if not isinstance(arguments,dict) or set(arguments)!={'task_id'} or not operation_uuid(arguments['task_id']):
            raise PauseRouteError('owner_client_task_identity_required')
        task_id=arguments['task_id']
        with store.read_snapshot() as db:
            if db.execute('SELECT 1 FROM tasks WHERE id=?',(task_id,)).fetchone() is None:
                raise PauseRouteError('owner_client_task_missing')
            row=db.execute('SELECT goal_revision,plan_revision FROM task_versions WHERE task_id=?',(task_id,)).fetchone()
            goal,plan=tuple(row) if row else (1,0)
        return {'task_id':task_id,'goal_revision':goal,'plan_revision':plan}
    if not isinstance(name,str) or not name.startswith('task_') or name[5:] not in OWNER_IPC_ACTIONS:
        raise PauseRouteError('owner_client_action_not_authorized')
    action=name[5:]
    if not isinstance(arguments,dict):
        raise PauseRouteError('owner_client_arguments_invalid')
    allowed=set(ACTIONS[action][1])-{'receipt_only'}
    required=set(ACTIONS[action][2]) | set(OWNER_IPC_REQUIRED.get(action,()))
    if not required <= set(arguments) <= allowed:
        raise PauseRouteError('owner_client_arguments_invalid')
    if action in ('pause_task','resume_task'):
        arguments={**arguments,'receipt_only':True}
    return store.call(action,arguments)


def _action_group(name):
    if 'supervis' in name or name == 'get_supervisor_handoff':
        return 'recovery'
    if name in COMPACT_ACTIONS or name in (
        'resolve', 'abandon', 'heartbeat', 'reattach', 'claim_any', 'defer', 'wake_item',
        'record_failure_receipt', 'exploration_frontier', 'list_failure_receipts',
        'get_investigation', 'list_investigations', 'resolve_investigation',
        'get_attempt_evidence', 'knowledge_lookup', 'record_verified_path', 'list_verified_paths',
        'spawn_followup', 'flowback_followup', 'list_followups',
    ):
        return 'core'
    if name.startswith('eval_') or name in ('evidence_query', 'run_summary'):
        return 'eval'
    if 'recover' in name or name in ('inspect_attempt', 'list_attempts', 'set_recovery_policy', 'resume_item'):
        return 'recovery'
    if 'plan' in name or 'revision' in name or 'goal' in name or 'input' in name or 'validator' in name or name == 'verify_item':
        return 'plan'
    if 'schedule' in name or name in ('pause_task', 'resume_task', 'pause_status', 'automation_status', 'ingest_event', 'get_event'):
        return 'schedule'
    if 'session' in name or name in ('handoff_status', 'bind_session', 'require_claim', 'resume_packet', 'get_history'):
        return 'session'
    if 'output' in name or name in ('import_run', 'configure_task', 'set_resources', 'task_classify'):
        return 'output'
    return 'other'


def _action_tool_def(name, store=None):
    description, properties, required = ACTIONS[name]
    if name == 'state':
        description += state_brief(store, limit=1, width=600)
    props = {k: v if isinstance(v, dict) else {'type': v, **({'items': {'type': 'string'}} if v == 'array' else {})} for k, v in properties.items()}
    if name == 'add_item':
        props['kind']['enum'] = ['manual', 'browser']
    if name == 'resolve':
        props['decision']['enum'] = ['retry', 'verified']
    if name == 'set_plan':
        props['steps']['items'] = {'type': 'object', 'properties': {
            'key': {'type': 'string'}, 'title': {'type': 'string'}, 'kind': {'type': 'string', 'enum': ['manual', 'browser']},
            'payload': {'type': 'object'}, 'depends_on': {'type': 'array', 'items': {'type': 'string'}},
            'input_keys': {'type': 'array', 'items': {'type': 'string'}}, 'resources': {'type': 'array', 'items': {'type': 'string'}},
            'validator': {'type': 'object'}}, 'required': ['key', 'title'], 'additionalProperties': False}
    return {'name': 'task_' + name, 'description': description,
            'inputSchema': {'type': 'object', 'properties': props, 'required': required, 'additionalProperties': False}}


def _compact_meta_tools():
    return [
        {
            'name': 'task_catalog',
            'description': 'Browse or inspect all yonclaw_tasks actions on demand. Pass group/query to list matching actions, or action to get its exact inputSchema.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'group': {'type': 'string', 'enum': ['core', 'eval', 'recovery', 'plan', 'schedule', 'session', 'output', 'other']},
                    'query': {'type': 'string'},
                    'action': {'type': 'string'},
                },
                'required': [],
                'additionalProperties': False,
            },
        },
        {
            'name': 'task_call',
            'description': 'Invoke any yonclaw_tasks action by name (accepts with or without task_ prefix). Use task_catalog(action=...) to inspect arguments.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'action': {'type': 'string'},
                    'arguments': {'type': 'object'},
                },
                'required': ['action'],
                'additionalProperties': False,
            },
        },
    ]


# Provider lifecycle is an owner operation, not a model-facing task action.
# An in-process dispatcher invokes the Store directly with its bound worker.
HOST_SUPERVISION_ACTIONS = frozenset({
    'scan_supervision', 'claim_supervision', 'heartbeat_supervision',
    'observe_supervision', 'finish_supervision',
})


def _require_public_action(action):
    if action in HOST_SUPERVISION_ACTIONS:
        raise TaskError(f'{action} is reserved for the scheduler host')


def _catalog_lookup(store, arguments):
    args = arguments or {}
    action = str(args.get('action') or '').strip()
    if action:
        key = action[5:] if action.startswith('task_') else action
        if key not in ACTIONS:
            raise TaskError(f'Unknown action: {action}')
        _require_public_action(key)
        tool = _action_tool_def(key, store)
        return {'action': key, 'tool': tool['name'], 'group': _action_group(key),
                'description': tool['description'], 'inputSchema': tool['inputSchema']}
    group = str(args.get('group') or '').strip()
    query = str(args.get('query') or '').strip().lower()
    groups = {}
    total = 0
    for name, (desc, _, _) in ACTIONS.items():
        if name in HOST_SUPERVISION_ACTIONS:
            continue
        g = _action_group(name)
        if group and g != group:
            continue
        if query and query not in name.lower() and query not in desc.lower():
            continue
        groups.setdefault(g, []).append({'action': name, 'description': desc.splitlines()[0][:100]})
        total += 1
    return {'total': total, 'all_actions': len(ACTIONS) - len(HOST_SUPERVISION_ACTIONS), 'groups': groups}


def tools_list(store=None, workspace_bound=False, profile='full'):
    if profile == 'compact':
        result = [_action_tool_def(name, store) for name in COMPACT_ACTIONS if name in ACTIONS and name not in HOST_SUPERVISION_ACTIONS]
        result.extend(_compact_meta_tools())
    else:
        result = [_action_tool_def(name, store) for name in ACTIONS if name not in HOST_SUPERVISION_ACTIONS]
    if workspace_bound:
        from workspace_tool import TOOL
        result.append({**TOOL, 'inputSchema': {**TOOL['inputSchema'], 'required': ['workspace']}})
    return result


def parent_alive(pid):
    """True while the given process still exists."""
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def record_abrupt_exit(store, reason='harness process ended without a shutdown hook'):
    """Best-effort record before this stdio server exits with its parent.

    A killed client fires no shutdown hook, so the only witness left is this process
    noticing that its parent is gone. Never blocks the exit for more than a few seconds.
    """
    try:
        for task in store.state(limit=6)['tasks'][:3]:
            if task['running']:
                store.session_event('exit', task_id=task['id'], worker='harness', note=reason)
    except Exception:
        pass


def watch_parent(interval=5.0, store=None):
    """Exit when the harness that spawned this stdio server is gone, so pipes cannot orphan it."""
    parent = os.getppid()

    def loop():
        while True:
            time.sleep(interval)
            if os.getppid() != parent or not parent_alive(parent):
                if store is not None:
                    writer = threading.Thread(target=record_abrupt_exit, args=(store,), daemon=True, name='exit-note')
                    writer.start()
                    writer.join(3)
                os._exit(0)

    threading.Thread(target=loop, daemon=True, name='parent-watch').start()


def _standalone_call(store, action, arguments):
    _require_public_action(action)
    # Preserve explicit standalone task creation on a new database. The
    # initialize, catalogue and read paths never bootstrap (including MCP).
    if action == 'create_task' and not Path(store.db).is_file():
        Store.bootstrap(store.db)
    return store.call(action, arguments)


def mcp(store, profile='full'):
    # Only the private compact relay consumes one output per input. It
    # monitors the real harness even while this worker is not resident.
    relay = os.environ.pop('_HEWITT_COMPACT_PIPE', '') if profile == 'compact' else ''
    if relay == 'exit':
        record_abrupt_exit(store)
        return
    owner_ipc = profile == 'owner-ipc'
    if owner_ipc:
        # This explicitly selected, trusted local stdio adapter never inherits
        # the general workspace/config tools or a legacy parent-exit write.
        workspace_bound = False
        watch_parent()
    else:
        from workspace_tool import binding_path, invoke
        config = binding_path()
        workspace_bound = config.is_file() or bool(os.environ.get('YONCLAW_TOOLKIT_CONFIG'))
        if workspace_bound:
            store._dispatch_binding = config
        watch_parent(store=None if relay == 'worker' else store)
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get('jsonrpc') != '2.0' or not isinstance(request.get('method'), str):
                raise TaskError('Invalid JSON-RPC request')
            method, params = request['method'], request.get('params', {})
            if 'id' not in request:
                if relay == 'worker':
                    print(flush=True)  # Internal notification acknowledgement only.
                continue
            if method == 'initialize':
                versions = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
                requested = params.get('protocolVersion')
                compact_note = ' Compact profile active: use task_catalog and task_call for additional actions.' if profile == 'compact' else ''
                if owner_ipc:
                    text_guide=('Local operator only. Read task_pause_status or task_owner_revisions first. '
                        'Send an exact operation UUID and revision. The existing owner decides authority; '
                        'an absent acknowledgement is not a failed mutation. Never fall back to a direct write.')
                else:
                    text_guide=instructions(store)+compact_note+(' For a bound project, call toolkit with its authorized absolute workspace for issues, dispatch and receipt review.' if workspace_bound else '')
                result={'protocolVersion':requested if requested in versions else '2025-06-18',
                        'capabilities':{'tools':{}}, 'instructions':text_guide,
                        'serverInfo':{'name':'hewitt-owner-ipc' if owner_ipc else 'yonclaw-tasks','version':VERSION}}
            elif method == 'ping':
                result = {}
            elif method == 'tools/list':
                if owner_ipc:
                    result={'tools':_owner_ipc_tools()}
                else:
                    result = {'tools': tools_list(store, workspace_bound, profile=profile)}
            elif method == 'tools/call':
                try:
                    name = params.get('name', '')
                    arguments = params.get('arguments', {})
                    if owner_ipc:
                        # Fixed action surface only, no generic task_call or
                        # arbitrary authorization serialized from the client.
                        data=_owner_ipc_call(store,name,arguments)
                    elif name == 'toolkit' and workspace_bound:
                        data = invoke(config, arguments)
                    elif name == 'task_catalog':
                        data = _catalog_lookup(store, arguments)
                    elif name == 'task_call':
                        act = str((arguments or {}).get('action') or '').strip()
                        if act.startswith('task_'):
                            act = act[5:]
                        if act not in ACTIONS:
                            raise TaskError(f'Unknown action: {act}')
                        data = _standalone_call(store, act, (arguments or {}).get('arguments') or {})
                    elif name.startswith('task_'):
                        data = _standalone_call(store, name[5:], arguments)
                    else:
                        raise TaskError('Unknown tool')
                    result = {'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False)}], 'isError': False}
                except BrowserReviewError as error:
                    content = json.dumps({'code': error.code, 'message': str(error)}, ensure_ascii=False)
                    result = {'content': [{'type': 'text', 'text': content}], 'isError': True}
                except PauseRouteError as error:
                    content=json.dumps({'code':error.code,'operation_id':error.operation_id},ensure_ascii=False)
                    result={'content':[{'type':'text','text':content}],'isError':True}
                except TypeError as error:
                    act_key = (str((arguments or {}).get('action') or '').strip().removeprefix('task_')
                               if name == 'task_call' else (name[5:] if name.startswith('task_') else ''))
                    hint = ''
                    if act_key in ACTIONS:
                        _, props, req = ACTIONS[act_key]
                        hint = f' | required={req}; allowed={list(props.keys())}'
                    result = {'content': [{'type': 'text', 'text': str(error) + hint}], 'isError': True}
                except Exception as error:
                    result = {'content': [{'type': 'text', 'text': str(error)}], 'isError': True}
            else:
                response = {'jsonrpc': '2.0', 'id': request['id'], 'error': {'code': -32601, 'message': 'Method not found'}}
                print(json.dumps(response, ensure_ascii=False), flush=True)
                continue
            response = {'jsonrpc': '2.0', 'id': request['id'], 'result': result}
        except Exception as error:
            response = {'jsonrpc': '2.0', 'id': request.get('id') if isinstance(request, dict) else None,
                        'error': {'code': -32700 if isinstance(error, json.JSONDecodeError) else -32600, 'message': str(error)}}
        print(json.dumps(response, ensure_ascii=False), flush=True)


class HudPreview:
    """Keep only display text; never wait on the ledger from the HTML route."""

    def __init__(self):
        self.latest = (0, "")
        self.lock = threading.Lock()

    def remember(self, snap):
        stamp = snap["generated_at"]
        counts = snap["summary"]["status_counts"]
        labels = (("running", "执行中"), ("review", "待复核"), ("queued", "待推进"),
                  ("human_required", "需要你处理"), ("done", "已完成"))
        cards = "".join(f'<div>{label}<strong>{int(counts[key])}</strong></div>' for key, label in labels)
        sections = []
        for key, title in (("running_items", "执行中"), ("attention_inbox", "待关注"),
                           ("task_lanes", "项目进度")):
            rows = "".join(f'<li>{escape(str(item["title"]))}</li>'
                           for item in snap[key][:5] if item.get("title"))
            if rows:
                sections.append(f'<h3>{title}</h3><ul>{rows}</ul>')
        when = time.strftime("%m-%d %H:%M:%S UTC", time.gmtime(stamp))
        # Render the same bounded, inert first view as the live HUD. Never
        # embed a handoff, evidence, wake target or a full queue in the HTML.
        summary = snap["summary"]
        model = {
            "generated_at": stamp,
            "summary": {k: summary[k] for k in (
                "status_counts", "parent_task_status_counts", "flow", "requires_human", "executing",
                "unconfirmed_running", "dispatch_ready", "one_shot_queued", "unplanned_tasks")},
            "highlights": snap["highlights"],
            "decisions": [{key: row[key] for key in ("id", "card_id", "title", "project", "at", "question", "recommendation")}
                          for row in snap["decisions"][:5]],
        }
        data = escape(json.dumps(model, ensure_ascii=False, separators=(",", ":")), quote=False)
        body = (f'<template id="hud-preview">{data}</template>'
                f'<noscript><aside class="hud-shell"><section class="card-block">'
                f'<p>只读快照 · {escape(when)} · 等待实时数据</p>'
                f'<div class="preview-counts">{cards}</div>{"".join(sections)}</section></aside></noscript>')
        with self.lock:
            if stamp > self.latest[0]:
                self.latest = (stamp, body)

    def html(self):
        stamp, body = self.latest
        return body if 0 <= time.time() - stamp < 86400 else ""

    def warm(self, hud):
        try:
            self.remember(hud.snapshot(scope="light", shared=True))
        except Exception as error:
            print(f"HUD preview unavailable: {type(error).__name__}", file=sys.stderr, flush=True)


def serve(store, host='127.0.0.1', port=9341, provider_config=None):
    import gzip
    import mimetypes
    import zlib
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse, parse_qs, quote
    from workbench import Workbench
    from evaluation_service import EvaluationService
    from hud_spend import CostBook, report as cost_report
    from hud_worklog import export_day
    from hud_service import HUD_SCOPES, HudService
    from hud_insights import HudInsights
    workbench = Workbench(store, provider_config=provider_config)
    evaluation = EvaluationService(store)
    cost_book = CostBook(store.db)
    from hud_operations import pulse, comparison, evaluation_overview
    from hud_changes import review, improvements
    from hud_service import _default_binding_path
    insights = HudInsights(evaluation)
    hud = HudService(store, workbench=workbench, port=port)
    binding = hud.binding_path or _default_binding_path()
    config = hud._binding()
    bound = binding if config.get('db') and Path(config['db']).resolve() == Path(store.db).resolve() else None
    workers = None
    preview = HudPreview()
    stop_event = threading.Event()
    ui_assets = ('hud-ui.js', 'workbench-ui.js', 'dashboard-navigation.js', 'hud-home.js',
                 'evaluation-ui.js', 'activity-map.js', 'hud-board.js', 'hud-insights.js',
                 'hud-insights.css', 'hud-workspace.css', 'hud-costs.js', 'hud-costs.css',
                 'hud-worklog.js', 'hud-worklog.css', 'hud.css', 'hewitt.ico', 'hewitt.png')
    ui_paths = {'/' + name: name for name in ui_assets}
    ui_paths['/favicon.ico'] = 'hewitt.ico'
    asset_types = {'.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8',
                   '.ico': 'image/x-icon', '.png': 'image/png'}
    ui_sources = (*ui_assets, 'hud.html', 'hud-insights.html', 'dashboard.html',
                  'hud_service.py', 'workbench.py', 'task_presentation.py')
    ui_fingerprint = hashlib.sha256()
    for name in ui_sources:
        source = ROOT / name
        if source.is_file():
            ui_fingerprint.update(name.encode('utf-8') + b'\0' + source.read_bytes())
    ui_build = ui_fingerprint.hexdigest()[:16]

    def delivery_path(task_id, index):
        deliveries = workbench.view(task_id).get('deliveries', [])
        if index < 0 or index >= len(deliveries):
            raise TaskError('没有找到这份交付结果')
        name = deliveries[index].get('path')
        if not name:
            raise TaskError('这份交付结果没有本地文件')
        path = Path(name).expanduser()
        candidates = [path] if path.is_absolute() else [ROOT.parent / path, ROOT / path]
        for candidate in candidates:
            if candidate.is_file():
                return candidate.resolve()
        raise TaskError('交付文件当前不可用，请查看结果说明')

    def business_result(value):
        if isinstance(value, dict) and isinstance(value.get('task'), dict):
            task_id = value['task']['id']
            for index, delivery in enumerate(value.get('deliveries', [])):
                if delivery.get('path') and not delivery.get('url'):
                    try:
                        delivery_path(task_id, index)
                    except (TaskError, OSError):
                        continue
                    delivery['url'] = f'/api/workbench/file?task_id={quote(task_id)}&index={index}'
        return value

    def http_writes_excluded():
        with store.read_snapshot() as con:
            return writer_fence_present(con)

    class Handler(BaseHTTPRequestHandler):
        def accepts_gzip(self):
            return 'gzip' in {s.strip().lower() for s in self.headers.get('Accept-Encoding', '').split(',')}

        def ui_headers(self, versioned=False):
            self.send_header('Cache-Control', 'private, max-age=86400' if versioned else 'no-store')
            self.send_header('X-Toolkit-UI-Build', ui_build)

        def send_body(self, status, body, content_type, *, versioned=False):
            self.send_response(status)
            if len(body) >= 1024 and not content_type.startswith('image/'):
                self.send_header('Vary', 'Accept-Encoding')
                if self.accepts_gzip():
                    body = gzip.compress(body, compresslevel=4)
                    self.send_header('Content-Encoding', 'gzip')
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.ui_headers(versioned)
            self.end_headers()
            self.wfile.write(body)

        def reply(self, status, value):
            body = json.dumps(value, ensure_ascii=False).encode('utf-8')
            self.send_body(status, body, 'application/json; charset=utf-8')

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == '/evaluation':
                date = parse_qs(url.query).get('date', [''])[0]
                target = '/hud' + ('?date=' + quote(date, safe='') if date else '')
                self.send_response(302)
                self.send_header('Location', target + '#eval-overview')
                self.send_header('Content-Length', '0')
                self.ui_headers()
                self.end_headers()
                return
            if url.path in ('/', '/hud', '/hud/insights'):
                page = {'/hud': 'hud.html', '/hud/insights': 'hud-insights.html'}.get(url.path, 'dashboard.html')
                content = (ROOT / page).read_text(encoding='utf-8')
                for asset in ui_assets:
                    content = content.replace(f'"/{asset}"', f'"/{asset}?v={ui_build}"')
                if page == 'hud.html':
                    content = content.replace('<!-- hud-preview -->', preview.html(), 1)
                self.send_body(200, content.encode('utf-8'), 'text/html; charset=utf-8')
                return
            if url.path in ui_paths:
                asset = ROOT / ui_paths[url.path]
                self.send_body(200, asset.read_bytes(), asset_types[asset.suffix],
                               versioned=parse_qs(url.query).get('v') == [ui_build])
                return
            try:
                if url.path == '/api/workbench':
                    self.reply(200, {'ok': True, 'data': workbench.overview()})
                elif url.path == '/api/hud/pulse':
                    self.reply(200, {'ok': True, 'data': pulse(store.db, bound)})
                elif url.path == '/api/hud/costs':
                    query = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
                    result = cost_report(cost_book, evaluation.agents, query, cache_allowed=lambda: not http_writes_excluded())
                    self.reply(200, {'ok': True, 'data': result})
                elif url.path == '/api/hud/worklog':
                    from datetime import datetime
                    from token_imports import HKT
                    query = parse_qs(url.query, keep_blank_values=True)
                    day = evaluation.day(query['date'][0]) if 'date' in query else datetime.now(HKT).date().isoformat()
                    report = evaluation.worklog.read(day, refresh=query.get('refresh') == ['1'],
                                                     cache_allowed=lambda: not http_writes_excluded())
                    if query.get('format') == ['csv']:
                        body = export_day(report)
                        self.send_response(200)
                        self.ui_headers()
                        self.send_header('Content-Type', 'text/csv; charset=utf-8')
                        self.send_header('Content-Disposition', f'attachment; filename="sample-worklog-{day}.csv"')
                        self.send_header('Content-Length', str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        self.reply(200, {'ok': True, 'data': report})
                elif url.path == '/api/hud/improvements':
                    self.reply(200, {'ok': True, 'data': improvements()})
                elif url.path == '/api/hud/changes':
                    self.reply(200, {'ok': True, 'data': review(config.get('workspace') if bound else None, store.db)})
                elif url.path == '/api/hud/comparison':
                    query = parse_qs(url.query)
                    end = evaluation.day(query.get('date', [None])[0])
                    period = query.get('period', ['week'])[0]
                    if period == 'day':
                        result = evaluation.daily_comparison(end)
                    elif period == 'week':
                        result = comparison(store.db, evaluation.output, end)
                    else:
                        raise ValueError('请选择按日或按周对比')
                    self.reply(200, {'ok': True, 'data': result})
                elif url.path == '/api/hud/insights':
                    query = parse_qs(url.query, keep_blank_values=True)
                    self.reply(200, {'ok': True, 'data': insights.read(
                        query.get('source', [None])[0], query.get('date', [None])[0])})
                elif url.path == '/api/workbench/archive':
                    self.reply(200, {'ok': True, 'data': workbench.archives()})
                elif url.path == '/api/hud/snapshot':
                    started = time.monotonic()
                    query = parse_qs(url.query)
                    scope = query.get('scope', ['light'])[0]
                    snap = hud.snapshot(scope=scope, shared=self.headers.get("X-HUD-Stream") == "1")
                    preview.remember(snap)
                    etag = f'W/"{scope}-{snap["revision"]}"'
                    if self.headers.get('If-None-Match') == etag:
                        self.send_response(304)
                        self.send_header('ETag', etag)
                        self.send_header('Vary', 'Accept-Encoding')
                        self.end_headers()
                        return
                    body = json.dumps({'ok': True, 'data': snap}, ensure_ascii=False).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Vary', 'Accept-Encoding')
                    if self.accepts_gzip():
                        body = gzip.compress(body, compresslevel=4)
                        self.send_header('Content-Encoding', 'gzip')
                    self.send_header('Content-Type', 'application/json; charset=utf-8')
                    self.send_header('Server-Timing', f'hud;dur={(time.monotonic() - started) * 1000:.1f}')
                    self.send_header('ETag', etag)
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif url.path == '/api/hud/item':
                    item_id = parse_qs(url.query)['id'][0]
                    self.reply(200, {'ok': True, 'data': hud.item_detail(item_id)})
                elif url.path == '/api/hud/events':
                    query = parse_qs(url.query)
                    scope = query.get('scope', ['light'])[0]
                    if scope not in HUD_SCOPES:
                        raise ValueError('scope must be ' + ', '.join(HUD_SCOPES))
                    compressor = zlib.compressobj(level=4, wbits=31) if self.accepts_gzip() else None

                    def send_frame(data):
                        # Flush every event, including errors and heartbeats;
                        # the stream has no end at which to flush a gzip file.
                        if compressor:
                            data = compressor.compress(data) + compressor.flush(zlib.Z_SYNC_FLUSH)
                        self.wfile.write(data)
                        self.wfile.flush()

                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                    self.send_header('Vary', 'Accept-Encoding')
                    if compressor:
                        self.send_header('Content-Encoding', 'gzip')
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('Connection', 'keep-alive')
                    self.send_header('X-Accel-Buffering', 'no')
                    self.end_headers()
                    # The initial GET already delivered this revision. On a
                    # browser reconnect prefer the last actually received ID.
                    last_rev = self.headers.get('Last-Event-ID') or query.get('since', [None])[0]
                    last_ping = time.monotonic()
                    try:
                        if last_rev:
                            send_frame(b": connected\n\n")
                        while not stop_event.is_set():
                            try:
                                snap = hud.snapshot(scope=scope, shared=True)
                                preview.remember(snap)
                            except sqlite3.Error as error:
                                unavailable = json.dumps(_ledger_read_error(error), ensure_ascii=False)
                                send_frame(f"event: unavailable\ndata: {unavailable}\n\n".encode('utf-8'))
                                # The next healthy snapshot may have the same
                                # version; always publish it to clear the gap.
                                last_rev = None
                                stop_event.wait(2.0)
                                continue
                            if snap['revision'] != last_rev:
                                last_rev = snap['revision']
                                frame = f"event: snapshot\nid: {last_rev}\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
                                send_frame(frame.encode('utf-8'))
                                last_ping = time.monotonic()
                            elif time.monotonic() - last_ping >= 15.0:
                                send_frame(b": heartbeat\n\n")
                                last_ping = time.monotonic()
                            stop_event.wait(2.0)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        pass
                    finally:
                        # The stream owns this response until the tab leaves.
                        # Don't try to read another request from a closed phone socket.
                        self.close_connection = True
                elif url.path == '/api/evaluation/agents':
                    reuse = parse_qs(url.query).get('reuse') == ['1']
                    self.reply(200, {'ok': True, 'data': evaluation.agents.read(reuse=reuse)})
                elif url.path == '/api/evaluation':
                    query = parse_qs(url.query)
                    result = evaluation.view(query.get('date', [None])[0])
                    if query.get('scope') == ['overview']:
                        result = evaluation_overview(result)
                    self.reply(200, {'ok': True, 'data': result})
                elif url.path == '/api/evaluation/efficiency':
                    date = parse_qs(url.query)['date'][0]
                    body = json.dumps(evaluation.efficiency_export(date), ensure_ascii=False, allow_nan=False).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json; charset=utf-8')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Content-Disposition', 'attachment; filename="task-efficiency-' + date + '.json"')
                    self.end_headers()
                    self.wfile.write(body)
                elif url.path == '/api/evaluation/report':
                    query = parse_qs(url.query)
                    path = evaluation.report_path(query['date'][0], query.get('format', ['json'])[0])
                    body = path.read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json; charset=utf-8' if path.suffix == '.json' else 'text/markdown; charset=utf-8')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Content-Disposition', 'attachment; filename="evaluation-' + path.parent.name + path.suffix + '"')
                    self.end_headers()
                    self.wfile.write(body)
                elif url.path == '/api/workbench/task':
                    task_id = parse_qs(url.query)['id'][0]
                    self.reply(200, {'ok': True, 'data': business_result(workbench.view(task_id))})
                elif url.path == '/api/workbench/file':
                    query = parse_qs(url.query)
                    path = delivery_path(query['task_id'][0], int(query['index'][0]))
                    with path.open('rb') as source:
                        self.send_response(200)
                        self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
                        self.send_header('Content-Length', str(path.stat().st_size))
                        self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(path.name))
                        self.end_headers()
                        while chunk := source.read(256 * 1024):
                            self.wfile.write(chunk)
                elif url.path == '/api/tasks':
                    self.reply(200, {'ok': True, 'data': store.list_tasks()})
                elif url.path == '/api/task':
                    task_id = parse_qs(url.query)['id'][0]
                    archive = workbench.archived_task(task_id) if task_id == SAMPLE_HISTORY_TASK else None
                    self.reply(200, {'ok': True, 'data': archive or store.get_task(task_id)})
                elif url.path == '/api/health':
                    self.reply(200, {'ok': True, 'product': 'Persistant_Worker', 'version': VERSION,
                                     'ui_build': ui_build, 'database': store.db,
                                     **({'workers': workers.state} if workers else {})})
                elif url.path == '/api/state':
                    self.reply(200, {'ok': True, 'data': store.state()})
                elif url.path == '/api/automation':
                    self.reply(200, {'ok': True, 'data': store.automation_status()})
                else:
                    self.reply(404, {'ok': False, 'error': 'Not found'})
            except sqlite3.Error as error:
                self.reply(503, _ledger_read_error(error))
            except Exception as error:
                self.reply(400, {'ok': False, 'error': str(error)})

        def do_POST(self):
            if self.path not in ('/api/call', '/api/workbench', '/api/evaluation', '/api/hud', '/api/service/stop'):
                self.reply(404, {'ok': False, 'error': 'Not found'})
                return
            # The standalone HTTP service has no verified per-request
            # principal. Its local service identity is not the web caller's
            # authority, even on loopback. No actor or bypass is taken from
            # the HTTP body; existing GET projections remain available.
            try:
                owner_only = http_writes_excluded()
            except sqlite3.Error as error:
                self.reply(503, _ledger_read_error(error))
                return
            if owner_only:
                self.reply(403, {'ok': False, 'code': 'http_owner_authority_unavailable',
                                 'error': 'HTTP mutations are unavailable in owner-only ledger mode.'})
                return
            if self.path == '/api/service/stop':
                self.reply(200, {'ok': True, 'data': {'state': 'stopping'}})
                stop_event.set()
                threading.Thread(target=server.shutdown, daemon=True, name='service-shutdown').start()
                return
            try:
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
                if self.path == '/api/hud':
                    action = body.get('action')
                    args = body.get('arguments') or {}
                    if action == 'release_held':
                        data = hud.release_held(args['entry_id'], send_now=bool(args.get('send_now', True)), note=args.get('note', ''))
                    elif action == 'save_charge':
                        data = cost_book.save(args)
                    elif action == 'worklog_count':
                        data = evaluation.worklog.adjust(args['id'], args['choice'], args['expected'])
                    elif action == 'dismiss_held':
                        data = hud.dismiss_held(args['entry_id'])
                    elif action == 'reset_pass_limit':
                        data = hud.reset_pass_limit(args['item_id'])
                    elif action == 'send_wake':
                        data = hud.send_manual_wake(
                            message=args.get('message', ''),
                            target_harness=args.get('target_harness'),
                            target_id=args.get('target_id'),
                            item_id=args.get('item_id'),
                            item_key=args.get('item_key'),
                        )
                    elif action == 'judgment_feedback':
                        data = hud.judgment_feedback(**args)
                    elif action == 'reply_attention':
                        data = hud.reply_attention(
                            attention_id=args.get('attention_id'),
                            task_id=args.get('task_id'),
                            item_id=args.get('item_id'),
                            handoff_id=args.get('handoff_id'),
                            text=args.get('text', ''),
                        )
                    else:
                        raise TaskError('无法识别 HUD 操作。')
                elif self.path == '/api/evaluation':
                    args = body.get('arguments', {})
                    if body['action'] == 'refresh':
                        data = evaluation.refresh(args.get('date'))
                    elif body['action'] == 'triage':
                        data = evaluation.triage(**args)
                    else:
                        raise TaskError('无法识别评估操作。')
                elif self.path == '/api/workbench':
                    data = business_result(workbench.act(body['action'], body.get('arguments', {})))
                else:
                    _require_public_action(body['action'])
                    data = store.call(body['action'], body.get('arguments', {}))
                self.reply(200, {'ok': True, 'data': data})
            except BrowserReviewError as error:
                self.reply(400, {'ok': False, 'code': error.code, 'error': str(error)})
            except Exception as error:
                self.reply(400, {'ok': False, 'error': str(error)})

        def log_message(self, fmt, *args):
            print(fmt % args, file=sys.stderr)

    server = ThreadingHTTPServer((host, port), Handler)
    print(f'Hewitt: http://{host}:{server.server_port} | {store.db}', flush=True)
    try:
        if (sys.platform == 'win32' and host == '127.0.0.1' and bound
                and (config.get('hewitt_host') or {}).get('port') == server.server_port):
            from managed_workers import ManagedWorkers
            workers = ManagedWorkers(bound, store.db, server.server_port)
            workers.start(stop_event)
        # These are legacy writers, distinct from rendering GET snapshots.
        # Unsupported background jobs must not start beside a fenced owner.
        try:
            owner_only = http_writes_excluded()
        except sqlite3.Error:
            owner_only = True
        if not owner_only:
            workbench.start()
            evaluation.start_catchup()
        threading.Thread(target=preview.warm, args=(hud,), daemon=True, name="hud-preview").start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        evaluation.close()
        workbench.close()
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=f'Hewitt {VERSION}')
    parser.add_argument('--db', default=DEFAULT_DB)
    sub = parser.add_subparsers(dest='mode', required=True)
    sub.add_parser('init', help='explicitly initialize or migrate an offline ledger')
    mcp_cmd = sub.add_parser('mcp', help='stdio MCP server for a Claude/Codex-compatible harness')
    mcp_cmd.add_argument('--profile', choices=('full', 'compact', 'owner-ipc'), default='full',
                         help='Full, compact, or explicitly trusted local operator owner IPC (no standalone writes)')
    web = sub.add_parser('serve', help='local task board and HTTP API')
    web.add_argument('--host', default='127.0.0.1')
    web.add_argument('--port', type=int, default=9341)
    web.add_argument('--provider', help='Provider configuration file for the background goal executor')
    withdraw = sub.add_parser('withdraw-item', help='operator-only: retire an explicitly withdrawn idle original')
    withdraw.add_argument('--item-id', required=True)
    withdraw.add_argument('--expected-attempt', required=True, type=int)
    withdraw.add_argument('--expected-wait-for', required=True)
    withdraw.add_argument('--authorization-ref', required=True, help='Reference to explicit user withdrawal for this item')
    withdraw.add_argument('--note', required=True, help='What is withdrawn and which prior evidence/configuration is retained')
    withdraw.add_argument('--confirm-user-withdrew', action='store_true', required=True,
                          help='Acknowledge that the user withdrew this exact item')
    call = sub.add_parser('call', help='call an action with a UTF-8 JSON object')
    call.add_argument('action', choices=ACTIONS)
    call.add_argument('--input', help='UTF-8 JSON file; omit to read JSON from stdin')
    args = parser.parse_args()
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    if args.mode == 'mcp':
        # A status probe or MCP initialization must not create or migrate the
        # task ledger. Standalone offline setup is provided by the init mode.
        owner_ipc=args.profile=='owner-ipc'
        mcp(Store.open_existing(args.db,pause_client=owner_ipc,owner_route_only=owner_ipc), profile=args.profile)
    elif args.mode == 'serve':
        # Explicit standalone service creation remains available on a new
        # path; an existing ledger is never migrated by this dashboard.
        store = Store.open_existing(args.db) if Path(args.db).is_file() else Store.bootstrap(args.db)
        serve(store, args.host, args.port, args.provider)
    elif args.mode == 'withdraw-item':
        from item_withdrawal import withdraw_waiting_item
        try:
            store = Store.open_existing(args.db)
            item = withdraw_waiting_item(store, args.item_id, args.expected_attempt,
                                         args.expected_wait_for, args.authorization_ref, args.note)
            print(json.dumps({'ok': True, 'data': item}, ensure_ascii=False, indent=2))
        except (TaskError, ValueError) as error:
            print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
            return 1
    else:
        try:
            if args.mode == 'init':
                Store.bootstrap(args.db)
                print(json.dumps({'ok': True, 'data': {'initialized': True}}))
                return 0
            pure_read = args.action in {
                'pause_status', 'get_task', 'list_tasks', 'state', 'get_provider_admission',
                'get_attempt_evidence', 'exploration_frontier', 'list_failure_receipts', 'get_investigation',
                'list_investigations', 'list_verified_paths', 'knowledge_lookup', 'get_event', 'get_history',
                'list_attempts', 'automation_status', 'recovery_status', 'sessions_status',
                'require_claim', 'get_supervision', 'get_supervisor_provider_state', 'get_supervisor_handoff',
                'get_input', 'get_plan', 'list_revisions', 'inspect_attempt',
            }
            # The legacy standalone CLI may still create/migrate a ledger on
            # its explicit mutation path pending owner adapter cutover.
            if args.action in {'pause_task', 'resume_task', 'add_item'}:
                store = Store.open_existing(args.db, pause_client=True)
            else:
                store = Store.open_existing(args.db) if pure_read else Store(args.db)
            raw = Path(args.input).read_text(encoding='utf-8-sig') if args.input else sys.stdin.read()
            arguments = json.loads(raw.removeprefix('\ufeff') or '{}')
            if args.action == 'claim' and isinstance(arguments, dict) and 'session_id' not in arguments:
                # A one-shot CLI belongs to its invoking shell. A shared MCP or
                # HTTP server's process environment cannot identify each caller.
                thread_id = os.environ.get('CODEX_THREAD_ID', '').strip()
                if thread_id:
                    arguments['session_id'] = thread_id
            _require_public_action(args.action)
            data = store.call(args.action, arguments)
            print(json.dumps({'ok': True, 'data': data}, ensure_ascii=False, indent=2))
        except BrowserReviewError as error:
            print(json.dumps({'ok': False, 'code': error.code, 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
            return 1
        except PauseRouteError as error:
            print(json.dumps({'ok': False, 'code': error.code, 'operation_id': error.operation_id,
                              'error': str(error)}, ensure_ascii=False), file=sys.stderr)
            return 1
        except WriterFenceError as error:
            print(json.dumps({'ok': False, 'code': str(error), 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
            return 1
        except sqlite3.Error as error:
            print(json.dumps(_ledger_read_error(error), ensure_ascii=False), file=sys.stderr)
            return 1
        except Exception as error:
            print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
