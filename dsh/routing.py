"""Resolve a DSH workspace and optional project label to one native Toolkit queue."""
from contextlib import nullcontext
from pathlib import Path
import os
import json
import time


def workspace_path(raw, cfg=None):
    path = Path(raw).expanduser()
    aliases = (cfg or {}).get("workspace_aliases") or {}
    if aliases:
        norm_raw = os.path.normcase(str(path.resolve() if path.exists() else path).rstrip("\\/"))
        for src, dst in aliases.items():
            src_p = Path(src).expanduser()
            norm_src = os.path.normcase(str(src_p.resolve() if src_p.exists() else src_p).rstrip("\\/"))
            if norm_raw == norm_src:
                path = Path(dst).expanduser()
                break
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("Choose an existing absolute workspace directory")
    return path.resolve()


def registry(con):
    con.execute("""CREATE TABLE IF NOT EXISTS dsh_workspace_queues (
        workspace TEXT NOT NULL, project_tag TEXT NOT NULL,
        queue TEXT NOT NULL UNIQUE REFERENCES tasks(id), PRIMARY KEY(workspace,project_tag))""")


def read_live_binding(store, cfg):
    """Read the same canonical owning binding used for SDK policy validation."""
    path = cfg.get('_binding_file')
    if path:
        path = Path(path)
        if not path.is_absolute() or path.resolve() != path or not path.is_file():
            raise ValueError('The supervisor route binding is not a canonical file')
        live = json.loads(path.read_text(encoding='utf-8-sig'))
    else:
        live = cfg.get('_route_owner', cfg)
    if not isinstance(live, dict):
        raise ValueError('The supervisor route binding is not an object')
    if live.get('db') and Path(live['db']).resolve() != Path(store.db).resolve():
        raise ValueError('The supervisor route binding ledger changed')
    return live


def supervisor_configures(cfg, queue):
    return queue in ((cfg.get('supervisor') or {}).get('routes') or {})


def supervisor_registered(con, queue):
    row = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?', (queue,)).fetchone()
    registered = json.loads(row['scope']) if row else {}
    return bool(registered.get('supervisor_route') or 'supervisor_item_ids' in registered)


def _require_workspace_scope(con, cfg, queue):
    if supervisor_registered(con, queue) or (queue != cfg['queue'] and supervisor_configures(cfg, queue)):
        raise ValueError('A supervisor-owned original requires its exact route, not a workspace route')


def _normalized_workspace(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        path = Path(raw)
        if path.is_absolute() and path.is_dir():
            return os.path.normcase(os.path.normpath(str(path.resolve())))
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _record_scope(con, cfg):
    # Persist route identity for the UI and the actual worker to share. Only
    # dispatch metadata is copied, never credentials or the full host config.
    scope = {k:cfg[k] for k in ('queue','workspace','project_tag','dispatch_plan') if k in cfg}
    row = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?', (cfg['queue'],)).fetchone()
    previous = json.loads(row['scope']) if row else {}
    if row and not isinstance(previous, dict):
        scope['supervisor_item_ids'] = []
    elif 'supervisor_item_ids' in previous:
        # The same workspace may be spelled differently on Windows. A
        # refresh must never inherit old approvals into a different scope or
        # silently widen an explicitly constrained route to unrestricted.
        old_path = _normalized_workspace(previous.get('workspace'))
        new_path = _normalized_workspace(scope.get('workspace'))
        restricted = previous['supervisor_item_ids']
        same_scope = (old_path is not None and old_path == new_path
                      and previous.get('project_tag') == scope.get('project_tag')
                      and previous.get('queue') == scope.get('queue'))
        scope['supervisor_item_ids'] = list(restricted) if (
            same_scope and isinstance(restricted, list)
            and all(isinstance(ident, str) for ident in restricted)) else []
    con.execute('INSERT INTO dsh_provider_routes(queue_id,scope,updated) VALUES(?,?,?) '
                'ON CONFLICT(queue_id) DO UPDATE SET scope=excluded.scope,updated=excluded.updated',
                (cfg['queue'],json.dumps(scope,ensure_ascii=False,sort_keys=True),time.time()))


def register_worker_scope(store, cfg, *, transaction=None):
    with (store.tx() if transaction is None else nullcontext(transaction)) as con:
        # A restricted primary can refresh only from its actual canonical host
        # binding. An ad-hoc workspace route cannot adopt a supervisor original.
        registered = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?',
                                 (cfg['queue'],)).fetchone()
        old = json.loads(registered['scope']) if registered else {}
        bound_primary = False
        if 'supervisor_item_ids' in old and not old.get('supervisor_route') and cfg.get('_binding_file'):
            live = read_live_binding(store, cfg)
            bound_primary = (live.get('queue') == cfg['queue'] and
                             _normalized_workspace(live.get('workspace')) == _normalized_workspace(cfg['workspace']))
        if not bound_primary:
            _require_workspace_scope(con, cfg, cfg['queue'])
        tag = store._classification(con,cfg['queue'])['project_tag']
        scope = {**cfg,'workspace':str(Path(cfg['workspace']).resolve()),'project_tag':tag}
        _record_scope(con,scope)
        if bound_primary:
            persisted = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?',
                                    (cfg['queue'],)).fetchone()
            scope['supervisor_item_ids'] = json.loads(persisted['scope'])['supervisor_item_ids']
    return scope


