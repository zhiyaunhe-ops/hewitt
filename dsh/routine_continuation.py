"""One conditional step from a previously authorized original review.

The reviewer fixes the condition and action before the read-only turn. The
worker can supply observations, never the objective, approval or next branch.
"""
import json
from pathlib import Path
from uuid import UUID

from runtime import Store, TaskError, packed


PREFIX = "L1.READONLY "


def instruction(criteria):
    """An ordinary prose criterion, partial directive or nested chain is not a grant."""
    if not isinstance(criteria, str):
        return None
    first, sep, last = criteria.strip().rpartition("\n")
    if not sep or not first.strip() or not last.startswith(PREFIX) or PREFIX in first:
        return None
    try:
        contract = json.loads(last[len(PREFIX):])
    except ValueError:
        return None
    if not isinstance(contract, dict) or set(contract) != {"when", "objective", "criteria"}:
        return None
    for k in ("objective", "criteria"):
        if not isinstance(contract[k], str) or not contract[k].strip() or PREFIX in contract[k]:
            return None
    condition = contract["when"]
    if (not isinstance(condition, dict) or condition.get("ready") is not True
            or type(condition.get("writes")) is not int or condition["writes"] != 0
            or not all(isinstance(condition.get(k), str) and condition[k].strip()
                       for k in ("target", "version"))):
        return None
    return contract


def preflight_criteria(criteria):
    contract = instruction(criteria)
    if not contract:
        return criteria
    return (criteria.rpartition("\n")[0] +
            "\nThis turn is ONLY a read-only check. Do not implement the next action. "
            "In the final browser_run return the measured fields as a compact result object. "
            "Use actual target and version strings, ready (boolean), writes (integer) and any "
            "other specified fields. Never echo expected values as measurements. Only if they "
            "match, return one observed result with evidence.source equal to that executionId, "
            "evidence.observed equal to the actual object, and evidence.expected equal to: "
            + packed(contract["when"]) + ". Otherwise return partial with the difference.")


def native_match(workspace, session, execution, observed):
    """The adapter summary truncates nested results. Match the native result, not prose."""
    if str(UUID(session)) != session or str(UUID(execution)) != execution:
        return False
    project = str(Path(workspace).resolve()).replace(':', '-').replace('\\', '-')
    path = Path.home()/'.yoncode'/'projects'/project/'transcripts'/f'{session}.jsonl'
    tools = set()
    matches = 0
    with path.open(encoding='utf-8') as lines:
        for line in lines:
            row = json.loads(line)
            if row.get("sessionId") != session:
                return False
            for part in (row.get("message") or {}).get("content", []) or []:
                if not isinstance(part, dict) or not part.get("toolUseId"):
                    continue
                call = part["toolUseId"]
                if part.get("type") == "tool_use" and part.get("toolName") == "mcp__browser-ai__browser_run":
                    tools.add(call)
                if part.get("type") != "tool_result" or call not in tools or part.get("isError") is not False:
                    continue
                data = json.loads(part["output"]).get("data") or {}
                if data.get("executionId") == execution:
                    if data.get("state") != "succeeded" or packed(data.get("result")) != packed(observed):
                        return False
                    matches += 1
    return matches == 1


def observed(checkpoint, original, key, contract):
    """Match only a clean, single-delivery readback, never a 'partial' or a suggestion."""
    cp = checkpoint
    if (cp.get("generation") != original["generation"] or cp.get("request_id") != original["request_id"]
            or cp.get("stop_reason") != "end_turn" or not cp.get("returned")
            or any(cp.get(k) for k in ("receipt_error", "error", "receipt_issues", "runtime_stalled",
                                       "reuse_only", "progress_diagnostic", "one_shot"))
            or (cp.get("progress_observation") or {}).get("repeat_episodes")):
        return None
    receipt = cp.get("receipt")
    if (not isinstance(receipt, dict) or receipt.get("format") != "toolkit.return.v1"
            or receipt.get("assignment_id") != original["item_id"] or receipt.get("receipt_issues")
            or not isinstance(receipt.get("results"), list) or len(receipt["results"]) != 1):
        return None
    result = receipt["results"][0]
    if (not isinstance(result, dict) or result.get("key") != key or result.get("outcome") != "observed"
            or any(result.get(k) for k in ("error", "failure_receipt", "reported_outcome",
                                           "blockers", "writesPerformed", "unknown_effects"))):
        return None
    for obj in (receipt, result):
        handoff = obj.get("handoff") or {}
        if not isinstance(handoff, dict) or handoff.get("blockers") or handoff.get("questions"):
            return None
    proof = Store.validate_evidence(result.get("evidence"))
    if packed(proof["observed"]) != packed(contract["when"]):
        return None
    return proof


