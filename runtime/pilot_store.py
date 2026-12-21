"""Legacy source routing on an explicit, dedicated ledger, never live Hewitt."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from control import ControlMixin, SCHEMA as CONTROL_SCHEMA, ACTIONS as CONTROL_ACTIONS
from ledger_writer_fence import require_standalone_dispatch
from orchestration import number, required
from pilot_routing import RoutingMixin, SCHEMA as ROUTING_SCHEMA, ACTIONS as ROUTING_ACTIONS
from runtime import Store, TaskError, packed, text

PILOT_ACTIONS = {**ROUTING_ACTIONS, **CONTROL_ACTIONS,
    'review_history': ('Read assessments, linked improvement tasks and observations across Browser and Telegram. Filter SAMPLE expense knowledge by product edition 超级版和旗舰版.', {'problem_id': 'string', 'attempt_id': 'string', 'source': 'string', 'domain_tag': 'string'}, []),
    'review_improve': ('Create an implementation task from a reviewed attempt. Specify the configuration, tool or procedure to change and a measurable acceptance condition. Inherits the source domain_tag. Reuse request_id for retries.', {'source': 'string', 'attempt_id': 'string', 'request_id': 'string', 'change_type': 'string', 'target': 'string', 'change': 'string', 'acceptance': 'string', 'domain_tag': 'string'}, ['source', 'attempt_id', 'request_id', 'change_type', 'target', 'change', 'acceptance']),
    'review_observe': ('Attach a later observation to a review attempt, with day, finding, evidence, and sample counts if measured. Read review_history for the source and attempt_id.', {'source': 'string', 'attempt_id': 'string', 'observation': 'object'}, ['source', 'attempt_id', 'observation']),
}
MARKER = "hewitt_source_pilot"


def pilot_file(db):
    """Refuse an occupied or differently purposed ledger before any DDL."""
    path = Path(db).expanduser().resolve()
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and MARKER not in tables:
                raise TaskError("Use an explicitly initialized source-pilot database, not the active Hewitt ledger")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("BEGIN IMMEDIATE")
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and MARKER not in tables:
            raise TaskError("Use an explicitly initialized source-pilot database, not the active Hewitt ledger")
        con.execute("CREATE TABLE IF NOT EXISTS hewitt_source_pilot (v INTEGER PRIMARY KEY CHECK(v=1))")
        con.execute("INSERT OR IGNORE INTO hewitt_source_pilot VALUES(1)")
        con.commit()
    return path


class PilotStore(ControlMixin, RoutingMixin, Store):
    def __init__(self, db):
        super().__init__(pilot_file(db))
        require_standalone_dispatch(self.db)
        with self.tx() as con:
            for script in (ROUTING_SCHEMA, CONTROL_SCHEMA):
                for stmt in script.split(";"):
                    if stmt.strip():
                        con.execute(stmt)

    def create_task(self, title, goal, project_tag=None, for_fun=False, *, request_id=None):
        if request_id is None:
            return super().create_task(title, goal, project_tag, for_fun)
        request_id = text(request_id, "request_id")
        signature = packed([title, goal, project_tag, for_fun])
        with self.tx() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS pilot_create_requests
                    (id TEXT PRIMARY KEY, signature TEXT NOT NULL, task_id TEXT NOT NULL)""")
            old = con.execute("SELECT signature,task_id FROM pilot_create_requests WHERE id=?", (request_id,)).fetchone()
            if old is not None:
                if old["signature"] != signature:
                    raise TaskError("Request ID already refers to a different task")
                task_id = old["task_id"]
            else:
                task_id = self._create_task_locked(con, title, goal, project_tag, for_fun)
                con.execute("INSERT INTO pilot_create_requests VALUES(?,?,?)", (request_id, signature, task_id))
            return {**self._task_snapshot(con, task_id), "ledger_snapshot": self._read_revision(con)}

    def claim_any(self, worker, lease_seconds=300, source=None):
        required(worker, "worker")
        number(lease_seconds, "lease_seconds", 1)
        if lease_seconds > 86400:
            raise TaskError("lease_seconds must be <= 86400")
        with self.tx() as con:
            self.recover_locked(con)
            self._tick_locked(con, time.time())
            tasks = con.execute("""SELECT t.id FROM tasks t JOIN automation a ON a.task_id=t.id
                JOIN mandates m ON m.task_id=t.id
                WHERE a.enabled=1 AND t.paused=0
                  AND (a.max_turns=0 OR a.used_turns<a.max_turns)
                  AND (a.max_seconds=0 OR a.used_seconds<a.max_seconds)
                  AND (a.checkpoint_every=0 OR a.used_turns-a.checkpoint_turns<a.checkpoint_every)
                  AND NOT EXISTS(SELECT 1 FROM items i WHERE i.task_id=t.id AND i.state='running')
                  AND (? IS NULL OR m.source=?)
                ORDER BY (SELECT MAX(at) FROM events e WHERE e.task_id=t.id AND e.action='claimed'),t.created""",
                (source, source)).fetchall()
            for task in tasks:
                item = self._claim_locked(con, task["id"], worker, lease_seconds)
                if item:
                    return item

    def _claim_locked(self, con, task_id, *args, **kwargs):
        if not self._task_claim_allowed(con, task_id):
            return None
        return super()._claim_locked(con, task_id, *args, **kwargs)

    def _task_claim_allowed(self, con, task_id):
        return not self._mandate_problem(con, task_id)

    def _task_snapshot(self, con, task_id):
        result = super()._task_snapshot(con, task_id)
        problem = self._mandate_problem(con, task_id)
        result.update(mandate=self._mandate_context(con, task_id), authorization_problem=problem)
        if problem and result["state"] in ("pending", "waiting", "blocked"):
            result["state"] = "authorization_changed"
        return result

    def resume_packet(self, item_id, claim_token, max_chars=None):
        packet = super().resume_packet(item_id, claim_token, max_chars)
        with self.read_snapshot() as con:
            self.owned(con, item_id, claim_token)
            task_id = packet["task"]["id"]
            if self._mandate_problem(con, task_id):
                raise TaskError("The original source authorization changed")
            context = self._mandate_context(con, task_id)
        if context is not None:
            packet["mandate"] = context
            budget = packet["budget"] or {}
            if len(packed(packet)) > (max_chars or budget.get("context_chars", 16000)):
                raise TaskError("The scoped mandate exceeds the context budget")
        return packet

    def call(self, action, args=None):
        if action in PILOT_ACTIONS:
            if args is not None and not isinstance(args, dict):
                raise TaskError("arguments must be an object")
            return getattr(self, action)(**(args or {}))
        return super().call(action, args)

    def review_history(self, problem_id=None, attempt_id=None, source=None, domain_tag=None):
        from review import read_history
        return read_history(problem_id, attempt_id=attempt_id, source=source, domain_tag=domain_tag, task_db=self.db,
                            telegram_db=os.environ.get('TELEGRAM_REVIEW_DB') or self.db)

    def review_improve(self, source, attempt_id, request_id, change_type, target, change, acceptance, domain_tag=None):
        from review_domain import resolve_domain
        request_id = text(request_id, 'request_id')
        attempt_id = text(attempt_id, 'attempt_id')
        if source not in ('browser', 'telegram'):
            raise TaskError('source must be browser or telegram')
        if change_type not in ('configuration', 'tool', 'procedure'):
            raise TaskError('change_type must be configuration, tool or procedure')
        target, change, acceptance = (text(value, key) for key, value in (
            ('target', target), ('change', change), ('acceptance', acceptance)))
        history = self.review_history(source=source, attempt_id=attempt_id)
        attempts = history['unlinked'] + [a for p in history['problems'] for a in p['attempts']]
        if not attempts:
            raise TaskError('Unknown review attempt')
        attempt = attempts[0]
        if source == 'telegram':
            if attempt.get('execution'):
                raise TaskError('Track this executable proposal on its existing Telegram ticket')
            if attempt['decision'] != '同意':
                raise TaskError('The owner has not approved this Telegram proposal')
        inherited = attempt['domain_tag']
        tag = resolve_domain({'domain_tag': domain_tag}) if domain_tag is not None else inherited
        if inherited and tag != inherited:
            raise TaskError('domain_tag must match the source review')
        request_key = 'review-improve:' + packed([source, attempt_id, request_id])
        task_id = str(uuid.uuid5(uuid.NAMESPACE_URL, request_key))
        payload = {'source': source, 'attempt_id': attempt_id, 'problem_id': attempt['problem_id'],
                   'domain_tag': tag, 'change_type': change_type, 'target': target,
                   'change': change, 'acceptance': acceptance}
        with self.tx() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS pilot_improvement_keys
                (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)""")
            written = con.execute("SELECT task_id,payload FROM pilot_improvement_keys WHERE id=?", (task_id,)).fetchone()
            if written:
                if json.loads(written["payload"]) != payload:
                    raise TaskError("Review request ID already has different content")
                task_id = written["task_id"]
            else:
                new_id = self._create_task_locked(con, f'{target} · {change}', acceptance)
                con.execute("INSERT INTO pilot_improvement_keys VALUES(?,?,?)", (task_id, new_id, packed(payload)))
                task_id = new_id
            item = self._add_item_locked(con, task_id, "review_improvement", change, payload=payload)
            if not written:
                self.event(con, task_id, item["id"], "review_improvement_registered",
                           {"origin": "review_improve", "attempt_id": attempt_id})
        return {'task_id': task_id, 'item_id': item['id'], 'domain_tag': tag}

    def review_observe(self, source, attempt_id, observation):
        from review import record_followup
        return record_followup(source, attempt_id, observation, telegram_db=os.environ.get('TELEGRAM_REVIEW_DB') or self.db)