def secondary_scope(cfg, workspace, tag, queue):
    # The publisher, Oracle, and any pre-authorized batch belong to the primary
    # deployment. A matching tag selects a board, never another scope's access.
    return {**{k: cfg[k] for k in ("python", "db", "launcher")},
            "workspace": str(workspace), "project_tag": tag, "queue": queue}


def resolve_scope(store, cfg, args, *, create=False, transaction=None):
    """The no-workspace CLI contract addresses the installed primary queue."""
    primary = Path(cfg["workspace"]).resolve()
    workspace = workspace_path(args["workspace"], cfg) if "workspace" in args else primary
    with (store.tx() if transaction is None else nullcontext(transaction)) as con:
        store.row(con, "tasks", cfg["queue"])
        primary_tag = store._classification(con, cfg["queue"])["project_tag"]
        defaults = {Path(k): v for k, v in cfg.get("workspace_defaults", {}).items()}
        default = primary_tag if workspace == primary else None
        if "workspace" in args:
            default = defaults.get(workspace, default)
        tag = store._classification_values(args.get("project_tag", default))["project_tag"]
        if workspace == primary and tag == primary_tag:
            _require_workspace_scope(con, cfg, cfg["queue"])
            scope = {**cfg, "workspace":str(workspace), "project_tag":tag}
            _record_scope(con,scope)
            return scope
        registry(con)
        identity = (str(workspace), tag or "")
        row = con.execute("SELECT queue FROM dsh_workspace_queues WHERE workspace=? AND project_tag=?", identity).fetchone()
        queue = row["queue"] if row else None
        if queue and store._classification(con, queue)["project_tag"] != tag:
            raise ValueError("This queue was reclassified outside the workspace binding; reconcile its label before dispatch.")
        if queue is None and create:
            title = f"{tag or workspace.name} delivery queue · {workspace}"
            queue = store._create_task_locked(con, title, f"Deliver authorized work in {workspace} through YonCode and review the evidence.", project_tag=tag)
            con.execute("INSERT INTO dsh_workspace_queues VALUES(?,?,?)", (*identity, queue))
        if queue is not None:
            _require_workspace_scope(con, cfg, queue)
            _record_scope(con,secondary_scope(cfg,workspace,tag,queue))
    return secondary_scope(cfg, workspace, tag, queue)



