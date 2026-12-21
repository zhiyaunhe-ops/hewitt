"""Offer current, unowned evidence gaps to the existing verification queue."""
import json
import time
from pathlib import Path

import provider_capacity
from runtime import Store, TaskError
from supervisor_return_ack import original_return_identity
from sample_identity import IDENTITY
from yoncode_first import STOP

NOTE = "YonCode idle review: reconcile this original's evidence once, read-only."
OBJECTIVE = ("一线 Supervisor：只核本原单最新回传与已留存的工具证据。先比对原验收标准、最后一条有效"
             "工具回包与执行者的下一步；核实哪些已完成、哪些仍缺证。仅限读取本机原项、文本与已有证据，"
             "不要执行回执所提操作，不开浏览器，不读图、不写业务、不改配置、不派工、不代签。")
CRITERIA = IDENTITY + """你负责裁决原单，不是另交复核报告。用 yonclaw_tasks 的 toolkit，workspace 取派单的工作区，
project_tag 沿用原项，evidence={key:原派工完整key,attempt:上代执行的代次,include_events:true,limit:50}。
读取原单的实际成功工具输出并独立核对验收标准。把以下 decision 对象放在唯一
results[0] 内（与 outcome 同级）：
{"action":"verified|continue|wait|escalate","evidence_id":"原执行 attempts[].id",
"tool_call_id":"原执行成功事件 toolCallId","quote":"该输出中逐字摘取的非敏感事实，8至240字",
"note":"证据差异和结论","effects":"none|reconciled|unknown"}
全部原标准有证据才用 verified，outcome=observed，evidence.expected/observed 必须与原执行实证一致。
仅剩明确可做步骤且既有作用已核清：continue，outcome=partial，填 error 和 next，列出下一步及判据，
evidence.expected 和 observed 填已证的当前前置值（不是预期业务成功）。禁止复做已完成部分。
有同队列明确未完依赖才用 wait，partial，填 error、next，并在 decision 加 dependency
{"kind":"data","item_id":"依赖完整ID","generation":实际正整数}。未知作用、无权、缺证或须决定时
用 escalate，说明唯一缺口。不得自己调用裁决、写入或派工动作。"""


def available(store, con, cfg):
    """One pending reservation at most; running reviews do not impose a count cap."""
    from bridge import supervisor_route_scope
    from work_handoff import eligible_delivery

    if not provider_capacity.memory_mode(con) or not provider_capacity.can_reserve(con):
        return False
    if con.execute("""SELECT 1 FROM dsh_recovery_dispatch r JOIN tasks t ON t.id=r.task_id
            JOIN items i ON i.id=r.item_id AND i.attempt=r.expected_attempt
            LEFT JOIN item_versions v ON v.item_id=i.id
            WHERE r.state='queued' AND i.state='needs_verification' AND t.paused=0
              AND coalesce(v.obsolete,0)=0 AND v.superseded_by IS NULL""").fetchone():
        return False
    if con.execute("""SELECT 1 FROM provider_intents p JOIN items i ON i.id=p.item_id
            JOIN tasks t ON t.id=i.task_id WHERE p.state IN ('queued','claiming')
            AND i.attempt=p.expected_generation AND i.state='pending' AND t.paused=0""").fetchone():
        return False
    for task, in con.execute("""SELECT DISTINCT t.id FROM tasks t JOIN items i ON t.id=i.task_id
            JOIN dsh_provider_routes r ON r.queue_id=t.id
            WHERE i.state='pending' AND t.paused=0"""):
        if not store._budget_available(con, task):
            continue
        try:
            scope = supervisor_route_scope(cfg, store, task, snapshot=con)
        except ValueError:
            # No current execution grant for this historical queue.
            continue
        for pending in store._claim_candidates(con, task):
            if eligible_delivery(con, store, scope, pending, readonly=True):
                return False
    return True


def backlog_enabled(live, task):
    queues = live.get("idle_review_queues")
    return isinstance(queues, list) and task in queues


