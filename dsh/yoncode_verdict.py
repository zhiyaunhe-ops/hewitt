"""Apply a witnessed YonCode review to its own original, never a report item."""
import json
from pathlib import Path
from uuid import UUID

from idle_review import NOTE, OBJECTIVE, CRITERIA
from receipt_disposition import ACTION, AUTO, STATES, classify, read_label
from recovery_dispatch import _check_binding, _review_attempt, enqueue
from routing import read_live_binding
from runtime import Store, TaskError, packed, text
from supervisor_return_ack import original_return_identity
from yoncode_first import STOP


def require(condition):
    if not condition:
        raise TaskError("YonCode decision lacks current original evidence")


def _result(cp, item):
    receipt = cp["receipt"]
    require(cp["stop_reason"] == "end_turn" and cp["returned"]
            and not any(cp.get(k) for k in ("error", "receipt_error", "receipt_issues", "runtime_stalled"))
            and receipt["assignment_id"] == item["id"] and not receipt.get("receipt_issues")
            and len(receipt["results"]) == 1)
    result = receipt["results"][0]
    require(result["key"] == item["key"] and not result.get("failure_receipt")
            and not result.get("unknown_effects") and not result.get("writesPerformed"))
    return result


def snapshot(store, con, cfg, original):
    """Re-read before committing, including plan, provider, ownership and evidence."""
    from sample_return_wake import owned_return
    from idle_review import backlog_enabled
    from planning import latest_review

    task, ident, gen = (original[k] for k in ("task_id", "item_id", "generation"))
    live = read_live_binding(store, cfg)
    fence = live.get("idle_review_after_seq")
    require(type(fence) is int and fence >= 0 and live.get("resident_terminal_recovery")
            and cfg.get("sample_return_wake") == live.get("sample_return_wake")
            and cfg["project_tag"] in ("SAMPLE", "SAMPLE-Private")
            and ident not in live["sample_return_wake"].get("external_item_ids", ())
            and not owned_return(con, original) and store._p1_claimable(con, ident)
            and (backlog_enabled(live, task) or con.execute(
                "SELECT 1 FROM events WHERE item_id=? AND action='item_added' AND seq>?",
                (ident, fence)).fetchone()))
    item = store.decode(store.row(con, "items", ident))
    require(item["state"] == "needs_verification" and item["kind"] == "manual"
            and item["task_id"] == task and item["attempt"] == gen)
    cp = item["checkpoint"]
    recovery = cp["dsh_recovery"]
    row = con.execute("""SELECT * FROM dsh_recovery_dispatch WHERE id=? AND task_id=? AND item_id=?
            AND state='claimed' AND purpose='verify' AND expected_attempt=? AND generation=?""",
            (recovery["id"], task, ident, gen-1, gen)).fetchone()
    require(row and row["note"] == NOTE and row["objective"] == OBJECTIVE and row["criteria"] == CRITERIA
            and recovery["previous_request_id"] == row["previous_request_id"]
            and recovery["previous_generation"] == gen-1 and recovery["purpose"] == "verify")
    prior = json.loads(row["reviewed_checkpoint"])
    require(con.execute("""SELECT 1 FROM events WHERE item_id=? AND task_id=?
        AND action='yoncode_review_bound' AND json_extract(data,'$.review_id')=?
        AND json_extract(data,'$.source_return.request_id')=?
        AND json_extract(data,'$.source_return.generation')=?""",
        (ident,task,row["id"],row["previous_request_id"],gen-1)).fetchone())
    _check_binding(store, con, cfg, dict(row), dict(item, checkpoint=prior))
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_member_reviews'").fetchone():
        require(not latest_review(con, ident))
    if row["linked_plan"] and (plan := json.loads(row["linked_plan"])):
        require(not con.execute("""SELECT 1 FROM events WHERE task_id=? AND at>=?
            AND action IN ('event_received','plan_revised','input_changed')""",
            (plan["task_id"], row["created_at"])).fetchone())
    require(prior["yoncode_session"] != cp["yoncode_session"])
    attempts = []
    for source, generation, request in ((prior, gen-1, row["previous_request_id"]),
                                        (cp, gen, original["request_id"])):
        require(source["generation"] == generation and source["request_id"] == request)
        attempt = con.execute("""SELECT a.* FROM attempts a JOIN attempt_evidence v
            ON v.item_id=a.item_id AND v.task_id=a.task_id AND v.attempt=a.generation
            AND v.session_id=a.provider_session_id WHERE a.task_id=? AND a.item_id=?
            AND a.generation=? AND a.id=? AND a.provider='yoncode' AND a.finished IS NOT NULL
            AND a.provider_session_id=? AND v.id=? AND v.trace_status='captured' AND v.tool_call_count>0""",
            (task, ident, generation, request, source["yoncode_session"],
             source["attempt_traces"][-1]["evidence_id"])).fetchone()
        require(attempt)
        attempts.append(dict(attempt))
    require(_review_attempt(store, con, item, gen) == attempts[-1])
    return item, prior, attempts