def resolve_scope_snapshot(store, cfg, args):
    """Read exactly the existing authorized route, without registration/DDL."""
    primary = Path(cfg["workspace"]).resolve()
    workspace = workspace_path(args["workspace"], cfg) if "workspace" in args else primary
    with store.read_snapshot() as con:
        store.row(con, "tasks", cfg["queue"])
        primary_tag = store._classification(con, cfg["queue"])["project_tag"]
        defaults = {Path(k): v for k, v in cfg.get("workspace_defaults", {}).items()}
        default = primary_tag if workspace == primary else None
        if "workspace" in args:
            default = defaults.get(workspace, default)
        tag = store._classification_values(args.get("project_tag", default))["project_tag"]
        if workspace == primary and tag == primary_tag:
            return {**cfg, "workspace": str(workspace), "project_tag": tag}
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_workspace_queues'").fetchone():
            return secondary_scope(cfg, workspace, tag, None)
        row = con.execute("SELECT queue FROM dsh_workspace_queues WHERE workspace=? AND project_tag=?",
                          (str(workspace), tag or "")).fetchone()
        queue = row["queue"] if row else None
        if queue and store._classification(con, queue)["project_tag"] != tag:
            raise ValueError("This queue was reclassified outside the workspace binding; reconcile its label before dispatch.")
        return secondary_scope(cfg, workspace, tag, queue)

def worker_scope(store, cfg, queue):
    if queue == cfg["queue"]:
        return resolve_scope(store,cfg,{})
    with store.read_snapshot() as con:
        _require_workspace_scope(con, cfg, queue)
        has_registry = con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_workspace_queues'").fetchone()
        row = (con.execute("SELECT workspace,project_tag FROM dsh_workspace_queues WHERE queue=?",
                           (queue,)).fetchone() if has_registry else None)
        if row and store._classification(con,queue)['project_tag'] != (row['project_tag'] or None):
            raise ValueError("This queue was reclassified outside the workspace binding; reconcile its label before dispatch.")
    if not row:
        raise ValueError("Unknown workspace queue")
    return secondary_scope(cfg, row["workspace"], row["project_tag"] or None, queue)


def supply_configured_originals(store, cfg, queue):
    """Use an existing exact host grant to supply the ordinary dispatcher.

    A concrete pending original already named in the live host binding needs
    no second model decision merely to register that same execution route.
    Keep the existing row, generation, dependencies, scope and claim guards.
    Ambiguous intake, unknown effects and recovery remain the existing
    supervisor's responsibility. Never derive authority from a project label.
    """
    live = read_live_binding(store, cfg)
    if live.get('queue') != cfg.get('queue'):
        raise ValueError('The owning primary queue changed; reload the dispatcher')
    with store.tx() as con:
        return supply_configured_originals_locked(con, store, live, queue)


def supply_configured_originals_locked(con, store, live, queue):
    """Register exact original routes within the caller-owned writer transaction."""
    from supervisor_actions import _route_locked
    from work_handoff import remaining

    options = live.get('supervisor') or {}
    route = (options.get('routes') or {}).get(queue)
    if queue == live['queue'] or queue not in options.get('task_ids', []) or not isinstance(route, dict):
        return []
    allowed = route.get('item_ids')
    if not isinstance(allowed, list) or not allowed:
        # Unscoped task routes may belong to a decomposition or a shared
        # historical ledger. Never widen their item authority automatically.
        return []
    if any(not isinstance(ident, str) or not ident for ident in allowed):
        raise ValueError('The configured original item whitelist is invalid')
    registered_ids = set()
    supplied = []
    task = store.row(con, 'tasks', queue)
    if task['paused']:
        return []
    tag = store._classification(con, queue)['project_tag']
    board_tag = live.get('board_project_tag', store._classification(con, live['queue'])['project_tag'])
    if tag != route.get('project_tag') or (board_tag and tag == board_tag):
        raise ValueError('Configured original route does not match the private project scope')
    row = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?', (queue,)).fetchone()
    if row:
        existing = json.loads(row['scope'])
        if 'supervisor_item_ids' in existing:
            registered_ids = set(existing['supervisor_item_ids'])
        elif existing.get('supervisor_route'):
            # Do not replace an already established task-wide route.
            return []
    # Preserve ledger order, avoid a query variable limit on large queues,
    # and never interpret an allowlisted ID as authority over its siblings.
    allowed_ids = set(allowed)
    for row in con.execute("SELECT * FROM items WHERE task_id=? AND state='pending' ORDER BY rowid", (queue,)):
        item = dict(row)
        if item['id'] not in allowed_ids or item['id'] in registered_ids:
            continue
        if item['kind'] != 'manual' or store._is_obsolete(con, item['id']):
            continue
        if store._supervision_dispatch_hold(con, item):
            continue
        if con.execute("SELECT 1 FROM attempts WHERE item_id=? AND status IN ('running','unknown')",
                       (item['id'],)).fetchone():
            continue
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_item_plans'").fetchone() and con.execute(
                'SELECT 1 FROM dsh_item_plans WHERE plan_id=?', (queue,)).fetchone():
            continue
        decoded = store.decode(item)
        payload = decoded['payload']
        brief, criteria = payload.get('brief'), payload.get('criteria') or payload.get('acceptance')
        if (not isinstance(brief, str) or not brief.strip() or
                not isinstance(criteria, str) or not criteria.strip() or
                payload.get('non_delivery_followup') or payload.get('source_task') or
                decoded['checkpoint'].get('reuse_only')):
            continue
        if not remaining(con, store, route, decoded, readonly=True)[2]:
            continue
        bound = _route_locked(store, con, queue, live, item)
        registered_ids = set(bound['supervisor_item_ids'])
        supplied.append(item['id'])
        store.event(con, queue, item['id'], 'dispatch_intake_supplied',
                    {'generation': item['attempt'], 'source': 'exact_live_host_route',
                     'queue_id': queue, 'workspace': bound['workspace'], 'project_tag': tag})
    return supplied


