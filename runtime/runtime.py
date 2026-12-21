"""Durable business tasks, independent of the browser and model harness."""
import json
import sqlite3
import time
import uuid
from functools import cache
from pathlib import Path
from urllib.parse import quote
from ledger_connections import (LEDGER_SCHEMA_VERSION, apply_schema_sql, read_snapshot,
                                schema_version, write_transaction, intake_transaction)
from ledger_commands import SCHEMA as LEDGER_COMMAND_SCHEMA
from ledger_pause_route import PauseRouteError, existing_route, read_route
from ledger_writer_fence import reject_legacy_connection
from ledger_dsh_schema import migrate as migrate_dsh_schema
from ledger_workbench_schema import SCHEMA as LEDGER_WORKBENCH_SCHEMA
from browser_eval_local import ACTIONS as BROWSER_EVAL_ACTIONS, call_browser_review
from xlsx_range import retry_hold
from orchestration import OrchestrationMixin, SCHEMA as ORCHESTRATION_SCHEMA, ACTIONS as ORCHESTRATION_ACTIONS, budget_exhausted
from versioning import VersioningMixin, SCHEMA as VERSION_SCHEMA, ACTIONS as VERSION_ACTIONS
from recovery import RecoveryMixin, SCHEMA as RECOVERY_SCHEMA, ACTIONS as RECOVERY_ACTIONS
from session import SessionMixin, session_identity, ACTIONS as SESSION_ACTIONS
from classification import ClassificationMixin, SCHEMA as CLASSIFICATION_SCHEMA, ACTIONS as CLASSIFICATION_ACTIONS
from agent_activity import SCHEMA as ACTIVITY_SCHEMA, record_contact
from provider_admission import ProviderAdmissionMixin, SCHEMA as PROVIDER_ADMISSION_SCHEMA, migrate as migrate_provider_intents
import provider_capacity
from task_outputs import OutputMixin, SCHEMA as OUTPUT_SCHEMA, ACTIONS as OUTPUT_ACTIONS, output_folder, output_history
from exploration import ExplorationMixin, SCHEMA as EXPLORATION_SCHEMA, ACTIONS as EXPLORATION_ACTIONS, validate_failure_receipt
from attempt_evidence import AttemptEvidenceMixin, SCHEMA as ATTEMPT_EVIDENCE_SCHEMA, ACTIONS as ATTEMPT_EVIDENCE_ACTIONS
from knowledge_index import KnowledgeIndexMixin, SCHEMA as KNOWLEDGE_SCHEMA, ACTIONS as KNOWLEDGE_ACTIONS
from supervision import SupervisionMixin as FollowupMixin, SCHEMA as FOLLOWUP_SCHEMA, ACTIONS as FOLLOWUP_ACTIONS
from scheduler_pool import SCHEMA as SCHEDULER_POOL_SCHEMA
from supervisor_state import SupervisionMixin, CONDUCTOR_DIRECT_SCHEMA, SCHEMA as SUPERVISION_SCHEMA, ACTIONS as SUPERVISION_ACTIONS
from task_archive import archived_task_ids
from task_progress import dependency_progress


class TaskError(ValueError):
    pass


@cache
def recorder_opener():
    # Most stdio sessions never import a Recorder run. Keep the HTTP stack
    # out of those sessions, and keep loopback requests off ambient proxies.
    from urllib.request import ProxyHandler, build_opener
    return build_opener(ProxyHandler({}))


def text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise TaskError(f"{name} must be nonempty text")
    return value.strip()


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


