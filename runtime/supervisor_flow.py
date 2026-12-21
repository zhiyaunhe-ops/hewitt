"""Current original ownership. Work orders are events in the original ledger, never item states."""
from collections import Counter, defaultdict
import json
import time
from pathlib import Path

ACTION = "supervisor_flow"
PROBE = "YonCode original readback: "
LABELS = dict(executing="执行中", verifying="核验中", queued="待派工", waiting="等待依赖",
              astra="监督复核", human="需要你决定", external="独立跟进", unbound="未绑定队列",
              unowned="待接管", accepted="已验收")


def _events(con):
    # Only the head of each stream is needed. Do not load checkpoint bodies or tool traces.
    rows = con.execute("""
        WITH heads AS (
            SELECT item_id, action, max(seq) seq FROM events
            WHERE action IN ('supervisor_flow','supervisor_readback_reconciled','yoncode_screened','yoncode_screen_failed',
              'yoncode_idle_batch_observed',
              'receipt_disposition_recorded','supervision_human_answered','completed','resolved',
              'business_review_reopened','supervision_decided',
              'outcome_unknown','lease_expired','attempt_evidence_recorded','terminal_return_review_required',
              'checkpoint','failure_receipt_recorded','dsh_memory_retry_exhausted')
            GROUP BY item_id,action)
        SELECT h.item_id,h.action,h.seq,e.at,CASE WHEN h.action IN
           ('supervisor_flow','supervisor_readback_reconciled','yoncode_screened','yoncode_screen_failed',
            'yoncode_idle_batch_observed','receipt_disposition_recorded','business_review_reopened','supervision_decided',
            'supervision_human_answered','resolved') THEN e.data ELSE '{}' END
        FROM heads h JOIN events e ON e.seq=h.seq""")
    heads = defaultdict(dict)
    for ident, action, seq, at, data in rows:
        heads[ident][action] = dict(json.loads(data), seq=seq, at=at)
    return heads


def _advice(row, events):
    witness = max((events[k]["seq"] for k in ("outcome_unknown","lease_expired","attempt_evidence_recorded",
                  "terminal_return_review_required","checkpoint","failure_receipt_recorded") if k in events), default=None)
    source = {k:row[k] for k in ("id","task_id","attempt","request","trace")}
    source["witness"] = witness
    advice = max((events[k] for k in ("yoncode_screened","yoncode_screen_failed")
                  if k in events and events[k]["source"] == source), key=lambda d:d["seq"], default={})
    return source, {k:v for k,v in advice.items() if k != "at"}


