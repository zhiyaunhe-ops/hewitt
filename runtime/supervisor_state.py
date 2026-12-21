"""Durable ownership of work that needs an advanced supervisor.

This ledger records handoffs, never fabricates an original execution, business
completion, or human acceptance. Public packets deliberately omit capabilities.
"""
import hashlib
import json
import math
import re
import time
from pathlib import Path
from uuid import UUID, uuid4
from recovery import same_original_item
from supervisor_lease import confirmed_no_launch, lease_check

DEFAULT_SUPERVISOR_CONCURRENCY = 1  # legacy host bindings retain their existing limit
MAX_SUPERVISOR_CONCURRENCY = 5


CONDUCTOR_DIRECT_SCHEMA = """
CREATE TABLE IF NOT EXISTS conductor_direct_runs (
 item_id TEXT NOT NULL REFERENCES items(id), generation INTEGER NOT NULL,
 provider TEXT NOT NULL, request_id TEXT, artifact_dir TEXT, process_id INTEGER,
 invoked INTEGER NOT NULL DEFAULT 0, terminal INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(item_id,generation)
);
CREATE INDEX IF NOT EXISTS conductor_direct_active ON conductor_direct_runs(terminal);
"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS supervisor_handoffs (
 id TEXT PRIMARY KEY, subject_key TEXT NOT NULL,
 task_id TEXT NOT NULL REFERENCES tasks(id), item_id TEXT REFERENCES items(id),
 generation INTEGER NOT NULL, goal_revision INTEGER NOT NULL,
 plan_revision INTEGER NOT NULL, reason_fingerprint TEXT NOT NULL,
 target_provider TEXT NOT NULL, disposition TEXT NOT NULL DEFAULT 'need_help',
 state TEXT NOT NULL DEFAULT 'queued', packet TEXT NOT NULL,
 details TEXT NOT NULL DEFAULT '{}', note TEXT NOT NULL DEFAULT '',
 created REAL NOT NULL, updated REAL NOT NULL, retry_at REAL,
 claim_token TEXT, lease_until REAL, worker TEXT, execution_count INTEGER NOT NULL DEFAULT 0,
 provider_receipt TEXT NOT NULL DEFAULT '{}', provider_started INTEGER NOT NULL DEFAULT 0,
 provider_terminal INTEGER NOT NULL DEFAULT 0,
 UNIQUE(subject_key,generation,goal_revision,plan_revision,reason_fingerprint)
);
CREATE INDEX IF NOT EXISTS supervisor_dispatch_queue
 ON supervisor_handoffs(state,retry_at,created);
CREATE INDEX IF NOT EXISTS supervisor_original
 ON supervisor_handoffs(item_id,created);
CREATE TABLE IF NOT EXISTS supervisor_observations (
 seq INTEGER PRIMARY KEY AUTOINCREMENT,
 handoff_id TEXT NOT NULL REFERENCES supervisor_handoffs(id),
 observed REAL NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS supervisor_provider_states (
 scope_key TEXT PRIMARY KEY, task_ids TEXT NOT NULL,
 state TEXT NOT NULL, updated REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS supervisor_original_claim_guard
BEFORE UPDATE OF state,attempt,worker,claim_token ON items
WHEN NEW.state='running' AND
 (OLD.state<>'running' OR OLD.attempt<>NEW.attempt OR OLD.claim_token IS NOT NEW.claim_token)
 AND EXISTS (
   SELECT 1 FROM supervisor_handoffs h WHERE h.item_id=OLD.id
     AND h.generation=OLD.attempt
     AND h.goal_revision=COALESCE((SELECT goal_revision FROM task_versions WHERE task_id=OLD.task_id),1)
     AND h.plan_revision=COALESCE((SELECT plan_revision FROM task_versions WHERE task_id=OLD.task_id),0)
     AND (h.state IN ('claimed','unknown','needs_human') OR
          (h.state IN ('queued','waiting') AND json_valid(h.details)
           AND json_extract(h.details,'$.human_answer_pending')=1))
 )
BEGIN
 SELECT RAISE(ABORT,'The original has an active supervisor or unresolved human action');
END;
""" + CONDUCTOR_DIRECT_SCHEMA

_PRIVATE = re.compile(
    r"(^|_)(claim_token|password|passwd|secret|api_key|access_token|refresh_token|"
    r"cookie|cookies|credential|credentials|authorization_header|private_key)$", re.I)
_BEARER = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/\-=]+", re.I)
_TERMINAL_STATES = {"completed", "superseded"}
_WAITING_DISPOSITIONS = {"executable", "need_help", "need_human_action"}
_PROVIDER_STATE_MAX_BYTES = 128 * 1024


def _bad(message):
    from runtime import TaskError
    raise TaskError(message)


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        _bad(name + " must be nonempty text")
    return value.strip()


def _pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _load(value, default=None):
    if value is None:
        return default
    return json.loads(value) if isinstance(value, str) else value


def _safe(value, forbidden=()):
    """Redact capability/credential fields even in nested checkpoint material."""
    if isinstance(value, dict):
        return {key: "[redacted]" if _PRIVATE.search(str(key)) else _safe(val, forbidden)
                for key, val in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe(val, forbidden) for val in value]
    if isinstance(value, str):
        for token in forbidden:
            if token:
                value = value.replace(token, "[redacted]")
        return _BEARER.sub(lambda m: m.group(1) + " [redacted]", value)
    return value


# Stable host-only name for the atomic decision helper and public event writers.
redact = _safe


def review_handoff(checkpoint, item_id, item_key, generation):
    """Return the worker's report and the exact location of their proposed action.

    A normalized partial can carry a host-generated 'next' beside a real
    delivery-level handoff. Never credit the host's review reminder to YonCode.
    """
    receipt = checkpoint.get("receipt")
    receipt = receipt if isinstance(receipt, dict) else {}
    top = receipt.get("handoff") or checkpoint.get("handoff") or {}
    source = "receipt.handoff" if receipt.get("handoff") else "handoff"
    report = dict(top) if isinstance(top, dict) else {"reported": top}
    if report.get("next_action"):
        return report, source + ".next_action"
    if checkpoint.get("next_action"):
        return report, "next_action"
    if (not item_id or receipt.get("assignment_id") != item_id or not item_key
            or checkpoint.get("generation", generation) != generation
            or not isinstance(receipt.get("results"), list)):
        return report, None
    matches = [(n, r) for n, r in enumerate(receipt["results"])
               if isinstance(r, dict) and r.get("key") == item_key]
    if len(matches) != 1:
        return report, None
    n, result = matches[0]
    path = f"receipt.results[{n}]"
    nested = result.get("handoff")
    if isinstance(nested, dict):
        report = {**nested, **report}
        if nested.get("next_action"):
            report["next_action"] = nested["next_action"]
            return report, path + ".handoff.next_action"
    # These are normalization messages from work_handoff.read_receipt, not advice.
    action = result.get("next")
    if isinstance(action, str) and action.strip() and action not in (
            "Inspect the actual evidence against the original acceptance criteria.",
            "Inspect the recorded execution trace and remaining acceptance evidence.",
            "Inspect this delivery's recorded execution trace.",
            "Inspect the original delivery; no result was returned."):
        report["next_action"] = action
        return report, path + ".next"
    return report, None


def _number(value, name, low, high):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or not low <= value <= high):
        _bad(f"{name} must be a finite number between {low} and {high}")
    return value


def _job(row):
    result = dict(row)
    for key in ("packet", "details", "provider_receipt"):
        result[key] = _load(result.get(key), {})
    return result