def eligible(store, con, cfg, original):
    from sample_return_wake import owned_return
    from planning import latest_review
    from routing import read_live_binding

    live = read_live_binding(store, cfg)
    fence = live.get("idle_review_after_seq")
    ident, gen = original["item_id"], original["generation"]
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if (type(fence) is not int or fence < 0
            or not 1 <= gen < 10 or not live.get("resident_terminal_recovery")
            or live.get("sample_return_wake") != cfg.get("sample_return_wake")
            or ident in live["sample_return_wake"].get("external_item_ids", ())
            or owned_return(con, original)
            or ("dsh_member_reviews" in tables and latest_review(con, ident))
            or not store._p1_claimable(con, ident)):
        return False
    item = store.decode(store.row(con, "items", ident))
    payload, cp = item["payload"], item["checkpoint"]
    historical = not con.execute("SELECT 1 FROM events WHERE action='item_added' AND item_id=? AND seq>?",
                                 (ident, fence)).fetchone()
    if (item["state"] != "needs_verification" or item["kind"] != "manual"
            or item["task_id"] != cfg["queue"] or cfg.get("project_tag") not in ("SAMPLE","SAMPLE-Private")
            or item["key"].startswith("sample-review-")
            or any(payload.get(k) for k in ("track_only","intake","parent_item_id","non_delivery_followup",
                                            "related_original_item_id","source_task"))
            or (historical and not backlog_enabled(live, item["task_id"]))
            or con.execute("SELECT 1 FROM item_versions WHERE item_id=? AND (obsolete=1 OR superseded_by IS NOT NULL)",
                           (ident,)).fetchone()
            or con.execute("SELECT 1 FROM dsh_recovery_dispatch WHERE item_id=? AND expected_attempt=?",
                           (ident,gen)).fetchone()
            or ("dsh_issue_details" in tables and con.execute(
                "SELECT 1 FROM dsh_issue_details WHERE item_id=?", (ident,)).fetchone())):
        return False
    first = cp.get("yoncode_first") or {}
    if historical and not first and not cp.get("dsh_recovery"):
        # Old business attempts have no first-pass marker. Never revive a previous review.
        if con.execute("SELECT 1 FROM events WHERE item_id=? AND action='yoncode_review_bound'",
                       (ident,)).fetchone():
            return False
    elif gen == 1:
        if (cp.get("dsh_recovery") or first.get("decision") not in ("standard_review","acceptance_review")
                or first.get("stale",0) >= 3 or first.get("rounds",0) >= 10):
            return False
    else:
        # Only the actual business turn claimed from our own continuation, never
        # another verification, a human retry or a replacement instruction.
        recovery = cp.get("dsh_recovery") or {}
        if not con.execute("""SELECT 1 FROM dsh_recovery_dispatch r JOIN events e
            ON e.item_id=r.item_id AND e.task_id=r.task_id AND e.action='receipt_disposition_recorded'
            AND json_extract(e.data,'$.queue_request')=r.id AND json_extract(e.data,'$.reviewer')='yoncode'
            WHERE r.id=? AND r.item_id=? AND r.generation=? AND r.state='claimed'
                AND r.purpose='continue' AND r.revision=0""", (recovery.get("id"),ident,gen)).fetchone():
            return False
    if (cp.get("request_id") != original["request_id"] or cp.get("generation") != gen
            or cp.get("stop_reason") != "end_turn" or not cp.get("returned")
            or any(cp.get(k) for k in ("receipt_error","error","one_shot","reuse_only",
                                       "runtime_stalled","progress_diagnostic"))):
        return False
    receipt = cp.get("receipt") or {}
    results = receipt.get("results") or []
    if (receipt.get("format") != "toolkit.return.v1" or receipt.get("assignment_id") != ident
            or receipt.get("receipt_issues") or len(results) != 1):
        return False
    entry = results[0]
    if (entry.get("key") != item["key"] or entry.get("outcome") not in ("partial", "observed")
            or (entry["outcome"] == "partial" and
                (entry.get("reported_outcome") != "partial" or not entry.get("next")))
            or (entry.get("handoff") or {}).get("questions")
            or any(entry.get(k) for k in ("failure_receipt","unknown_effects","writesPerformed"))
            or STOP.search(str(entry.get("error")) + " " + str(entry.get("next")))):
        return False
    if entry["outcome"] == "observed":
        store.validate_evidence(entry.get("evidence"))
    return bool(con.execute("""SELECT 1 FROM attempts a JOIN attempt_evidence e
        ON e.item_id=a.item_id AND e.attempt=a.generation AND e.session_id=a.provider_session_id
        WHERE a.id=? AND a.item_id=? AND a.generation=? AND a.finished IS NOT NULL
        AND a.provider='yoncode' AND a.provider_session_id=? AND e.trace_status='captured'
        AND e.tool_call_count>0 AND e.error_count=0""",
        (original["request_id"], ident, gen, cp.get("yoncode_session"))).fetchone())