def originals(con, cfg):
    """Return the census including holds. Classification is not an execution grant."""
    workspace = cfg["workspace"]
    heads = _events(con)
    reviews = {}
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_delivery_reviews'").fetchone():
        reviews = {r[0]:(r[1],r[2]) for r in con.execute("SELECT item_id,verdict,updated FROM dsh_delivery_reviews")}
    rows = con.execute("""
        SELECT i.id,i.task_id,i.key,i.title,i.attempt,i.state,i.kind,i.lease_until,i.worker,
               i.claim_token IS NOT NULL claimed,i.deps,i.payload,t.paused,c.project_tag,
               coalesce(tv.goal_revision,1) goal,coalesce(tv.plan_revision,0) plan,
               a.id request,a.finished,s.state slot,d.id dispatch,d.purpose,d.created_at queued_at,
               p.max_retries,p.recovery_count,w.wake_at,w.wait_for,
               (SELECT id FROM attempt_evidence WHERE item_id=i.id AND attempt=i.attempt
                ORDER BY created DESC LIMIT 1) trace,
               json_extract(i.checkpoint,'$.generation') checkpoint_generation,
               json_extract(i.checkpoint,'$.request_id') checkpoint_request,
               json_extract(i.checkpoint,'$.dsh_recovery.purpose') last_purpose,
               json_extract(i.checkpoint,'$.one_shot') one_shot,
               json_extract(i.checkpoint,'$.reuse_only') reuse_only,
               i.evidence IS NOT NULL has_evidence,
               f.parent_item_id parent,f.status link_status,f.mode,
               CASE WHEN json_valid(f.result_summary) AND json_extract(f.result_summary,'$.outcome')='history_attached'
                    THEN f.result_summary END attached,
               l.item_id plan_parent,r.scope,q.workspace registered,
               (SELECT max(seq) FROM events) head,
               EXISTS (SELECT 1 FROM conductor_direct_runs WHERE item_id=i.id
                       AND invoked=1 AND terminal=0) conductor,
               EXISTS (SELECT 1 FROM provider_intents WHERE item_id=i.id AND expected_generation=i.attempt
                       AND state IN ('queued','claiming','claimed')) intent
        FROM items i JOIN tasks t ON t.id=i.task_id JOIN task_classification c ON c.task_id=t.id
        LEFT JOIN task_versions tv ON tv.task_id=i.task_id
        LEFT JOIN item_versions v ON v.item_id=i.id
        LEFT JOIN attempts a ON a.item_id=i.id AND a.task_id=i.task_id AND a.generation=i.attempt
        LEFT JOIN provider_slots s ON s.item_id=i.id AND s.request_id=a.id AND s.generation=i.attempt
             AND s.claim_token=a.claim_token
        LEFT JOIN dsh_recovery_dispatch d ON d.item_id=i.id AND d.expected_attempt=i.attempt AND d.state='queued'
        LEFT JOIN item_recovery p ON p.item_id=i.id
        LEFT JOIN item_waits w ON w.item_id=i.id
        LEFT JOIN failure_followups f ON f.followup_item_id=i.id
        LEFT JOIN dsh_item_plans l ON l.plan_id=i.task_id
        LEFT JOIN dsh_provider_routes r ON r.queue_id=i.task_id
        LEFT JOIN dsh_workspace_queues q ON q.queue=i.task_id
        WHERE c.project_tag IN ('SAMPLE','SAMPLE-Private') AND NOT c.for_fun AND i.state!='superseded'
          AND coalesce(v.obsolete,0)=0 AND v.superseded_by IS NULL
          AND (q.workspace IS NULL OR q.workspace=? COLLATE NOCASE)
          AND (r.scope IS NULL OR json_extract(r.scope,'$.workspace')=? COLLATE NOCASE)
        ORDER BY i.id""", (workspace,workspace))
    items = {}
    for r in rows:
        item = dict(r)
        ident = item["id"]
        payload = json.loads(item["payload"])
        item["payload"] = payload
        item["verdict"], item["reviewed"] = reviews.get(ident,(None,None))
        item["parent"] = (item["parent"] or item["plan_parent"] or payload.get("parent_item_id")
                          or payload.get("related_original_item_id"))
        item["source"], item["advice"] = _advice(item, heads[ident])
        items[ident] = item

    jobs = defaultdict(list)
    for job in con.execute("""SELECT id,item_id,generation,goal_revision,plan_revision,state,details,
             execution_count,updated,lease_until,provider_started,provider_terminal,retry_at
             FROM supervisor_handoffs WHERE state IN ('queued','claimed','waiting','needs_human','unknown')
             ORDER BY updated DESC"""):
        row = items.get(job["item_id"])
        if row and (row["attempt"],row["goal"],row["plan"]) == tuple(job)[2:5]:
            jobs[row["id"]].append(dict(job,details=json.loads(job["details"])))
    links = defaultdict(list)
    for child in items.values():
        parent = items.get(child["parent"])
        if not parent:
            continue
        if (child["claimed"] or child["state"]=="running" or child["dispatch"] or child["intent"]
                or child["conductor"] or child["slot"] not in (None,"unknown","released")
                or any(j["state"] in ("claimed","unknown") for j in jobs[child["id"]])):
            parent["active_child"] = child["id"]
        if child["link_status"] == "merged":
            if not child["attached"]:
                continue
            summary = json.loads(child["attached"])
            root = items.get(summary["original_item_id"])
            if root:
                root.setdefault("historical_checks",[]).append(dict(
                    item_id=child["id"],generation=child["attempt"],state=child["state"],
                    source_seq=summary["source_seq"],title=summary["title"],
                    evidence_needed=summary["evidence_needed"],
                    same_generation=summary["same_generation"] and root["attempt"]==summary["generation"]))
            if not summary["same_generation"]:
                continue
        # A child can supply a lead, never the parent's evidence or write credentials.
        data = child["advice"]
        payload = child["payload"]
        matching = (parent["task_id"] == child["task_id"] and not child["paused"]
                    and payload.get("parent_item_id") == parent["id"]
                    and payload.get("parent_attempt") == parent["attempt"]
                    and payload.get("parent_key",parent["key"]) == parent["key"]
                    and all(not payload.get(k) or payload[k] == parent["payload"].get(k)
                            for k in ("environment","product_version")))
        if matching and data.get("finding") and data.get("next"):
            links[parent["id"]].append(dict(item_id=child["id"],generation=child["attempt"],
                seq=data["seq"],finding=data["finding"],next=data["next"]))

    for ident, row in items.items():
        payload, events = row["payload"], heads[ident]
        if (row["parent"] or payload.get("non_delivery_followup") or payload.get("track_only")
                or payload.get("intake") or payload.get("source_task") or row["key"].startswith("intake:")):
            continue
        row["auxiliary"] = (row["key"].startswith(("sample-review-","hewitt-review-","yoncode-provider-health-"))
                            or row["state"] == "completed" and payload.get("execution_mode") == "diagnosis")
        row["jobs"] = jobs[ident]
        row["leads"] = links[ident]
        row["answer"] = {}
        if any(j["details"].get("human_answer_pending") for j in jobs[ident]):
            row["answer"] = events.get("supervision_human_answered",{})
        elif events.get(ACTION,{}).get("basis",{}).get("attempt") == row["attempt"]:
            row["answer"] = events[ACTION].get("answer",{})
        row["receipt"] = events.get("receipt_disposition_recorded",{})
        if (row["receipt"].get("source_return") or {}).get("generation") != row["attempt"]:
            row["receipt"] = {}
        idle_obs = events.get("yoncode_idle_batch_observed", {})
        idle_ident = idle_obs.get("identity") if isinstance(idle_obs, dict) else None
        if not (isinstance(idle_ident, dict) and idle_ident.get("generation") == row["attempt"]
                and idle_ident.get("request_id") == row["request"]):
            idle_obs = {}
        row["idle_observation"] = idle_obs
        row["exhausted"] = (row["max_retries"] is not None and row["recovery_count"] >= row["max_retries"]
                            or events.get("dsh_memory_retry_exhausted",{}).get("seq",0) > (row["source"]["witness"] or 0))
        row["basis"] = dict(row["source"],state=row["state"],goal=row["goal"],plan=row["plan"],
            advice=row["advice"].get("seq"),children=[d["seq"] for d in links[ident]],
            answer=row["answer"].get("seq"),receipt=row["receipt"].get("seq"),exhausted=row["exhausted"])
        correction = events.get("business_review_reopened", {})
        if correction.get("generation") == row["attempt"] and row["state"] == "needs_verification":
            row["basis"]["correction"] = correction["seq"]
            row["gap"] = correction["gap"]
            row["correction_at"] = correction["at"]
        previous = events.get("supervisor_readback_reconciled",{})
        if previous.get("basis")==row["basis"]:
            row["readback_review"] = previous
        row["last"] = events.get(ACTION,{})
        row["order"] = row["last"] if row["last"].get("basis") == row["basis"] else {}
        # An old inbox notification is not a perpetual lease. Only a later
        # decision returning this exact original to its own waiting review
        # may yield the notification to a native evidence reader.
        prior = events.get("supervision_decided", {})
        if (not row["request"] and row["trace"] and row["state"] == "needs_verification"
                and row["order"].get("route") in ("verify", "review")
                and prior.get("disposition") == "need_help" and not prior.get("source_return")
                and (prior.get("generation"), prior.get("goal_revision"), prior.get("plan_revision"))
                    == (row["attempt"], row["goal"], row["plan"])
                and any(j["id"] == prior.get("handoff_id") and j["state"] == "waiting"
                        and not j["provider_started"] for j in row["jobs"])):
            row["notice_review_at"] = prior["at"]
        if (row["state"] == "pending" and row["attempt"] == 0 and not row["request"] and not row["answer"]
                and not row["checkpoint_request"] and not row["trace"] and not row["source"]["witness"]
                and not any(job["details"].get("human_answer_pending") for job in row["jobs"])
                and row["order"].get("phase") == "queued"
                and row["order"].get("route") in ("screen", "verify", "review", "acceptance", "astra")):
            # A legacy queued review is not evidence of an execution.
            # Retain the event for audit but do not route or display it as live.
            row["order"] = {}
        row["accepted_at"] = None
        if row["state"] == "completed" and row["has_evidence"]:
            completed, resolved = events.get("completed",{}), events.get("resolved",{})
            if row["verdict"] == "accepted" and row["reviewed"] >= completed.get("at",0):
                row["accepted_at"] = row["reviewed"]
            elif (not row["verdict"] and completed and resolved.get("decision") == "verified"
                  and resolved["seq"] > completed["seq"]):
                row["accepted_at"] = resolved["at"]
        yield row


