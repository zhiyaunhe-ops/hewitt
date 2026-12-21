"""Reconcile interrupted originals independently of notifications and receipt cursors."""
from collections import defaultdict
import json
from pathlib import Path

from runtime import Store, TaskError

NOTE = "Interrupted original: verify the actual outcome once; never replay the interrupted operation."
OBJECTIVE = ("仅只读核对原单。上轮可能在启动前因内存不足退出，或在执行中租约到期。"
             "核对原请求、最近一次实际执行和现存证据；上代检查点不代表本代已经执行。"
             "不得重复写入、提交、审批、改配置、改身份或代签。")
CRITERIA = ("对照原验收条件，逐项说明已证实的实际状态和未确定的影响，附工具证据。"
            "证据不足时明确还缺什么、责任人和可恢复条件；不能因进程退出而报验收通过。")


def inventory(con, cfg, only=None):
    """The outstanding set is the live ledger, not a list of delivered messages."""
    from sample_return_wake import cohort_roots
    from workbench_projects import delivery_plan_parents

    route = cfg["sample_return_wake"]
    excluded = set(route.get("external_item_ids", ()))
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if route.get("cohort"):
        excluded.update(cohort_roots(con, route["cohort"], "dsh_item_plans" in tables))
    queues = [q for q in cfg["idle_review_queues"] if not delivery_plan_parents(con, q)]
    rows = con.execute("""
        SELECT i.id,i.task_id,i.attempt,i.key,i.payload,i.checkpoint,i.claim_token,i.lease_until,
               a.id request,a.provider,a.started,a.finished,a.detail,s.state slot,d.state dispatch,
               prev.note prior_note,prev.id prior_id,p.max_retries,p.recovery_count,
               (SELECT h.state FROM supervisor_handoffs h WHERE h.item_id=i.id AND h.generation=i.attempt
                AND h.state IN ('claimed','queued','waiting','unknown','needs_human','resolved')
                ORDER BY h.updated DESC LIMIT 1) owner
        FROM items i JOIN tasks t ON t.id=i.task_id
        JOIN task_classification c ON c.task_id=t.id
        LEFT JOIN item_versions v ON v.item_id=i.id
        LEFT JOIN attempts a ON a.item_id=i.id AND a.generation=i.attempt AND a.task_id=i.task_id
        LEFT JOIN provider_slots s ON s.request_id=a.id AND s.item_id=i.id
            AND s.generation=i.attempt AND s.claim_token=a.claim_token
        LEFT JOIN dsh_recovery_dispatch d ON d.item_id=i.id AND d.expected_attempt=i.attempt
        LEFT JOIN dsh_recovery_dispatch prev ON prev.item_id=i.id AND prev.generation=i.attempt
            AND prev.state='claimed'
        LEFT JOIN item_recovery p ON p.item_id=i.id
        WHERE i.task_id IN (SELECT value FROM json_each(?)) AND (? IS NULL OR i.id=?)
          AND t.paused=0 AND c.project_tag IN ('SAMPLE','SAMPLE-Private') AND c.for_fun=0
          AND i.state='needs_verification' AND i.kind='manual'
          AND coalesce(v.obsolete,0)=0 AND v.superseded_by IS NULL
        ORDER BY a.finished,i.id""", (json.dumps(queues), only, only)).fetchall()
    by_id = {row["id"]: row for row in rows if interruption(row) in ("memory", "interrupted", "receipt")}
    facts = defaultdict(set)
    returns = {}
    if by_id:
        for event in con.execute("""
                SELECT item_id,seq,at,action,json_extract(data,'$.source_return.generation') generation
                FROM events WHERE item_id IN (SELECT value FROM json_each(?))
                  AND action IN ('lease_expired','outcome_unknown','terminal_return_review_required',
                                 'receipt_disposition_recorded','supervision_decided','resolved',
                                 'dsh_memory_retry_exhausted')""", (json.dumps(list(by_id)),)):
            row = by_id[event["item_id"]]
            if event["at"] >= row["started"] and event["generation"] in (None,row["attempt"]):
                facts[row["id"]].add(event["action"])
                if event["action"] == "outcome_unknown":
                    returns[row["id"]] = max(returns.get(row["id"],0), event["seq"])
    for row in rows:
        if row["id"] in excluded:
            continue
        payload = json.loads(row["payload"])
        if row["key"].startswith("sample-review-") or any(payload.get(k) for k in (
                "track_only","intake","parent_item_id","non_delivery_followup","related_original_item_id","source_task")):
            continue
        yield dict(row, facts=facts[row["id"]], return_seq=returns.get(row["id"]))


def interruption(row):
    from ledger_normal_attempt import MEMORY_ADMISSION_DEFERRED

    if row["dispatch"] or row["owner"]:
        return "dispatch:" + row["dispatch"] if row["dispatch"] else "supervisor:" + row["owner"]
    if row["claim_token"] or row["lease_until"] is not None or row["slot"] != "released":
        return "check_executor"
    if row["provider"] != "yoncode" or not row["finished"]:
        return "check_executor"
    cp, detail = json.loads(row["checkpoint"] or "{}"), json.loads(row["detail"] or "{}")
    if cp.get("reuse_only") or cp.get("one_shot"):
        return "specialist"
    facts = row.get("facts") if isinstance(row, dict) else None
    if cp.get("generation") == row["attempt"] and cp.get("returned"):
        if facts and facts.intersection({"receipt_disposition_recorded","supervision_decided","resolved"}):
            return "decided"
        return "receipt" if cp.get("request_id") == row["request"] else "check_identity"
    if row["prior_note"] == NOTE:
        return "supervisor:interrupted_verification"
    if row["max_retries"] is not None and row["recovery_count"] >= row["max_retries"]:
        return "supervisor:retry_limit"
    if facts is not None and facts - {"lease_expired", "outcome_unknown"}:
        return "existing_disposition_or_terminal_review"
    if (detail.get("status") == "not_started" and row["prior_id"]
            and (facts is None or "outcome_unknown" in facts)
            and detail.get("prelaunch_reason") == MEMORY_ADMISSION_DEFERRED
            and detail.get("provider_invoked") is False and detail.get("recovery_request_id") == row["prior_id"]):
        return "memory"
    if ((facts is None or "lease_expired" in facts)
            and cp.get("generation") == row["attempt"] and cp.get("request_id") == row["request"]
            and not cp.get("receipt") and not cp.get("error") and not cp.get("receipt_error")):
        return "interrupted"
    return "check_identity"


