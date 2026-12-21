"""ASK one-shot admission through the existing typed DSH writer, not a lane owner."""
from dataclasses import dataclass
import json
import time
from threading import Lock
from uuid import NAMESPACE_URL, uuid4, uuid5

from dispatch_health import Result, State


KIND = "yoncode_one_shot_claim"
WORKER = "DSH / YonCode one-shot"
INTENT_FIELDS = (
    "id", "task_id", "item_id", "expected_generation", "goal_revision",
    "plan_revision", "queue_id", "workspace", "project_tag", "provider",
    "request_key", "permission_mode", "authorization", "authorization_expires",
    "objective", "criteria",
)


@dataclass(frozen=True)
class Prepared:
    command: object
    intent: tuple
    output: object


class OneShotCommands:
    """Uses existing intent authority only; accepts no request/IPC input."""
    def __init__(self, store, routes, *, claim_open):
        from ledger_commands import CommandAuthority
        self.store, self.routes, self.claim_open = store, routes, claim_open
        self.authority = CommandAuthority("hewitt-existing-dsh-owner",
                                          "local-dsh-one-shot-admission-v1", frozenset(routes))
        self.pending = None
        self._turns = {}
        self._guard = Lock()

    def handler(self):
        from ledger_commands import CommandHandler
        return CommandHandler(self._apply, self._authorize)

    def lifecycle_handlers(self):
        from ledger_one_shot_attempt import build_handlers
        return build_handlers(self.store, self)

    def connect(self, writer):
        self.writer = writer

    def _current(self):
        with self._guard:
            return self.pending

    def _set(self, prepared):
        with self._guard:
            self.pending = prepared

    def pending_queue(self):
        prepared = self._current()
        return prepared.command.task_id if prepared else None

    def has_unconfirmed_claim(self):
        prepared = self._current()
        if not prepared:
            return False
        response = self.writer.status(prepared.command.operation_id, self.authority)
        if (response.status in ("rejected", "conflict")
                or (response.status == "committed"
                    and (response.value or {}).get("disposition") == "not_claimable")):
            self._set(None)
            return False
        return True

    @staticmethod
    def _same_intent(row, prepared):
        return bool(row and tuple(row[key] for key in INTENT_FIELDS) == prepared.intent)

    def _scope_is_exact(self, scope):
        return (scope is not None and scope.get("queue") in self.routes
                and self.routes[scope["queue"]] == (scope.get("workspace"),scope.get("project_tag"))
                and not scope.get("dispatch_plan"))

    def _route_is_current(self, con, queue):
        from runtime import TaskError
        expected = self.routes.get(queue)
        if not expected:
            return False
        row = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (queue,)).fetchone()
        try:
            native = json.loads(row["scope"]) if row else {}
            return ((native.get("queue"), native.get("workspace"), native.get("project_tag"),
                     native.get("dispatch_plan")) == (queue, *expected, None)
                    and self.store._classification(con, queue)["project_tag"] == expected[1])
        except (ValueError, AttributeError, TaskError):
            return False

    def _authorize(self, con, authority, cmd):
        prepared = self._current()
        if (not self.claim_open() or authority != self.authority or not prepared
                or prepared.command != cmd or not self._route_is_current(con, cmd.task_id)):
            return False
        row = con.execute("SELECT * FROM provider_intents WHERE id=? AND queue_id=?",
                          (cmd.params["intent_id"], cmd.task_id)).fetchone()
        return self._same_intent(row, prepared)

    def _apply(self, con, _, cmd):
        prepared = self._current()
        if not prepared or not self.claim_open():
            return {"disposition": "not_claimable"}
        route = con.execute("SELECT * FROM provider_intents WHERE id=?", (cmd.params["intent_id"],)).fetchone()
        if not self._same_intent(route, prepared) or route["state"] != "queued":
            return {"disposition": "not_claimable"}
        # Clear only this intent's legacy diagnostic after fresh exact policy
        # discovery. Native domain checks and reservation are one transaction.
        con.execute("UPDATE provider_intents SET route_gate=NULL WHERE id=? AND route_gate IS NOT NULL",
                    (route["id"],))
        claim = self.store._claim_exact_one_shot_locked(con, route, prepared_output=prepared.output)
        if claim is None:
            return {"disposition": "not_claimable"}
        # No path, objective, criteria, permission material or lease in receipts.
        return {"disposition":"claimed", "intent_id":route["id"], "original_id":claim["task_id"],
                "item_id":claim["id"], "generation":claim["attempt"]}

    def _select(self, scopes, permit_gates):
        from ledger_commands import LedgerCommand
        unsupported, gated = False, False
        with self.store.read_snapshot() as con:
            for route in con.execute("SELECT * FROM provider_intents WHERE state='queued' ORDER BY created,rowid"):
                queue = route["queue_id"]
                # A historical intent record is not an executable reservation.
                # Recognize terminal/currently ineligible originals before an
                # obsolete route can turn every otherwise idle wave into a hold.
                item = self.store.row(con,"items",route["item_id"])
                task = self.store.row(con,"tasks",route["task_id"])
                if (item["task_id"] != task["id"] or item["attempt"] != route["expected_generation"]
                        or item["state"] != "pending" or task["paused"]
                        or self.store._is_obsolete(con,item["id"])
                        or route["authorization_expires"] and route["authorization_expires"] <= time.time()):
                    continue
                scope = scopes.get(queue)
                if (route["provider"] != "yoncode" or route["permission_mode"] != "ASK"
                        or not self._scope_is_exact(scope) or not self._route_is_current(con, queue)
                        or (route["workspace"],route["project_tag"]) != self.routes.get(queue)):
                    unsupported = True
                    continue
                if permit_gates.get(route["id"], "scope_unavailable") is not None:
                    gated = True
                    continue
                intent = dict(route)
                intent["route_gate"] = None  # Read preview, no compatibility transaction.
                issues = self.store._one_shot_issues(con, task, item, intent)
                if issues and {issue["code"] for issue in issues} <= {
                        "dependency_pending", "route_queue_paused", "automation_boundary", "revision_changed"}:
                    continue  # Exact, known nonclaimable; not a free pass to run it.
                if issues or self.store._supervision_dispatch_hold(con, item):
                    gated = True
                    continue
                fields = tuple(route[key] for key in INTENT_FIELDS)
                cmd = LedgerCommand(KIND, str(uuid4()), queue, params={"intent_id":route["id"]})
                original = intent["task_id"]
                break
            else:
                return None, Result(State.BLOCKED if unsupported or gated else State.IDLE,
                    "one_shot_exact_route_unsupported" if unsupported else
                    "one_shot_native_admission_wait" if gated else "one_shot_no_queued_snapshot")
        return Prepared(cmd, fields, self.store.prepare_claim_output(original)), None

    def _claimed(self, prepared, value, scope):
        from one_shot import route_policy_gate
        cmd = prepared.command
        with self.store.read_snapshot() as con:
            route = con.execute("SELECT * FROM provider_intents WHERE id=?", (cmd.params["intent_id"],)).fetchone()
            if (not self._scope_is_exact(scope) or not self._route_is_current(con, cmd.task_id)
                    or not self._same_intent(route, prepared) or route["state"] != "claimed"):
                return None
            item = self.store.row(con,"items",route["item_id"])
            if ((value.get("intent_id"),value.get("original_id"),value.get("item_id"),value.get("generation"))
                    != (route["id"],item["task_id"],item["id"],item["attempt"])
                    or item["task_id"] != route["task_id"] or item["attempt"] != route["claimed_generation"]
                    or item["attempt"] != route["expected_generation"]+1 or item["state"] != "running"
                    or item["worker"] != WORKER
                    or not item["lease_until"] or item["lease_until"] <= time.time()):
                return None
            slot = con.execute("""SELECT 1 FROM provider_slots s JOIN provider_managed_prelaunch p
              ON p.item_id=s.item_id AND p.generation=s.generation AND p.claim_token=s.claim_token
              WHERE s.item_id=? AND s.generation=? AND s.claim_token=? AND s.state='reserved'
              AND s.provider='yoncode' AND s.request_id IS NULL AND p.route='one_shot'""",
                (item["id"],item["attempt"],item["claim_token"])).fetchone()
            if not slot:
                return None
            self.store._one_shot_attempt_guard(con,item,"yoncode")
            item = self.store.decode(item)
            intent = self.store._worker_intent(route)
        if not self.claim_open() or route_policy_gate(scope,intent):
            return None
        return {**item, "output_folder":prepared.output.path, "_one_shot_intent":intent}

    def _attach(self, scope, item):
        key = (item["id"],item["attempt"])
        with self._guard:
            if key in self._turns:
                return None
            handoff = OneShotTurn(self, scope, item)
            self._turns[key] = handoff
        return handoff

    def owns_turn(self, cmd, intent):
        p = cmd.params
        with self._guard:
            turn = self._turns.get((p["item_id"],p["generation"]))
        return bool(turn and turn.matches(cmd,intent))

    def release_turn(self, handoff):
        key = (handoff.item_id,handoff.generation)
        with self._guard:
            if self._turns.get(key) is handoff:
                del self._turns[key]

    def claim(self, scopes, permit_gates):
        prepared = self._current()
        if prepared is None:
            prepared, observation = self._select(scopes, permit_gates)
            if prepared is None:
                return None, observation
            self._set(prepared)
        cmd = prepared.command
        scope = scopes.get(cmd.task_id)
        result = self.writer.status(cmd.operation_id,self.authority)
        if result.status == "pending" or (result.status == "contended"
                and (result.retry_at is None or result.retry_at <= time.time())):
            # A pending command whose guard no longer matches stays unlaunched.
            valid_scope = self._scope_is_exact(scope) and self.claim_open()
            from one_shot import route_policy_gate
            valid_policy = valid_scope and not route_policy_gate(scope,dict(zip(INTENT_FIELDS,prepared.intent)))
            if not valid_policy:
                # A confirmed BUSY from status means the exact transaction
                # did not commit and is no longer queued in this sole writer.
                # Never clear an unconfirmed or committed operation.
                if result.status == "contended":
                    self._set(None)
                return None, Result(State.BLOCKED, "one_shot_permission_changed" if valid_scope else
                                    "one_shot_original_route_changed")
            prior = result
            result = self.writer.submit(cmd,self.authority,wait=.22)
            if prior.status == "contended" and result.status == "pending":
                result = prior  # Preserve actual SQLite BUSY across async retry.
        if result.status == "committed":
            value = result.value or {}
            if value.get("disposition") == "claimed":
                item = self._claimed(prepared,value,scope)
                if item is None:
                    return None, Result(State.BLOCKED, "one_shot_claim_needs_reconciliation")
                handoff = self._attach(scope,item)
                if handoff is None:
                    return None, Result(State.BLOCKED, "one_shot_claim_handoff_already_owned")
                self._set(None)
                return (scope,{**item,"_resident_one_shot":handoff}), None
            self._set(None)
            return None, Result(State.BLOCKED, "one_shot_native_admission_changed")
        if result.status in ("rejected", "conflict"):
            self._set(None)
            return None, Result(State.BLOCKED, "one_shot_exact_command_rejected")
        state = (State.CONTENDED if result.status == "contended" else State.BLOCKED
                 if result.status in ("pending","backpressure") else State.UNAVAILABLE)
        return None, Result(state, "one_shot_writer_"+result.status)