def owner(row, now):
    """Facts that preempt a new consumer; a bare historical queue is not one."""
    if row["accepted_at"]:
        return "accepted", "原单验收通过"
    if row["paused"]:
        return "waiting", "原队列已暂停，恢复后重新核对"
    if row["claimed"] and (row["lease_until"] or 0) > now:
        return ("verifying" if row["last_purpose"] == "verify" else "executing"), row["worker"] or "原执行者"
    for job in row["jobs"]:
        if job["state"] == "needs_human":
            return "human", job["details"].get("human_action","")
        if job["state"] == "claimed" and (job["lease_until"] or 0) > now:
            return "astra", "监督者已领取"
    if row["dispatch"] and now - row["queued_at"] < 1200:
        return "queued", ("只读核验" if row["purpose"]=="verify" else "原单执行") + " · " + row["dispatch"][:8]
    if row["wake_at"] and row["wake_at"] > now:
        return "waiting", row["wait_for"] or "等待原定唤醒时间"
    return None


def external_owner(row, cfg):
    wake = cfg["sample_return_wake"]
    supervisor = cfg.get("supervisor", {})
    if row["id"] in wake.get("external_item_ids", ()):
        return "external", "原执行方负责，等待回传"
    if (row["id"] in wake.get("cohort", {}).get("item_ids", ())
            or supervisor.get("enabled") and row["task_id"] in supervisor.get("task_ids", ())):
        return "external", "独立监督队列，等待原监督方回传"