class Store(SupervisionMixin, ProviderAdmissionMixin, FollowupMixin, KnowledgeIndexMixin, AttemptEvidenceMixin, ExplorationMixin, OutputMixin, ClassificationMixin, VersioningMixin, RecoveryMixin, OrchestrationMixin, SessionMixin):
    validate_failure_receipt = staticmethod(validate_failure_receipt)
    def __init__(self, db, *, initialize=True, pause_client=False, owner_route_only=False):
        self.db = str(Path(db).resolve())
        # Never inherit the OS owner's online pause identity in an unrelated
        # HTTP, MCP, background or other unproven caller adapter.
        self._pause_client = pause_client
        self._owner_route_only = owner_route_only
        if not initialize:
            return
        # Legacy construction remains compatible for existing standalone tools
        # and old ledgers. Established versioned ledgers never re-run migration.
        # Pure and online adapters must instead call open_existing().
        path = Path(self.db)
        if path.is_file():
            with read_snapshot(path, timeout=2) as con:
                version = schema_version(con)
            if version == LEDGER_SCHEMA_VERSION:
                return
            if version == 1:
                raise TaskError('Ledger schema v1 needs explicit offline init; online clients cannot migrate')
            if version != 0:
                raise TaskError(f'Unsupported ledger schema version: {version}')
        self._bootstrap_schema()

    @classmethod
    def open_existing(cls, db, *, pause_client=False, owner_route_only=False):
        # No mkdir/create, DDL, registration, or reconciliation in a reader.
        return cls(db, initialize=False, pause_client=pause_client, owner_route_only=owner_route_only)

    @classmethod
    def bootstrap(cls, db):
        # Explicit initialization under the caller's maintenance exclusion.
        store = cls.open_existing(db)
        store._bootstrap_schema()
        return store

    def _bootstrap_schema(self):
        Path(self.db).parent.mkdir(parents=True, exist_ok=True)
        with write_transaction(self.db, timeout=15, create=True, preflight=reject_legacy_connection) as con:
            version = schema_version(con)
            if version in (1, LEDGER_SCHEMA_VERSION):
                # A fresh schema already includes this additive extension. Existing v2
                # readers remain compatible; only explicit bootstrap installs it.
                apply_schema_sql(con, CONDUCTOR_DIRECT_SCHEMA)
                if version == LEDGER_SCHEMA_VERSION:
                    self._ensure_columns(con)
                    return
                for ddl in (
                        ORCHESTRATION_SCHEMA, VERSION_SCHEMA, RECOVERY_SCHEMA, CLASSIFICATION_SCHEMA,
                        ACTIVITY_SCHEMA, OUTPUT_SCHEMA, EXPLORATION_SCHEMA, ATTEMPT_EVIDENCE_SCHEMA, KNOWLEDGE_SCHEMA,
                        FOLLOWUP_SCHEMA, SCHEDULER_POOL_SCHEMA, PROVIDER_ADMISSION_SCHEMA, SUPERVISION_SCHEMA,
                        LEDGER_COMMAND_SCHEMA, LEDGER_WORKBENCH_SCHEMA):
                    apply_schema_sql(con, ddl)
                self._ensure_columns(con)
                migrate_provider_intents(con)
                provider_capacity.schema(con)
                migrate_dsh_schema(con)
                con.execute(f'PRAGMA user_version={LEDGER_SCHEMA_VERSION}')
                return
            if version != 0:
                raise TaskError(f'Unsupported ledger schema version: {version}')
            apply_schema_sql(con, '''
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS items (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
                    key TEXT NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL,
                    payload TEXT NOT NULL, deps TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', checkpoint TEXT NOT NULL DEFAULT '{}',
                    worker TEXT, claim_token TEXT, lease_until REAL, attempt INTEGER NOT NULL DEFAULT 0,
                    evidence TEXT, UNIQUE(task_id, key));
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                    item_id TEXT, action TEXT NOT NULL, data TEXT NOT NULL, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (
                    bridge TEXT NOT NULL, run_id TEXT NOT NULL, item_id TEXT NOT NULL,
                    snapshot TEXT NOT NULL, PRIMARY KEY(bridge,run_id));
                CREATE UNIQUE INDEX IF NOT EXISTS one_credit_per_run ON runs(run_id);
            ''')
            for ddl in (
                    ORCHESTRATION_SCHEMA, VERSION_SCHEMA, RECOVERY_SCHEMA, CLASSIFICATION_SCHEMA,
                    ACTIVITY_SCHEMA, OUTPUT_SCHEMA, EXPLORATION_SCHEMA, ATTEMPT_EVIDENCE_SCHEMA, KNOWLEDGE_SCHEMA,
                    FOLLOWUP_SCHEMA, SCHEDULER_POOL_SCHEMA, PROVIDER_ADMISSION_SCHEMA, SUPERVISION_SCHEMA, LEDGER_COMMAND_SCHEMA, LEDGER_WORKBENCH_SCHEMA):
                apply_schema_sql(con, ddl)
            self._ensure_columns(con)
            migrate_provider_intents(con)
            provider_capacity.schema(con)
            migrate_dsh_schema(con)
            con.execute(f'PRAGMA user_version={LEDGER_SCHEMA_VERSION}')

    @staticmethod
    def _ensure_columns(con):
        """Add columns introduced after a database was created."""
        item_columns = {row[1] for row in con.execute('PRAGMA table_info(items)')}
        if 'session_id' not in item_columns:
            con.execute('ALTER TABLE items ADD COLUMN session_id TEXT')
        existing = {row[1] for row in con.execute('PRAGMA table_info(automation)')}
        for name, ddl in (('checkpoint_every', 'INTEGER NOT NULL DEFAULT 0'),
                          ('checkpoint_turns', 'INTEGER NOT NULL DEFAULT 0')):
            if existing and name not in existing:
                con.execute('ALTER TABLE automation ADD COLUMN %s %s' % (name, ddl))
        receipt_cols = {row[1] for row in con.execute('PRAGMA table_info(exploration_receipts)')}
        if receipt_cols and 'failure_level' not in receipt_cols:
            con.execute("ALTER TABLE exploration_receipts ADD COLUMN failure_level TEXT NOT NULL DEFAULT 'path_failure'")

    def tx(self):
        # Remaining legacy mutation entrypoints use their existing timeout.
        # New owner commands have the separate bounded transaction contract.
        return write_transaction(self.db, timeout=15, preflight=reject_legacy_connection)

    def read_snapshot(self):
        return self.existing_read_snapshot(self.db)

    @staticmethod
    def existing_read_snapshot(db):
        return read_snapshot(db)

    @staticmethod
    def event(con, task_id, item_id, action, data):
        con.execute('INSERT INTO events(task_id,item_id,action,data,at) VALUES(?,?,?,?,?)',
                    (task_id, item_id, action, packed(data), time.time()))

    @staticmethod
    def row(con, table, ident):
        row = con.execute(f'SELECT * FROM {table} WHERE id=?', (ident,)).fetchone()
        if row is None:
            if table == 'tasks':
                as_item = con.execute('SELECT task_id, key FROM items WHERE id=?', (ident,)).fetchone()
                if as_item is not None:
                    raise TaskError(
                        f"Unknown tasks id: {ident} (this UUID is an item_id for key={as_item['key']!r}; "
                        f"its parent task_id is {as_item['task_id']})"
                    )
            raise TaskError(f"Unknown {table} id: {ident}")
        return dict(row)

    @staticmethod
    def decode(row):
        result = dict(row)
        # An unreadable prerequisite list must never look like "ready".
        defaults = {'payload': {}, 'deps': [None], 'checkpoint': {}, 'evidence': None}
        for key in ('payload', 'deps', 'checkpoint', 'evidence'):
            if key in result and result[key] is not None:
                try:
                    result[key] = json.loads(result[key])
                except (TypeError, ValueError):
                    result[key] = defaults[key]
        if 'deps' in result and (not isinstance(result['deps'], list)
                                 or not all(isinstance(dep, str) for dep in result['deps'])):
            result['deps'] = [None]
        return result

    def _create_task_locked(self, con, title, goal, project_tag=None, for_fun=False):
        classification = self._classification_values(project_tag, for_fun)
        ident = str(uuid.uuid4())
        con.execute('INSERT INTO tasks VALUES(?,?,?,?,?)',
                    (ident, text(title, 'title'), text(goal, 'goal'), 0, time.time()))
        self.event(con, ident, None, 'created', {})
        self._ensure_versions(con, ident)
        self._write_classification(con, ident, classification)
        self._ensure_output_folder(con, ident)
        return ident

    def intake(self):
        return intake_transaction(self.db, preflight=reject_legacy_connection)

    def create_task(self, title, goal, project_tag=None, for_fun=False):
        with self.intake() as con:
            ident = self._create_task_locked(con, title, goal, project_tag, for_fun)
            binding = getattr(self, '_dispatch_binding', None)
            if binding and not for_fun and binding.is_file():
                host = json.loads(binding.read_text(encoding='utf-8-sig'))
                tag = self._classification(con, ident)['project_tag']
                tags = host.get('auto_dispatch_new_tasks')
                if (isinstance(tags, list) and tag in tags and host.get('db')
                        and Path(host['db']).resolve() == Path(self.db)):
                    workspace = Path(host['workspace'])
                    if not workspace.is_absolute() or not workspace.is_dir():
                        raise TaskError('Default dispatch requires the bound workspace')
                    self.row(con, 'tasks', host['queue'])
                    scope = dict(queue=ident, workspace=str(workspace.resolve()), project_tag=tag,
                                 supervisor_route=True, default_owner=host['queue'])
                    con.execute('INSERT INTO dsh_provider_routes(queue_id,scope,updated) VALUES(?,?,?)',
                                (ident, json.dumps(scope), time.time()))
                    self.event(con, ident, None, 'default_dispatch_bound', scope)
            # Capture the response before commit so a contended second read
            # cannot report failure after a non-idempotent root was created.
            return {**self._task_snapshot(con, ident), 'ledger_snapshot': self._read_revision(con)}

    def add_item(self, task_id, key, title, depends_on=None, payload=None, kind='manual', validator=None, *,
                 item_id=None, resources=None, operation_id=None, expected_goal_revision=None,
                 expected_plan_revision=None):
        owner_args = any(value is not None for value in
                         (operation_id, expected_goal_revision, expected_plan_revision))
        route = existing_route(self.db) if self._pause_client or owner_args else None
        if route is not None:
            if not self._pause_client or item_id is not None:
                raise PauseRouteError('owner_client_adapter_not_authorized', operation_id)
            from ledger_online_pause import submit_intake
            result = submit_intake(route, task_id, operation_id=operation_id,
                                   expected_goal_revision=expected_goal_revision,
                                   expected_plan_revision=expected_plan_revision,
                                   params={'key': key, 'title': title, 'depends_on': depends_on,
                                           'payload': payload, 'kind': kind, 'validator': validator,
                                           'resources': resources})
            if result.status != 'committed':
                raise PauseRouteError(result.code or result.status, operation_id)
            receipt = result.value
            if not receipt or receipt.get('task_id') != task_id or receipt.get('operation_id') != operation_id:
                raise PauseRouteError('owner_ack_unknown', operation_id)
            if self._owner_route_only:
                return receipt
            try:
                with self.read_snapshot() as con:
                    return {**self.decode(self.row(con, 'items', receipt['id'])), 'intake_receipt': receipt}
            except (TaskError, OSError, sqlite3.Error):
                return {**receipt, 'intake_receipt': receipt, 'projection_freshness': 'unavailable'}
        if self._owner_route_only or owner_args:
            raise PauseRouteError('owner_intake_route_not_activated', operation_id)
        with self.intake() as con:
            return self.add_local_item_locked(con, task_id, key, title, depends_on, payload, kind,
                                             validator, item_id=item_id, resources=resources)

    def add_local_item_locked(self, con, task_id, key, title, depends_on=None, payload=None,
                              kind='manual', validator=None, *, item_id=None, resources=None):
        # A route may have been activated while this caller was waiting.
        if read_route(con) is not None:
            raise PauseRouteError('owner_client_adapter_not_authorized')
        return self._add_item_locked(con, task_id, key, title, depends_on, payload, kind,
                                     validator, item_id=item_id, resources=resources)

    def _add_item_locked(self, con, task_id, key, title, depends_on=None, payload=None, kind='manual', validator=None, *, item_id=None, resources=None):
        """Publish an item and its requirements inside the caller's transaction."""
        key, title = text(key, 'key'), text(title, 'title')
        depends_on = [] if depends_on is None else depends_on
        payload = {} if payload is None else payload
        if kind not in ('manual', 'browser') or not isinstance(payload, dict):
            raise TaskError('kind must be manual/browser; payload must be an object')
        if not isinstance(depends_on, list) or any(not isinstance(d, str) for d in depends_on):
            raise TaskError('depends_on must be an array of item IDs')
        deps = sorted(set(depends_on))
        self.row(con, 'tasks', task_id)
        old = con.execute('SELECT * FROM items WHERE task_id=? AND key=?', (task_id, key)).fetchone()
        if old:
            if (old['title'], old['kind'], old['payload'], old['deps']) != (title, kind, packed(payload), packed(deps)):
                raise TaskError('Item key already exists with different content')
            if resources is not None:
                self._set_resources_locked(con, old['id'], resources)
            return self.decode(old)
        from sample_original import reject_child
        reject_child(con,task_id,payload)
        for dep in deps:
            if self.row(con, 'items', dep)['task_id'] != task_id:
                raise TaskError('Dependencies must belong to the same task')
        ident = str(uuid.UUID(item_id)) if item_id is not None else str(uuid.uuid4())
        con.execute('INSERT INTO items(id,task_id,key,title,kind,payload,deps) VALUES(?,?,?,?,?,?,?)',
                    (ident, task_id, key, title, kind, packed(payload), packed(deps)))
        self.event(con, task_id, ident, 'item_added', {'key': key})
        if validator is not None:
            self._set_validator_locked(con, ident, validator)
        if resources is not None:
            # Publish the item and its field requirements together so a
            # concurrent dispatcher never sees an unprotected assignment.
            self._set_resources_locked(con, ident, resources)
        return self.decode(self.row(con, 'items', ident))

    def recover_locked(self, con):
        rows = con.execute("SELECT * FROM items WHERE state='running' AND (lease_until IS NULL OR lease_until<=?)", (time.time(),)).fetchall()
        self._expire_claim_rows_locked(con,rows)
        self._reconcile_attempts(con)
        return len(rows)

    def _recover_scoped_locked(self, con, task_id, now, limit):
        rows=con.execute("""SELECT * FROM items WHERE task_id=? AND state='running' AND (lease_until IS NULL OR lease_until<=?)
                           ORDER BY COALESCE(lease_until,0),rowid LIMIT ?""",(task_id,now,limit)).fetchall()
        self._expire_claim_rows_locked(con,rows)
        self._reconcile_attempts(con,task_id=task_id,limit=limit)
        return len(rows)

    def _expire_claim_rows_locked(self, con, rows):
        for row in rows:
            con.execute("UPDATE items SET state='needs_verification',claim_token=NULL,lease_until=NULL WHERE id=?", (row['id'],))
            self.event(con, row['task_id'], row['id'], 'lease_expired', {'previous_worker': row['worker']})

    def recover(self):
        with self.tx() as con:
            return {'recovered': self.recover_locked(con)}

    def get_task(self, task_id):
        with self.read_snapshot() as con:
            revision = self._read_revision(con)
            return {**self._task_snapshot(con, task_id), 'ledger_snapshot': revision}

    @staticmethod
    def _read_revision(con):
        return {'revision': con.execute('SELECT COALESCE(MAX(seq),0) FROM events').fetchone()[0],
                'observed_at': time.time(), 'freshness': 'live_snapshot'}

    def _task_snapshot(self, con, task_id):
        task = self.row(con, 'tasks', task_id)
        task['output_folder'] = output_folder(con, task_id)
        task['output_history'] = output_history(con, task_id)
        task['items'] = [self.decode(r) for r in con.execute('SELECT * FROM items WHERE task_id=? ORDER BY rowid', (task_id,))]
        task['events'] = [{**dict(r), 'data': json.loads(r['data'])} for r in con.execute(
            'SELECT * FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 100', (task_id,))]
        task['automation'] = self._policy(con, task_id)
        task['waits'] = [dict(r) for r in con.execute('SELECT w.* FROM item_waits w JOIN items i ON i.id=w.item_id WHERE i.task_id=?', (task_id,))]
        task['versions'], task['items'], task['historical_items'], task['unresolved_history'] = self._version_view(con, task_id, task['items'])
        now = time.time()
        for item in task['items'] + task['historical_items']:
            if item['state'] == 'running' and (item['lease_until'] or 0) <= now:
                # Observation does not release a seat or alter the old claim.
                item['lease_reconciliation_pending'] = True
            view = self._supervision_view_locked(con, item)
            item['dispatch_disposition'] = view['disposition']
            item['supervision'] = view
        task['recovery'] = self._recovery_view(con, task_id)
        task.update(self._classification(con, task_id))
        # Retired records remain available in items/history, but do not count
        # toward the current scope or keep an otherwise finished task pending.
        states = [item['state'] for item in task['items'] if item['state'] != 'superseded']
        task['done'] = states.count('completed')
        task['total'] = len(states)
        if task['paused']:
            task['state'] = 'paused'
        elif task['unresolved_history']:
            task['state'] = 'needs_verification'
        elif states and task['done'] == len(states):
            task['state'] = 'completed'
        elif states:
            task['state'] = next((state for state in (
                'needs_verification', 'running', 'investigating', 'pending', 'waiting', 'blocked'
            ) if state in states), states[0])
        else:
            records = task['items'] or task['historical_items']
            # Idle means no current work items, not that the delivery was never
            # assigned. Prior work and handoff evidence are still retained.
            task['state'] = ('superseded' if records and all(
                item['state'] == 'superseded' for item in records) else 'idle')
        policy = task['automation']
        if task['state'] == 'pending' and policy and policy['enabled'] and budget_exhausted(policy):
            task['state'] = 'budget_exhausted'
        return task

    def list_tasks(self, query=None, limit=None):
        """Match literal title or goal text before loading task progress."""
        if limit is not None and (type(limit) is not int or limit < 1):
            raise TaskError('limit must be a positive integer')
        sql = 'SELECT id FROM tasks WHERE id IS NOT ?'
        params = []
        if query:
            sql += ' AND (instr(lower(title), lower(?)) OR instr(lower(goal), lower(?)))'
            params.extend([query, query])
        sql += ' ORDER BY created DESC'
        if limit is not None:
            sql += ' LIMIT ?'
            params.append(limit)
        # One coherent snapshot for the entire result, not N writer locks.
        with self.read_snapshot() as con:
            revision = self._read_revision(con)
            params.insert(0, next(iter(archived_task_ids(con)), None))
            ids = [row[0] for row in con.execute(sql, params)]
            hidden = ('items', 'events', 'historical_items', 'recovery')
            return [{**{k: v for k, v in self._task_snapshot(con, ident).items() if k not in hidden},
                     'ledger_snapshot': revision} for ident in ids]

    def apply_supervision_decision(self, handoff_id, claim_token, decision, allowed_task_ids, scope=None):
        """Apply a host-scoped supervisor result with the original version fence."""
        from supervisor_actions import apply_supervision_decision
        return apply_supervision_decision(self, handoff_id, claim_token, decision,
                                          allowed_task_ids, scope=scope)

    def _task_claim_allowed(self, con, task_id):
        return True

    def state(self, limit=6):
        """Find actionable work globally, then bound the digest without claiming."""
        if type(limit) is not int or not 1 <= limit <= 20:
            raise TaskError('limit must be an integer between 1 and 20')
        with self.read_snapshot() as con:
            revision = self._read_revision(con)
            pending_reconciliation = []
            from workbench_projects import delivery_plan_parents
            plans = delivery_plan_parents(con)
            excluded = archived_task_ids(con)
            rows = (dict(r) for r in con.execute('SELECT * FROM tasks ORDER BY created DESC')
                    if r['id'] not in plans and r['id'] not in excluded)
            # A recovery is work on the original, never a second manual candidate.
            queued = {}
            if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_recovery_dispatch'").fetchone():
                queued = dict(con.execute('''SELECT i.id, r.id FROM dsh_recovery_dispatch r
                    JOIN items i ON i.task_id=r.task_id AND i.id=r.item_id AND i.attempt=r.expected_attempt
                    WHERE r.state='queued' AND i.state='needs_verification' '''))
            tasks, open_total, ready_total, verify_total, one_shot_total, provider_gated_total = [], 0, 0, 0, 0, 0
            provider_ready_total, investigating_total = 0, 0
            routes_configured = bool(con.execute('SELECT 1 FROM dsh_provider_routes LIMIT 1').fetchone())
            def priority(task):
                return (not task['provider_ready'], not task['ready'], not task['needs_verification'],
                        not task['investigating'], -(task['updated'] or 0))

            for row in rows:
                # Only pending items undergo admission. Historical receipts
                # can be much larger than the whole digest; get_task still
                # reads them in full. Keep payload for original/child routing.
                items = [self.decode(r) for r in con.execute('''
                    SELECT id,task_id,key,title,kind,payload,deps,state,worker,claim_token,
                           lease_until,attempt,session_id,
                           CASE WHEN state='pending' THEN checkpoint END AS checkpoint,
                           CASE WHEN state='pending' THEN evidence END AS evidence
                    FROM items WHERE task_id=? ORDER BY rowid''', (row['id'],))]
                _, current, historical, unresolved = self._version_view(con, row['id'], items)
                live = [item for item in current if item['state'] != 'superseded']
                unresolved = set(unresolved)
                running = [item['key'] for item in historical
                           if item['id'] in unresolved and item['state'] == 'running']
                verify = [item['key'] for item in historical
                          if item['id'] in unresolved and item['state'] == 'needs_verification']
                if not (running or verify) and (not live or all(item['state'] == 'completed' for item in live)):
                    continue
                open_total += 1
                done = {item['id'] for item in live if item['state'] == 'completed'}
                # An explicit dependency may still refer to a verified earlier
                # version, even though it contributes no current-scope credit.
                completed_ids = {item['id'] for item in items if item['state'] == 'completed'}
                claimable = (not row['paused'] and self._budget_available(con, row['id'])
                             and self._task_claim_allowed(con, row['id']))
                ready, investigating, blocked = [], [], []
                deps = dependency_progress(items)
                waiting, dependency_wait, blocked_dependencies, gated = [], [], [], []
                one_shot_ready, provider_gated, provider_ready, admissions = [], [], [], []
                for item in live:
                    state = item['state']
                    if state == 'completed':
                        continue
                    if state == 'needs_verification':
                        if item['id'] not in queued:
                            verify.append(item['key'])
                    elif state == 'investigating':
                        investigating.append(item['key'])
                    elif state == 'running':
                        running.append(item['key'])
                        if (item['lease_until'] or 0) <= revision['observed_at']:
                            pending_reconciliation.append(item['id'])
                    elif state == 'pending':
                        # A provider-reserved original must not be offered as a
                        # generic claim or counted as a Workbench auto pickup.
                        admission = self._provider_admission(con,row,item)
                        admissions.append({'key':item['key'],**admission})
                        if admission['ready']:
                            provider_ready.append(item['key'])
                            if (admission.get('route') or {}).get('state') == 'queued':
                                one_shot_ready.append(item['key'])
                        else:
                            provider_gated.append({'key':item['key'],'item_id':item['id'],
                                                   'reasons':admission['reasons'],
                                                   'original_item_id':admission.get('original_item_id')})
                        unmet, blockers = deps[item['id']]
                        if blockers:
                            blocked_dependencies.append(item['key'])
                        elif unmet:
                            dependency_wait.append(item['key'])
                        elif (self._reserved_provider(con,item)
                              or self._supervision_dispatch_hold(con,item)
                              or any(r['code']=='automation_disabled_no_intent' for r in admission['reasons'])):
                            pass
                        elif claimable and set(item['deps']) <= completed_ids and self._p1_claimable(con,item['id']):
                            ready.append(item['key'])
                        else:
                            gated.append(item['key'])
                    elif state == 'waiting':
                        waiting.append(item['key'])
                    else:
                        blocked.append(item['key'])
                last = con.execute('SELECT MAX(at) FROM events WHERE task_id=?', (row['id'],)).fetchone()[0]
                ready_total += len(ready)
                one_shot_total += len(one_shot_ready)
                provider_ready_total += len(provider_ready)
                provider_gated_total += len(provider_gated)
                verify_total += len(verify)
                investigating_total += len(investigating)
                tasks.append({'id': row['id'], 'title': row['title'], 'paused': bool(row['paused']),
                              'goal': row['goal'][:200], 'done': len(done), 'total': len(live),
                              'ready': ready, 'yoncode_one_shot_ready':one_shot_ready,'provider_gated':provider_gated,
                              'generic_claimable':ready,'provider_ready':provider_ready,'provider_admission':admissions,
                              'queued_recovery': {i['key']:queued[i['id']] for i in live if i['id'] in queued},
                              'running': running, 'needs_verification': verify,
                              'investigating': investigating,
                              'blocked': blocked, 'waiting': waiting, 'dependency_wait': dependency_wait,
                              'blocked_dependencies': blocked_dependencies, 'gated': gated, 'updated': last,
                               'last_session': None})
                if len(tasks) >= limit * 2:
                    tasks.sort(key=priority)
                    del tasks[limit:]
            # A recent empty plan or waiter must not hide older ready work, and
            # the global counts must not depend on the caller's display limit.
            tasks.sort(key=priority)
            tasks = tasks[:limit]
            for task in tasks:
                task['last_session'] = self._last_session(con, task['id'])
            capacity = provider_capacity.status(con)
        next_dispatch = next(({'action':'await_provider_claim',
                               'provider':row['route']['provider'],'task_id':task['id'],'item_key':row['key']}
                              for task in tasks for row in task['provider_admission'] if row['ready']),None)
        next_step = next_dispatch
        for task in tasks:
            if next_step is None and task['yoncode_one_shot_ready']:
                next_step = {'action':'await_provider_claim','provider':'yoncode','task_id':task['id'],
                             'item_key':task['yoncode_one_shot_ready'][0]}
                break
        for task in tasks:
            if next_step is None and task['ready'] and not task['paused']:
                next_step = {'action': 'claim', 'task_id': task['id'], 'item_key': task['ready'][0]}
                break
        if next_step is None:
            for task in tasks:
                if task['needs_verification']:
                    next_step = {'action': 'resolve', 'task_id': task['id'], 'item_key': task['needs_verification'][0]}
                    break
        if next_step is None:
            for task in tasks:
                if task['investigating']:
                    next_step = {'action': 'resolve_investigation', 'task_id': task['id'], 'item_key': task['investigating'][0]}
                    break
        return {'open_tasks': open_total, 'returned': len(tasks), 'ready': ready_total,
                'generic_claimable':ready_total,'provider_ready':provider_ready_total,
                'ready_semantics':'generic_manual_claimability','routes_configured':routes_configured,
                'provider_capacity':capacity,'next_dispatch':next_dispatch,'queued_recovery':len(queued),
                'yoncode_one_shot_ready':one_shot_total,'provider_gated':provider_gated_total,'verify': verify_total,
                'investigating':investigating_total,'next': next_step, 'tasks': tasks,
                'ledger_snapshot': revision, 'lease_reconciliation_pending': pending_reconciliation}

    def claim(self, task_id, worker, lease_seconds=300, session_id=None, item_key=None, *, eligible=None):
        worker = text(worker, 'worker')
        session_id = session_identity(session_id) if session_id is not None else None
        if type(lease_seconds) not in (int, float) or not 1 <= lease_seconds <= 86400:
            raise TaskError('lease_seconds must be between 1 and 86400')
        with self.tx() as con:
            self.recover_locked(con)
            if session_id and con.execute("SELECT 1 FROM items WHERE session_id=? AND state='running'", (session_id,)).fetchone():
                raise TaskError('Session already has a live claim; call task_reattach instead of claiming again')
            parent = None
            if session_id and 'yoncode' in worker.lower():
                try:
                    parent = provider_capacity.plan_session_parent(con, task_id, session_id)
                except ValueError as error:
                    raise TaskError(str(error)) from error
            return self._claim_locked(con, task_id, worker, lease_seconds, session_id=session_id,
                                      item_key=item_key, eligible=eligible, internal_step_parent=parent)

    def claim_plan_step(self, parent_item_id, task_id, worker, lease_seconds=300, item_key=None):
        """Claim an internal DSH step inside its existing parent's executor."""
        worker = text(worker, 'worker')
        if type(lease_seconds) not in (int,float) or not 1 <= lease_seconds <= 86400:
            raise TaskError('lease_seconds must be between 1 and 86400')
        with self.tx() as con:
            self.recover_locked(con)
            if not con.execute("SELECT 1 FROM dsh_item_plans WHERE item_id=? AND plan_id=?",
                               (parent_item_id,task_id)).fetchone():
                raise TaskError('Select an internal step of the original delivery plan')
            try:
                parent = provider_capacity.internal_parent(con,parent_item_id)
            except ValueError as error:
                # Manual supervisors still use the existing ordinary claim path.
                # A YonCode step must never silently become another executor.
                if 'yoncode' in worker.lower():
                    raise TaskError(str(error)) from error
                parent = None
            return self._claim_locked(con,task_id,worker,lease_seconds,item_key=item_key,
                                      internal_step_parent=parent, checklist=True)

    def _claim_candidates(self, con, task_id, *, item_key=None, provider_intent_id=None):
        """Same eligibility on the discovery snapshot and the final writer connection."""
        # An exact reservation needs one pending row, not every sibling's
        # checkpoint, payload and evidence under BEGIN IMMEDIATE.
        sql = "SELECT * FROM items WHERE task_id=? AND state='pending'"
        args = (task_id,)
        if item_key is not None:
            sql += " AND key=?"
            args += (item_key,)
        for row in con.execute(sql + " ORDER BY rowid", args):
            item = self.decode(row)
            if not all(con.execute("SELECT 1 FROM items WHERE task_id=? AND id=? AND state='completed'",
                                   (task_id, dep)).fetchone() for dep in item['deps']):
                continue
            if (self._p1_claimable(con, item['id']) and not self._supervision_dispatch_hold(con, item)
                    and not self._reserved_provider(con, item, provider_intent_id)):
                yield item

    def _claim_locked(self, con, task_id, worker, lease_seconds, session_id=None, item_key=None, *, eligible=None,
                      provider_intent_id=None, internal_step_parent=None, prepared_output=None, checklist=False):
        task = self.row(con, 'tasks', task_id)
        if internal_step_parent is None and not checklist:
            from workbench_projects import delivery_plan_parents
            if delivery_plan_parents(con, task_id):
                return None
        if task['paused'] or not self._budget_available(con, task_id):
            return None
        if internal_step_parent is None and 'yoncode' in worker.lower() and not provider_capacity.can_reserve(con):
            return None
        for item in self._claim_candidates(con, task_id, item_key=item_key, provider_intent_id=provider_intent_id):
            if eligible is not None and not eligible(con, item):
                continue
            folder = (self._ensure_output_folder(con,task_id) if prepared_output is None
                      else self._commit_prepared_claim_output_locked(con,task_id,prepared_output))
            token = str(uuid.uuid4())
            lease_until = time.time() + lease_seconds
            if internal_step_parent is not None:
                provider_capacity.bind_internal_step(con,item,item['attempt']+1,token,internal_step_parent)
                lease_until = min(lease_until,internal_step_parent['lease_until'])
            con.execute("UPDATE items SET state='running',worker=?,claim_token=?,lease_until=?,session_id=?,attempt=attempt+1 WHERE id=?",
                        (worker, token, lease_until, session_id, item['id']))
            self._reserve_turn(con, task_id)
            self._capture_inputs(con, item['id'], token)
            receipt = {'task_id': task_id, 'item_id': item['id'], 'attempt': item['attempt'] + 1,
                       'worker': worker, 'session_id': session_id, 'lease_until': lease_until,
                       'output_folder': folder}
            if internal_step_parent is not None:
                receipt['execution_owner'] = {
                    'kind':'internal_plan_step', 'provider':'yoncode',
                    'item_id':internal_step_parent['item_id'],
                    'generation':internal_step_parent['generation'],
                    'request_id':internal_step_parent['request_id']}
            self.event(con, task_id, item['id'], 'claimed', receipt)
            if session_id:
                self.event(con, task_id, item['id'], 'session_bound', {'session_id': session_id})
            claimed = self.decode(self.row(con, 'items', item['id']))
            record_contact(con, claimed, claimed['lease_until'])
            claimed['output_folder'] = folder
            claimed['claim_receipt'] = receipt
            return claimed
        return None

    def owned(self, con, item_id, claim_token):
        item = self.row(con, 'items', item_id)
        if item['state'] != 'running' or not claim_token or item['claim_token'] != claim_token or item['lease_until'] <= time.time():
            raise TaskError('Claim is stale; read task and resolve uncertain work before retrying')
        try:
            provider_capacity.require_internal_parent(con,item)
        except ValueError as error:
            raise TaskError(str(error)) from error
        return item

    def checkpoint(self, item_id, claim_token, checkpoint, lease_seconds=300):
        self._check_checkpoint_arguments(checkpoint,lease_seconds)
        with self.tx() as con:
            return self._checkpoint_locked(con,item_id,claim_token,checkpoint,lease_seconds)

    @staticmethod
    def _check_checkpoint_arguments(checkpoint,lease_seconds):
        if not isinstance(checkpoint, dict):
            raise TaskError('checkpoint must be an object')
        if type(lease_seconds) not in (int, float) or not 1 <= lease_seconds <= 86400:
            raise TaskError('lease_seconds must be between 1 and 86400')

    def _checkpoint_locked(self, con, item_id, claim_token, checkpoint, lease_seconds=300):
        self._check_checkpoint_arguments(checkpoint,lease_seconds)
        item = self.owned(con, item_id, claim_token)
        lease_until = provider_capacity.internal_lease_limit(con,item,time.time()+lease_seconds)
        encoded = packed(checkpoint)
        con.execute('UPDATE items SET checkpoint=?,lease_until=? WHERE id=?', (encoded, lease_until, item_id))
        self._mark_checkpoint(con, item['task_id'])
        # A monitor tick can otherwise duplicate the entire recovery history
        # every 15 seconds. Keep the full current checkpoint, and journal a
        # delta only when no business or diagnostic field changed.
        observation = checkpoint.get('progress_observation')
        if (isinstance(observation, dict) and observation.get('generation') == item['attempt']
                and observation.get('request_id') and observation['request_id'] == checkpoint.get('request_id')
                and packed({**json.loads(item['checkpoint']), 'progress_observation': observation}) == encoded):
            self.event(con, item['task_id'], item_id, 'progress_observed', observation)
        else:
            self.event(con, item['task_id'], item_id, 'checkpoint', checkpoint)
        record_contact(con, item, lease_until)
        return self.decode(self.row(con, 'items', item_id))

    def abandon(self, item_id, claim_token, note):
        note = text(note, 'note')
        with self.tx() as con:
            return self._abandon_locked(con,item_id,claim_token,note)

    def _abandon_locked(self, con, item_id, claim_token, note):
        note=text(note,'note')
        item = self.owned(con, item_id, claim_token)
        con.execute("UPDATE items SET state='needs_verification',claim_token=NULL,lease_until=NULL WHERE id=?", (item_id,))
        self.event(con, item['task_id'], item_id, 'outcome_unknown', {'note': note})
        return self.decode(self.row(con, 'items', item_id))

    def heartbeat(self, item_id, claim_token, lease_seconds=300):
        with self.tx() as con:
            return self._heartbeat_locked(con, item_id, claim_token, lease_seconds)

    def _heartbeat_locked(self, con, item_id, claim_token, lease_seconds=300):
        if type(lease_seconds) not in (int, float) or not 1 <= lease_seconds <= 86400:
            raise TaskError('lease_seconds must be between 1 and 86400')
        item = self.owned(con, item_id, claim_token)
        lease_until = provider_capacity.internal_lease_limit(con,item,time.time()+lease_seconds)
        con.execute('UPDATE items SET lease_until=? WHERE id=?', (lease_until, item_id))
        record_contact(con, item, lease_until, heartbeat=True)
        return self.decode(self.row(con, 'items', item_id))

    @staticmethod
    def validate_observation(evidence):
        if not isinstance(evidence, dict):
            raise TaskError('evidence must be an object')
        text(evidence.get('summary'), 'evidence.summary')
        text(evidence.get('source'), 'evidence.source')
        if 'expected' not in evidence or 'observed' not in evidence:
            missing = [k for k in ('expected', 'observed') if k not in evidence]
            raise TaskError(
                f'Evidence must contain matching typed expected and observed values '
                f'(missing {missing})'
            )
        return evidence

    @staticmethod
    def validate_evidence(evidence):
        Store.validate_observation(evidence)
        exp, obs = evidence['expected'], evidence['observed']
        if packed(exp) != packed(obs):
            if isinstance(exp, dict) and isinstance(obs, dict):
                diff_keys = sorted(
                    k for k in (exp.keys() | obs.keys())
                    if k not in exp or k not in obs or packed(exp[k]) != packed(obs[k])
                )
                detail = f'differing keys={diff_keys[:6]}'
                if len(diff_keys) > 6:
                    detail += f' (+{len(diff_keys) - 6} more)'
            else:
                detail = f'expected[{type(exp).__name__}] != observed[{type(obs).__name__}]'
            raise TaskError(
                f'Evidence must contain matching typed expected and observed values '
                f'({detail}; completion requires identical typed expected and observed values)'
            )
        return evidence

    def completed(self, con, item, evidence, *, effect_verified=False):
        from business_acceptance import require_completion
        require_completion(con, item, evidence)
        self._require_output_deliveries(con, item, evidence)
        con.execute("UPDATE items SET state='completed',evidence=?,claim_token=NULL,lease_until=NULL WHERE id=?", (packed(evidence), item['id']))
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='item_waits'").fetchone():
            con.execute('DELETE FROM item_waits WHERE item_id=?', (item['id'],))
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='supervisor_handoffs'").fetchone():
            # Auto-resolve non-claimed open handoffs (including needs_human/unknown) so completed items
            # never remain stuck in human-action or waiting queues. Active claimed handoffs finish via _finish.
            con.execute(
                "UPDATE supervisor_handoffs SET state='resolved', disposition='completed', retry_at=NULL, "
                "claim_token=NULL, lease_until=NULL, updated=? "
                "WHERE item_id=? AND state IN ('queued','waiting','needs_human','unknown')",
                (time.time(), item['id']),
            )
        self.event(con, item['task_id'], item['id'], 'completed', evidence)
        if effect_verified:
            self._close_effect_verified_investigations_locked(con, item['id'])
        # Auto-close any open failure_followups linked to this completed follow-up item.
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='failure_followups'").fetchone():
            now = time.time()
            summary = packed({'outcome': 'completed', 'summary': evidence.get('summary', ''), 'merged_at': now})
            con.execute(
                "UPDATE failure_followups SET status='merged', result_summary=COALESCE(result_summary, ?), merged_at=COALESCE(merged_at, ?) WHERE followup_item_id=? AND status='open'",
                (summary, now, item['id']),
            )
        return self.decode(self.row(con, 'items', item['id']))

    @staticmethod
    def _require_managed_verification(con, task_id, verification):
        table = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workbench_managed'").fetchone()
        managed = table and con.execute('SELECT 1 FROM workbench_managed WHERE task_id=?', (task_id,)).fetchone()
        if managed and not (verification and verification.get('configured') and verification.get('verified')):
            raise TaskError('Managed work requires successful independent verification before completion')

    def complete(self, item_id, claim_token, evidence):
        evidence = self.validate_evidence(evidence)
        with self.tx() as con:
            initial_item = self.owned(con, item_id, claim_token)
            if initial_item['kind'] == 'browser':
                raise TaskError('Browser work requires import_run from the Recorder Bridge')
            self._require_output_deliveries(con, initial_item, evidence)
        verification = self.verify_item(item_id)
        if verification['configured']:
            if not verification['verified']:
                raise TaskError('Independent business verification failed: ' + verification['note'])
            evidence = verification['evidence']
        with self.tx() as con:
            item = self.owned(con, item_id, claim_token)
            if item['kind'] == 'browser':
                raise TaskError('Browser work requires import_run from the Recorder Bridge')
            self._assert_validator_current(con, item_id, verification.get('validator'))
            self._require_managed_verification(con, item['task_id'], verification)
            return self.completed(con, item, evidence,
                                  effect_verified=bool(verification['configured'] and verification['verified']))

    @staticmethod
    def _assert_validator_current(con, item_id, spec):
        row = con.execute('SELECT validator FROM item_validators WHERE item_id=?', (item_id,)).fetchone()
        if (json.loads(row['validator']) if row else None) != spec:
            raise TaskError('Validator changed during observation; verify again')

    def import_run(self, item_id, claim_token, bridge_url, memory_run_id):
        bridge = text(bridge_url, 'bridge_url').rstrip('/')
        run_id = str(uuid.UUID(memory_run_id))
        # Read from the actual Bridge rather than accepting caller-supplied success.
        with recorder_opener().open(f'{bridge}/memory/runs/{quote(run_id)}', timeout=20) as response:
            envelope = json.load(response)
        run = envelope.get('data', {})
        feedback = run.get('feedback') or {}
        verification = feedback.get('verification') or {}
        if (envelope.get('ok') is not True or run.get('memoryRunId') != run_id or
                run.get('status') != 'completed' or feedback.get('outcome') != 'succeeded' or
                run.get('pendingCommands') or run.get('feedbackRequired') is not False or
                feedback.get('decision') not in ('confirmed', 'learned', 'corrected', 'no-change') or
                not verification.get('commandId') or 'path' not in verification or 'equals' not in verification or
                verification['commandId'] not in feedback.get('evidenceCommandIds', [])):
            raise TaskError('Recorder run is not a finished, business-verified success')
        with self.tx() as con:
            validator_row = con.execute('SELECT validator FROM item_validators WHERE item_id=?', (item_id,)).fetchone()
        validator = json.loads(validator_row['validator']) if validator_row else None
        checks = self._check_validator(validator) if validator else []
        if any(not check['passed'] for check in checks):
            raise TaskError('Independent business verification failed')
        with self.tx() as con:
            previous = con.execute('SELECT * FROM runs WHERE run_id=?', (run_id,)).fetchone()
            if previous:
                if previous['item_id'] != item_id:
                    raise TaskError('MemoryRun already credited to another item')
                return self.decode(self.row(con, 'items', item_id))
            item = self.owned(con, item_id, claim_token)
            self._assert_validator_current(con, item_id, validator)
            if item['kind'] != 'browser':
                raise TaskError('Only browser work accepts Recorder runs')
            binding = json.loads(item['checkpoint']).get('memory_run_id')
            if binding != run_id:
                raise TaskError('Checkpoint memory_run_id before importing its result')
            con.execute('INSERT INTO runs VALUES(?,?,?,?)', (bridge, run_id, item_id, packed(run)))
            return self.completed(con, item, {'source': f'{bridge}/memory/runs/{run_id}',
                'summary': feedback.get('note') or 'Recorder business verification passed', 'memory_run': run,
                **({'checks': checks} if checks else {})}, effect_verified=True)

    def resolve(self, item_id, decision, note, evidence=None):
        note = text(note, 'note')
        if decision not in ('retry', 'verified'):
            raise TaskError('decision must be retry or verified')
        verification = self.verify_item(item_id) if decision == 'verified' else None
        retry_spec = self._configured_validator(item_id) if decision == 'retry' else None
        retry_checks = self._workbook_retry_checks(retry_spec)
        if verification and verification['configured']:
            if not verification['verified']:
                raise TaskError('Independent business verification failed: ' + verification['note'])
            evidence = verification['evidence']
        with self.tx() as con:
            self.recover_locked(con)
            item = self.row(con, 'items', item_id)
            from sample_original import ensure_original
            ensure_original(con,item)
            if item['state'] != 'needs_verification':
                raise TaskError('Only needs_verification items can be resolved')
            from business_acceptance import manual_recovery_held
            if decision == 'retry' and manual_recovery_held(con, item):
                raise TaskError('Original under review: use toolkit.review; do not retry')
            if decision == 'verified':
                self._assert_validator_current(con, item_id, verification.get('validator'))
                self._require_managed_verification(con, item['task_id'], verification)
                if item['kind'] == 'browser':
                    raise TaskError('Use retry to reclaim, then import the original Recorder run')
                result = self.completed(con, item, self.validate_evidence(evidence), effect_verified=True)
            else:
                self._assert_validator_current(con, item_id, retry_spec)
                state = 'superseded' if self._is_obsolete(con, item_id) else 'pending'
                hold = retry_hold(retry_checks) if state == 'pending' and item['kind'] == 'manual' else None
                if hold:
                    raise TaskError(hold)
                con.execute("UPDATE items SET state=?,worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?", (state, item_id))
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='item_waits'").fetchone():
                    con.execute('DELETE FROM item_waits WHERE item_id=?', (item_id,))
                result = self.decode(self.row(con, 'items', item_id))
            self.event(con, item['task_id'], item_id, 'resolved', {'decision': decision, 'note': note,
                       **({'checks': retry_checks} if retry_checks else {})})
            return result

    @staticmethod
    def _pause_status_locked(con, task_id):
        task = Store.row(con, 'tasks', task_id)
        audit = con.execute("""SELECT seq,action,data FROM events WHERE task_id=?
                            AND action IN ('paused','resumed') ORDER BY seq DESC LIMIT 1""", (task_id,)).fetchone()
        return {'id': task_id, 'paused': task['paused'], 'pause_event_seq': audit['seq'] if audit else 0,
                'pause_transition_id': json.loads(audit['data']).get('transition_id') if audit else None}

    def pause_status(self, task_id):
        return self.existing_pause_status(self.db, task_id)

    @classmethod
    def existing_pause_status(cls, db, task_id):
        with cls.existing_read_snapshot(db) as con:
            return cls._pause_status_locked(con, task_id)

    def set_pause(self, task_id, paused, *, expected_pause_seq=None, transition_id=None, receipt_only=False, actor=None, reason=None):
        if type(receipt_only) is not bool:
            raise TaskError('receipt_only must be a boolean')
        route = existing_route(self.db)
        if route is not None:
            if not self._pause_client:
                raise PauseRouteError('owner_client_adapter_not_authorized', transition_id)
            from ledger_online_pause import submit_pause
            result = submit_pause(route, task_id, paused, expected_pause_seq=expected_pause_seq,
                                  transition_id=transition_id, actor=actor, reason=reason)
            if result.status != 'committed':
                raise PauseRouteError(result.code or result.status, transition_id)
            receipt = result.value
            if not receipt or receipt.get('id') != task_id or receipt.get('pause_transition_id') != transition_id:
                raise PauseRouteError('owner_ack_unknown', transition_id)
            if receipt_only:
                return receipt
            try:
                snapshot = self.get_task(task_id)
            except (OSError, sqlite3.Error):
                return {'id': task_id, 'pause_receipt': receipt, 'projection_freshness': 'unavailable'}
            return {**snapshot, 'pause_receipt': receipt}
        if self._owner_route_only:
            raise PauseRouteError('owner_pause_route_not_activated', transition_id)
        with self.tx() as con:
            return self._set_pause_locked(con, task_id, paused, expected_pause_seq=expected_pause_seq,
                                          transition_id=transition_id, receipt_only=receipt_only, actor=actor, reason=reason)

    def _set_pause_locked(self, con, task_id, paused, *, expected_pause_seq=None, transition_id=None, receipt_only=False, actor=None, reason=None):
        if expected_pause_seq is not None and (type(expected_pause_seq) is not int or expected_pause_seq < 0):
            raise TaskError('expected_pause_seq must be a nonnegative integer')
        if transition_id is not None:
            try:
                if str(uuid.UUID(transition_id)) != transition_id:
                    raise ValueError('noncanonical UUID')
            except (TypeError, AttributeError, ValueError) as exc:
                raise TaskError('transition_id must be a canonical UUID') from exc
        if type(receipt_only) is not bool:
            raise TaskError('receipt_only must be a boolean')
        prior = self._pause_status_locked(con, task_id)
        if expected_pause_seq is not None and prior['pause_event_seq'] != expected_pause_seq:
            raise TaskError('Queue pause changed; inspect before retrying')
        if type(paused) is not bool:
            raise TaskError('paused must be boolean')
        audit = {'actor': text(actor, 'actor') if actor is not None else 'unspecified legacy caller',
                 'reason': text(reason, 'reason') if reason is not None else 'unspecified legacy caller',
                 'previous_paused': bool(prior['paused']), 'previous_pause_event': prior['pause_event_seq'] or None}
        if transition_id is not None:
            audit['transition_id'] = transition_id
        con.execute('UPDATE tasks SET paused=? WHERE id=?', (int(paused), task_id))
        self.event(con, task_id, None, 'paused' if paused else 'resumed', audit)
        receipt = {'id': task_id, 'paused': int(paused), 'old_paused': prior['paused'],
                   'pause_event_seq': con.execute('SELECT last_insert_rowid()').fetchone()[0],
                   'pause_transition_id': transition_id}
        if receipt_only:
            return receipt
        # Legacy callers still receive the full task projection. Some of
        # its versions are lazily initialized: same transaction, never a
        # second writer acquisition after an already committed pause.
        return {**self._task_snapshot(con, task_id), 'pause_receipt': receipt}

    def pause_task(self, task_id, **guard):
        return self.set_pause(task_id, True, **guard)

    def resume_task(self, task_id, **guard):
        return self.set_pause(task_id, False, **guard)

    def acknowledge_receipt(self, original, state):
        from receipt_disposition import AUTO, HUMAN, LEGACY_HOLD, STATES, classify, read_label, record_and_read
        from supervisor_return_ack import observe_return_reviews, original_return_identity
        if state not in STATES and state != LEGACY_HOLD:
            raise TaskError("签收失败：状态须为 " + "、".join(STATES))
        if not isinstance(original,dict) or set(original)!={"task_id","item_id","seq","generation","request_id"}:
            raise TaskError("签收失败：请复制交接中的完整原回执五元组")
        with self.read_snapshot() as con:
            found = read_label(con,original)
            if not found and original_return_identity(con,original["task_id"],original["item_id"],original["generation"]) != original:
                # A real continuation advances the generation before the receipt is acknowledged.
                # Only a host-journaled immutable original can use the historical path.
                from workspace_tool import binding_path
                cfg=json.loads(binding_path().read_text(encoding="utf-8-sig"))
                if Path(cfg["db"]).resolve()!=Path(self.db).resolve():
                    raise TaskError("签收失败：账本绑定不匹配")
                journal=Path(cfg["sample_return_wake"]["cursor"]).with_suffix(".sqlite3")
                from contextlib import closing
                with closing(sqlite3.connect(journal.as_uri()+"?mode=ro",uri=True)) as history:
                    delivered=history.execute("""SELECT 1 FROM wake_return_reviews r JOIN wake_journal j
                        ON j.id=r.wake_id WHERE r.seq=? AND r.original_json=? AND j.status='delivered'""",
                        (original["seq"],json.dumps(original,sort_keys=True))).fetchone()
                if not delivered:
                    raise TaskError("签收失败：没有匹配原单、代次和请求的交接记录；不要重派")
            decision = observe_return_reviews(con,[original],True)[0]
            label = found[1] if found else classify(con,original,decision,None)
            if state == LEGACY_HOLD:
                # Preserve old callers without letting their label decide who acts.
                if not label or label["state"] not in (AUTO, HUMAN):
                    raise TaskError("签收失败：缺原单的接续依据或人工决定")
                state = label["state"]
            if not label or label["state"] != state:
                hint = {STATES[0]:"缺匹配的独立验收决定",STATES[1]:"缺同原单同代次的继续请求；不要重复派单",
                        STATES[2]:"缺同原单同代次的只读核验请求；不要重复派单",
                        AUTO:"缺已核证的原单接续条件", HUMAN:"缺已核证且必须由人完成的具体操作"}[state]
                raise TaskError("签收失败："+("原单证据支持「"+label["state"]+"」" if label else hint))
        receipt = found or record_and_read(self, original, decision, expected_state=state)
        if not receipt or receipt[1]["state"] != state:
            raise TaskError("签收失败：原单状态变化或未读到事件；留待办")
        return {"event_seq":receipt[0],"state":state,"original":original}

    def audit_deadlocks(self, wake_db=None):
        from state_graph import analyze_state_graph, audit_ledger_deadlocks
        wake_con = None
        try:
            if wake_db and Path(wake_db).is_file():
                wake_con = sqlite3.connect(f'file:{Path(wake_db)}?mode=ro', uri=True)
                wake_con.row_factory = sqlite3.Row
            with self.read_snapshot() as con:
                ledger = audit_ledger_deadlocks(con, wake_con=wake_con)
        finally:
            if wake_con is not None:
                wake_con.close()
        return {'graph': analyze_state_graph(), 'ledger': ledger}

    def cutover_legacy_states(self, wake_db=None, dry_run=False, reclaim_technical_human=True):
        from state_cutover import cutover_ledger
        return cutover_ledger(self, wake_db=wake_db, dry_run=bool(dry_run),
                              reclaim_technical_human=bool(reclaim_technical_human))

    def call(self, action, args=None):
        if action not in ACTIONS:
            raise TaskError(f'Unknown action: {action}')
        if args is not None and not isinstance(args, dict):
            raise TaskError('arguments must be an object')
        if action in BROWSER_EVAL_ACTIONS:
            return call_browser_review(action, args or {})
        return getattr(self, action)(**(args or {}))