def exact_supervisor_route(con, store, cfg, queue, *, reviewed_item_id=None):
    """Read the intersection of host configuration and reviewed IDs, never a new queue."""
    options = cfg.get('supervisor') or {}
    routes = options.get('routes') or {}
    if queue != cfg.get('queue') and queue not in routes and cfg.get('auto_dispatch_new_tasks'):
        row = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?', (queue,)).fetchone()
        scope = json.loads(row[0]) if row else {}
        tags = cfg['auto_dispatch_new_tasks']
        classification = store._classification(con, queue)
        if (scope.get('default_owner') and scope['default_owner'] == cfg.get('queue')
                and scope.get('queue') == queue and scope.get('supervisor_route') is True
                and 'supervisor_item_ids' not in scope and 'dispatch_plan' not in scope
                and isinstance(tags, list) and scope['project_tag'] in tags
                and not classification['for_fun'] and classification['project_tag'] == scope['project_tag']
                and workspace_path(cfg['workspace']) == Path(scope['workspace'])
                and cfg.get('db') and Path(cfg['db']).resolve() == Path(store.db)):
            # The host delegates ordinary new originals only, never imports,
            # checklist steps or linked diagnostics attached subsequently.
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'dsh_item_plans' in tables and con.execute(
                    'SELECT 1 FROM dsh_item_plans WHERE plan_id=?', (queue,)).fetchone():
                raise ValueError('A plan step cannot inherit default dispatch')
            exclude = ('AND NOT EXISTS (SELECT 1 FROM dsh_issue_details d WHERE d.item_id=i.id)'
                       if 'dsh_issue_details' in tables else '')
            ids = [r[0] for r in con.execute(f'''SELECT id FROM items i WHERE task_id=? AND kind='manual'
                   AND NOT coalesce(json_extract(payload,'$.non_delivery_followup'),0)
                   AND json_extract(payload,'$.source_task') IS NULL
                   AND json_extract(payload,'$.related_original_item_id') IS NULL {exclude}''', (queue,))]
            if reviewed_item_id is not None and reviewed_item_id not in ids:
                raise ValueError('Not an ordinary original')
            return {**scope, 'supervisor_item_ids': ids}
    if queue == cfg.get('queue') or queue not in options.get('task_ids', []) or queue not in routes:
        raise ValueError('No separate host-configured supervisor route for this original task')
    exact = routes[queue]
    if exact.get('queue', queue) != queue:
        raise ValueError('A supervisor route must stay on its exact original task')
    workspace = workspace_path(exact['workspace'])
    tag = exact.get('project_tag')
    row = con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?', (queue,)).fetchone()
    registered = json.loads(row['scope']) if row else None
    if (store._classification(con, queue)['project_tag'] != tag or not registered or
            registered.get('queue') != queue or Path(registered['workspace']).resolve() != workspace or
            registered.get('project_tag') != tag or
            registered.get('dispatch_plan') != exact.get('dispatch_plan')):
        raise ValueError('The configured supervisor route does not match the original registered scope')
    if 'item_ids' in exact or 'supervisor_item_ids' in registered or reviewed_item_id is not None:
        board_tag = (cfg['board_project_tag'] if 'board_project_tag' in cfg else
                     store._classification(con, cfg['queue'])['project_tag'])
        if board_tag and board_tag == tag:
            raise ValueError('Exact historical supply requires a project outside the member board')
        allowed = exact.get('item_ids', [])
        reviewed = registered.get('supervisor_item_ids', [])
        if (not isinstance(allowed,list) or not isinstance(reviewed,list) or
                any(not isinstance(i,str) or not i for i in allowed + reviewed)):
            raise ValueError('The supervisor route item whitelist is invalid')
        ids = sorted(set(allowed) & set(reviewed))
        if reviewed_item_id is not None and reviewed_item_id not in ids:
            raise ValueError('This historical original has no exact reviewed route')
        return {**exact, 'workspace': str(workspace), 'supervisor_item_ids': ids}
    return {**exact, 'workspace': str(workspace)}