def offer(db, binding, config, candidate, target):
    from bridge import inherited_execution_scope, supervisor_route_scope
    from recovery_dispatch import enqueue
    from receipt_disposition import record_and_read

    if (not binding or not 1 <= candidate.get("generation",0) < 10 or candidate.get("state") != "needs_verification"
            or not candidate.get("request_id") or any(candidate.get(k) for k in
            ("paused","technical","expired_lease","spooled_return","original_id","waiting_parents","continuation"))
            or type(config.get("idle_review_after_seq")) is not int):
        return None
    cfg = dict(config, _binding_file=str(Path(binding).resolve()))
    store = Store.open_existing(db)
    try:
        with store.read_snapshot() as con:
            ident = candidate["item_id"]
            task = store.row(con, "items", ident)["task_id"]
            original = original_return_identity(con, task, ident, candidate["generation"])
            if not original or any(original[k] != candidate[k] for k in ("seq","request_id")):
                return None
            scope = supervisor_route_scope(cfg, store, task, snapshot=con)
            if (target != "workspace:" + str(Path(scope["workspace"]).resolve())
                    or ident not in scope.get("supervisor_item_ids", [ident])):
                return None
            scoped = inherited_execution_scope(cfg, scope)
            if not eligible(store, con, scoped, original):
                return None
            if con.execute("""SELECT 1 FROM dsh_recovery_dispatch WHERE note=? AND state='queued'
                              AND created_at>?""", (NOTE, time.time()-90)).fetchone():
                # Keep this wake in the FIFO until the previous review starts.
                # Never strand the watcher behind an unclaimable reservation.
                return False
            if not available(store, con, cfg):
                return None
        queued = enqueue(store, task, ident, original["generation"], NOTE, cfg=scoped, purpose="verify",
                         expected_request_id=original["request_id"], objective=OBJECTIVE,
                         criteria=CRITERIA, idle_original=original)
    except (TaskError, ValueError, KeyError, OSError, TypeError, AttributeError):
        return None
    label = record_and_read(store, original, {})
    if not label or label[1].get("queue_request") != queued["id"]:
        raise TaskError("Missing idle review queue receipt")
    return queued["id"]


def refill(db, binding, config, background, route, journal, through, cohort, screen=None):
    """Reconsider outstanding returns behind the cursor without rewinding delivery."""
    from sample_return_wake import read_batch_details

    fence = config.get("idle_review_after_seq")
    if type(fence) is not int or fence < 0 or not binding:
        return {}
    store = Store.open_existing(db)
    with store.read_snapshot() as con:
        if con.execute("SELECT 1 FROM dsh_recovery_dispatch WHERE note=? AND state='queued' AND created_at>?",
                       (NOTE, time.time()-90)).fetchone():
            return {"idle_wait": True}
        if not available(store, con, config):
            return {"idle_scan": "business queued or capacity unavailable"}
        # Narrow the scan to live business attempts with a usable transcript.
        rows = con.execute("""
            SELECT i.id, i.task_id, i.attempt FROM items i JOIN tasks t ON t.id=i.task_id
            JOIN task_classification c ON c.task_id=t.id
            WHERE t.paused=0 AND c.project_tag IN ('SAMPLE','SAMPLE-Private') AND c.for_fun=0
              AND i.state='needs_verification' AND i.kind='manual' AND i.attempt BETWEEN 1 AND 9
              AND i.claim_token IS NULL AND i.lease_until IS NULL
              AND json_extract(i.checkpoint,'$.stop_reason')='end_turn'
              AND coalesce(json_extract(i.checkpoint,'$.dsh_recovery.purpose'),'')!='verify'
              AND EXISTS (SELECT 1 FROM attempt_evidence v WHERE v.item_id=i.id AND v.attempt=i.attempt
                          AND v.trace_status='captured' AND v.tool_call_count>0 AND v.error_count=0)
              AND NOT EXISTS (SELECT 1 FROM dsh_recovery_dispatch d WHERE d.item_id=i.id
                              AND d.expected_attempt=i.attempt)
        """).fetchall()
        ids = set()
        floor = through
        for ident, task, generation in rows:
            original = original_return_identity(con, task, ident, generation)
            if not original or original["seq"] > through:
                continue
            key = (ident,generation,original["request_id"])
            if screen and (key in screen.notes or key in screen.pending):
                continue
            if original["seq"] <= fence and not backlog_enabled(config, task):
                continue
            ids.add(ident)
            floor = min(floor, original["seq"] - 1)
    if not ids:
        return {"idle_scan": "no eligible outstanding trace"}
    target = background.target
    _, items = read_batch_details(db, floor, cohort=cohort, workspace=target.removeprefix("workspace:"))
    candidates = [i for i in items if i["item_id"] in ids and i["seq"] <= through]
    covered = journal.covered_events("codex", target, [i["seq"] for i in candidates])
    for item in candidates:
        if item["seq"] in covered or background.busy(route, item):
            continue
        request = offer(db, binding, config, item, target)
        if request is False:
            return {"idle_wait": True}
        if request:
            return {"idle_request": request, "seqs": [item["seq"]]}
    return {"idle_scan": f"{len(candidates)} checked, none dispatchable"}
