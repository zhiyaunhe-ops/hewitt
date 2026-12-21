"""First transaction-safe native terminal observation command for the DSH owner.

This handler records review evidence, never a completed business delivery.
Exact exit capacity reconciliation remains exclusively with provider_capacity.
The command executor commits this transition and its idempotence receipt
together. No file access, second transaction, or business API call here.
"""
import hmac
import json
import time

COMMAND_KIND = "yoncode-terminal-review-v1"
ONE_SHOT_KIND = "yoncode-one-shot-terminal-review-v1"
AUTHORITY_SCOPE = "local-dsh-terminal-recovery-v1"
AUTHORITY_PRINCIPAL = "hewitt-existing-dsh-owner"


def _route_matches(store, con, queue, routes):
    row = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (queue,)).fetchone()
    route = json.loads(row["scope"]) if row else {}
    expected = routes.get(queue)
    return bool(expected and route.get("queue") == queue
                and (route.get("workspace"), route.get("project_tag")) == expected
                and store._classification(con, queue)["project_tag"] == expected[1])


def one_shot_route(store, con, record, routes):
    """Resolve only a native admitted one-shot; this never grants an original broadly.

    A claimed intent belongs to an owning DSH queue even when its original
    business task is elsewhere. The immutable request, provenance and native
    intent must bind the *same* queue, original and generation.
    """
    from receipt_spool import claim_digest
    if not isinstance(record, dict):
        return False, None
    exact = (record.get("request_id"), record.get("task_id"), record.get("item_id"), record.get("generation"))
    row = con.execute("""SELECT a.detail,a.claim_token,i.worker,i.attempt AS current_attempt,i.key,
                              p.route AS admitted_route
        FROM attempts a JOIN items i ON i.id=a.item_id AND i.task_id=a.task_id
        LEFT JOIN provider_managed_prelaunch p ON p.item_id=a.item_id AND p.generation=a.generation
                                               AND p.claim_token=a.claim_token
        WHERE a.id=? AND a.task_id=? AND a.item_id=? AND a.generation=? AND a.provider='yoncode'""",
        exact).fetchone()
    if not row:
        return False, None
    detail = json.loads(row["detail"])
    intent_id = detail.get("one_shot_intent_id")
    if not intent_id and row["admitted_route"] != "one_shot":
        return False, None
    if (not isinstance(intent_id, str) or row["admitted_route"] != "one_shot"
            or row["worker"] != "DSH / YonCode one-shot" or row["current_attempt"] != exact[3]
            or detail.get("recovery_request_id") or record.get("delivery_keys") != [row["key"]]
            or not isinstance(record.get("claim_digest"), str)
            or not row["claim_token"] or not hmac.compare_digest(
                claim_digest(row["claim_token"]), record.get("claim_digest", ""))):
        return True, None
    intent = con.execute("""SELECT queue_id,workspace,project_tag,permission_mode FROM provider_intents
            WHERE id=? AND task_id=? AND item_id=? AND claimed_generation=? AND expected_generation=?
            AND provider='yoncode' AND state='claimed'""",
            (intent_id, exact[1], exact[2], exact[3], exact[3] - 1)).fetchone()
    if (not intent or routes.get(intent["queue_id"]) != (intent["workspace"], intent["project_tag"])
            or intent["permission_mode"] != detail.get("permission_mode")
            or store._classification(con, exact[1])["project_tag"] != intent["project_tag"]
            or not _route_matches(store, con, intent["queue_id"], routes)):
        return True, None
    return True, intent["queue_id"]