def guarded_execution_route(con, store, cfg):
    """Return current exact authority, or fail closed instead of broadening a route."""
    queue = cfg['queue']
    live = read_live_binding(store, cfg)
    is_exact = cfg.get('_supervisor_route') or 'supervisor_item_ids' in cfg
    if (not is_exact and not supervisor_registered(con, queue)
            and not (queue != live.get('queue') and supervisor_configures(live, queue))):
        return None
    if not is_exact:
        raise ValueError('A supervisor-owned original requires its exact route, not a workspace route')
    exact = exact_supervisor_route(con, store, live, queue)
    if (Path(exact['workspace']) != Path(cfg['workspace']).resolve() or
            exact.get('project_tag') != cfg.get('project_tag') or
            exact.get('dispatch_plan') != cfg.get('dispatch_plan')):
        raise ValueError('The supervisor execution scope changed before launch')
    return exact


def checked_launch(con, store, cfg, item):
    """Check again after asynchronous claim, immediately before provider invocation."""
    exact = guarded_execution_route(con, store, cfg)
    if exact is None:
        return
    current = store.owned(con, item['id'], item['claim_token'])
    if current['task_id'] != cfg['queue'] or current['attempt'] != item['attempt']:
        raise ValueError('The exact supervisor launch belongs to a different original or generation')
    if ('supervisor_item_ids' in exact and item['id'] not in exact['supervisor_item_ids']):
        raise ValueError('This historical original no longer has an exact reviewed route')
    if store.row(con, 'tasks', current['task_id'])['paused'] or store._is_obsolete(con, item['id']):
        raise ValueError('The exact supervisor original is paused or obsolete')
    if not store._original_step_available(con, item['id']):
        raise ValueError('This original already has an unresolved execution or revision')


def existing_worker_scope(store, con, cfg, queue):
    """Discover one existing route in caller's read snapshot. Never register it."""
    tag = store._classification(con, queue)["project_tag"]
    row = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (queue,)).fetchone()
    persisted = json.loads(row["scope"]) if row else {}
    _require_workspace_scope(con, cfg, queue)
    if queue == cfg["queue"]:
        workspace = str(Path(cfg["workspace"]).resolve())
        scope = {**cfg, "workspace": workspace, "project_tag": tag}
    else:
        bound = con.execute("SELECT workspace,project_tag FROM dsh_workspace_queues WHERE queue=?",
                            (queue,)).fetchone()
        if not bound or (bound["project_tag"] or None) != tag:
            raise ValueError("The existing workspace queue has no matching project route")
        workspace = bound["workspace"]
        scope = secondary_scope(cfg, workspace, tag, queue)
    if (persisted.get("queue"), persisted.get("workspace"), persisted.get("project_tag"),
            persisted.get("dispatch_plan")) != (queue, workspace, tag, scope.get("dispatch_plan")):
        raise ValueError("The existing DSH route differs from the installed binding")
    return scope