def _contains(value, quote):
    if isinstance(value, str):
        return quote in value
    if isinstance(value, dict):
        return any(_contains(v, quote) for v in value.values())
    return isinstance(value, list) and any(_contains(v, quote) for v in value)


def witnessed(workspace, session, ident, generation, decision):
    """Require a successful evidence tool result, not a reference in the model reply."""
    require(str(UUID(session)) == session)
    project = str(Path(workspace).resolve()).replace(':', '-').replace('\\', '-')
    trace = Path.home()/'.yoncode'/'projects'/project/'transcripts'/f'{session}.jsonl'
    calls = set()
    with trace.open(encoding="utf8") as lines:
        for line in lines:
            row = json.loads(line)
            require(row.get("sessionId") == session)
            for part in (row.get("message") or {}).get("content", []):
                if not isinstance(part, dict) or not part.get("toolUseId"):
                    continue
                call = part["toolUseId"]
                if part.get("type") == "tool_use" and part.get("toolName") in (
                        "mcp__yonclaw_tasks__toolkit", "mcp__yonclaw_tasks__task_call", "mcp"):
                    calls.add(call)
                if part.get("type") != "tool_result" or call not in calls or part.get("isError") is not False:
                    continue
                try:
                    data = json.loads(part["output"])
                except (ValueError, TypeError, KeyError):
                    continue
                if not isinstance(data, dict) or data.get("item_id") != ident:
                    continue
                for rec in data.get("attempts", []):
                    if rec.get("id") != decision["evidence_id"] or rec.get("attempt") != generation:
                        continue
                    for event in rec.get("events", []):
                        if (event.get("toolCallId") == decision["tool_call_id"]
                                and event.get("status") == "completed" and not event.get("error")
                                and any(_contains(event.get(k), decision["quote"])
                                        for k in ("content", "result", "output"))):
                            return True
    return False


def _decision(item, prior, original):
    cp = item["checkpoint"]
    result, first = _result(cp, item), _result(prior, item)
    d = result["decision"]
    require(d["action"] in ("verified", "continue", "wait")
            and d["effects"] in ("none", "reconciled")
            and d["evidence_id"] == prior["attempt_traces"][-1]["evidence_id"]
            and 8 <= len(text(d["quote"], "quote")) <= 240
            and len(text(d["note"], "note")) <= 600 and text(d["tool_call_id"], "tool_call_id"))
    if d["action"] == "wait":
        from review_evidence import valid_dependency
        require(valid_dependency(d["dependency"]) and result["outcome"] == "partial"
                and result.get("reported_outcome") == "partial" and d["effects"] == "none")
    elif d["action"] == "verified":
        require(result["outcome"] == "observed" and first["outcome"] == "observed"
                and not result.get("error") and not result.get("blockers"))
    else:
        require(result["outcome"] == "partial" and result.get("reported_outcome") == "partial"
                and not STOP.search(str(result.get("error"))+" "+str(result.get("next"))))
    decision = dict(d, next=result.get("next"))
    if d["action"] != "verified":
        require(len(text(result["next"], "next")) <= 1000)
    if d["action"] != "wait":
        proof = Store.validate_evidence(result.get("evidence") or result.get("reported_evidence"))
        source = Store.validate_observation(first.get("evidence") or first.get("reported_evidence"))
        require(source["observed"] not in (None, "", [], {}) and
                packed(source["observed"]) == packed(proof["observed"]))
        if d["action"] == "verified":
            require(packed(source["expected"]) == packed(proof["expected"]))
        decision["proof"] = dict(expected=proof["expected"], observed=proof["observed"],
                                 item_id=item["id"], generation=item["attempt"],
                                 request_id=original["request_id"], source=d["evidence_id"]+":"+d["tool_call_id"],
                                 summary=d["note"], original_source=source["source"])
    return decision