class OneShotTurn:
    """Single-use in-memory handoff of a native confirmed one-shot claim."""
    def __init__(self, owner, scope, item):
        self.owner, self.store, self.scope = owner, owner.store, scope
        self.original_id, self.item_id = item["task_id"],item["id"]
        self.generation, self.token = item["attempt"],item["claim_token"]
        self.intent = item["_one_shot_intent"].copy()
        self._entered = Lock()
        self._invoked = Lock()

    def enter_once(self):
        return self._entered.acquire(blocking=False)

    def close(self):
        self.owner.release_turn(self)

    def matches(self,cmd,intent):
        p=cmd.params
        return ((cmd.task_id,p["intent_id"],p["original_id"],p["item_id"],p["generation"],p["claim_token"])
                == (self.scope["queue"],self.intent["id"],self.original_id,self.item_id,self.generation,self.token)
                and self.intent == self.store._worker_intent(intent))

    def _command(self, kind, request, extra, *, operation=None):
        from ledger_commands import LedgerCommand
        params = {"intent_id":self.intent["id"],"original_id":self.original_id,"item_id":self.item_id,
                  "generation":self.generation,"claim_token":self.token,"request_id":request,**extra}
        return LedgerCommand(kind, operation or str(uuid4()), self.scope["queue"],
            params=json.loads(json.dumps(params,allow_nan=False)))

    def _wait(self, cmd, stage, timeout=30):
        from resident_dispatch import LifecycleUnconfirmed
        from runtime import TaskError
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            result=self.owner.writer.submit(cmd,self.owner.authority,wait=.22)
            if result.status=="committed":
                value=result.value or {}
                if ((value.get("task_id"),value.get("item_id"),value.get("generation"),
                     value.get("request_id"),value.get("stage"))
                      != (self.original_id,self.item_id,self.generation,cmd.params["request_id"],stage)):
                    raise LifecycleUnconfirmed("Typed one-shot acknowledgement identity mismatch")
                return value
            if result.status in ("rejected","conflict"):
                raise TaskError(f"Typed one-shot operation rejected: {cmd.kind}")
            if result.status=="error":
                raise LifecycleUnconfirmed(f"Typed one-shot operation failed: {cmd.kind}")
            time.sleep(.12)
        raise LifecycleUnconfirmed(f"Typed one-shot acknowledgement unconfirmed: {cmd.kind}")

    def attempt_start(self, _item):
        from ledger_one_shot_attempt import START
        from one_shot import route_policy_gate
        from runtime import TaskError
        if route_policy_gate(self.scope,self.intent):
            raise TaskError("One-shot issuer policy changed before request registration")
        operation=str(uuid5(NAMESPACE_URL,f"hewitt:one-shot:attempt:{self.intent['id']}:{self.generation}"))
        return self._wait(self._command(START,None,{},operation=operation),"durable_attempt_recorded_only")

    def cancel_prelaunch(self,_item,reason):
        from ledger_one_shot_attempt import CANCEL
        return self._wait(self._command(CANCEL,None,{"reason":reason}),"prelaunch_cancelled")

    def record_event(self,_item,request,event,*,invoke=False):
        from ledger_one_shot_attempt import EVENT,INVOKE
        from one_shot import route_policy_gate
        from runtime import TaskError
        if invoke:
            if route_policy_gate(self.scope,self.intent) or not self._invoked.acquire(blocking=False):
                raise TaskError("One-shot original invocation permission or current handoff changed")
            operation=str(uuid5(NAMESPACE_URL,f"hewitt:one-shot:invoke:{request}"))
            return self._wait(self._command(INVOKE,request,{"event":event},operation=operation),"invoke_boundary_committed")
        return self._wait(self._command(EVENT,request,{"event":event}),"attempt_metadata_recorded")

    def checkpoint_live(self, request, checkpoint, lease_seconds=300):
        from ledger_one_shot_attempt import LIVE_CHECKPOINT
        return self._wait(self._command(LIVE_CHECKPOINT,request,
            {"checkpoint":checkpoint,"lease_seconds":lease_seconds}),"one_shot_live_checkpoint")

    def heartbeat(self,_item,request_id=None,lease_seconds=300):
        from ledger_one_shot_attempt import RESERVED_HEARTBEAT, ACTIVE_HEARTBEAT
        kind = ACTIVE_HEARTBEAT if request_id else RESERVED_HEARTBEAT
        command = None
        lock = Lock()
        def renew(*,wait=.22):
            nonlocal command
            with lock:
                if command is None:
                    command=self._command(kind,request_id,{"lease_seconds":lease_seconds})
                result=self.owner.writer.submit(command,self.owner.authority,wait=wait)
                if result.status=="committed":
                    value=result.value or {}
                    if ((value.get("task_id"),value.get("item_id"),value.get("generation"),
                         value.get("request_id"),value.get("stage"))
                        != (self.original_id,self.item_id,self.generation,request_id,"one_shot_heartbeat")):
                        from ledger_commands import CommandResult
                        return CommandResult("rejected",command.operation_id,code="one_shot_heartbeat_identity")
                    command = None
                return result
        return renew