# The same small tool surface is shared by CLI, HTTP and MCP.
ACTIONS = {
    'create_task': ('Create a persistent business goal with an optional project label or for_fun category.', {'title': 'string', 'goal': 'string', 'project_tag': 'string', 'for_fun': 'boolean'}, ['title', 'goal']),
    'add_item': ('Append an idempotent unit of work, atomically recording its validator and resource requirements.', {'task_id': 'string', 'key': 'string', 'title': 'string', 'depends_on': 'array', 'payload': 'object', 'kind': 'string', 'validator': 'object', 'resources':'array', 'operation_id': 'string', 'expected_goal_revision': 'integer', 'expected_plan_revision': 'integer'}, ['task_id', 'key', 'title']),
    'list_tasks': ('List ordinary parent tasks newest first. Optional query matches literal title or goal text; use each returned id with task_get_task.', {'query': 'string', 'limit': 'integer'}, []),
    'state': ('Summarize open tasks, ready items and the next action without claiming.', {'limit': 'integer'}, []),
    'get_provider_admission': ('Inspect one named provider admission, exact open prerequisites and receipts without claiming.', {'item_id':'string'}, ['item_id']),
    'get_task': ('Read items, checkpoints, evidence and recent events to resume work.', {'task_id': 'string'}, ['task_id']),
    'claim': ('Atomically claim a ready item, optionally restricted to item_key. Supply the actual session_id.', {'task_id': 'string', 'worker': 'string', 'lease_seconds': 'number', 'session_id': 'string', 'item_key': 'string'}, ['task_id', 'worker']),
    'checkpoint': ('Save continuation context and renew the lease; include memory_run_id for browser work.', {'item_id': 'string', 'claim_token': 'string', 'checkpoint': 'object', 'lease_seconds': 'number'}, ['item_id', 'claim_token', 'checkpoint']),
    'abandon': ('Mark a current attempt as outcome unknown after interruption; requires inspection before retry.', {'item_id': 'string', 'claim_token': 'string', 'note': 'string'}, ['item_id', 'claim_token', 'note']),
    'heartbeat': ('Renew a claim without replacing saved continuation context.', {'item_id': 'string', 'claim_token': 'string', 'lease_seconds': 'number'}, ['item_id', 'claim_token']),
    'complete': ('Complete manual work with externally observed business evidence, never just process exit status.', {'item_id': 'string', 'claim_token': 'string', 'evidence': 'object'}, ['item_id', 'claim_token', 'evidence']),
    'import_run': ('Read and credit a business-verified Recorder run saved in checkpoint.', {'item_id': 'string', 'claim_token': 'string', 'bridge_url': 'string', 'memory_run_id': 'string'}, ['item_id', 'claim_token', 'bridge_url', 'memory_run_id']),
    'resolve': ('After inspection, resolve unknown work for retry or complete manual work with evidence.', {'item_id': 'string', 'decision': 'string', 'note': 'string', 'evidence': 'object'}, ['item_id', 'decision', 'note']),
    'pause_status': ('Read current task pause flag and last pause audit sequence.', {'task_id': 'string'}, ['task_id']),
    'pause_task': ('Stop new claims; existing claims may finish.', {'task_id': 'string', 'expected_pause_seq': 'integer', 'transition_id': 'string', 'receipt_only': 'boolean', 'actor': 'string', 'reason': 'string'}, ['task_id']),
    'resume_task': ('Allow new claims again.', {'task_id': 'string', 'expected_pause_seq': 'integer', 'transition_id': 'string', 'receipt_only': 'boolean', 'actor': 'string', 'reason': 'string'}, ['task_id']),
    'recover': ('Expire abandoned leases into needs_verification, never replay them.', {}, []),
}
ACTIONS["acknowledge_receipt"] = ("Validate the requested four-state disposition against the original ledger and return its committed event number.",{"original":"object","state":"string"},["original","state"])
ACTIONS["audit_deadlocks"] = ("Run the formal state-graph deadlock proof and audit the live ledger for stuck/legacy states.", {"wake_db": "string"}, [])
ACTIONS["cutover_legacy_states"] = ("Safely cut over legacy/deadlocked rows into the deadlock-free state graph without replaying uncertain writes.", {"wake_db": "string", "dry_run": "boolean", "reclaim_technical_human": "boolean"}, [])
ACTIONS.update(ORCHESTRATION_ACTIONS)
ACTIONS.update(BROWSER_EVAL_ACTIONS)
ACTIONS.update(VERSION_ACTIONS)
ACTIONS.update(RECOVERY_ACTIONS)
ACTIONS.update(SESSION_ACTIONS)
ACTIONS.update(CLASSIFICATION_ACTIONS)
ACTIONS.update(OUTPUT_ACTIONS)
ACTIONS.update(EXPLORATION_ACTIONS)
ACTIONS.update(ATTEMPT_EVIDENCE_ACTIONS)
ACTIONS.update(KNOWLEDGE_ACTIONS)
ACTIONS.update(FOLLOWUP_ACTIONS)
ACTIONS.update(SUPERVISION_ACTIONS)
