"""Ordinary claim, attempt reservation and liveness on the same resident writer."""
from dataclasses import dataclass
import json
from pathlib import Path
from threading import Lock
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from dispatch_health import Result, State
from runtime import TaskError


PRINCIPAL = "hewitt-existing-dsh-owner"
SCOPE = "local-dsh-ordinary-dispatch-v1"


class LifecycleUnconfirmed(TaskError):
    """No authoritative acknowledgement; never re-run a possible external effect."""


@dataclass(frozen=True)
class Prepared:
    command: object
    output: object
    scope: dict
    plan: dict | None


@dataclass
class RecoveryClaim:
    command: object
    request: dict
    previous: dict
    observation: object
    output: object
    scope: dict
    session_id: str
    plan: dict | None
    refusal: str | None


class OrdinaryCommands:
    """Only inside the pre-existing DSH singleton; no incoming wires or tokens."""
    def __init__(self, store, routes, *, claim_open, binding):
        from ledger_commands import CommandAuthority

        self.store = store
        self.routes = routes
        self.binding = binding
        self.claim_open = claim_open
        self.authority = CommandAuthority(PRINCIPAL, SCOPE, frozenset(routes))
        self.pending = {}
        self.pending_invocations = {}
        self.maintenance = {}
        self.capacity = {}
        self.intake = {}
        self.manual_exit_command = None
        self.manual_exit_entry = None
        self._capacity_refreshes = {}
        self._guard = Lock()

    def handlers(self):
        from ledger_task_commands import (build_normal_claim_handler,
            build_provider_start_handler, build_reserved_heartbeat_handler, build_task_handlers)

        task = build_task_handlers(self.store, allow_pause=lambda *_: False,
                                   allow_heartbeat=self.authorize)
        from ledger_normal_attempt import (build_normal_attempt_handlers,
            build_normal_prelaunch_cancel_handler, build_normal_trace_evidence_handler)
        from ledger_scheduler_maintenance import build_scheduler_maintenance_handler
        from ledger_capacity_release import build_bound_capacity_release_handler
        from ledger_commands import CommandHandler
        from manual_resume_exit import apply_capacity
        from recovery_dispatch import schedule_memory_retry
        handlers = {
            "ordinary_intake_supply": CommandHandler(self._commit_intake_supply, self.authorize),
            "manual_resume_capacity": CommandHandler(
                lambda con, _auth, cmd: apply_capacity(self.store,con,cmd,self.manual_exit_command), self.authorize),
            "recovery_claim": CommandHandler(self._commit_recovery_claim, self.authorize,
                                              on_refusal=self._refuse_recovery_claim),
            "recovery_invoke_boundary": CommandHandler(self._commit_recovery_invoke, self.authorize),
            "normal_claim": build_normal_claim_handler(self.store, authorize=self.authorize,
                prepared_output_for=self._prepared_output, still_eligible=self._still_eligible),
            "provider_attempt_start": build_provider_start_handler(self.store,
                authorize=self.authorize, allowed_providers=("yoncode",)),
            "reserved_heartbeat": build_reserved_heartbeat_handler(self.store, authorize=self.authorize, allowed_routes=("normal", "recovery")),
            "task_heartbeat": task["task_heartbeat"],
            "task_scheduler_maintenance": build_scheduler_maintenance_handler(
                self.store, authorize=self.authorize),
            "normal_attempt_evidence": build_normal_trace_evidence_handler(
                self.store, authorize=self.authorize, shared_recovery=True),
            "normal_prelaunch_cancel": build_normal_prelaunch_cancel_handler(
                self.store, authorize=self.authorize, shared_recovery=True),
            "bound_capacity_release": build_bound_capacity_release_handler(
                self.store, authorize=self.authorize, prepared_for=self._prepared_capacity),
        }
        handlers.update(build_normal_attempt_handlers(self.store, authorize=self.authorize, shared_recovery=True,
            authorize_invoke=lambda con, _authority, cmd: self.claim_open() and self._original_allowed(con, cmd),
            authorize_cleanup=lambda _con, _authority, cmd: cmd.kind in
                ("normal_attempt_abandon", "normal_attempt_finish", "normal_memory_defer"),
            schedule_memory_retry=lambda con, item, attempt: schedule_memory_retry(self.store, con, item, attempt)))
        return handlers

    def connect(self, writer):
        self.writer = writer

    def pending_claim_queues(self):
        """Observe only this owner's in-memory exact reservation commands."""
        with self._guard:
            return frozenset(entry.command.task_id for entry in self.pending.values())

    def has_unconfirmed_claims(self):
        with self._guard:
            entries = tuple(self.pending.items())
        for queue, prepared in entries:
            result = self.writer.status(prepared.command.operation_id, self.authority)
            no_claim_committed = (result.status == "committed"
                and (result.value or {}).get("disposition") == "not_claimable")
            if no_claim_committed or result.status in ("rejected", "conflict"):
                with self._guard:
                    if self.pending.get(queue) is prepared:
                        del self.pending[queue]
        with self._guard:
            return bool(self.pending)

    def _route(self, con, queue):
        expected = self.routes.get(queue)
        if not expected:
            return False
        row = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (queue,)).fetchone()
        route = json.loads(row["scope"]) if row else {}
        return ((route.get("queue"), route.get("workspace"), route.get("project_tag"),
                 route.get("dispatch_plan")) == (queue, *expected, self._plan_path(queue))
                and self.store._classification(con, queue)["project_tag"] == expected[1])

    def authorize(self, con, authority, command):
        if (authority != self.authority or command.task_id not in authority.task_ids
                or not self._route(con, command.task_id)):
            return False
        if command.kind == "ordinary_intake_supply":
            return self.claim_open()
        if command.kind == "recovery_invoke_boundary":
            return self.claim_open() and self._original_allowed(con, command) and bool(con.execute(
                """SELECT 1 FROM provider_managed_prelaunch
                   WHERE item_id=? AND generation=? AND claim_token=? AND route='recovery'""",
                (command.item_id, command.expected_generation, command.params.get("claim_token"))).fetchone())
        if command.kind == "recovery_claim":
            return self.claim_open() and self._original_allowed(con, command)
        if command.kind == "normal_claim":
            # The owner loop may have timed out after enqueueing. Do not
            # admit that queued command across a newer maintenance fence.
            return self.claim_open()
        if command.kind == "task_scheduler_maintenance":
            return self.claim_open()
        if command.kind == "manual_resume_capacity":
            from routing import read_live_binding
            return (self.manual_exit_command == command and self.manual_exit_entry in
                    read_live_binding(self.store,self.binding).get("manual_resume_exit_receipts", [])
                    and self._original_allowed(con, command))
        if command.kind == "bound_capacity_release":
            return True  # Exact physical cleanup also allowed during a fenced drain.
        # Even after a worker reaches the owner queue its type must be the
        # intended ordinary reservation, never an unrelated one-shot or recovery.
        token = command.params.get("claim_token")
        managed = con.execute("""SELECT route FROM provider_managed_prelaunch
            WHERE item_id=? AND generation=? AND claim_token=?""",
            (command.item_id, command.expected_generation, token)).fetchone()
        if not managed or managed["route"] != "recovery":
            return bool(managed and managed["route"] == "normal")
        if command.kind == "normal_invoke_boundary":
            return False  # Recovery must recheck the reviewed intent before invoking.
        # The new session identity is the exact committed claim operation. A
        # legacy recovery or a neighboring reservation has no such authority.
        return bool(con.execute("""SELECT 1 FROM dsh_recovery_dispatch r
            JOIN ledger_command_receipts c ON c.scope=? AND c.operation_id=r.session_id
            WHERE c.kind='recovery_claim' AND c.principal=? AND c.task_id=r.task_id
              AND json_extract(c.result,'$.disposition')='claimed'
              AND json_extract(c.result,'$.item_id')=r.item_id
              AND json_extract(c.result,'$.generation')=r.generation
              AND r.state='claimed' AND r.task_id=? AND r.item_id=? AND r.generation=?""",
            (self.authority.scope, self.authority.principal, command.task_id,
             command.item_id, command.expected_generation)).fetchone())

    def _plan_path(self, queue):
        if queue == self.binding.get("queue"):
            return self.binding.get("dispatch_plan")
        route = (self.binding.get("supervisor") or {}).get("routes", {}).get(queue, {})
        return route.get("dispatch_plan")

    def handles(self, scope):
        return scope.get("queue") in self.routes

    def _scope_matches(self, scope):
        queue = scope["queue"]
        return (self.routes.get(queue) == (scope.get("workspace"), scope.get("project_tag"))
                and scope.get("dispatch_plan") == self._plan_path(queue))

    def _eligible(self, con, item, scope, plan):
        from work_handoff import eligible_delivery
        from bridge import conductor_direct_item_ids
        if item["id"] in conductor_direct_item_ids(self.binding):
            return False
        return eligible_delivery(con, self.store, scope, item, readonly=True, prepared_plan=plan)

    def _original_allowed(self, con, cmd):
        from routing import exact_supervisor_route, read_live_binding, supervisor_configures, supervisor_registered
        live = read_live_binding(self.store, self.binding)
        from bridge import conductor_direct_item_ids
        if cmd.item_id in conductor_direct_item_ids(live):
            return False
        queue = cmd.task_id
        if queue == self.binding.get("queue"):
            row = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (queue,)).fetchone()
            route = json.loads(row["scope"]) if row else {}
            return (live.get("dispatch_plan") == self._plan_path(queue)
                    and live.get("workspace") == self.binding["workspace"]
                    and not route.get("supervisor_route")
                    and ("supervisor_item_ids" not in route or cmd.item_id in route["supervisor_item_ids"]))
        if (supervisor_registered(con, queue) or supervisor_configures(self.binding, queue)
                or supervisor_configures(live, queue)):
            exact = exact_supervisor_route(con, self.store, live, queue)
            allowed = exact.get('supervisor_item_ids')
            return ((allowed is None or cmd.item_id in allowed) and
                    (exact.get('workspace'), exact.get('project_tag')) == self.routes.get(queue))
        return True

    def _still_eligible(self, con, cmd, item):
        with self._guard:
            prepared = self.pending.get(cmd.task_id)
        if prepared is not None and "supervisor_item_ids" in prepared.scope:
            route = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?",
                                (cmd.task_id,)).fetchone()
            if (not route or item["id"] not in
                    json.loads(route["scope"]).get("supervisor_item_ids", [])):
                return False
        return (prepared is not None and prepared.command == cmd and self._original_allowed(con, cmd)
                and not item["checkpoint"].get("reuse_only")
                and self._eligible(con, item, prepared.scope, prepared.plan))

    def _prepared_output(self, cmd):
        with self._guard:
            prepared = self.pending.get(cmd.task_id)
        return prepared.output if prepared and prepared.command == cmd else None

    def _candidate(self, scope, plan_document):
        queue = scope["queue"]
        import provider_capacity
        from provider_admission import _revisions

        with self.store.read_snapshot() as con:
            if not self._route(con, queue):
                return None, Result(State.UNAVAILABLE, "ordinary_bound_route_changed")
            if not provider_capacity.can_reserve(con):
                return None, Result(State.BLOCKED, "ordinary_capacity_full")
            task = self.store.row(con, "tasks", queue)
            if task["paused"] or not self.store._budget_available(con, queue):
                return None, Result(State.BLOCKED, "ordinary_native_task_gate")
            goal, plan = _revisions(con, queue)
            for item in self.store._claim_candidates(con, queue):
                if not self._eligible(con, item, scope, plan_document):
                    continue
                return (item, goal, plan), None
        return None, Result(State.IDLE, "ordinary_no_eligible_snapshot")

    def _prepared_recovery(self, cmd):
        with self._guard:
            p = self.pending.get(("recovery", cmd.task_id))
        if p is None or p.command != cmd:
            raise TaskError("No prepared recovery claim for this operation")
        return p

    def _commit_recovery_claim(self, con, _auth, cmd):
        from recovery_dispatch import recovery_admission
        p = self._prepared_recovery(cmd)
        if p.refusal is not None:
            raise TaskError(p.refusal)
        admission = recovery_admission(self.store, p.scope, p.request,
            lambda db, item: self._eligible(db, item, p.scope, p.plan))
        item = self.store._commit_resume_locked(con, cmd.item_id, 'DSH / YonCode', p.request['note'],
            cmd.expected_generation, 300, p.session_id, p.previous, p.observation,
            accept_claim=admission, prepared_output=p.output)
        return {"disposition": "claimed", "item_id": item["id"], "generation": item["attempt"],
                "claim_receipt": item["claim_receipt"], "recovery_receipt": item["recovery_receipt"]}

    def _refuse_recovery_claim(self, con, _auth, cmd, error):
        from recovery_dispatch import reject_request, temporarily_held
        import provider_capacity
        p = self._prepared_recovery(cmd)
        if not provider_capacity.is_capacity_error(error) and not temporarily_held(self.store, con, p.request):
            current = con.execute("SELECT * FROM attempts WHERE id=?", (p.previous["id"],)).fetchone()
            if current and dict(current) == p.previous:
                reject_request(self.store, con, p.request, error)
        return {"disposition": "not_claimable"}

    def claim_recovery(self, scope):
        from ledger_commands import LedgerCommand
        from recovery_dispatch import next_request, _metadata
        from dispatch import load_plan
        if not self._scope_matches(scope):
            return None, Result(State.BLOCKED, "recovery_scope_changed")
        queue = scope["queue"]
        key = ("recovery", queue)
        with self._guard:
            p = self.pending.get(key)
        if p is None:
            request = next_request(self.store, scope, ready_only=True, resident_scope=True)
            if request is None:
                return None, None
            generation = request["expected_attempt"]
            with self.store.read_snapshot() as con:
                previous = con.execute("SELECT * FROM attempts WHERE id=?", (request["previous_request_id"],)).fetchone()
            if not previous or previous["status"] == "running":
                # Expiry reconciliation runs on the same owner's maintenance lane.
                return None, None
            previous = dict(previous)
            refusal = None
            try:
                obs = self.store._prepare_resume_observation(previous, request['purpose'])
            except TaskError as error:
                obs, refusal = None, str(error)
            cmd = LedgerCommand("recovery_claim", str(uuid4()), queue, request["item_id"], generation,
                                params={"intent":request["id"], "revision":request["revision"]})
            p = RecoveryClaim(cmd, request, previous, obs, self.store.prepare_claim_output(queue),
                              scope, cmd.operation_id, load_plan(scope) if scope.get("dispatch_plan") else None, refusal)
            with self._guard:
                self.pending[key] = p
        result = self._submit(p.command, wait=.22)
        if result.status not in ("committed", "rejected", "conflict"):
            return None, self._health(result)
        value = result.value or {}
        if value.get("disposition") != "claimed":
            self._forget(key)
            return None, None
        with self.store.read_snapshot() as con:
            row = self.store.row(con, "items", p.command.item_id)
            if (row["task_id"] != queue or row["state"] != "running" or row["session_id"] != p.session_id
                    or row["attempt"] != value["generation"] or row["lease_until"] <= time.time()):
                self._forget(key)
                return None, Result(State.BLOCKED, "recovery_claim_no_longer_owned")
            claim = self.store.decode(row)
        self._forget(key)
        return {**claim, "claim_receipt":value["claim_receipt"], "recovery_receipt":value["recovery_receipt"],
                "output_folder":p.output.path, "_resident_recovery":True, "_resident_plan":p.plan, "_dsh_recovery_request":_metadata(p.request)}, None

    def claim(self, scope):
        """Return native leased item or typed status; never re-claim on ambiguity."""
        from ledger_commands import LedgerCommand
        queue = scope["queue"]
        with self._guard:
            request = self.pending.get(queue)
        if request is None:
            from dispatch import load_plan
            if not self._scope_matches(scope):
                return None, Result(State.BLOCKED, "ordinary_scope_changed")
            plan_document = load_plan(scope) if scope.get("dispatch_plan") else None
            candidate, result = self._candidate(scope, plan_document)
            if candidate is None:
                return None, result
            item, goal, plan = candidate
            cmd = LedgerCommand("normal_claim", str(uuid4()), queue, item["id"], item["attempt"],
                                expected_goal_revision=goal, expected_plan_revision=plan)
            output = self.store.prepare_claim_output(queue)  # Explicit filesystem preflight before writer.
            request = Prepared(cmd, output, scope, plan_document)
            with self._guard:
                self.pending[queue] = request
        cmd = request.command
        result = self._submit(cmd, wait=.22)
        if result.status == "committed":
            value = result.value or {}
            if value.get("disposition") == "claimed":
                with self.store.read_snapshot() as con:
                    row = self.store.row(con, "items", cmd.item_id)
                    route_ok = self._route(con, queue)
                    slot = con.execute("""SELECT 1 FROM provider_slots s JOIN provider_managed_prelaunch p
                        ON p.item_id=s.item_id AND p.generation=s.generation AND p.claim_token=s.claim_token
                        WHERE s.item_id=? AND s.generation=? AND s.claim_token=? AND s.provider='yoncode'
                        AND s.state='reserved' AND s.request_id IS NULL AND p.route='normal'""",
                        (cmd.item_id, row["attempt"], row["claim_token"])).fetchone()
                    if (not route_ok or not slot or row["state"] != "running" or row["worker"] != "DSH / YonCode"
                            or (row["task_id"], row["id"], row["attempt"]) !=
                            (queue, value.get("item_id"), cmd.expected_generation + 1)
                            or row["attempt"] != value.get("generation")):
                        return None, Result(State.BLOCKED, "ordinary_claim_needs_reconciliation")
                    item = self.store.decode(row)
                self._forget(queue)
                return {**item, "output_folder": request.output.path, "_resident_normal": True,
                        "_resident_plan": request.plan, "_resident_revisions": (cmd.expected_goal_revision, cmd.expected_plan_revision)}, None
            self._forget(queue)
            return None, Result(State.BLOCKED, "ordinary_native_admission_changed")
        if result.status in ("rejected", "conflict"):
            self._forget(queue)
            return None, Result(State.BLOCKED, "ordinary_exact_admission_rejected")
        return None, self._health(result)

    def supply_originals(self, queue, live):
        from ledger_commands import LedgerCommand
        if queue not in self.authority.task_ids or not self.claim_open():
            return
        cmd = self.intake.get(queue)
        if cmd is None:
            options = live.get("supervisor") or {}
            configured = (options.get("routes") or {}).get(queue) or {}
            allowed = configured.get("item_ids")
            if (not isinstance(allowed, list) or not allowed
                    or any(not isinstance(ident, str) or not ident for ident in allowed)):
                return
            with self.store.read_snapshot() as con:
                if not self._route(con, queue):
                    return
                row = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (queue,)).fetchone()
                registered = json.loads(row["scope"])
                if registered.get("supervisor_route") and "supervisor_item_ids" not in registered:
                    return
                missing = set(allowed).difference(registered.get("supervisor_item_ids", ()))
                if not missing.intersection(row[0] for row in con.execute(
                        "SELECT id FROM items WHERE task_id=? AND state='pending'", (queue,))):
                    return
            cmd = LedgerCommand("ordinary_intake_supply", str(uuid4()), queue)
            self.intake[queue] = cmd
        result = self._submit(cmd, wait=.22)
        if result.status in ("committed", "rejected", "conflict"):
            self.intake.pop(queue, None)

    def _commit_intake_supply(self, con, _auth, cmd):
        from routing import read_live_binding, supply_configured_originals_locked
        live = read_live_binding(self.store, self.binding)
        if live.get("queue") != self.binding["queue"]:
            raise TaskError("The owning primary queue changed; reload the dispatcher")
        exact = ((live.get("supervisor") or {}).get("routes") or {}).get(cmd.task_id) or {}
        workspace, tag = self.routes[cmd.task_id]
        if (not exact.get("workspace") or Path(exact["workspace"]).resolve() != Path(workspace)
                or exact.get("project_tag") != tag or exact.get("dispatch_plan") != self._plan_path(cmd.task_id)):
            raise TaskError("The configured intake route changed outside resident authority")
        return {"supplied": supply_configured_originals_locked(con, self.store, live, cmd.task_id)}

    def _forget(self, queue):
        with self._guard:
            self.pending.pop(queue, None)

    @staticmethod
    def _health(result):
        if result.status == "contended":
            return Result(State.CONTENDED, "ordinary_writer_busy")
        if result.status in ("pending", "backpressure"):
            return Result(State.BLOCKED, "ordinary_exact_operation_pending")
        return Result(State.UNAVAILABLE, "ordinary_writer_not_confirmed")

    def _submit(self, cmd, wait):
        prior = self.writer.status(cmd.operation_id, self.authority)
        if prior.status == "pending" or (prior.status == "contended" and
                (prior.retry_at is None or prior.retry_at <= time.time())):
            response = self.writer.submit(cmd, self.authority, wait=wait)
            return prior if prior.status == "contended" and response.status == "pending" else response
        return prior

    def attempt_start(self, item, *, timeout=90):
        from ledger_commands import LedgerCommand
        from runtime import TaskError
        # Exact and deterministic under this lease; a timeout never mints a
        # different request or calls the provider without a committed receipt.
        key = f"hewitt:ordinary-dsh:attempt:{item['id']}:{item['attempt']}"
        operation = str(uuid5(NAMESPACE_URL, key))
        cmd = LedgerCommand("provider_attempt_start", operation, item["task_id"], item["id"],
                            item["attempt"], params={"provider": "yoncode", "claim_token": item["claim_token"]})
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            result = self._submit(cmd, wait=.22)
            if result.status == "committed":
                value = result.value or {}
                if ((value.get("task_id"), value.get("item_id"), value.get("generation"),
                     value.get("provider"), value.get("stage")) !=
                    (item["task_id"], item["id"], item["attempt"], "yoncode", "durable_attempt_recorded_only")):
                    raise LifecycleUnconfirmed("Typed YonCode reservation acknowledgement identity mismatch")
                return value
            if result.status in ("rejected", "conflict"):
                raise TaskError("Typed YonCode reservation rejected; provider was not started")
            if result.status == "error":
                raise LifecycleUnconfirmed("Typed YonCode reservation was not verified")
            time.sleep(.12)
        raise LifecycleUnconfirmed("Typed YonCode reservation not confirmed before deadline; do not start provider")

    def heartbeat(self, item, request_id=None, lease_seconds=300):
        from ledger_task_commands import bind_reserved_heartbeat, bind_running_heartbeat
        kwargs = dict(task_id=item["task_id"], item_id=item["id"], generation=item["attempt"],
                      claim_token=item["claim_token"], lease_seconds=lease_seconds)
        if request_id:
            return bind_running_heartbeat(self.writer, self.authority, request_id=request_id, **kwargs)
        return bind_reserved_heartbeat(self.writer, self.authority, **kwargs)

    def tick_scheduler(self):
        from ledger_commands import LedgerCommand
        from ledger_scheduler_maintenance import due_scheduler_tasks

        due = due_scheduler_tasks(self.store, self.authority.task_ids)
        status, committed = Result(State.IDLE, "resident_scoped_scheduler_scan"), False
        # In-flight observations precede new due slots and remain bound to
        # precisely the same scoped operation across SQLite contention.
        for task in tuple(dict.fromkeys([*self.maintenance, *due]))[:8]:
            if task not in self.maintenance:
                self.maintenance[task] = LedgerCommand("task_scheduler_maintenance",
                    str(uuid4()), task, params={"limit": 32})
            result = self._submit(self.maintenance[task], wait=0)
            if result.status == "committed":
                value = result.value or {}
                if value.get("task_id") != task:
                    return False, Result(State.ERROR, "resident_scoped_scheduler_ack_mismatch")
                self.maintenance.pop(task, None)
                committed = True
            elif result.status in ("rejected", "conflict"):
                self.maintenance.pop(task, None)
                if status.state is not State.CONTENDED:
                    status = Result(State.BLOCKED, "resident_scoped_scheduler_route_rejected")
            else:
                typed = self._health(result)
                if typed.state is State.CONTENDED or status.state is State.IDLE:
                    status = typed
        return committed, status

    def _prepared_capacity(self, command):
        key = command.params.get("request_id")
        with self._guard:
            entry = self.capacity.get(key)
        return entry[1] if entry is not None and entry[0] == command else None

    def capacity_pending(self):
        with self._guard:
            return bool(self.capacity)

    @staticmethod
    def _same_exited_process_witness(before, after):
        if (before.mode != "local_process_exit" or after.mode != before.mode
                or not before.process_observation or not after.process_observation
                or before.process_observation != after.process_observation):
            return False
        fields = ("provider","process_id","process_identity","provider_session_id")
        return ((before.task_id,before.item_id,before.generation,before.request_id)
                 == (after.task_id,after.item_id,after.generation,after.request_id)
                and before.attempt_digest != after.attempt_digest
                and all(before.compact_run[key] == after.compact_run[key] for key in fields))

    def tick_manual_capacity(self):
        from ledger_commands import LedgerCommand
        from manual_resume_exit import inspect_resume_exit, reservation
        cmd = self.manual_exit_command
        if cmd is None:
            for entry in self.binding.get("manual_resume_exit_receipts", []):
                if entry["task_id"] not in self.authority.task_ids:
                    continue
                with self.store.read_snapshot() as con:
                    row = reservation(con,entry["item_id"],entry["generation"],entry["session_id"])
                if not row or row[0] != entry["task_id"]:
                    continue
                proof = inspect_resume_exit(self.store,self.routes[row[0]][0],Path.home()/".yoncode",
                    json.loads(Path(entry["live"]).read_bytes()),json.loads(Path(entry["ended"]).read_bytes()))
                if any(proof[k]!=entry[k] for k in ("task_id","item_id","generation","session_id")):
                    raise ValueError("Manual receipt differs from its host-bound original")
                cmd=LedgerCommand("manual_resume_capacity",str(uuid4()),row[0],entry["item_id"],
                                  entry["generation"],params=proof)
                self.manual_exit_entry=dict(entry)
                self.manual_exit_command=cmd
                break
        if cmd is None:
            return False
        result=self._submit(cmd,wait=0)
        if result.status in ("committed","rejected","conflict"):
            self.manual_exit_command=None
        return result.status=="committed" and (result.value or {}).get("released") is True

    def tick_bound_capacity(self):
        from ledger_commands import LedgerCommand
        from ledger_capacity_release import prepare_bound_capacity_observation

        with self.store.read_snapshot() as con:
            # A started session cannot settle while its exact claim is running.
            # Otherwise a false release acknowledgement can consume the final
            # receipt wake and leave an idle seat until the 10-second fallback.
            # A proven prelaunch cancellation has no session and remains eligible.
            requests = tuple(row["request_id"] for row in con.execute("""SELECT s.request_id,a.task_id
                    FROM provider_slots s JOIN attempts a ON a.id=s.request_id
                    WHERE s.provider='yoncode' AND s.state<>'released'
                    AND NOT EXISTS (SELECT 1 FROM items i WHERE i.id=a.item_id
                        AND a.provider_session_id IS NOT NULL AND i.state='running'
                        AND i.attempt=a.generation AND i.claim_token=a.claim_token)
                    ORDER BY s.reserved_at""")
                    if row["task_id"] in self.authority.task_ids)
        with self._guard:
            pending = tuple(self.capacity)
            keep = set(requests) | set(pending)
            self._capacity_refreshes = {r:n for r,n in self._capacity_refreshes.items() if r in keep}
        try:
            released, status = self.tick_manual_capacity(), Result(State.IDLE, "resident_bound_capacity_scan")
        except (KeyError, ValueError, TypeError, OSError) as exc:
            released, status = False, Result(State.BLOCKED, f"manual_capacity_evidence_unavailable: {exc}")

        for request in tuple(dict.fromkeys([*pending, *requests])):
            with self._guard:
                current = self.capacity.get(request)
            if current is None:
                witness = prepare_bound_capacity_observation(self.store, request, self.authority.task_ids)
                if witness is None:
                    continue
                command = LedgerCommand("bound_capacity_release", str(uuid4()), witness.task_id,
                                        params=witness.command_params())
                current = command, witness
                with self._guard:
                    self.capacity[request] = current
            command, witness = current
            result = self._submit(command, wait=0)
            if result.status == "committed":
                value = result.value or {}
                if ((value.get("task_id"), value.get("item_id"), value.get("generation"),
                     value.get("request_id")) != (witness.task_id,witness.item_id,witness.generation,request)
                        or type(value.get("released")) is not bool):
                    return released, Result(State.ERROR, "resident_capacity_ack_mismatch")
                released |= value["released"]
            elif (result.status == "rejected" and result.code == "domain_validation_failed"
                    and self._capacity_refreshes.get(request, 0) < 3):
                # A terminal receipt can change attempts.* between native PID
                # observation and the writer CAS. Keep the fence; only a fresh
                # independently proven exit of the same process on the same
                # bound attempt can schedule one continuation. Do not repeat
                # the stale command, fabricate an exit, or change idle cadence.
                refreshed = prepare_bound_capacity_observation(self.store, request, self.authority.task_ids)
                if refreshed is not None and self._same_exited_process_witness(witness,refreshed):
                    replacement = LedgerCommand("bound_capacity_release", str(uuid4()), refreshed.task_id,
                                                params=refreshed.command_params())
                    with self._guard:
                        self.capacity[request] = replacement, refreshed
                        self._capacity_refreshes[request] = self._capacity_refreshes.get(request,0)+1
                    # Queue the newly observed proof now rather than losing
                    # one full owner loop before the first submission. A later
                    # poll observes this same operation, even if the ack is lost.
                    self._submit(replacement, wait=0)
                    if status.state is not State.CONTENDED:
                        status = Result(State.BLOCKED, "resident_capacity_fresh_exit_witness")
                    continue  # capacity_pending() keeps the existing bounded continuation.
            elif result.status not in ("rejected", "conflict"):
                typed = self._health(result)
                if typed.state is State.CONTENDED or status.state is State.IDLE:
                    status = typed
                continue  # retain exact local proof and command identity
            with self._guard:
                self.capacity.pop(request, None)
        return released, status

    def _lifecycle(self, kind, stage, item, request_id, data, *, revisions=None, timeout=30):
        from ledger_commands import LedgerCommand

        # Freeze templates/metadata at this native operation boundary. Retry
        # the same operation ID and exact payload until a typed outcome.
        params = json.loads(json.dumps({**data, "claim_token": item["claim_token"]}, allow_nan=False))
        goal, plan = revisions or (None, None)
        cmd = LedgerCommand(kind, str(uuid4()), item["task_id"], item["id"], item["attempt"],
                            request_id, params, goal, plan)
        until = time.monotonic() + timeout
        # This UUID was just generated here. Do not open a second SQLite
        # connection to look for a receipt before even enqueuing the write.
        result = self.writer.submit(cmd, self.authority, wait=.22)
        while True:
            if result.status == "committed":
                value = result.value or {}
                if ((value.get("task_id"), value.get("item_id"), value.get("generation"),
                     value.get("request_id"), value.get("stage")) !=
                        (item["task_id"], item["id"], item["attempt"], request_id, stage)):
                    raise LifecycleUnconfirmed("Typed ordinary ledger acknowledgement identity mismatch")
                return value
            if result.status in ("rejected", "conflict"):
                raise TaskError(f"Typed ordinary ledger operation rejected: {kind} ({result.code})")
            if result.status == "error":
                raise LifecycleUnconfirmed(f"Typed ordinary ledger operation failed: {kind}")
            if time.monotonic() >= until:
                raise LifecycleUnconfirmed(f"Typed ordinary ledger acknowledgement pending: {kind}")
            time.sleep(.12)
            result = self._submit(cmd, wait=.22)

    def invoke_recovery(self, item, request, previous, inspection, invocation):
        # Like a prepared recovery claim, keep the frozen observation in the
        # singleton. Prior unstarted requests can each carry a whole checkpoint.
        observation = json.dumps({
            "request": request, "previous": previous,
            "chain": inspection.get("_held_recovery_chain", []),
            "checkpoint": item["checkpoint"], "metadata": item["_dsh_recovery_request"],
        }, allow_nan=False, ensure_ascii=False)
        ref = str(uuid4())
        identity = (item["task_id"], item["id"], item["attempt"], invocation["request_id"])
        with self._guard:
            self.pending_invocations[ref] = (identity, observation)
        try:
            return self._lifecycle("recovery_invoke_boundary", "invoke_boundary_committed",
                item, invocation["request_id"], {"event": invocation, "observation": ref})
        finally:
            with self._guard:
                self.pending_invocations.pop(ref)

    def _commit_recovery_invoke(self, con, _authority, cmd):
        from recovery_dispatch import check_launch_locked
        with self._guard:
            prepared = self.pending_invocations.get(cmd.params["observation"])
        if not prepared or prepared[0] != (cmd.task_id, cmd.item_id, cmd.expected_generation, cmd.request_id):
            raise TaskError("Missing or stale recovery invocation observation")
        data = json.loads(prepared[1])
        workspace, tag = self.routes[cmd.task_id]
        scope = {**self.binding, "queue": cmd.task_id, "workspace": workspace,
                 "project_tag": tag, "_route_owner": self.binding}
        item = {"id": cmd.item_id, "claim_token": cmd.params["claim_token"],
                "checkpoint": data["checkpoint"], "_dsh_recovery_request": data["metadata"]}
        if cmd.params["event"].get("request_id") != cmd.request_id:
            raise TaskError("Recovery invocation attempt changed")
        identity = con.execute("SELECT invocation_possible,conflict FROM provider_execution_identity WHERE request_id=?",
                               (cmd.request_id,)).fetchone()
        if not identity or identity["invocation_possible"] or identity["conflict"]:
            raise TaskError("Recovery provider invocation already consumed or its identity is uncertain")
        check_launch_locked(self.store, con, scope, item, data["request"], data["previous"],
                            {"_held_recovery_chain": data["chain"]}, cmd.params["event"])
        return {"task_id": cmd.task_id, "item_id": cmd.item_id, "generation": cmd.expected_generation,
                "request_id": cmd.request_id, "stage": "invoke_boundary_committed"}

    def record_event(self, item, request_id, event, *, invoke=False):
        if invoke:
            return self._lifecycle("normal_invoke_boundary", "invoke_boundary_committed", item, request_id,
                                   {"event": event}, revisions=item["_resident_revisions"])
        return self._lifecycle("normal_attempt_event", "attempt_metadata_recorded", item, request_id,
                               {"event": event})

    def checkpoint(self, item, request_id, checkpoint, lease_seconds=300):
        return self._lifecycle("normal_checkpoint", "checkpoint_recorded", item, request_id,
                               {"checkpoint": checkpoint, "lease_seconds": lease_seconds})

    def abandon(self, item, request_id, note):
        return self._lifecycle("normal_attempt_abandon", "business_needs_verification", item, request_id, {"note": note})

    def settle_memory_defer(self, item, request_id):
        return self._lifecycle("normal_memory_defer", "memory_prelaunch_settled", item, request_id, {})

    def cancel_prelaunch(self, item, reason):
        """Caller saw no worker or knows it has not requested a provider."""
        return self._lifecycle("normal_prelaunch_cancel", "prelaunch_cancelled", item, None, {"reason": reason})

    def finish(self, item, request_id, detail):
        self._lifecycle("normal_attempt_finish", "attempt_cleanup_recorded", item, request_id, {"detail": detail})
        if detail.get("status") == "not_started":
            # Compatibility proof checks the authoritative original row, not
            # the intended data, after acknowledging the cleanup command.
            with self.store.read_snapshot() as con:
                row = con.execute("SELECT detail FROM attempts WHERE id=? AND item_id=? AND generation=?",
                                  (request_id, item["id"], item["attempt"])).fetchone()
                return dict(row) if row else None

    def trace(self, item, request_id, trace_meta):
        from ledger_normal_attempt import prepare_normal_trace_metadata

        # Raw events are already collected/redacted locally. Only the exact
        # bounded native link enters the writer, not file bytes.
        prepared = prepare_normal_trace_metadata(self.store, item["id"], item["attempt"], trace_meta)
        receipt = self._lifecycle("normal_attempt_evidence", "attempt_trace_recorded", item, request_id,
                                  {"trace_meta": prepared})
        return {**prepared, "id": receipt["id"], "trace_status": receipt["trace_status"],
                "tool_call_count": receipt["tool_call_count"], "error_count": receipt["error_count"]}