def decision(store, con, cfg, original):
    """Run in a snapshot for selection, then again in the actual enqueue transaction."""
    from sample_return_wake import owned_return
    from planning import latest_review
    from recovery_dispatch import _linked_plan, _revisions
    from routing import read_live_binding
    from one_shot import execution_permission

    task, item, gen = (original[k] for k in ("task_id", "item_id", "generation"))
    prior = con.execute("""SELECT * FROM dsh_recovery_dispatch
        WHERE task_id=? AND item_id=? AND expected_attempt=? AND generation=?
          AND purpose='continue' AND state='claimed'""", (task, item, gen-1, gen)).fetchone()
    contract = instruction(prior["criteria"]) if prior else None
    if not contract:
        return None
    route = cfg["sample_return_wake"]
    live = read_live_binding(store, cfg)
    if (live.get("sample_return_wake") != route or not live.get("resident_terminal_recovery")
            or route["target_id"] != "workspace:" + str(Path(cfg["workspace"]).resolve())
            or item in route.get("external_item_ids", ()) or cfg.get("queue") != task
            or cfg.get("project_tag") not in ("SAMPLE", "SAMPLE-Private")
            or prior["project_tag"] != cfg.get("project_tag") or prior["workspace"] != str(Path(cfg["workspace"]).resolve())
            or prior["permission_mode"] != execution_permission(cfg)
            or _revisions(con, task) != (prior["goal_revision"], prior["plan_revision"])
            or _linked_plan(con, item) != json.loads(prior["linked_plan"])
            or owned_return(con, original) or not store._original_step_available(con, item)):
        return None
    record = store.row(con, "items", item)
    if (record["state"] != "needs_verification" or record["kind"] != "manual"
            or json.loads(record["payload"]).get("non_delivery_followup")
            or store._is_obsolete(con, item)):
        return None
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "dsh_member_reviews" in tables and latest_review(con, item):
        return None
    if "dsh_item_plans" in tables and con.execute("""SELECT 1 FROM events
            WHERE task_id=(SELECT plan_id FROM dsh_item_plans WHERE item_id=?) AND seq>?
              AND action IN ('event_received','plan_revised','input_changed') LIMIT 1""",
            (item, original["seq"])).fetchone():
        return None
    cp = json.loads(record["checkpoint"])
    recovery = cp.get("dsh_recovery") or {}
    if (recovery.get("id") != prior["id"] or recovery.get("previous_generation") != gen-1
            or recovery.get("previous_request_id") != prior["previous_request_id"]
            or recovery.get("criteria") != prior["criteria"] or recovery.get("objective") != prior["objective"]
            or recovery.get("purpose") != "continue" or contract["objective"] == prior["objective"]):
        return None
    authorization = Store.validate_evidence(json.loads(prior["evidence"]))
    if (authorization.get("item_id") != item or authorization.get("generation") != gen-1
            or authorization.get("request_id") != prior["previous_request_id"]):
        return None
    proof = observed(cp, original, record["key"], contract)
    if not proof:
        return None
    trace = con.execute("""SELECT e.id FROM attempts a JOIN attempt_evidence e
        ON e.task_id=a.task_id AND e.item_id=a.item_id AND e.attempt=a.generation
          AND e.session_id=a.provider_session_id
        WHERE a.task_id=? AND a.item_id=? AND a.id=? AND a.generation=?
          AND a.provider='yoncode' AND a.finished IS NOT NULL AND a.provider_session_id=?
          AND json_extract(a.detail,'$.status')='finished' AND json_extract(a.detail,'$.returncode')=0
          AND e.trace_status='captured' AND e.tool_call_count>0 AND e.error_count=0
          AND e.id=json_extract(?, '$.attempt_traces[#-1].evidence_id')""",
        (task,item,original["request_id"],gen,cp.get("yoncode_session"),record["checkpoint"])).fetchone()
    if not trace:
        return None
    return dict(objective=contract["objective"], criteria=contract["criteria"],
                evidence=dict(item_id=item, generation=gen, request_id=original["request_id"],
                              expected=contract["when"], observed=proof["observed"],
                              source=f"review:{prior['id']} / evidence:{trace[0]} / execution:{proof['source']}",
                              summary="Original read-only precondition matched the authorized next step."))


def route_one(db, binding, config, item, target):
    """Return a queue receipt only after the ordinary dispatcher commits the intent."""
    from bridge import inherited_execution_scope, supervisor_route_scope
    from recovery_dispatch import enqueue
    from receipt_disposition import record_and_read
    from supervisor_return_ack import original_return_identity
    if (not binding or item.get("state") != "needs_verification" or item.get("paused")
            or item.get("generation", 0) < 2 or not item.get("request_id")
            or any(item.get(k) for k in ("expired_lease", "waiting_parents", "continuation",
                                        "technical", "original_id", "spooled_return"))):
        return None
    cfg = dict(config, _binding_file=str(Path(binding).resolve()))
    store = Store.open_existing(db)
    try:
        with store.read_snapshot() as con:
            row = con.execute("""SELECT task_id FROM dsh_recovery_dispatch
                WHERE item_id=? AND generation=? AND state='claimed' AND purpose='continue'
                  AND instr(criteria,?)>0""", (item["item_id"],item["generation"],PREFIX)).fetchone()
            if not row:
                return None
            original = original_return_identity(con, row[0], item["item_id"], item["generation"])
            if not original or any(original[k] != item[k] for k in ("seq","request_id")):
                return None
            scope = supervisor_route_scope(cfg, store, row[0], snapshot=con)
            if (item["item_id"] not in scope.get("supervisor_item_ids", [item["item_id"]])
                    or cfg["sample_return_wake"]["target_id"] != target):
                return None
            scoped = inherited_execution_scope(cfg, scope)
            proposal = decision(store, con, scoped, original)
            if not proposal:
                return None
            cp = json.loads(store.row(con, "items", item["item_id"])["checkpoint"])
        proof = cp["receipt"]["results"][0]["evidence"]
        if not native_match(scoped["workspace"], cp["yoncode_session"], proof["source"], proof["observed"]):
            return None
        queued = enqueue(store, row[0], original["item_id"], original["generation"],
                         f"L1 #{original['seq']} 已核定前置，执行原监督预定的下一步。",
                         cfg=scoped, purpose="continue", expected_request_id=original["request_id"],
                         routine_original=original, **proposal)
    except (TaskError, ValueError, OSError, KeyError, TypeError, AttributeError):
        return None
    label = record_and_read(store, original, {})
    if not label or label[1].get("queue_request") != queued["id"]:
        raise TaskError("L1 queue receipt did not match the committed original")
    return queued["id"]