def missing_owner(row, cfg):
    if not row["scope"] and not row["registered"] and row["task_id"] != cfg.get("queue"):
        return "unbound", "未绑定派工路径，需核对原队列及授权"
    if row["dispatch"] or row["intent"] or row["claimed"] or row["conductor"]:
        return "unowned", "派工超时，须核实原请求与退出状态"
    if row["order"].get("phase") == "incident":
        return "unowned", row["order"]["next"]
    return "unowned", "未确认执行者或可消费队列"


def dashboard(con, cfg, now):
    cursor = cfg["sample_return_wake"].get("cursor")
    online = False
    if cursor:
        from managed_workers import owned
        import sys
        online = sys.platform == "win32" and owned(Path(cursor).with_suffix(".watch.lock"))
    from provider_capacity import status as capacity_status
    capacity = capacity_status(con)
    waiting = "等待可用容量，恢复后按原单顺序派发。"
    if capacity["reason"] == "low_physical_memory":
        waiting = (f"可用内存 {int(capacity['available_mib'])} MiB，"
                   f"恢复到 {capacity['min_available_mib']} MiB 后自动重查。")
    elif capacity["reason"] == "low_commit_memory":
        waiting = (f"Windows 提交余量 {int(capacity['commit_free_mib'])} MiB，"
                   f"恢复到 {capacity['min_commit_free_mib']} MiB 后自动重查。")
    counts = Counter(dict.fromkeys(LABELS,0))
    result = {}
    midnight = (int(now+8*3600)//86400)*86400-8*3600
    for row in originals(con,cfg):
        if row["auxiliary"]:
            continue
        order = row["order"]
        state = owner(row,now)
        # A saved order can predate the transfer of this original. It must
        # not promise dispatch on capacity recovery outside the local lane.
        external = external_owner(row, cfg)
        if not state and not external and online and order:
            phase = order["phase"]
            if phase == "active" and order["until"] > now:
                state = ("verifying" if not order.get("wake") else "astra", order["next"])
            elif phase == "queued" and order.get("due",0)>now:
                state = ("waiting", "等新证据，最晚 " + time.strftime("%m-%d %H:%M",time.localtime(order["due"]))
                         + " 复查 · " + order["next"])
            elif phase=="queued" and not capacity["can_start"] and order["route"] in ("verify","screen","review","acceptance","astra"):
                state = ("waiting", (row["gap"] + " " if row.get("gap") else "") + waiting)
            elif phase in ("queued","starting"):
                prefix = {"verify":"只读核验","screen":"初审","continue":"业务执行","astra":"YonCode 复核","review":"YonCode 复核","acceptance":"YonCode 验收裁决"}
                state = ("queued", prefix[order["route"]] + " · " + order["next"])
            elif phase == "wait":
                state = ("waiting", order["next"])
        if not state:
            code, reason = external or missing_owner(row, cfg)
            status = {"pending":"待派工", "completed":"已完成，待验收", "blocked":"受阻",
                      "needs_verification":"待核验", "waiting":"等待中"}.get(row["state"], row["state"])
            state = code, status + " · " + reason
        code, reason = state
        counts[code] += 1
        view = dict(code=code,label=LABELS[code],next=reason,
                    today=bool(row["accepted_at"] and row["accepted_at"] >= midnight))
        if code == "human":
            job = next(j for j in row["jobs"] if j["state"]=="needs_human")
            view.update(recommendation=job["details"].get("recommendation"),handoff_id=job["id"])
        result[row["id"]] = view
    return result, dict(counts=counts,labels=LABELS,today=sum(v["today"] for v in result.values()),
                        online=online,total=len(result))