def _apply(store, cfg, original, before, decision):
    item, prior, attempts = before
    key, task = item["id"], item["task_id"]
    source = store.get_attempt_evidence(key, item["attempt"]-1, include_events=True, limit=200)
    require(any(rec["id"] == decision["evidence_id"] and event.get("status") == "completed"
                and event.get("kind") in ("tool_call", "tool_call_update")
                and event.get("toolCallId") == decision["tool_call_id"] and not event.get("error")
                and any(_contains(event.get(k), decision["quote"]) for k in ("content", "result", "output"))
                for rec in source["attempts"] for event in rec.get("events", [])))
    for attempt in attempts:
        store._resume_terminal_provider(attempt)
    require(witnessed(cfg["workspace"], item["checkpoint"]["yoncode_session"],
                      key, item["attempt"]-1, decision))
    action = decision["action"]
    note = decision["note"]
    if action == "continue":
        criteria = text(item["payload"]["criteria"], "criteria")
        require("L1.READONLY " not in criteria and "L1.READONLY " not in decision["next"])
        queued = enqueue(store, task, key, item["attempt"], note, cfg=cfg, purpose="continue",
                         expected_request_id=original["request_id"], evidence=decision["proof"],
                         objective="仅限原授权未完成部分，先核最新状态，禁止重放。复核建议：" + decision["next"],
                         criteria=criteria, yoncode_decision=(original, before))
        return queued["id"]
    if action == "verified":
        verification = store.verify_item(key)
        proof = decision["proof"]
        if verification["configured"]:
            require(verification["verified"])
            proof = dict(store.validate_evidence(verification["evidence"]), item_id=key,
                         generation=item["attempt"], request_id=original["request_id"])
    with store.tx() as con:
        require(snapshot(store, con, cfg, original) == before)
        if action == "verified":
            store._assert_validator_current(con, key, verification.get("validator"))
            store._require_managed_verification(con, task, verification)
            store.completed(con, item, proof, effect_verified=True)
            store.event(con, task, key, "resolved", dict(decision="verified", note=note,
                        reviewer="yoncode", source_return=original))
            label = classify(con, original, {}, None)
        else:
            dep = decision["dependency"]
            producer = store.row(con, "items", dep["item_id"])
            # Prevent cross-plane dependency cycles across items.deps, item_waits, and supervisor_flow.
            def _reaches_key(start_id):
                seen = set()
                stack = [start_id]
                while stack:
                    cur = stack.pop()
                    if cur == key:
                        return True
                    if cur in seen:
                        continue
                    seen.add(cur)
                    row_cur = con.execute("SELECT deps FROM items WHERE id=?", (cur,)).fetchone()
                    if row_cur:
                        try:
                            for d in json.loads(row_cur["deps"]):
                                if isinstance(d, str):
                                    stack.append(d)
                        except (TypeError, ValueError):
                            pass
                    w_row = con.execute("SELECT wait_for FROM item_waits WHERE item_id=?", (cur,)).fetchone()
                    if w_row and isinstance(w_row["wait_for"], str) and w_row["wait_for"].startswith("yoncode-followup:"):
                        stack.append(w_row["wait_for"].split(":", 1)[1])
                    f_row = con.execute(
                        "SELECT data FROM events WHERE item_id=? AND action='supervisor_flow' ORDER BY seq DESC LIMIT 1",
                        (cur,),
                    ).fetchone()
                    if f_row:
                        try:
                            fd = json.loads(f_row["data"])
                            fdep = fd.get("dependency") if isinstance(fd, dict) else None
                            if isinstance(fdep, dict) and isinstance(fdep.get("item_id"), str):
                                stack.append(fdep["item_id"])
                        except (TypeError, ValueError):
                            pass
                return False
            require(producer["task_id"] == task and producer["attempt"] == dep["generation"]
                    and producer["id"] != key and producer["state"] in ("running","needs_verification")
                    and producer["id"] not in cfg["sample_return_wake"].get("external_item_ids", ())
                    and not _reaches_key(producer["id"])
                    and not store._is_obsolete(con, producer["id"]))
            wait_for = "yoncode-followup:" + producer["id"]
            blocker = dict(owner=producer["key"], condition=note, dependency=dep,
                           evidence=dict(id=item["checkpoint"]["attempt_traces"][-1]["evidence_id"],
                                         observed=decision["quote"]))
            label = classify(con, original, {}, blocker)
            require(label and label.get("dependency") == dep)
            label.update(next_action=decision["next"])
            store._defer_locked(con, item, item["checkpoint"], dict(
                state="waiting", wake_at=None, wait_for=wait_for, note=note, source_return=original,
                next_action=decision["next"], reviewer="yoncode"))
        require(label and label["state"] == (AUTO if action == "wait" else STATES[0]))
        store.event(con, task, key, ACTION, dict(label, source_return=original, reviewer="yoncode",
                    note=note, witness=decision["evidence_id"]))
    return None


