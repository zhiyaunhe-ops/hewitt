"""Host-side receipt disposition. Recording an outcome never dispatches work."""
import json

AUTO = "待自动接续"
HUMAN = "需要人协助"
LEGACY_HOLD = "明确阻塞"
STATES = ("验收通过", "已排原单续作", "已排只读核验", AUTO, HUMAN)
ACTION = "receipt_disposition_recorded"


def read_label(con, original):
    row = con.execute("""SELECT seq,data FROM events WHERE task_id=? AND item_id=? AND action=?
        AND json_extract(data,'$.source_return.seq')=? ORDER BY seq DESC LIMIT 1""",
        (original["task_id"],original["item_id"],ACTION,original["seq"])).fetchone()
    if row:
        data = json.loads(row[1])
        if data["source_return"] != original:
            return None
        if data["state"] == LEGACY_HOLD:
            # Old receipts merged two responsibilities. Recover the original
            # signed decision, never infer a human request from the wording.
            decision = con.execute("""SELECT data FROM events
                WHERE task_id=? AND item_id=? AND seq=? AND action='supervision_decided'""",
                (original["task_id"], original["item_id"], data.get("decision_seq"))).fetchone()
            prior = json.loads(decision[0]) if decision else {}
            human = (prior.get("source_return") == original and
                     prior.get("disposition") == "need_human_action")
            data["state"] = HUMAN if human else AUTO
        if data["state"] in STATES:
            return row[0], data
    return None


def direct_verification(con, original):
    """The ordinary review endpoint commits completed + resolved, without a supervisor job."""
    from runtime import Store, TaskError
    from supervisor_return_ack import original_return_identity
    task, item, generation = (original[k] for k in ("task_id", "item_id", "generation"))
    row = con.execute("""SELECT r.seq, i.evidence FROM items i
        JOIN events c ON c.task_id=i.task_id AND c.item_id=i.id AND c.action='completed' AND c.data=i.evidence
        JOIN events r ON r.task_id=i.task_id AND r.item_id=i.id AND r.action='resolved' AND r.seq>c.seq
        WHERE i.task_id=? AND i.id=? AND i.attempt=? AND i.state='completed' AND c.seq>?
          AND json_extract(r.data,'$.decision')='verified'
          AND json_type(r.data,'$.supervisor_handoff_id') IS NULL
        ORDER BY r.seq DESC LIMIT 1""", (task,item,generation,original["seq"])).fetchone()
    if not row or original_return_identity(con, task, item, generation) != original:
        return None
    try:
        evidence = Store.validate_evidence(json.loads(row[1]))
    except (TaskError, ValueError):
        return None
    if (type(evidence.get("generation")) is int and
            all(evidence.get(k) == original[k] for k in ("item_id", "generation", "request_id"))):
        return {"state": STATES[0], "decision_seq": row[0]}
    return None