def build_handler(store, *, routes=None, one_shot=False):
    from receipt_spool import MAX_BYTES, artifact_digest, claim_digest, validate
    from ledger_commands import CommandHandler
    from provider_capacity import _sticky_identity
    from runtime import TaskError, packed

    def authorize(con, authority, command):
        if (authority.principal != AUTHORITY_PRINCIPAL or authority.scope != AUTHORITY_SCOPE
                or command.kind != (ONE_SHOT_KIND if one_shot else COMMAND_KIND)
                or command.task_id not in authority.task_ids):
            return False
        if one_shot:
            # The generic task fence binds only the already allowed owning
            # queue. Its handler explicitly rechecks the inner original.
            return (command.item_id is None and command.request_id is None
                    and command.expected_generation is None and routes is not None
                    and one_shot_route(store, con, command.params.get("observation"), routes)
                        == (True, command.task_id))
        if routes is not None:
            if not _route_matches(store, con, command.task_id, routes):
                return False
        return True

    def apply(con, authority, command):
        try:
            record = validate(command.params["observation"],
                              expected_request=None if one_shot else command.request_id)
        except (KeyError, ValueError, TypeError, RecursionError) as exc:
            raise TaskError("Invalid native terminal observation") from exc
        if (set(command.params) != {"observation"}
                or record["event_id"] != command.operation_id
                or not one_shot and (record["task_id"], record["item_id"], record["generation"])
                    != (command.task_id, command.item_id, command.expected_generation)):
            raise TaskError("Invalid native terminal command identity")
        task_id, item_id, request_id, generation = (record[k] for k in ("task_id","item_id","request_id","generation"))
        old = con.execute("SELECT * FROM attempts WHERE id=?", (request_id,)).fetchone()
        if (old is None or old["task_id"] != task_id or old["item_id"] != item_id
                or old["generation"] != generation or old["provider"] != "yoncode"
                or not old["claim_token"] or not hmac.compare_digest(
                    claim_digest(old["claim_token"]), record["claim_digest"])):
            raise TaskError("Native terminal observation has no exact admitted attempt")
        detail = json.loads(old["detail"])
        sticky = _sticky_identity(con, old)
        if (old["provider_session_id"] != record["session_id"]
                or detail.get("provider_session_id") != record["session_id"]
                or detail.get("request_id") != request_id
                or detail.get("item_id") != item_id
                or detail.get("generation") != generation
                or detail.get("provider") != "yoncode" or detail.get("provider_invoked") is not True
                or detail.get("launch_stage") != "invoke_committed"
                or detail.get("terminal_receipt_scope") != record["delivery_keys"]
                or detail.get("process_id") != record["process_id"]
                or detail.get("process_identity") != record["process_identity"]
                or not sticky or sticky["conflict"] or not sticky["invocation_possible"]
                or sticky["session_id"] != record["session_id"]
                or sticky["process_id"] != record["process_id"]
                or sticky["process_identity"] != record["process_identity"]
                or record["observed_at"] < old["started"]):
            raise TaskError("Native terminal observation does not match invocation and session fences")
        receipt = record["receipt"]
        native = store.row(con, "items", item_id)
        admitted_route = con.execute("""SELECT route FROM provider_managed_prelaunch
            WHERE item_id=? AND generation=? AND claim_token=?""",
            (item_id, generation, old["claim_token"])).fetchone()
        is_native_one_shot = bool(admitted_route and admitted_route["route"] == "one_shot")
        current = json.loads(native["checkpoint"])
        common = {"request_id": request_id, "generation": generation,
                  "event_id": command.operation_id, "artifact_sha256": artifact_digest(record)}
        if native["attempt"] == old["generation"] and current.get("terminal_return_event_id") == command.operation_id:
            return {"disposition": "recorded", **common}
        if (native["attempt"] == old["generation"] and current.get("request_id") == request_id
                and current.get("receipt") == receipt and native["state"] != "running"):
            # Existing compatibility return landed before the spool was read.
            return {"disposition": "recorded", **common}

        # Uncertain/lost ownership is not released. A stale observation can be
        # audited against its original attempt, but cannot change current work.
        reason = None
        if native["attempt"] != old["generation"] or native["state"] != "running":
            reason = "no_current_claim"
        elif native["claim_token"] != old["claim_token"] or not native["lease_until"] or native["lease_until"] <= time.time():
            reason = "stale_claim"
        elif old["status"] not in ("running", "unknown") or current.get("request_id") != request_id:
            reason = "different_return_boundary"
        elif one_shot and store._is_obsolete(con, item_id):
            reason = "superseded_one_shot_original"
        elif (detail.get("status") == "failed" or (detail.get("status") == "finished"
                and detail.get("returncode") != record["returncode"])):
            reason = "conflicting_exit_observations"
        elif record["returncode"] != 0 or not record["process_identity"]:
            reason = "exit_not_proven_successful"
        elif (receipt.get("format") != "toolkit.return.v1"
                or any(result["outcome"] != "observed" or "failure_receipt" in result
                       for result in receipt["results"])
                or ((detail.get("one_shot_intent_id") or is_native_one_shot) and not one_shot)
                or detail.get("recovery_request_id")
                or json.loads(native["payload"]).get("non_delivery_followup")):
            # Legacy specialized flowback/failure handlers need their own typed
            # transaction-aware commands and are not silently replayed here.
            reason = "specialized_receipt_needs_review"
        elif current.get("receipt") not in (None, receipt):
            reason = "conflicting_native_receipt"
        if reason:
            store.event(con, task_id, item_id, "terminal_return_review_required",
                        {**common, "reason": reason})
            return {"disposition": "review", **common, "reason": reason}

        try:
            store.owned(con, item_id, old["claim_token"])
        except TaskError:
            store.event(con, task_id, item_id, "terminal_return_review_required",
                        {**common, "reason": "ownership_fence"})
            return {"disposition": "review", **common, "reason": "ownership_fence"}
        updated = {**current, "receipt": receipt, "returned": record["observed_at"],
                   "yoncode_session": record["session_id"], "stop_reason": record["stop_reason"],
                   "terminal_return_event_id": command.operation_id}
        updated.pop("receipt_error", None)
        con.execute("UPDATE items SET state='needs_verification',checkpoint=?,claim_token=NULL,"
                    "lease_until=NULL WHERE id=?", (packed(updated), item_id))
        store._mark_checkpoint(con, task_id)
        # A small native event, no model prose, credentials, or checkpoint echo.
        store.event(con, task_id, item_id, "outcome_unknown",
                    {**common, "note": "YonCode returned; inspect its original evidence before accepting."})
        return {"disposition": "recorded", **common}

    # Only this in-process local receipt handler may exceed the small
    # generic command budget; the full envelope remains tightly bounded.
    options = ({"max_params_bytes": MAX_BYTES + 1024}
               if "max_params_bytes" in CommandHandler.__dataclass_fields__ else {})
    return CommandHandler(apply=apply, authorize=authorize, **options)