def consume(db, binding, config, candidate, target):
    """Return only a committed and re-read disposition. Otherwise retain normal review."""
    from bridge import inherited_execution_scope, supervisor_route_scope

    if (not binding or not 2 <= candidate.get("generation",0) <= 10 or candidate.get("state") != "needs_verification"
            or any(candidate.get(k) for k in ("technical","waiting_parents","continuation",
                                               "expired_lease","spooled_return","original_id","paused"))
            or type(config.get("idle_review_after_seq")) is not int):
        return None
    cfg = dict(config, _binding_file=str(Path(binding).resolve()))
    store = Store.open_existing(db)
    ident = candidate["item_id"]
    try:
        with store.read_snapshot() as con:
            row = store.row(con, "items", ident)
            if (json.loads(row["checkpoint"]).get("dsh_recovery") or {}).get("note") != NOTE:
                return None
            original = original_return_identity(con, row["task_id"], ident, candidate["generation"])
            require(original and all(original[k] == candidate[k] for k in ("seq", "request_id")))
            scope = supervisor_route_scope(cfg, store, row["task_id"], snapshot=con)
            require(target == "workspace:" + str(Path(scope["workspace"]).resolve())
                    and ident in scope.get("supervisor_item_ids", [ident]))
            scoped = inherited_execution_scope(cfg, scope)
            existing = read_label(con, original)
            if existing:
                return existing[0]
            before = snapshot(store, con, scoped, original)
            decision = _decision(before[0], before[1], original)
        request = _apply(store, scoped, original, before, decision)
    except (ValueError, KeyError, IndexError, TaskError, TypeError, AttributeError, OSError) as error:
        print(f"YonCode decision not applied #{candidate['seq']}: {type(error).__name__}; retain supervisor review",
              flush=True)
        return None
    with store.read_snapshot() as con:
        label = read_label(con, original)
        require(label and label[1].get("queue_request") == request)
        if decision["action"] == "wait":
            require(con.execute("""SELECT 1 FROM item_waits w JOIN items i ON i.id=w.item_id
                WHERE i.id=? AND i.state='waiting' AND w.wait_for=?""",
                (ident, "yoncode-followup:"+decision["dependency"]["item_id"])).fetchone())
        return label[0]