def classify(con, o, decision, reviewed_blocker):
    task,item,gen,seq,req = (o[k] for k in ("task_id","item_id","generation","seq","request_id"))
    source = con.execute("""SELECT e.at FROM events e JOIN attempts a ON a.id=?
        AND a.task_id=e.task_id AND a.item_id=e.item_id AND a.generation=?
        WHERE e.seq=? AND e.task_id=? AND e.item_id=?""",(req,gen,seq,task,item)).fetchone()
    if not source:
        return None
    queued = con.execute("""SELECT id,purpose FROM dsh_recovery_dispatch WHERE task_id=? AND item_id=?
        AND expected_attempt=? AND previous_request_id=? AND created_at>=? AND state IN ('queued','claimed')
        AND purpose IN ('verify','continue')""",(task,item,gen,req,source[0])).fetchone()
    if queued:
        return {"state": STATES[2 if queued[1]=="verify" else 1], "queue_request":queued[0]}
    verified = direct_verification(con, o)
    if verified:
        return verified
    if decision.get("decision_seq"):
        row=con.execute("SELECT data FROM events WHERE seq=? AND task_id=? AND item_id=? AND action='supervision_decided'",
                        (decision["decision_seq"],task,item)).fetchone()
        d=json.loads(row[0]) if row else {}
        if d.get("source_return")==o and d.get("generation")==gen and decision["decision_seq"]>seq:
            if d["disposition"]=="completed":
                return {"state":STATES[0],"decision_seq":decision["decision_seq"]}
            details=d.get("details") or {}
            # Ordinary retry returns the original to the existing dispatch queue.
            # It never creates a dsh_recovery_dispatch row. Match the atomic
            # transition, not today's item state (it may already be running).
            # Admission may still need help (e.g. a missing route) after
            # resolve. The receipt describes queuing, not worker admission.
            if d["disposition"] in ("executable","need_help") and details.get("action")=="retry":
                result = details.get("result")
                saved = result.get("item") if isinstance(result, dict) else None
                if (isinstance(saved,dict) and saved.get("id")==item and saved.get("task_id")==task and
                        saved.get("attempt")==gen and saved.get("state")=="pending" and
                        con.execute("""SELECT 1 FROM events r JOIN events a
                            ON a.task_id=r.task_id AND a.item_id=r.item_id AND a.seq<r.seq
                            WHERE r.task_id=? AND r.item_id=? AND a.seq>? AND r.seq<?
                            AND r.action='resolved' AND a.action='supervisor_decision_applied'
                            AND json_extract(r.data,'$.decision')='retry' AND json_extract(a.data,'$.action')='retry'
                            AND json_extract(r.data,'$.supervisor_handoff_id')=json_extract(a.data,'$.handoff_id')
                            AND json_extract(a.data,'$.handoff_id')=?""",
                            (task,item,seq,decision["decision_seq"],d.get("handoff_id"))).fetchone()):
                    return {"state":STATES[1],"decision_seq":decision["decision_seq"]}
            owner=details.get("next_owner")
            condition=details.get("prerequisite")
            held_readback = (details.get("workspace_verdict")=="not_completed"
                             and details.get("retry_held")=="prior_effect_readback_mismatch"
                             and details.get("previous_request_id")==req
                             and details.get("ready_to_retry") is False and d.get("retry_at"))
            if d["disposition"] == "need_human_action":
                # finish_supervision has already validated the evidence,
                # attempted checks, specific action and resumption plan.
                return {"state": HUMAN, "owner": owner or "原单决策人",
                        "condition": details["human_action"], "resume_plan": details["resume_plan"],
                        "decision_seq": decision["decision_seq"]}
            if d["disposition"] == "need_help" and owner and condition and (details.get("wait_for") or held_readback):
                return {"state": AUTO, "owner": owner, "condition": condition,
                        "next_action": details["next_action"], "decision_seq": decision["decision_seq"]}
    if reviewed_blocker:
        from supervisor_return_ack import original_return_identity
        if original_return_identity(con, task, item, gen) != o:
            return None
        # Recheck ownership and the exact evidence inside the receipt transaction.
        row = con.execute("""SELECT 1 FROM items i JOIN tasks t ON t.id=i.task_id
            JOIN attempts a ON a.item_id=i.id AND a.generation=i.attempt
            JOIN attempt_evidence v ON v.item_id=i.id AND v.task_id=t.id
                AND v.attempt=i.attempt AND v.session_id=a.provider_session_id
            WHERE t.id=? AND i.id=? AND a.id=? AND v.id=? AND t.paused=0
              AND v.trace_status='captured' AND v.tool_call_count>0
              AND i.state IN ('needs_verification','blocked','investigating')
              AND i.claim_token IS NULL AND i.lease_until IS NULL
              AND NOT EXISTS (SELECT 1 FROM item_versions WHERE item_id=i.id
                                AND (obsolete OR superseded_by IS NOT NULL))
              AND NOT EXISTS (SELECT 1 FROM supervisor_handoffs h
                  WHERE h.item_id=i.id AND h.generation=i.attempt
                    AND h.state IN ('queued','claimed','unknown','needs_human','waiting'))
              AND NOT EXISTS (SELECT 1 FROM events e WHERE e.item_id=i.id
                  AND e.seq>? AND e.action='supervision_decided')""",
            (task, item, req, reviewed_blocker["evidence"]["id"], seq)).fetchone()
        if row:
            label = {"state": AUTO, "owner": reviewed_blocker["owner"],
                     "condition": reviewed_blocker["condition"], "evidence": reviewed_blocker["evidence"]}
            dependency = reviewed_blocker.get("dependency")
            if dependency is not None:
                from review_evidence import valid_dependency
                if (not valid_dependency(dependency) or dependency['item_id'] == item
                        or not con.execute("""SELECT 1 FROM items p JOIN items i ON i.task_id=p.task_id
                                WHERE p.id=? AND p.attempt=? AND i.id=? AND i.task_id=?
                                AND p.state<>'superseded'
                                AND (p.state<>'completed' OR EXISTS (
                                    SELECT 1 FROM events proof WHERE proof.item_id=p.id AND proof.task_id=p.task_id
                                    AND proof.action='completed' AND proof.seq>? AND proof.data=p.evidence))
                                AND json_extract(p.payload,'$.environment') IS json_extract(i.payload,'$.environment')
                                AND json_extract(p.payload,'$.product_version') IS json_extract(i.payload,'$.product_version')""",
                                (dependency['item_id'], dependency['generation'], item, task, seq)).fetchone()):
                    return None
                label["dependency"] = dependency
            return label
    return None


def record_and_read(store, original, decision, *, reviewed_blocker=None, expected_state=None):
    with store.read_snapshot() as con:
        existing=read_label(con,original)
        if existing or not classify(con,original,decision,reviewed_blocker):
            return existing
    with store.tx() as con:
        if not read_label(con,original):
            label=classify(con,original,decision,reviewed_blocker)
            if label and (expected_state is None or expected_state == label["state"]):
                store.event(con,original["task_id"],original["item_id"],ACTION,{"source_return":original,**label})
    with store.read_snapshot() as con:
        return read_label(con,original)
