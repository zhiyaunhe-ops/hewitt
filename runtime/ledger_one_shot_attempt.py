"""Exact queue-authorized lifecycle for an existing Workbench ASK one-shot."""
import json

from ledger_commands import CommandHandler
from ledger_normal_attempt import _post_invoke_observation
from ledger_pause_route import operation_uuid
from runtime import TaskError


START = "one_shot_attempt_start"
RESERVED_HEARTBEAT = "one_shot_reserved_heartbeat"
ACTIVE_HEARTBEAT = "one_shot_active_heartbeat"
EVENT = "one_shot_attempt_event"
LIVE_CHECKPOINT = "one_shot_live_checkpoint"
INVOKE = "one_shot_invoke_boundary"
CANCEL = "one_shot_prelaunch_cancel"
_BASE = {"intent_id", "original_id", "item_id", "generation", "claim_token", "request_id"}


def build_handlers(store, owner):
    """No network/CLI entry point. All operations use the resident writer."""
    fields = {START:set(), RESERVED_HEARTBEAT:{"lease_seconds"}, ACTIVE_HEARTBEAT:{"lease_seconds"},
              EVENT:{"event"}, INVOKE:{"event"}, CANCEL:{"reason"},
              LIVE_CHECKPOINT:{"checkpoint","lease_seconds"}}

    def identity(cmd):
        p=cmd.params
        request=p.get("request_id")
        return (cmd.kind in fields and set(p)==_BASE|fields[cmd.kind]
            and cmd.item_id is None and cmd.expected_generation is None and cmd.request_id is None
            and all(operation_uuid(val) for val in (cmd.operation_id,cmd.task_id,
                p["original_id"],p["intent_id"],p["item_id"],p["claim_token"]))
            and type(p["generation"]) is int and p["generation"] >= 1
            and (request is None if cmd.kind in (START,RESERVED_HEARTBEAT,CANCEL)
                 else operation_uuid(request)))

    def authorize(con, authority, cmd):
        if (authority != owner.authority or cmd.task_id not in owner.routes or not identity(cmd)):
            return False
        p=cmd.params
        intent=con.execute("""SELECT * FROM provider_intents WHERE id=? AND task_id=? AND item_id=?
            AND queue_id=? AND provider='yoncode' AND permission_mode='ASK' AND state='claimed'
            AND claimed_generation=? AND expected_generation=?""",
            (p["intent_id"],p["original_id"],p["item_id"],cmd.task_id,p["generation"],p["generation"]-1)).fetchone()
        item=con.execute("SELECT * FROM items WHERE id=?", (p["item_id"],)).fetchone()
        if (not intent or not item or (intent["workspace"],intent["project_tag"]) != owner.routes[cmd.task_id]
                or (item["task_id"],item["attempt"],item["worker"],item["claim_token"],item["state"])
                != (p["original_id"],p["generation"],"DSH / YonCode one-shot",p["claim_token"],"running")
                or not owner.owns_turn(cmd, intent)):
            return False
        if cmd.kind in (START,INVOKE):
            if not owner.claim_open() or not owner._route_is_current(con,cmd.task_id):
                return False
            try:
                store.owned(con,p["item_id"],p["claim_token"])
                store._one_shot_attempt_guard(con,item,"yoncode")
            except TaskError:
                return False
            if store._is_obsolete(con,p["item_id"]):
                return False
        return True

    def receipt(cmd,stage,**details):
        p=cmd.params
        return {"task_id":p["original_id"],"item_id":p["item_id"],"generation":p["generation"],
                "request_id":p["request_id"],"stage":stage,**details}

    def slot(con,p):
        return con.execute("""SELECT s.state,s.request_id FROM provider_slots s
          JOIN provider_managed_prelaunch m ON m.item_id=s.item_id AND m.generation=s.generation
            AND m.claim_token=s.claim_token AND m.route='one_shot'
          WHERE s.provider='yoncode' AND s.item_id=? AND s.generation=? AND s.claim_token=?""",
          (p["item_id"],p["generation"],p["claim_token"])).fetchone()

    def unopened(con,p):
        s=slot(con,p)
        return bool(s and (s["state"],s["request_id"])==("reserved",None)
            and not con.execute("SELECT 1 FROM attempts WHERE item_id=? AND generation=?",
                                (p["item_id"],p["generation"])).fetchone())

    def attempt(con,p):
        s=slot(con,p)
        row=con.execute("""SELECT a.*, e.invocation_possible, e.conflict FROM attempts a
           JOIN provider_execution_identity e ON e.request_id=a.id
           WHERE a.id=? AND a.task_id=? AND a.item_id=? AND a.generation=?
              AND a.claim_token=? AND a.provider='yoncode' AND a.status='running'""",
           (p["request_id"],p["original_id"],p["item_id"],p["generation"],p["claim_token"])).fetchone()
        if not row or not s or s["state"]=="released" or s["request_id"]!=p["request_id"]:
            raise ValueError("Active one-shot attempt changed")
        return row

    def apply(con, _authority, cmd):
        p=cmd.params
        if cmd.kind in (START,RESERVED_HEARTBEAT,CANCEL) and not unopened(con,p):
            raise ValueError("Exact unopened one-shot reservation not found")
        if cmd.kind==START:
            row=store._attempt_start_locked(con,p["item_id"],p["claim_token"],"yoncode")
            return receipt(cmd,"durable_attempt_recorded_only",id=row["id"],started=row["started"],provider="yoncode")
        if cmd.kind==CANCEL:
            import provider_capacity
            store.owned(con,p["item_id"],p["claim_token"])
            if (not isinstance(p["reason"],str) or not p["reason"].strip()
                    or not provider_capacity.cancel_unstarted(con,p["item_id"],p["generation"],p["claim_token"],p["reason"])):
                raise ValueError("Host unopened proof no longer matches reservation")
            store._abandon_locked(con,p["item_id"],p["claim_token"],p["reason"])
            return receipt(cmd,"prelaunch_cancelled",released=True)
        if cmd.kind!=RESERVED_HEARTBEAT:
            row=attempt(con,p)
        if cmd.kind in (RESERVED_HEARTBEAT,ACTIVE_HEARTBEAT):
            updated=store._heartbeat_locked(con,p["item_id"],p["claim_token"],p["lease_seconds"])
            return receipt(cmd,"one_shot_heartbeat",lease_until=updated["lease_until"])

        if cmd.kind==LIVE_CHECKPOINT:
            if not row["invocation_possible"] or row["conflict"] or not row["provider_session_id"]:
                raise ValueError("Live checkpoint requires the known invocation and new session")
            saved=store._checkpoint_locked(con,p["item_id"],p["claim_token"],p["checkpoint"],p["lease_seconds"])
            return receipt(cmd,"one_shot_live_checkpoint",lease_until=saved["lease_until"])

        event=p["event"]
        if (not isinstance(event,dict) or event.get("provider")!="yoncode"
                or event.get("request_id")!=p["request_id"] or event.get("item_id")!=p["item_id"]
                or type(event.get("generation")) is not int or event["generation"]!=p["generation"]
                or event.get("finished_at") is not None or event.get("returncode") is not None
                or row["conflict"]):
            raise ValueError("Expected exact nonterminal same-request observation")
        possible=row["invocation_possible"]
        if cmd.kind==INVOKE:
            prior=json.loads(row["detail"])
            if (possible or prior.get("record_stage")!="prelaunch_policy_metadata"
                    or prior.get("one_shot_intent_id")!=p["intent_id"] or prior.get("permission_mode")!="ASK"
                    or event.get("permission_mode")!="ASK" or event.get("one_shot_intent_id")!=p["intent_id"]
                    or (event.get("status"),event.get("provider_invoked"),event.get("launch_stage"))
                        !=("starting",True,"invoke_committed")
                    or any(event.get(name) is not None for name in
                            ("provider_session_id","process_id","process_identity"))):
                raise ValueError("Exact one-shot invoke gate is not eligible")
            stage="invoke_boundary_committed"
        else:
            if (event.get("status") not in ("preparing","running")
                    or (possible and (event.get("provider_invoked") is False
                                       or event.get("launch_stage")=="prelaunch_no_invoke"))
                    or (not possible and _post_invoke_observation(event))):
                raise ValueError("Generic one-shot event cannot set or erase first invocation")
            if event.get("record_stage")=="prelaunch_policy_metadata" and (
                    possible or event.get("permission_mode")!="ASK" or event.get("one_shot_intent_id")!=p["intent_id"]):
                raise ValueError("Unexpected one-shot permission or scope in policy metadata")
            stage="attempt_metadata_recorded"
        store._attempt_event_locked(con,p["request_id"],event)
        return receipt(cmd,stage)

    return {kind:CommandHandler(apply,authorize,max_params_bytes=1024*1024) if kind==LIVE_CHECKPOINT
            else CommandHandler(apply,authorize) for kind in fields}