def wake_dependency(db, binding, config, event):
    """Consume only waits created by this reviewer. Other parents keep their owner."""
    from bridge import inherited_execution_scope, supervisor_route_scope
    from planning import latest_review
    from review_evidence import _proof

    if not binding or type(config.get("idle_review_after_seq")) is not int:
        return False
    store = Store.open_existing(db)
    cfg = dict(config, _binding_file=str(Path(binding).resolve()))
    try:
        with store.tx() as con:
            live = read_live_binding(store, cfg)
            require(live.get("sample_return_wake") == config["sample_return_wake"]
                    and live.get("idle_review_after_seq") == config["idle_review_after_seq"])
            producer = store.row(con, "items", event["item_id"])
            task = producer["task_id"]
            require(producer["state"] == "completed" and producer["attempt"] == event["generation"]
                    and not store._is_obsolete(con, producer["id"])
                    and _proof(producer["id"],producer["attempt"],producer["evidence"],producer["key"])
                    and con.execute("""SELECT 1 FROM events WHERE seq=? AND action='completed'
                        AND item_id=? AND task_id=? AND data=?""",
                        (event["seq"],producer["id"],task,producer["evidence"])).fetchone())
            scoped = inherited_execution_scope(cfg, supervisor_route_scope(cfg,store,task,snapshot=con))
            require(not store.row(con,"tasks",task)["paused"])
            for parent in event["waiting_parents"]:
                key, gen = parent["item_id"], parent["generation"]
                item = store.row(con,"items",key)
                require(item["state"] == "waiting" and item["task_id"] == task and item["attempt"] == gen
                        and not item["claim_token"] and not item["lease_until"]
                        and not store._is_obsolete(con,key) and not store._supervision_dispatch_hold(con,item)
                        and key not in live["sample_return_wake"].get("external_item_ids", ())
                        and not con.execute("""SELECT 1 FROM supervisor_handoffs WHERE item_id=?
                            AND generation=? AND state IN ('queued','claimed','unknown','waiting','needs_human')""",
                            (key,gen)).fetchone())
                origin = original_return_identity(con,task,key,gen)
                seq, label = read_label(con,origin)
                dep = label["dependency"]
                require(label.get("reviewer") == "yoncode" and label["state"] == AUTO
                        and dep["item_id"] == producer["id"] and dep["generation"] == producer["attempt"]
                        and config["idle_review_after_seq"] < seq < event["seq"]
                        and con.execute("SELECT 1 FROM item_waits WHERE item_id=? AND wait_for=?",
                                        (key,"yoncode-followup:"+producer["id"])).fetchone())
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                require("dsh_member_reviews" not in tables or not latest_review(con,key))
                cp = json.loads(item["checkpoint"])
                req = dict(con.execute("""SELECT * FROM dsh_recovery_dispatch WHERE id=? AND item_id=?
                    AND task_id=? AND state='claimed' AND generation=?""",
                    (cp["dsh_recovery"]["id"],key,task,gen)).fetchone())
                _check_binding(store,con,scoped,req,dict(item,checkpoint=req["reviewed_checkpoint"]))
                if req["linked_plan"] and (plan := json.loads(req["linked_plan"])):
                    require(not con.execute("""SELECT 1 FROM events WHERE task_id=? AND seq>?
                        AND action IN ('event_received','input_changed','plan_revised')""",
                        (plan["task_id"],seq)).fetchone())
                note = f"前置 #{event['seq']} 已核；仅按原授权续作，不重放。"+label["next_action"]
                store._wake_locked(con,key,note)
                require(store.row(con,"items",key)["state"] == "pending"
                        and not con.execute("SELECT 1 FROM item_waits WHERE item_id=?", (key,)).fetchone())
        return True
    except (ValueError, KeyError, TypeError, AttributeError, TaskError, OSError):
        return False