class LeaseRenewal:
    """Shift from exact managed reserve to exact real attempt without a legacy write."""
    def __init__(self, normal, item, *, interval=45, retry=2):
        self.normal, self.item = normal, item
        self.interval, self.retry = interval, retry
        self._guard = Lock()
        self._request = None
        self._heartbeat = normal.heartbeat(item)

    def bind(self, request_id):
        with self._guard:
            self._request = request_id
            self._heartbeat = self.normal.heartbeat(self.item, request_id)

    def run(self, stop):
        import sys
        delayed, delay = False, self.interval
        while not stop.wait(delay):
            with self._guard:
                heartbeat, request = self._heartbeat, self._request
            result = heartbeat(wait=.22)
            with self._guard:
                if heartbeat is not self._heartbeat:
                    delay = self.retry
                    continue  # An old reserved reply cannot terminate the new phase.
            if result.status == "committed":
                if delayed:
                    print("DSH typed heartbeat recovered", file=sys.stderr, flush=True)
                delayed, delay = False, self.interval
            elif result.status in ("contended", "unavailable", "pending", "backpressure"):
                if not delayed:
                    print("DSH typed heartbeat delayed; retaining exact active phase",
                          file=sys.stderr, flush=True)
                delayed = True
                # Keep the same operation ID. A live process merits a shorter
                # retry, never authority to resurrect an expired claim.
                delay = min(.25, self.retry) if self._live_attempt(request) else self.retry
            else:
                # A preattempt denial can coincide with a just-committed
                # registration before its worker receives the acknowledgement.
                # Retry that phase only; a stale request never extends a lease.
                if self._read_matches():
                    delay = self.retry
                    continue
                return

    def _live_attempt(self, request):
        import sqlite3
        from process_identity import observe_process
        if not request:
            return False
        try:
            with self.normal.store.read_snapshot() as con:
                row = con.execute("""SELECT json_extract(detail,'$.process_id'),
                    json_extract(detail,'$.process_identity') FROM attempts
                    WHERE id=? AND item_id=? AND generation=? AND claim_token=?
                      AND status='running' AND provider='yoncode'""",
                    (request, self.item["id"], self.item["attempt"], self.item["claim_token"])).fetchone()
        except sqlite3.Error:
            return False
        if not row or not row[1]:
            return False
        seen = observe_process(row[0])
        return seen["state"] == "live" and seen["identity"] == row[1]

    def _read_matches(self):
        import sqlite3
        try:
            with self.normal.store.read_snapshot() as con:
                row = self.normal.store.row(con, "items", self.item["id"])
                return ((row["state"], row["attempt"], row["claim_token"]) ==
                        ("running", self.item["attempt"], self.item["claim_token"])
                        and row["lease_until"] > time.time())
        except sqlite3.Error:
            # A unavailable read is not proof lease ownership changed.
            return True
        except ValueError:
            return False