def followup_hold(con, ident, *, read_only):
    """A link is not a lease. Unknown child effects still prevent a business replay."""
    return con.execute("""SELECT 1 FROM failure_followups f JOIN items i ON i.id=f.followup_item_id
        WHERE f.parent_item_id=? AND (
          i.claim_token IS NOT NULL OR i.state='running'
          OR EXISTS (SELECT 1 FROM provider_intents p WHERE p.item_id=i.id
                     AND p.expected_generation=i.attempt AND p.state IN ('queued','claiming','claimed'))
          OR EXISTS (SELECT 1 FROM dsh_recovery_dispatch d WHERE d.item_id=i.id
                     AND d.expected_attempt=i.attempt AND d.state IN ('queued','claimed'))
          OR EXISTS (SELECT 1 FROM supervisor_handoffs h WHERE h.item_id=i.id
                     AND h.generation=i.attempt AND h.state IN ('claimed','unknown'))
          OR EXISTS (SELECT 1 FROM conductor_direct_runs x WHERE x.item_id=i.id AND x.invoked=1 AND x.terminal=0)
          OR EXISTS (SELECT 1 FROM provider_slots s WHERE s.item_id=i.id AND s.state NOT IN ('released','unknown'))
          OR (?=0 AND (f.status='open' OR EXISTS (
             SELECT 1 FROM provider_slots s WHERE s.item_id=i.id AND s.state='unknown')))
        ) LIMIT 1""",(ident,int(read_only))).fetchone() is not None


def available_original(store, con, row, *, read_only=True):
    from sample_return_wake import _unowned_original
    from planning import latest_review

    ident, gen = row["id"], row["attempt"]
    if (not _unowned_original(con, dict(item_id=ident, generation=gen))
            or not store._p1_claimable(con, ident)):
        return False
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "dsh_member_reviews" in tables and latest_review(con, ident):
        return False
    if "dsh_issue_details" in tables and con.execute(
            "SELECT 1 FROM dsh_issue_details WHERE item_id=?", (ident,)).fetchone():
        return False
    if followup_hold(con,ident,read_only=read_only):
        return False
    item = store.row(con, "items", ident)
    return (not store._supervision_dispatch_hold(con, item)
            and not con.execute("""SELECT 1 FROM json_each(?) dep LEFT JOIN items i
                ON dep.value=i.id AND i.task_id=? WHERE i.state IS NOT 'completed'""",
                (item["deps"],row["task_id"])).fetchone())


def check_gap(store, con, cfg, attempt, kind):
    from idle_review import available, backlog_enabled
    from routing import read_live_binding

    live = read_live_binding(store, cfg)
    if (not live.get("resident_terminal_recovery") or not backlog_enabled(live, attempt["task_id"])
            or live.get("sample_return_wake") != cfg.get("sample_return_wake")):
        raise TaskError("Interrupted review binding changed")
    rows = list(inventory(con, live, attempt["item_id"]))
    if (len(rows) != 1 or rows[0]["request"] != attempt["id"] or interruption(rows[0]) != kind
            or not available_original(store, con, rows[0]) or not available(store, con, live)):
        raise TaskError("Interrupted review no longer eligible")


def reconcile(db, binding, config, background, *, outstanding=None):
    from bridge import inherited_execution_scope, supervisor_route_scope
    from idle_review import available
    from recovery_dispatch import enqueue

    route = config["sample_return_wake"]
    cfg = dict(config, _binding_file=str(Path(binding).resolve()))
    store = Store.open_existing(db)
    holds = defaultdict(list)
    eligible = []
    with store.read_snapshot() as con:
        spare = available(store, con, cfg)
        for row in inventory(con, cfg):
            kind = interruption(row)
            if kind == "receipt" and row["return_seq"] and outstanding is not None:
                outstanding.add(row["return_seq"])
            if kind in ("interrupted", "memory"):
                if not available_original(store, con, row):
                    kind = "held"
                elif spare:
                    eligible.append((kind, row))
                    continue
            holds[kind].append(row["id"][:8])
    for kind, row in eligible:
        ident, task = row["id"], row["task_id"]
        if background.busy(route, {"item_id":ident}):
            holds["busy"].append(ident[:8])
            continue
        try:
            with store.read_snapshot() as con:
                scope = supervisor_route_scope(cfg, store, task, snapshot=con)
                if (background.target != "workspace:" + str(Path(scope["workspace"]).resolve())
                        or ident not in scope.get("supervisor_item_ids", [ident])):
                    holds["route"].append(ident[:8])
                    continue
            request = enqueue(store, task, ident, row["attempt"], NOTE, purpose="verify",
                              expected_request_id=row["request"], cfg=inherited_execution_scope(cfg, scope),
                              objective=OBJECTIVE, criteria=CRITERIA, interruption_kind=kind)
        except (TaskError, ValueError, OSError) as exc:
            holds[str(exc).split(";")[0][:96]].append(ident[:8])
            continue
        return request["id"], f"{kind} {ident} G{row['attempt']}"
    return None, dict(holds)