def _table(con, name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _revisions(con, task_id):
    row = con.execute(
        "SELECT goal_revision,plan_revision FROM task_versions WHERE task_id=?", (task_id,)).fetchone()
    return (row[0], row[1]) if row else (1, 0)


class SupervisionMixin:
    @staticmethod
    def _public_supervision_job(value):
        result = _job(value)
        token = result.pop("claim_token", None)
        result["handoff_id"] = result["id"]
        result["attempts"] = result["execution_count"]
        return _safe(result, (token,))

    def _supervision_snapshot_locked(self, con, task_id, item_id=None):
        task = self.row(con, "tasks", task_id)
        item = self.row(con, "items", item_id) if item_id else None
        goal_revision, plan_revision = _revisions(con, task_id)
        return {
            "task_id": task_id, "item_id": item_id,
            "generation": item["attempt"] if item else 0,
            "goal_revision": goal_revision, "plan_revision": plan_revision,
            "state": item["state"] if item else "idle",
            "paused": bool(task["paused"]),
            "key": item["key"] if item else None,
            "title": item["title"] if item else task["title"],
        }

    @staticmethod
    def _supervision_identity_matches(job, current):
        return all(job[key] == current[key] for key in
                   ("task_id", "item_id", "generation", "goal_revision", "plan_revision"))

    def _supervision_parent_locked(self, con, item):
        if _table(con, "dsh_item_plans"):
            row = con.execute(
                "SELECT item_id FROM dsh_item_plans WHERE plan_id=?", (item["task_id"],)).fetchone()
            if row and row[0] != item["id"]:
                return self.row(con, "items", row[0])
        return None

    def _overdue_ordinary_wait_locked(self, con, task, item, codes):
        """A scheduler-owned wait still needs a bounded diagnostic path.

        The timer only requests review; it never satisfies a dependency,
        releases a resource, replays an old executor or wakes business work.
        """
        now = time.time()
        last = con.execute("""SELECT MAX(at) FROM events WHERE item_id=?
            AND action NOT LIKE 'supervis%'""", (item['id'],)).fetchone()[0]
        if now - (last if last is not None else task['created']) < 300:
            return None
        wait = con.execute('SELECT wake_at,wait_for FROM item_waits WHERE item_id=?', (item['id'],)).fetchone()
        if wait and wait['wake_at'] is not None and now < wait['wake_at'] + 300:
            return None
        blockers = []
        if 'dependency_pending' in codes:
            for ident in _load(item['deps'], []):
                row = con.execute('SELECT id,task_id,state,lease_until FROM items WHERE id=?', (ident,)).fetchone()
                if row is None:
                    blockers.append({'id': ident, 'state': 'missing'})
                elif row['state'] != 'completed':
                    blockers.append(dict(row))
        # An exact current human request or a live predecessor is a real wait,
        # not another copy of the same review job.
        if blockers and all(b.get('state') == 'running' and
                            (b.get('lease_until') or 0) > now for b in blockers):
            return None
        stalled = [b for b in blockers if not (
            b.get('state') == 'running' and (b.get('lease_until') or 0) > now)]
        unresolved = []
        for b in stalled:
            row = con.execute('SELECT * FROM items WHERE id=?', (b['id'],)).fetchone()
            hold = self._supervision_dispatch_hold(con, dict(row)) if row else None
            if not hold or hold['code'] != 'supervisor_human_action':
                unresolved.append({'item_id': b['id'], 'task_id': b.get('task_id'), 'state': b['state']})
        if blockers and not unresolved:
            return None
        return {'code': 'automatic_wait_reassessment', 'next_owner': 'advanced_supervisor',
                'message': 'A recorded wait has not progressed; inspect its producer or prerequisite and arrange the next independent action. Do not mark the wait satisfied without evidence.',
                'blockers': sorted(unresolved, key=lambda b: b['item_id']),
                'wait_for': wait['wait_for'] if wait else None}

    def _supervision_base_locked(self, con, item):
        item = dict(item)
        task = self.row(con, "tasks", item["task_id"])
        from sample_original import original_id
        root = original_id(con,item)
        if root:
            return dict(task_id=item["task_id"],item_id=item["id"],original_item_id=root,
                        category="diagnostic_history",independent=False,lifecycle_state=item["state"],
                        disposition=item["state"] if item["state"] in _TERMINAL_STATES else "need_help",
                        reasons=[dict(code="diagnostic_history",next_owner="original_task_owner")])
        parent = self._supervision_parent_locked(con, item)
        if parent:
            result = self._supervision_base_locked(con, parent)
            return {**result, "item_id": item["id"], "original_item_id": parent["id"],
                    "category": "plan_step", "independent": False,
                    "lifecycle_state": item["state"]}
        common = {"task_id": item["task_id"], "item_id": item["id"],
                  "original_item_id": item["id"], "category": "original",
                  "independent": True, "lifecycle_state": item["state"]}
        if item["state"] in _TERMINAL_STATES:
            return {**common, "disposition": item["state"], "reasons": []}
        if item["state"] == "running" and (
                item.get("lease_until") is None or item["lease_until"] > time.time()):
            diagnostic = _load(item.get("checkpoint"), {}).get("progress_diagnostic")
            if (isinstance(diagnostic, dict) and diagnostic.get("needs_diagnosis") is True
                    and diagnostic.get("generation") == item["attempt"]):
                if diagnostic.get("reason") == "repeated_tool_result":
                    return {**common, "disposition": "need_help", "reasons": [{
                        "code": "repeated_tool_result", "next_owner": "advanced_supervisor",
                        "message": "Check whether the repeated result is expected. If not, point to a different "
                                   "source or discriminating check. Keep the existing execution and lease.",
                        "diagnostic": _safe(diagnostic)}]}
                return {**common, "disposition": "need_help", "reasons": [{
                    "code": "execution_progress_unobserved", "next_owner": "advanced_supervisor",
                    "message": "Inspect the exact live executor and its tool results; do not duplicate, release or replay this original.",
                    "diagnostic": _safe(diagnostic)}]}
            return {**common, "disposition": "running", "reasons": []}
        try:
            admission_method = getattr(self, "_provider_admission_base", self._provider_admission)
            admission = admission_method(con, task, item)
            reasons = list(admission.get("reasons") or [])
        except (ValueError, OSError, KeyError) as exc:
            admission = {}
            reasons = [{"code": "admission_error", "next_owner": "advanced_supervisor",
                        "message": str(exc)}]
        # A supervisor ownership projection must not recursively block its own
        # assessment of whether it repaired the underlying execution route.
        reasons = [r for r in reasons if r.get("code") not in
                   ("supervisor_active", "supervision_in_progress", "supervision_hold",
                    "supervisor_human_action", "need_human_action")]
        if item["state"] == "running":
            reasons.append({"code": "execution_status_unknown", "next_owner": "advanced_supervisor",
                            "message": "The original lease expired; inspect the actual executor before another write."})
        actual_reasons = [r for r in reasons if r.get("code") != "provider_capacity"]
        executable = item["state"] == "pending" and not actual_reasons and bool(admission.get("route"))
        # The scheduler already owns these ordinary wait conditions. Do not
        # spend an advanced model turn asking it to rediscover an occupied original
        # or unfinished prerequisite. Missing routes and unknown effects still
        # require review.
        codes = {r["code"] for r in reasons}
        known_wait = bool(admission.get("route")) and (
            (item["state"] == "pending" and bool(codes & {"dependency_pending", "original_revision_inflight"})
             and codes <= {"dependency_pending", "original_revision_inflight", "provider_capacity"})
            or (item["state"] == "waiting"
                and codes <= {"item_waiting", "dependency_pending", "original_revision_inflight", "provider_capacity"}
                and con.execute("SELECT 1 FROM item_waits WHERE item_id=? AND "
                                "(wake_at IS NOT NULL OR wait_for IS NOT NULL)", (item["id"],)).fetchone() is not None)
        )
        if known_wait and not task['paused']:
            overdue = self._overdue_ordinary_wait_locked(con, task, item, codes)
            if overdue:
                reasons.append(overdue)
                known_wait = False
        return {**common, "category": admission.get("category", "original"),
                "automatic_wait": known_wait,
                "disposition": "executable" if executable else "need_help",
                "reasons": _safe(reasons), "route": _safe(admission.get("route")),
                "waiting_for_capacity": executable and bool(reasons)}

    def adopt_supervision_locked(self, con, item, jobs):
        """Retire only witnessed idle legacy orders in the same commit as their successor."""
        current = self._supervision_snapshot_locked(con, item["task_id"], item["id"])
        for prior in jobs:
            job = _job(self.row(con, "supervisor_handoffs", prior["id"]))
            if (not self._supervision_identity_matches(job, current)
                    or job["updated"] != prior["updated"] or job["state"] not in ("queued","waiting","claimed")
                    or (job["lease_until"] or 0) > time.time()
                    or job["provider_started"] and not job["provider_terminal"]):
                _bad("Supervisor ownership changed before adoption")
            con.execute("""UPDATE supervisor_handoffs SET state='stale',updated=?,claim_token=NULL,
                           lease_until=NULL WHERE id=?""", (time.time(), job["id"]))
            self.event(con, item["task_id"], item["id"], "supervision_adopted",
                       dict(handoff_id=job["id"], generation=item["attempt"], previous=job["state"],
                            execution_count=job["execution_count"], consumer="sample_return_wake"))

    def _supervision_dispatch_hold(self, con, item, *, evidence_only=False):
        """Read-only idle reconciliation can observe evidence without releasing a human hold."""
        if not _table(con, "supervisor_handoffs"):
            return None
        item = dict(item)
        if con.execute("SELECT 1 FROM conductor_direct_runs WHERE item_id=? AND invoked=1 AND terminal=0",
                       (item["id"],)).fetchone():
            return {"code": "conductor_execution_unresolved", "disposition": "need_help",
                    "owner": "conductor_direct"}
        snapshot = self._supervision_snapshot_locked(con, item["task_id"], item["id"])
        rows = con.execute("""SELECT * FROM supervisor_handoffs WHERE item_id=?
            AND state IN ('claimed','unknown','needs_human','queued','waiting')
            ORDER BY created DESC,rowid DESC""",
                           (item["id"],)).fetchall()
        for row in rows:
            job = _job(row)
            if self._supervision_identity_matches(job, snapshot) and (
                    job["state"] in ("claimed", "unknown", "needs_human")
                    or job["details"].get("human_answer_pending")):
                # No provider claim, no review writeback, and no change to the
                # handoff. Continue checking older records for a live owner.
                if (evidence_only and job["state"] == "needs_human"
                        and not job["claim_token"]
                        and not (job["provider_started"] and not job["provider_terminal"])):
                    continue
                return {"handoff_id": job["id"],
                        "code": "supervisor_human_action" if job["state"] == "needs_human" else "supervisor_active",
                        "disposition": "need_human_action" if job["state"] == "needs_human" else "need_help",
                        "owner": job["worker"] or "advanced_supervisor"}
        return None

    def _supervision_view_locked(self, con, item):
        result = self._supervision_base_locked(con, item)
        if result["category"]=="diagnostic_history":
            snapshot = self._supervision_snapshot_locked(con,item["task_id"],item["id"])
            return dict(result,handoff_id=None,generation=snapshot["generation"],
                        goal_revision=snapshot["goal_revision"],plan_revision=snapshot["plan_revision"])
        ident = result["original_item_id"]
        original = self.row(con, "items", ident)
        snapshot = self._supervision_snapshot_locked(con, original["task_id"], ident)
        result.update(generation=snapshot["generation"], goal_revision=snapshot["goal_revision"],
                      plan_revision=snapshot["plan_revision"], handoff_id=None)
        if not _table(con, "supervisor_handoffs"):
            return result
        rows = con.execute(
            "SELECT * FROM supervisor_handoffs WHERE item_id=? ORDER BY created DESC,rowid DESC",
            (ident,)).fetchall()
        for row in rows:
            job = _job(row)
            if not self._supervision_identity_matches(job, snapshot):
                continue
            result.update(handoff_id=job["id"], supervisor_state=job["state"],
                          supervisor_owner=job["worker"] or "advanced_supervisor",
                          target_provider=job["target_provider"], retry_at=job["retry_at"],
                          note=job["note"])
            if job["state"] == "unknown" and job["details"].get("_host_lease_check"):
                result["supervisor_lease_check"] = _safe(job["details"]["_host_lease_check"])
            command = job["details"].get("hud_command")
            if command and ((command == job["id"] and original["state"] == "pending") or con.execute(
                    "SELECT 1 FROM dsh_recovery_dispatch WHERE id=? AND state='queued'",
                    (command,)).fetchone()):
                result.update(disposition="need_help", automatic_wait=True, supervisor_owner="YonCode", hud_command_queued=True)
            elif job["state"] == "needs_human" and original["state"] not in _TERMINAL_STATES:
                result.update(disposition="need_human_action", human_action=_safe(job["details"]), automatic_wait=False)
            elif job["state"] in ("claimed", "unknown") and original["state"] not in _TERMINAL_STATES:
                result.update(disposition="need_help", automatic_wait=False)
            elif job["details"].get("human_answer_pending") and original["state"] not in _TERMINAL_STATES:
                result.update(disposition="need_help", automatic_wait=False)
            break
        return result

    def get_supervision(self, item_id):
        with self.read_snapshot() as con:
            return self._supervision_view_locked(con, self.row(con, "items", item_id))

    def get_supervisor_provider_state(self, task_ids):
        """Read only the canonical host state for this exact configured scope.

        Handoff details are historical observations. They must never resurrect
        a cleared approval/unknown hold after a supervisor restart.
        """
        scope = self._supervisor_provider_scope(task_ids, allow_empty=True)
        if scope is None:
            return None
        scope_key, canonical_ids = scope
        with self.read_snapshot() as con:
            row = con.execute("SELECT task_ids,state FROM supervisor_provider_states WHERE scope_key=?",
                              (scope_key,)).fetchone()
            if row is None:
                return None
            if _load(row["task_ids"]) != canonical_ids:
                _bad("Canonical supervisor provider scope does not match its recorded task IDs")
            return self._supervisor_provider_state(_load(row["state"]))

    @classmethod
    def _supervisor_provider_scope(cls, task_ids, *, allow_empty=False):
        task_ids = cls._supervision_task_ids(task_ids)
        if not task_ids:
            if allow_empty:
                return None
            _bad("Supervisor provider state requires nonempty exact task_ids")
        canonical = sorted(set(_text(ident, "task_id") for ident in task_ids))
        return hashlib.sha256(_pack(canonical).encode()).hexdigest(), canonical

    @staticmethod
    def _supervisor_provider_state(state):
        if not isinstance(state, dict) or type(state.get("version")) is not int or state["version"] != 1:
            _bad("Supervisor provider state must be a version 1 object")
        try:
            serialized = _pack(state)
        except (TypeError, ValueError, RecursionError) as error:
            _bad("Supervisor provider state must contain finite JSON data: " + str(error))
        if len(serialized.encode("utf-8")) > _PROVIDER_STATE_MAX_BYTES:
            _bad("Supervisor provider state exceeds the 128 KiB host-state limit")
        # Canonical storage accepts only host-produced state. Apply the same
        # nested capability/credential redaction used for other durable packets.
        return _safe(json.loads(serialized))

    def set_supervisor_provider_state(self, task_ids, state):
        """Host-only upsert; this method is deliberately not a model action."""
        scope_key, canonical_ids = self._supervisor_provider_scope(task_ids)
        safe_state = self._supervisor_provider_state(state)
        with self.tx() as con:
            for ident in canonical_ids:
                self.row(con, "tasks", ident)
            con.execute("""INSERT INTO supervisor_provider_states(scope_key,task_ids,state,updated)
                VALUES(?,?,?,?) ON CONFLICT(scope_key) DO UPDATE SET
                task_ids=excluded.task_ids,state=excluded.state,updated=excluded.updated""",
                (scope_key, _pack(canonical_ids), _pack(safe_state), time.time()))
        return safe_state

    def get_supervisor_handoff(self, handoff_id):
        with self.read_snapshot() as con:
            return self._public_supervision_job(self.row(con, "supervisor_handoffs", handoff_id))

    def _supervision_packet_locked(self, con, task, item, reasons):
        snapshot = self._supervision_snapshot_locked(con, task["id"], item["id"] if item else None)
        from supervisor_return_ack import original_return_identity
        return_identity = original_return_identity(con, task["id"], item["id"], item["attempt"]) if item else None
        payload = _load(item["payload"], {}) if item else {}
        checkpoint = _load(item["checkpoint"], {}) if item else {}
        evidence = _load(item["evidence"], None) if item else None
        worker_handoff, _ = review_handoff(checkpoint, item["id"], item["key"], item["attempt"]) if item else ({}, None)
        forbidden = (item.get("claim_token"),) if item else ()
        events = [dict(row) for row in con.execute("""SELECT seq,action,data,at FROM events
            WHERE task_id=? AND (? IS NULL OR item_id=? OR item_id IS NULL)
            AND action NOT LIKE 'supervis%' ORDER BY seq DESC LIMIT 16""",
            (task["id"], item["id"] if item else None, item["id"] if item else None))]
        for event in events:
            event["data"] = _load(event["data"], {})
        attempts = []
        if item:
            attempts = [dict(row) for row in con.execute("""SELECT id,provider,provider_session_id,generation,
                status,started,finished,detail FROM attempts WHERE item_id=? ORDER BY started DESC LIMIT 3""",
                (item["id"],))]
            for attempt in attempts:
                attempt["detail"] = _load(attempt["detail"], {})
        validator = con.execute(
            "SELECT validator FROM item_validators WHERE item_id=?", (item["id"],)).fetchone() if item else None
        criteria = (payload.get("criteria") or payload.get("acceptance") or checkpoint.get("acceptance")
                    or worker_handoff.get("acceptance"))
        questions = (worker_handoff.get("reviewer_questions") or worker_handoff.get("questions")
                     or checkpoint.get("reviewer_questions") or checkpoint.get("questions"))
        if not questions:
            questions = ["What current evidence resolves each blocker?",
                         "What specific original action can run next under the existing authorization?"]
        missing = []
        if not criteria and not validator:
            missing.append("No explicit acceptance criterion was recorded; derive it from the original goal and sources.")
        if not checkpoint:
            missing.append("No worker checkpoint was recorded; inspect original events and actual system state.")
        resources = [r[0] for r in con.execute(
            "SELECT resource FROM item_resources WHERE item_id=?", (item["id"],))] if item else []
        return _safe({
            "schema_version": 1, **snapshot, "original": snapshot, "source_return": return_identity,
            "goal": task["goal"], "task_title": task["title"],
            "acceptance": {"recorded": criteria, "validator": _load(validator[0]) if validator else None,
                           "source": "Original task payload and configured validator"},
            "already_done": {"checkpoint": checkpoint, "evidence": evidence,
                             "attempts": attempts, "recent_events": list(reversed(events)),
                             "worker_report": worker_handoff.get("already_done")},
            "current_state": snapshot, "blockers": reasons,
            "worker_handoff": worker_handoff,
            "why_escalate": worker_handoff.get("why_escalate") or worker_handoff.get("why_need_help")
                            or "; ".join(r.get("message") or r["code"] for r in reasons)
                            or "The original work needs a concrete executable next action.",
            "reviewer_questions": questions,
            "next_action": worker_handoff.get("next_action") or checkpoint.get("next_action") or
                "Inspect the original evidence, resolve the specific blocker, then record an executable next action or verified result.",
            "payload": payload, "write_scope": resources, "missing_handoff_fields": missing,
            "instructions": [
                "Use the existing task authorization; do not ask the user to repeat permission.",
                "Missing worker explanations are your investigation work, not a reason to leave the handoff unowned.",
                "An unknown prior write requires readback and executor inspection before a repeat write.",
                "Only escalate to a human with attempted checks, results, exact required action and a resumption plan.",
            ],
        }, forbidden)

    def _supervision_enqueue_locked(self, con, task, item, reasons, provider):
        packet = self._supervision_packet_locked(con, task, item, reasons)
        identity = packet["original"]
        meaningful = [r for r in reasons if r.get("code") != "provider_capacity"]
        cp_for_fp = packet["already_done"]["checkpoint"]
        if isinstance(cp_for_fp, dict):
            cp_for_fp = {k: v for k, v in cp_for_fp.items()
                         if k not in ("progress_observation", "progress_diagnostic")}
        fingerprint = hashlib.sha256(_pack({
            "state": identity["state"], "reasons": meaningful,
            **({"source_return":packet["source_return"]} if packet.get("source_return") else {}),
            "checkpoint": cp_for_fp,
            "evidence": packet["already_done"]["evidence"],
        }).encode()).hexdigest()
        subject = "item:" + item["id"] if item else "task:" + task["id"]
        key = (subject, identity["generation"], identity["goal_revision"], identity["plan_revision"], fingerprint)
        existing = con.execute("""SELECT * FROM supervisor_handoffs WHERE subject_key=?
            AND generation=? AND goal_revision=? AND plan_revision=? AND reason_fingerprint=?""", key).fetchone()
        if existing:
            existing_job = _job(existing)
            if (existing_job['state'] in ('resolved', 'stale')
                    and not (existing_job['provider_started'] and not existing_job['provider_terminal'])):
                # The same blocker can recur after a successful route repair.
                # Preserve the exact original and prior receipt; requeue the
                # existing handoff rather than strand it behind its unique key.
                con.execute("""UPDATE supervisor_handoffs SET state='queued',disposition='need_help',
                    updated=?,retry_at=NULL,claim_token=NULL,lease_until=NULL,packet=?,details='{}'
                    WHERE id=?""", (time.time(), _pack(packet), existing_job['id']))
                self.event(con, task['id'], item['id'] if item else None, 'supervision_reopened',
                           {'handoff_id': existing_job['id'], 'previous_state': existing_job['state'],
                            'generation': identity['generation']})
                return self._public_supervision_job(self.row(con, 'supervisor_handoffs', existing_job['id'])), True
            if (existing_job["target_provider"] != provider
                    and existing_job["state"] in ("queued", "waiting")
                    and (existing_job["execution_count"] == 0 or existing_job["provider_terminal"])):
                con.execute("UPDATE supervisor_handoffs SET target_provider=?,updated=? WHERE id=?",
                            (provider, time.time(), existing_job["id"]))
                self.event(con, task["id"], item["id"] if item else None, "supervision_provider_rebound",
                           {"handoff_id": existing_job["id"], "previous_provider": existing_job["target_provider"],
                            "target_provider": provider})
                existing = self.row(con, "supervisor_handoffs", existing_job["id"])
            return self._public_supervision_job(existing), False
        # Inactive older handoffs remain as audit records. A live/unknown provider
        # keeps its ownership until its exact terminal receipt is observed.
        con.execute("""UPDATE supervisor_handoffs SET state='stale',updated=?
            WHERE subject_key=? AND state IN ('queued','waiting')
            AND NOT (generation=? AND goal_revision=? AND plan_revision=? AND reason_fingerprint=?)""",
            (time.time(), *key))
        ident, now = str(uuid4()), time.time()
        con.execute("""INSERT INTO supervisor_handoffs
            (id,subject_key,task_id,item_id,generation,goal_revision,plan_revision,reason_fingerprint,
             target_provider,packet,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ident, subject, task["id"], item["id"] if item else None, identity["generation"],
             identity["goal_revision"], identity["plan_revision"], fingerprint, provider, _pack(packet), now, now))
        self.event(con, task["id"], item["id"] if item else None, "supervision_requested",
                   {"handoff_id": ident, "generation": identity["generation"],
                    "goal_revision": identity["goal_revision"], "plan_revision": identity["plan_revision"],
                    "target_provider": provider, "reasons": [r["code"] for r in meaningful]})
        return self._public_supervision_job(self.row(con, "supervisor_handoffs", ident)), True

    @staticmethod
    def _supervision_task_ids(task_ids):
        if task_ids is None:
            return None
        if not isinstance(task_ids, list) or any(not isinstance(v, str) or not v for v in task_ids):
            _bad("task_ids must be an array of task IDs")
        return list(dict.fromkeys(task_ids))

    def supervision_cursor(self, task_ids):
        """Idle hint only. Any event or timer edge triggers the normal fenced scan."""
        with self.read_snapshot() as con:
            seq = con.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
            now = time.time()
            due = con.execute("""SELECT COUNT(*) FROM supervisor_handoffs
                WHERE task_id IN (SELECT value FROM json_each(?))
                AND ((state='waiting' AND retry_at<=?) OR (state='claimed' AND lease_until<=?))""",
                (_pack(task_ids), now, now)).fetchone()[0]
            return seq, due

    def scan_supervision(self, task_ids=None, target_provider="codex"):
        provider = _text(target_provider, "target_provider")
        task_ids = self._supervision_task_ids(task_ids)
        counts = {name: 0 for name in (*sorted(_WAITING_DISPOSITIONS), "running", "completed", "superseded")}
        jobs, enqueued, auxiliary = [], 0, 0
        with self.tx() as con:
            self._reconcile_supervision_locked(con, task_ids)
            tasks = ([self.row(con, "tasks", ident) for ident in task_ids] if task_ids is not None else
                     [dict(row) for row in con.execute("SELECT * FROM tasks ORDER BY created")])
            for task in tasks:
                rows = [dict(row) for row in con.execute("SELECT * FROM items WHERE task_id=? ORDER BY rowid", (task["id"],))]
                if not rows:
                    if task["paused"]:
                        continue
                    # Auxiliary empty plan containers belong to their original.
                    if _table(con, "dsh_item_plans") and con.execute(
                            "SELECT 1 FROM dsh_item_plans WHERE plan_id=?", (task["id"],)).fetchone():
                        auxiliary += 1
                        continue
                    reasons = [{"code": "missing_decomposition", "next_owner": "advanced_supervisor",
                                "message": "The task has a goal but no work items; inspect and create its concrete next actions."}]
                    job, created = self._supervision_enqueue_locked(con, task, None, reasons, provider)
                    jobs.append(job)
                    enqueued += int(created)
                    counts["need_human_action" if job["state"] == "needs_human" else "need_help"] += 1
                for item in rows:
                    view = self._supervision_view_locked(con, item)
                    if not view["independent"]:
                        auxiliary += 1
                        continue
                    disposition = view["disposition"]
                    counts[disposition] = counts.get(disposition, 0) + 1
                    if (disposition == "need_help" and not task["paused"]
                            and not view.get("automatic_wait")
                            and view.get("supervisor_state") not in ("claimed", "unknown")):
                        job, created = self._supervision_enqueue_locked(con, task, item, view["reasons"], provider)
                        jobs.append(job)
                        enqueued += int(created)
            return {"counts": counts, **counts, "enqueued": enqueued, "jobs": jobs,
                    "auxiliary_excluded": auxiliary, "target_provider": provider}

    def recheck_supervision_leases(self):
        """Host maintenance only. Even a full pool can inspect exact exit evidence.

        An unchanged queue takes only a read snapshot. The writer re-evaluates
        identity, receipt and expiry; it neither creates nor claims work.
        """
        now = time.time()
        with self.read_snapshot() as con:
            due = con.execute("""SELECT 1 FROM supervisor_handoffs WHERE
                (state='claimed' AND coalesce(lease_until,0)<=?) OR
                (state='unknown' AND (provider_terminal=1 OR
                  coalesce(json_extract(details,'$._host_lease_check.next_check_at'),0)<=?))
                LIMIT 1""", (now, now)).fetchone()
        if not due:
            return False
        with self.tx() as con:
            self._reconcile_supervision_locked(con, [])
        return True

    def _reconcile_supervision_locked(self, con, task_ids=None):
        now = time.time()
        # Live/unknown processes count globally. Inactive jobs from other
        # scopes do not need their packets decoded under this writer.
        rows = con.execute("""SELECT * FROM supervisor_handoffs
            WHERE state IN ('claimed','unknown') OR
                (state IN ('queued','waiting','needs_human')
                 AND (? IS NULL OR task_id IN (SELECT value FROM json_each(?))))""",
            (None if task_ids is None else 1, _pack(task_ids))).fetchall()
        for row in rows:
            job = _job(row)
            if job["state"] == "unknown" or (
                    job["state"] == "claimed" and (job["lease_until"] or 0) <= now):
                self._reconcile_supervision_provider_locked(con, job)
            current = self._supervision_snapshot_locked(con, job["task_id"], job["item_id"])
            current_identity = self._supervision_identity_matches(job, current)
            # Retire open handoffs on items that already reached terminal completed/superseded,
            # or task-level decomposition handoffs once items exist.
            if job["item_id"] and current.get("state") in _TERMINAL_STATES and job["state"] != "claimed":
                con.execute(
                    "UPDATE supervisor_handoffs SET state='resolved',disposition=?,updated=?,retry_at=NULL,"
                    "claim_token=NULL,lease_until=NULL WHERE id=?",
                    (current["state"], now, job["id"]),
                )
                continue
            if (job["item_id"] is None and job["state"] in ("queued", "waiting", "needs_human")
                    and con.execute("SELECT 1 FROM items WHERE task_id=? AND state<>'superseded' LIMIT 1",
                                    (job["task_id"],)).fetchone()):
                con.execute(
                    "UPDATE supervisor_handoffs SET state='resolved',disposition='executable',updated=?,"
                    "retry_at=NULL,claim_token=NULL,lease_until=NULL WHERE id=?",
                    (now, job["id"]),
                )
                continue
            live = job["state"] in ("claimed", "unknown") and not job["provider_terminal"] and (
                job["state"] == "claimed" or bool(job["provider_started"])
            )
            if not current_identity and not live:
                con.execute("UPDATE supervisor_handoffs SET state='stale',updated=?,claim_token=NULL,lease_until=NULL WHERE id=?",
                            (now, job["id"]))
            elif job["state"] == "unknown" or (
                    job["state"] == "claimed" and (job["lease_until"] or 0) <= now):
                expired = job["state"] == "claimed"
                details = dict(job["details"])
                if job["provider_terminal"]:
                    details.pop("_host_lease_check", None)
                    con.execute("""UPDATE supervisor_handoffs SET state='waiting',updated=?,retry_at=?,
                        claim_token=NULL,lease_until=NULL,details=? WHERE id=?""",
                        (now, now + 60, _pack(details), job["id"]))
                    outcome = ("not_started" if job["provider_receipt"].get("last_event") == "not_started"
                               else "terminal")
                    diagnostic = {"provider_outcome": outcome, "next_action": "Reassess this review, not business work."}
                else:
                    previous = details.get("_host_lease_check") or {}
                    if not expired and previous.get("next_check_at", 0) > now:
                        continue
                    check = lease_check(job, now)
                    details["_host_lease_check"] = check
                    # Keep the capability for late observations only. A diagnostic
                    # deadline must never be interpreted as permission to retry.
                    con.execute("""UPDATE supervisor_handoffs SET state='unknown',updated=?,retry_at=NULL,
                        details=? WHERE id=?""", (now if expired else job["updated"], _pack(details), job["id"]))
                    if not expired and previous.get("reason") == check["reason"]:
                        continue  # don't wake consumers on unchanged diagnostic polls
                    diagnostic = {"provider_outcome": "unknown", **check}
                action = ("supervision_lease_expired" if expired else
                          "supervision_lease_recovered" if job["provider_terminal"] else "supervision_lease_check")
                self.event(con, job["task_id"], job["item_id"], action,
                           {"handoff_id": job["id"], "generation": job["generation"], **diagnostic})

    def _reconcile_supervision_provider_locked(self, con, job):
        """Recover only the exact host-recorded terminal artifact or verified OS exit after restart."""
        receipt = job["provider_receipt"]
        if job["provider_terminal"]:
            return False
        # Pre-prepare / pre-boot failure: provider never started and never wrote an artifact directory.
        from process_identity import host_boot_time
        boot_time = host_boot_time()
        unstarted_proven = (
            receipt.get("launch_attempted") is False
            or (boot_time is not None and (job.get("updated") or 0) < boot_time)
        )
        if (job["state"] == "unknown" and not job["provider_started"]
                and not receipt.get("artifact_dir") and receipt.get("process_id") is None
                and unstarted_proven):
            terminal = dict(provider=job["target_provider"], request_id=receipt.get("request_id"),
                            type="not_started", status="not_started", process_created=False,
                            source=("prelaunch_not_started" if receipt.get("launch_attempted") is False
                                    else "pre_boot_unstarted"),
                            last_event="not_started")
            receipt.update(terminal)
            job["provider_terminal"] = 1
            con.execute("""UPDATE supervisor_handoffs SET provider_receipt=?,provider_terminal=1,
                updated=? WHERE id=?""", (_pack(_safe(receipt)), time.time(), job["id"]))
            self.event(con, job["task_id"], job["item_id"], "supervision_provider_reconciled",
                       {"handoff_id": job["id"], **terminal})
            return True
        if not all(isinstance(receipt.get(key), str) and receipt[key].strip()
                   for key in ("artifact_dir", "request_id")):
            return False
        path = Path(receipt["artifact_dir"]) / "run.json"
        try:
            if path.stat().st_size > 1024 * 1024:
                return False
            run = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return False
        if not isinstance(run, dict):
            return False
        if (run.get("provider") != job["target_provider"]
                or run.get("request_id") != receipt["request_id"]):
            return False
        for key in ("process_id", "provider_session_id"):
            if receipt.get(key) is not None and receipt[key] != run.get(key):
                return False
        if (receipt.get("last_event") == "provider_prepared"
                and confirmed_no_launch(run, started=job["provider_started"], receipt=receipt)):
            terminal = dict(provider=job["target_provider"], request_id=receipt["request_id"],
                            type="not_started", status="not_started", process_created=False)
        else:
            from process_identity import process_exited
            os_exited = (
                type(run.get("process_id")) is int and run["process_id"] > 0
                and isinstance(run.get("process_identity"), str) and run["process_identity"]
                and process_exited(run["process_identity"], run["process_id"])
            )
            if os_exited and (run.get("process_exited") is False or type(run.get("returncode")) is not int):
                terminal = {key: run.get(key) for key in
                            ("provider", "request_id", "process_id", "provider_session_id", "process_identity")}
                terminal.update(type="provider_terminal", status="local_process_exited", process_exited=True)
            elif (run.get("status") not in ("finished", "failed", "cancelled", "completed")
                    or run.get("process_exited") is False
                    or type(run.get("returncode")) is not int
                    or type(run.get("process_id")) is not int or run["process_id"] <= 0):
                return False
            else:
                terminal = {key: run.get(key) for key in
                            ("provider", "request_id", "process_id", "provider_session_id", "status", "returncode")}
                terminal.update(type="provider_terminal", process_exited=True)
        terminal.update(source="exact_saved_run", artifact_dir=receipt["artifact_dir"], last_event=terminal["type"])
        receipt.update(terminal)
        job["provider_terminal"] = 1
        con.execute("""UPDATE supervisor_handoffs SET provider_receipt=?,provider_terminal=1,
            updated=? WHERE id=?""", (_pack(_safe(receipt)), time.time(), job["id"]))
        self.event(con, job["task_id"], job["item_id"], "supervision_provider_reconciled",
                   {"handoff_id": job["id"], **terminal})
        return True

    @staticmethod
    def _supervision_wait_ready_locked(con, job):
        wait = job["details"].get("wait_for")
        if not wait:
            return True
        if job["details"].get("workspace_verdict")=="not_completed":
            if not isinstance(wait,dict):
                return False
            if set(wait)=={"item_id","state","generation"} and type(wait["generation"]) is int:
                row=con.execute("SELECT state,attempt FROM items WHERE id=?",(wait["item_id"],)).fetchone()
                if not row:
                    return True  # Target vanished; wake to reassess instead of deadlocking.
                if row["state"] == "superseded" or row["attempt"] > wait["generation"]:
                    return True  # Target superseded or moved past waited generation; wake to reassess.
                if row["state"]!=wait["state"] or row["attempt"]!=wait["generation"]:
                    return False
                # Already in waited target state (whether event landed before or after job['updated']).
                return bool(con.execute("""SELECT 1 FROM events WHERE item_id=?
                    AND action IN ('completed','resolved','blocked','superseded','event_received') LIMIT 1""",
                    (wait["item_id"],)).fetchone())
            if set(wait)=={"event_id","event_type"}:
                return bool(con.execute("""SELECT 1 FROM inbox WHERE task_id=? AND event_id=?
                    AND event_type=? AND received>? LIMIT 1""",
                    (job["task_id"],wait["event_id"],wait["event_type"],job["updated"])).fetchone())
            return False
        if isinstance(wait, dict) and wait.get("item_id"):
            row = con.execute("SELECT state,attempt FROM items WHERE id=?", (wait["item_id"],)).fetchone()
            return bool(row and row["state"] == wait.get("state", "completed")
                        and (wait.get("generation") is None or row["attempt"] == wait["generation"]))
        event_type = wait if isinstance(wait, str) else wait.get("event_type") if isinstance(wait, dict) else None
        if not event_type:
            return False
        return bool(con.execute("""SELECT 1 FROM inbox WHERE task_id=? AND event_type=?
            AND received>? LIMIT 1""", (job["task_id"], event_type, job["updated"])).fetchone()
            or con.execute("""SELECT 1 FROM events WHERE task_id=? AND action=?
                AND at>? LIMIT 1""", (job["task_id"], event_type, job["updated"])).fetchone())

    def _supervision_wake_locked(self, con, job, now, recheck_seconds):
        """Wake a reviewer on evidence or a due check, never release business work.

        A missing dependency event is not evidence that the dependency is ready.
        Its timer only returns the same handoff to supervision so the owner can
        inspect the dependency, repair the path, or arrange a different action.
        Legacy waits without a timer use their durable last update, so a restart
        cannot postpone their next check indefinitely.
        """
        wait = job["details"].get("wait_for")
        due_at = job["retry_at"]
        if wait and due_at is None:
            due_at = job["updated"] + recheck_seconds
        dependency_ready = bool(wait and self._supervision_wait_ready_locked(con, job))
        if job["details"].get("_host_retry_gate") and not dependency_ready:
            # Only new information about this exact original can replace a
            # failed plan. Polling, leases and unrelated returns are not proof.
            dependency_ready = bool(con.execute("""SELECT 1 FROM events
                WHERE task_id=? AND item_id IS ? AND at>? AND action IN
                ('attempt_evidence_recorded','manual_original_evidence_attached',
                 'checkpoint','plan_changed','receipt_disposition_recorded',
                 'yoncode_idle_batch_observed','dsh_recovery_queued',
                 'supervision_human_answered','resolved','completed',
                 'legacy_cutover_waiting_unblocked') LIMIT 1""",
                (job["task_id"], job["item_id"], job["updated"])).fetchone())
            if not dependency_ready and not job["details"].get("human_answer_pending"):
                return None
        if (job["details"].get("workspace_verdict")=="not_completed" and wait
                and not dependency_ready and not job["details"].get("human_answer_pending")):
            # Typed completion of this review is not another review timer.
            # Existing dependency/human evidence can wake the next action;
            # unchanged feedback alone cannot consume another model turn.
            return None

        if job["details"].get("human_answer_pending"):
            # The supported answer endpoint already returned this exact human
            # request to the reviewer. An older wait_for must not delay reading
            # the answer; it still does not satisfy a business dependency.
            reason = "human_answer_received"
        elif dependency_ready:
            reason = "dependency_satisfied"
        elif due_at is not None and due_at > now:
            return None
        elif wait:
            reason = "reassessment_due"
        else:
            reason = "retry_due" if due_at is not None else "queued"
        return {
            "reason": reason, "observed_at": now,
            "wait_for": wait, "dependency_satisfied": dependency_ready if wait else None,
            "check_due_at": due_at,
            "overdue_seconds": max(0, now - due_at) if due_at is not None else 0,
            "original_execution_unchanged": True,
        }

    def workspace_continuations(self, con, item_ids):
        """Return the event that made this exact workspace handoff actionable.

        A human answer is input to the reviewer, not consent to execute. A
        mismatched readback gets one evidence check, not a periodic retry.
        """
        from supervisor_return_ack import original_return_identity
        for row in con.execute("""SELECT * FROM supervisor_handoffs
                WHERE target_provider='codex_workspace_return' AND state IN ('queued','waiting')
                  AND item_id IN (SELECT value FROM json_each(?))
                  AND provider_started=0 AND claim_token IS NULL ORDER BY updated""", (_pack(list(item_ids)),)):
            job = _job(row)
            original = job["packet"].get("source_return")
            details = job["details"]
            if not original or details.get("workspace_verdict") != "not_completed":
                continue
            task, item, generation = job["task_id"], job["item_id"], job["generation"]
            current = self._supervision_snapshot_locked(con, task, item)
            if (current["paused"] or not self._supervision_identity_matches(job, current)
                    or current["state"] not in ("needs_verification", "investigating", "blocked")
                    or self._is_obsolete(con, item)
                    or original != original_return_identity(con, task, item, generation)):
                continue
            wake = self._supervision_wake_locked(con, job, time.time(), 300)
            if not wake:
                continue
            answered = (job["state"] == "queued" and job["packet"].get("human_answer")
                        and wake["reason"] == "human_answer_received")
            mismatch = (details.get("retry_held") == "prior_effect_readback_mismatch"
                        and details.get("previous_request_id") == original["request_id"]
                        and wake["reason"] == "retry_due")
            if not answered and not (job["state"] == "waiting" and (wake["dependency_satisfied"] or mismatch)):
                continue
            # An unchanged mismatch on a second review must not feed a
            # perpetual retry loop. It owns one wake per original handoff.
            event = con.execute("""SELECT CASE WHEN ? THEN min(seq) ELSE max(seq) END
                    FROM events WHERE task_id=? AND item_id=? AND seq>?
                    AND action=? AND json_extract(data,'$.handoff_id')=?
                    AND (NOT ? OR json_extract(data,'$.details.retry_held')='prior_effect_readback_mismatch')""",
                    (mismatch, task, item, original["seq"], "supervision_human_answered" if answered
                     else "supervision_decided", job["id"], mismatch)).fetchone()
            if event[0] is None:
                continue
            queued = con.execute("""SELECT id,purpose,revision,state FROM dsh_recovery_dispatch
                WHERE task_id=? AND item_id=? AND expected_attempt=? AND previous_request_id=?
                AND state IN ('queued','claimed')""", (task, item, generation, original["request_id"])).fetchone()
            if queued and (not answered or queued["purpose"] != "verify" or queued["state"] != "queued"):
                continue
            yield {"original": original, "trigger": event[0], "handoff_id": job["id"],
                   "updated": job["updated"], "revision": queued["revision"] if queued else None,
                   "reason": wake["reason"], "verification": queued["id"] if queued else None}

    @staticmethod
    def _related_return_unknown(con, item_id, other):
        """Never infer independence from a missing or malformed relationship."""
        records = {r["id"]: r for r in con.execute("""SELECT i.id,i.deps,i.payload,w.wait_for
            FROM items i LEFT JOIN item_waits w ON w.item_id=i.id WHERE i.id IN (?,?)""",
            (item_id, other))}
        if (len(records) != 2 or same_original_item(con, item_id, other)
                or same_original_item(con, other, item_id)):
            return True
        for source, target in ((item_id, other), (other, item_id)):
            row = records[source]
            try:
                deps, payload = _load(row["deps"]), _load(row["payload"])
            except (ValueError, TypeError):
                return True
            if (not isinstance(deps, list) or not all(isinstance(x, str) and x for x in deps)
                    or not isinstance(payload, dict) or target in deps):
                return True
            for key in ("parent_item_id", "target_item_id", "related_original_item_id"):
                ref = payload.get(key)
                if ref is not None:
                    try:
                        if str(UUID(ref)) != ref or ref == target:
                            return True
                    except (AttributeError, TypeError, ValueError):
                        return True
            w = row["wait_for"]
            if w is not None and not isinstance(w, str):
                return True
            if w:
                if not w.startswith("yoncode-followup:"):
                    return True  # an opaque wait cannot prove independence
                try:
                    target_id = w.removeprefix("yoncode-followup:")
                    if str(UUID(target_id)) != target_id or target_id == target:
                        return True
                except ValueError:
                    return True
        return False

    def _exact_return_slot_busy(self, con, item_id, settle_only):
        """Host-only receipt settlement is not a new provider seat.

        Preserve every actual/possible launch and related uncertainty. The
        sole exception is an already completed, independently authorized
        observation settling beside old, unrelated, unobserved claims.
        """
        for row in con.execute("""SELECT item_id,state,provider_started,
                    provider_terminal,provider_receipt FROM supervisor_handoffs
                    WHERE state IN ('claimed','unknown')"""):
            other = row["item_id"]
            if (not settle_only or row["state"] != "unknown"
                    or row["provider_started"] or row["provider_terminal"]
                    or _load(row["provider_receipt"], {}) != {}
                    or not other or self._related_return_unknown(con, item_id, other)
                    or con.execute("""SELECT 1 FROM item_resources a JOIN item_resources b
                       ON a.resource=b.resource WHERE a.item_id=? AND b.item_id=?""",
                       (item_id, other)).fetchone()
                    or con.execute("""SELECT 1 FROM failure_followups WHERE
                       (parent_item_id=? AND followup_item_id=?) OR
                       (parent_item_id=? AND followup_item_id=?)""",
                       (item_id, other, other, item_id)).fetchone()):
                return True
        if not settle_only:
            return False
        return con.execute("""SELECT 1 FROM conductor_direct_runs d JOIN items i ON i.id=d.item_id
            WHERE d.terminal=0 AND (d.invoked=1 OR
              (i.state='running' AND i.attempt=d.generation AND i.lease_until>?))
            LIMIT 1""", (time.time(),)).fetchone() is not None

    def _claim_exact_return_review(self, original, worker, *, continuation=None, settle_only=False):
        from supervisor_return_ack import original_return_identity
        if type(settle_only) is not bool:
            _bad("Host return settlement scope must be explicit")
        task_id, item_id, generation = (original[k] for k in ("task_id","item_id","generation"))
        with self.tx() as con:
            self._reconcile_supervision_locked(con)
            if original != original_return_identity(con,task_id,item_id,generation):
                return None
            task,item=self.row(con,"tasks",task_id),self.row(con,"items",item_id)
            if task["paused"] or item["claim_token"] is not None or item["lease_until"] is not None or item["state"] not in {
                    "needs_verification","investigating","blocked"} or self._is_obsolete(con, item_id):
                return None
            base=self._supervision_view_locked(con,item)
            if not base["independent"] or base["disposition"]!="need_help":
                return None
            if continuation:
                if continuation["original"] != original or continuation not in self.workspace_continuations(con, [item_id]):
                    return None
                job = _job(self.row(con, "supervisor_handoffs", continuation["handoff_id"]))
            prior=con.execute("""SELECT 1 FROM supervisor_handoffs WHERE item_id=? AND generation=? AND id<>? AND (
                state IN ('claimed','unknown','needs_human','waiting') OR
                (state='queued' AND target_provider<>'codex_workspace_return') OR
                (state='resolved' AND json_extract(packet,'$.source_return.seq')=?)) LIMIT 1""",
                (item_id,generation,continuation["handoff_id"] if continuation else "",original["seq"])).fetchone()
            if prior:
                return None
            if self._exact_return_slot_busy(con, item_id, settle_only):
                # The original is eligible. An unrelated reviewer owns the slot;
                # defer committing this existing decision, not the business turn.
                return {"deferred": "supervisor_slot_busy"}
            if not continuation:
                job,_=self._supervision_enqueue_locked(con,task,item,base["reasons"],"codex_workspace_return")
                if job["state"]!="queued" or job["packet"].get("source_return")!=original:
                    return None
                if job["execution_count"] and not job["provider_terminal"]:
                    return None
                if job["packet"].get("human_answer"):
                    return None
            now,token=time.time(),str(uuid4())
            packet = job["packet"]
            if settle_only:
                packet["host_settle_only"] = True
            else:
                packet.pop("host_settle_only", None)
            con.execute("""UPDATE supervisor_handoffs SET state='claimed',worker=?,claim_token=?,
                lease_until=?,updated=?,execution_count=execution_count+1,packet=?,
                provider_receipt='{}',provider_started=0,provider_terminal=0 WHERE id=? AND state=?""",
                (worker,token,now+300,now,_pack(packet),job["id"],job["state"]))
            self.event(con,task_id,item_id,"supervision_claimed",
                {"handoff_id":job["id"],"worker":worker,"generation":generation,
                 "source_return":original,"execution_mode":"terminal_workspace_return",
                 "host_settle_only":settle_only,
                 **({"trigger_seq":continuation["trigger"]} if continuation else {})})
            return {"id":job["id"],"claim_token":token}

    def supervision_capacity(self, *, direct):
        """Check before scanning; both claim paths recheck under transaction."""
        from provider_capacity import memory_admission, memory_mode, status
        with self.read_snapshot() as con:
            if memory_mode(con):
                return "memory" if memory_admission()[1] is None else "defer"
            if direct:
                ordinary = status(con)
                if max(ordinary["limit"], ordinary["occupied"]) > 10:
                    return "incompatible"
            return "fixed"

    def claim_supervision(self, worker, task_ids=None, lease_seconds=300, recheck_seconds=300,
                          *, max_parallel=DEFAULT_SUPERVISOR_CONCURRENCY):
        worker = _text(worker, "worker")
        lease_seconds = _number(lease_seconds, "lease_seconds", 1, 86400)
        recheck_seconds = _number(recheck_seconds, "recheck_seconds", 1, 86400)
        task_ids = self._supervision_task_ids(task_ids)
        if type(max_parallel) is not int or not 1 <= max_parallel <= MAX_SUPERVISOR_CONCURRENCY:
            _bad("max_parallel must be an integer from 1 to 5")
        with self.tx() as con:
            self._reconcile_supervision_locked(con, task_ids)
            # Unknown executions keep their own slot, not every other slot.
            active = [dict(row) for row in con.execute("""SELECT task_id,item_id
                FROM supervisor_handoffs WHERE state IN ('claimed','unknown')""")]
            from conductor_direct import active_direct
            direct = active_direct(self, con)
            from provider_capacity import memory_mode, memory_admission
            if memory_mode(con):
                if memory_admission()[1]:
                    return None
            elif len(active) + len(direct) >= max_parallel:
                return None
            active.extend(direct)
            now = time.time()
            # A returned review joins the back of the existing ready work.
            # Sorting only by its original creation time lets an old recurring
            # failure take every turn when each review outlasts its retry delay.
            rows = con.execute("""SELECT * FROM supervisor_handoffs WHERE state IN ('queued','waiting')
                AND (? IS NULL OR task_id IN (SELECT value FROM json_each(?)))
                ORDER BY updated,created,rowid""", (None if task_ids is None else 1, _pack(task_ids))).fetchall()
            for row in rows:
                job = _job(row)
                # An exact original (including previous verified plan versions)
                # has one live reviewer. Task-level handoffs only fence duplicates
                # of that task-level handoff, not the independent item handoffs.
                if any((job["item_id"] is None and owner["item_id"] is None
                        and owner["task_id"] == job["task_id"])
                       or same_original_item(con, job["item_id"], owner["item_id"])
                       for owner in active):
                    continue
                wake = self._supervision_wake_locked(con, job, now, recheck_seconds)
                if wake is None:
                    continue
                current = self._supervision_snapshot_locked(con, job["task_id"], job["item_id"])
                if not self._supervision_identity_matches(job, current) or current["paused"]:
                    continue
                if job["item_id"]:
                    item = self.row(con, "items", job["item_id"])
                    base = self._supervision_base_locked(con, item)
                    if base["category"]=="diagnostic_history":
                        continue
                    if base.get("automatic_wait") and not job["details"].get("human_answer_pending"):
                        continue
                    if base["disposition"] in _TERMINAL_STATES or (
                            base["disposition"] != "need_help" and not job["details"].get("human_answer_pending")):
                        con.execute("""UPDATE supervisor_handoffs SET state='resolved',disposition=?,
                            updated=? WHERE id=?""", (base["disposition"], now, job["id"]))
                        continue
                else:
                    if con.execute("SELECT 1 FROM items WHERE task_id=? AND state<>'superseded' LIMIT 1",
                                   (job["task_id"],)).fetchone():
                        con.execute("""UPDATE supervisor_handoffs SET state='resolved',disposition='executable',
                            updated=? WHERE id=?""", (now, job["id"]))
                        continue
                    item, base = None, {"reasons": job["packet"].get("blockers", [])}
                packet = self._supervision_packet_locked(
                    con, self.row(con, "tasks", job["task_id"]), item, base["reasons"])
                for key in ("human_answer", "previous_supervision"):
                    if key in job["packet"]:
                        packet[key] = job["packet"][key]
                packet["supervision_wake"] = _safe(wake)
                token = str(uuid4())
                con.execute("""UPDATE supervisor_handoffs SET state='claimed',worker=?,claim_token=?,
                    lease_until=?,updated=?,execution_count=execution_count+1,retry_at=NULL,
                    packet=?,provider_receipt='{}',provider_started=0,provider_terminal=0,
                    details=json_remove(details,'$._host_lease_check') WHERE id=?""",
                    (worker, token, now + lease_seconds, now, _pack(packet), job["id"]))
                self.event(con, job["task_id"], job["item_id"], "supervision_claimed",
                           {"handoff_id": job["id"], "worker": worker,
                            "generation": job["generation"], "execution_count": job["execution_count"] + 1,
                            "wake": _safe(wake)})
                result = self._public_supervision_job(self.row(con, "supervisor_handoffs", job["id"]))
                # A capability is returned only to the claiming caller.
                result["claim_token"] = token
                # Host-only observations survive resetting the new attempt's
                # receipt. The coordinator may reconcile its exact old transport
                # guard, never treating this new claim as old process termination.
                result["prior_provider_receipt"] = _safe(job["provider_receipt"])
                result["prior_provider_terminal"] = bool(job["provider_terminal"])
                return result
            return None

    def _validate_supervision_locked(self, con, handoff_id, claim_token,
                                     require_current=True, require_live=True):
        job = _job(self.row(con, "supervisor_handoffs", handoff_id))
        if not claim_token or job["claim_token"] != claim_token or job["state"] not in ("claimed", "unknown"):
            _bad("Supervisor claim is stale or not owned by this caller")
        if require_live and (job["state"] != "claimed" or (job["lease_until"] or 0) <= time.time()):
            _bad("Supervisor lease expired; inspect its exact provider outcome")
        current = self._supervision_snapshot_locked(con, job["task_id"], job["item_id"])
        if require_current and not self._supervision_identity_matches(job, current):
            _bad("Original generation or goal/plan revision changed; stale supervision cannot apply a decision")
        return job, current

    def validate_supervision_target(self, handoff_id, claim_token):
        with self.tx() as con:
            job, current = self._validate_supervision_locked(con, handoff_id, claim_token)
            if job["packet"].get("host_settle_only"):
                _bad("A host-only return settlement is not a provider claim")
            return {"handoff_id": job["id"], "expected": job["packet"]["original"], "current": current}

    def bind_supervisor_provider(self, handoff_id, claim_token, target_provider):
        """Bind a freshly claimed review before any transport preparation.

        The coordinator chooses only from host configuration after inspecting
        the exact handoff's transport history. This does not alter the original
        generation, resources, authorization, or lifecycle. It is not exposed
        through ACTIONS and cannot replace an in-flight executor.
        """
        provider = _text(target_provider, "target_provider")
        with self.tx() as con:
            job, _ = self._validate_supervision_locked(con, handoff_id, claim_token)
            if job["packet"].get("host_settle_only"):
                _bad("A host-only return settlement cannot bind a provider")
            if job["provider_started"] or job["provider_terminal"] or job["provider_receipt"]:
                _bad("A supervisor provider can only be bound before transport preparation or execution")
            previous = job["target_provider"]
            if previous != provider:
                con.execute("UPDATE supervisor_handoffs SET target_provider=?,updated=? WHERE id=?",
                            (provider, time.time(), handoff_id))
                self.event(con, job["task_id"], job["item_id"], "supervision_provider_bound",
                           {"handoff_id": handoff_id, "generation": job["generation"],
                            "previous_provider": previous, "target_provider": provider})
            return {"handoff_id": handoff_id, "task_id": job["task_id"], "item_id": job["item_id"],
                    "generation": job["generation"], "previous_provider": previous,
                    "target_provider": provider, "changed": previous != provider}

    def heartbeat_supervision(self, handoff_id, claim_token, lease_seconds=300):
        lease_seconds = _number(lease_seconds, "lease_seconds", 1, 86400)
        with self.tx() as con:
            job, _ = self._validate_supervision_locked(con, handoff_id, claim_token, require_current=False)
            until = time.time() + lease_seconds
            con.execute("UPDATE supervisor_handoffs SET lease_until=?,updated=? WHERE id=?", (until, time.time(), job["id"]))
            return {"handoff_id": job["id"], "lease_until": until}

    def observe_supervision(self, handoff_id, claim_token, event):
        if not isinstance(event, dict):
            _bad("event must be an object")
        event = _safe(event, (claim_token,))
        kind = event.get("type", event.get("event", "progress"))
        invoking = kind == "provider_invoking"
        with self.tx() as con:
            job, _ = self._validate_supervision_locked(con, handoff_id, claim_token,
                                                       require_current=invoking, require_live=invoking)
            receipt = job["provider_receipt"]
            if job["packet"].get("host_settle_only"):
                _bad("A host-only return settlement may not invoke or observe a provider")
            if invoking:
                _text(event.get("request_id"), "provider request_id")
                if (receipt or job["provider_started"] or job["provider_terminal"]
                        or event.get("provider") != job["target_provider"]):
                    _bad("Supervisor invocation requires a fresh claim and exact provider")
            if event.get("provider") and event["provider"] != job["target_provider"]:
                _bad("Supervisor observation names a different provider")
            for key in ("request_id", "process_id", "provider_session_id", "artifact_dir"):
                if receipt.get(key) is not None and event.get(key) is not None and receipt[key] != event[key]:
                    _bad("Supervisor observation does not match the exact " + key)
            started, terminal = job["provider_started"], job["provider_terminal"]
            if kind == "provider_start":
                if terminal:
                    _bad("A terminal receipt cannot start a provider")
                _text(event.get("request_id"), "provider request_id")
                started = 1
            if kind == "not_started":
                if (started or event.get("launch_attempted") is not False
                        or (receipt.get("request_id") and event.get("request_id") != receipt["request_id"])
                        or any(source.get(key) is not None for source in (receipt, event)
                               for key in ("process_id", "provider_session_id", "process_exited", "returncode"))):
                    _bad("A no-launch receipt must prove the provider was never started")
                _text(event.get("reason"), "no-launch reason")
                terminal = 1
            elif kind == "provider_terminal":
                if (not receipt.get("request_id") or event.get("request_id") != receipt["request_id"]
                        or event.get("process_exited") is not True or type(event.get("returncode")) is not int):
                    _bad("Terminal proof requires the exact request, process exit and integer return code")
                terminal = 1
            for key in ("provider", "request_id", "process_id", "provider_session_id", "artifact_dir",
                        "status", "returncode", "process_exited", "reason"):
                if event.get(key) is not None:
                    receipt[key] = event[key]
            receipt["last_event"] = kind
            receipt["observed_at"] = time.time()
            con.execute("""UPDATE supervisor_handoffs SET provider_receipt=?,provider_started=?,
                provider_terminal=?,updated=? WHERE id=?""",
                (_pack(receipt), started, terminal, time.time(), job["id"]))
            con.execute("INSERT INTO supervisor_observations(handoff_id,observed,data) VALUES(?,?,?)",
                        (job["id"], time.time(), _pack(event)))
            self.event(con, job["task_id"], job["item_id"], "supervision_observed",
                       {"handoff_id": job["id"], **event})
            return self._public_supervision_job(self.row(con, "supervisor_handoffs", job["id"]))

    @staticmethod
    def _validate_human_escalation(details):
        _text(details.get("problem"), "problem")
        if not details.get("evidence"):
            _bad("Human escalation requires evidence references or observed results")
        checks = details.get("attempted_checks")
        if not isinstance(checks, list) or not checks:
            _bad("Human escalation requires attempted_checks with concrete results")
        for check in checks:
            if not isinstance(check, dict):
                _bad("Each attempted check must include check and result")
            _text(check.get("check") or check.get("action"), "attempted check")
            _text(check.get("result"), "attempted check result")
        for key in ("why_agent_cannot_resolve", "human_action", "recommendation", "resume_plan", "impact"):
            _text(details.get(key), key)
        options = details.get("options")
        if not isinstance(options, list) or not options or any(not option for option in options):
            _bad("Human escalation requires concrete options, including the required action when there is no decision")
        from human_decision_gate import validate_major_decision_escalation
        validate_major_decision_escalation(details)

    def _finish_supervision_locked(self, con, job, disposition, note, details=None, retry_at=None, *, validated=False):
        job = _job(job)
        note = _text(note, "note")
        details = {} if details is None else details
        if not isinstance(details, dict):
            _bad("details must be an object")
        note = _safe(note, (job["claim_token"],))
        details = _safe(details, (job["claim_token"],))
        current = self._supervision_snapshot_locked(con, job["task_id"], job["item_id"])
        if not validated and not self._supervision_identity_matches(job, current):
            _bad("Original generation or goal/plan revision changed; stale supervision cannot apply a decision")
        source_return = job["packet"].get("source_return")
        if source_return:
            from supervisor_return_ack import original_return_identity
            if source_return != original_return_identity(con, job["task_id"], job["item_id"], job["generation"]):
                _bad("Original return sequence or request changed; stale supervision cannot apply a decision")
        if job["provider_started"] and not job["provider_terminal"]:
            _bad("The supervisor provider has not proved termination; its ownership cannot be released")
        if job["item_id"]:
            base = self._supervision_base_locked(con, self.row(con, "items", job["item_id"]))
            actual = base["disposition"]
        else:
            members = [dict(r) for r in con.execute("SELECT * FROM items WHERE task_id=? AND state<>'superseded'", (job["task_id"],))]
            views = [self._supervision_base_locked(con, item) for item in members]
            actual = ("completed" if members and all(v["disposition"] == "completed" for v in views)
                      else "executable" if views and any(v["disposition"] == "executable" for v in views)
                      else "need_help")
        if disposition == "resolved":
            disposition = actual
            if disposition == "need_help":
                _bad("The original still needs help; record its concrete next action and retry condition")
        if disposition not in _WAITING_DISPOSITIONS | {"completed", "running", "superseded"}:
            _bad("Unknown supervision disposition")
        if disposition in {"executable", "completed", "running", "superseded"} and actual != disposition:
            _bad(f"Cannot report {disposition}: the current original is {actual}")
        if disposition == "need_human_action":
            self._validate_human_escalation(details)
            state, retry_at = "needs_human", None
        elif disposition == "need_help":
            state = "waiting"
            now = time.time()
            # Repeated unchanged technical failures remain owned, with bounded
            # backoff rather than an arbitrary permanently exhausted counter.
            if retry_at is None:
                retry_at = now + min(1800, 60 * 2 ** min(job["execution_count"] - 1, 5))
            retry_at = _number(retry_at, "retry_at", now + 1, now + 86400)
            if details.get("_host_retry_gate"):
                retry_at = None
                details.pop("next_check_at", None)
                details.pop("retry_after_seconds", None)
            if not details.get("next_action"):
                details["next_action"] = "Inspect the unresolved blocker using the saved handoff and latest original evidence."
        else:
            state, retry_at = "resolved", None
        packet = job["packet"]
        packet["previous_supervision"] = {"note": note, "details": details,
                                           "disposition": disposition, "at": time.time(),
                                           "provider_receipt": job["provider_receipt"]}
        con.execute("""UPDATE supervisor_handoffs SET disposition=?,state=?,note=?,details=?,retry_at=?,
            updated=?,packet=?,claim_token=NULL,lease_until=NULL WHERE id=?""",
            (disposition, state, note, _pack(details), retry_at, time.time(), _pack(packet), job["id"]))
        self.event(con, job["task_id"], job["item_id"], "supervision_decided",
                   {"handoff_id": job["id"], "disposition": disposition, "note": note,
                    "details": details, "retry_at": retry_at,
                    "source_return": packet.get("source_return"), "reviewer": job["worker"],
                    "generation": job["generation"], "goal_revision": job["goal_revision"],
                    "plan_revision": job["plan_revision"]})
        return self._public_supervision_job(self.row(con, "supervisor_handoffs", job["id"]))

    def finish_supervision(self, handoff_id, claim_token, disposition, note, details=None, retry_at=None):
        with self.tx() as con:
            job, _ = self._validate_supervision_locked(con, handoff_id, claim_token)
            if job["packet"].get("host_settle_only") and (
                    disposition not in ("need_help", "need_human_action")
                    or (isinstance(details, dict) and details.get("ready_to_retry") is True)):
                _bad("A host-only return settlement can record a wait, not release work")
            return self._finish_supervision_locked(con, job, disposition, note, details, retry_at)

    def answer_supervision(self, handoff_id, answer):
        return self._answer_handoff(handoff_id, answer)

    def _answer_handoff(self, handoff_id, answer, *, direct=None):
        answer = _text(answer, "answer")
        with self.tx() as con:
            job = _job(self.row(con, "supervisor_handoffs", handoff_id))
            if job["state"] != "needs_human":
                _bad("This handoff has no pending human action")
            current = self._supervision_snapshot_locked(con, job["task_id"], job["item_id"])
            if not self._supervision_identity_matches(job, current):
                _bad("The original changed; read its current human request before answering")
            packet = job["packet"]
            packet["human_answer"] = {"answer": _safe(answer), "at": time.time(),
                                      "request": job["details"]}
            if direct is not None:
                if not job["item_id"] or not current["generation"] or current["paused"]:
                    _bad("原项已暂停或没有可续接的会话，指令未发送。")
                request = direct(con, job, packet["human_answer"]["answer"])
                con.execute("""UPDATE supervisor_handoffs SET state='resolved',disposition='executable',packet=?,details=?,
                    note=?,updated=?,retry_at=NULL WHERE id=?""",
                    (_pack(packet), _pack({"hud_command": request}), "已排队发送到原会话", time.time(), job["id"]))
                self.event(con, job["task_id"], job["item_id"], "supervision_human_answered",
                           {"handoff_id": job["id"], "answer": packet["human_answer"]["answer"],
                            "dispatch_id": request, "next_action": "原会话按用户指令继续"})
                return self._public_supervision_job(self.row(con, "supervisor_handoffs", job["id"]))
            details = {**job["details"], "human_answer_pending": True}
            # Answer ingestion is not approval completion or business success.
            con.execute("""UPDATE supervisor_handoffs SET state='queued',disposition='need_help',
                packet=?,details=?,retry_at=NULL,updated=?,provider_started=0,provider_terminal=0,
                provider_receipt='{}' WHERE id=?""", (_pack(packet), _pack(details), time.time(), job["id"]))
            self.event(con, job["task_id"], job["item_id"], "supervision_human_answered",
                       {"handoff_id": job["id"], "answer": _safe(answer),
                        "next_action": "The supervisor will validate the answer and continue the original work."})
            return self._public_supervision_job(self.row(con, "supervisor_handoffs", job["id"]))


ACTIONS = {
    "scan_supervision": ("Queue detailed, idempotent advanced-supervisor handoffs without changing original item states.",
                        {"task_ids": "array", "target_provider": "string"}, []),
    "get_supervision": ("Read the original work's next owner and three-category waiting disposition.",
                       {"item_id": "string"}, ["item_id"]),
    "get_supervisor_handoff": ("Read the complete capability-free supervisor handoff.",
                              {"handoff_id": "string"}, ["handoff_id"]),
    "claim_supervision": ("Claim one durable advanced-supervisor handoff.",
                         {"worker": "string", "task_ids": "array", "lease_seconds": "number",
                          "recheck_seconds": "number"}, ["worker"]),
    "validate_supervision_target": ("Inspect the current fenced original; this read does not itself apply a decision.",
                                   {"handoff_id": "string", "claim_token": "string"}, ["handoff_id", "claim_token"]),
    "heartbeat_supervision": ("Renew the existing supervisor owner.",
                             {"handoff_id": "string", "claim_token": "string", "lease_seconds": "number"},
                             ["handoff_id", "claim_token"]),
    "observe_supervision": ("Record an exact provider lifecycle observation without modifying original business work.",
                           {"handoff_id": "string", "claim_token": "string", "event": "object"},
                           ["handoff_id", "claim_token", "event"]),
    "finish_supervision": ("Record the supervised outcome after checking original truth; never fabricate execution or completion.",
                          {"handoff_id": "string", "claim_token": "string", "disposition": "string",
                           "note": "string", "details": "object", "retry_at": "number"},
                          ["handoff_id", "claim_token", "disposition", "note"]),
    "answer_supervision": ("Save an answer to the exact human request and return it to its advanced supervisor.",
                          {"handoff_id": "string", "answer": "string"}, ["handoff_id", "answer"]),
}
