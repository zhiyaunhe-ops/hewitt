"""Wake the configured SAMPLE supervisor from committed YonCode return events.

Upgraded with Agent HUD-inspired delivery discipline:
- Multi-harness routing (codex, antigravity, etc.) via runtime/hud_wake.py.
- Durable delivery journal (fingerprint dedup + uncertain no-blind-retry).
- Count-independent event admission and safe legacy count-hold reconciliation.
"""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

_RUNTIME_DIR = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)

from hud_wake import (  # noqa: E402
    WakeJournal,
    DependencyWakeNotStarted,
    file_lock,
    journal_path_for,
    make_fingerprint,
    deliver_to_harness,
    send_journaled_wake,
)


def _return_review_members(db, items):
    from supervisor_return_ack import original_return_identity
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as con:
        con.execute("BEGIN")
        members = []
        for item in items:
            row = con.execute("SELECT task_id FROM events WHERE seq=? AND item_id=?",
                              (item['seq'], item['item_id'])).fetchone()
            if row:
                witness = original_return_identity(con, row[0], item['item_id'], item['generation'])
                if not witness or witness['seq'] != item['seq'] or witness['request_id'] != item['request_id']:
                    # A missing exact provider identity is itself an unresolved
                    # review, never an excuse to drop a member of the batch.
                    witness = {"task_id":row[0],"item_id":item['item_id'],"seq":item['seq'],
                               "generation":item['generation'],"request_id":None}
                members.append(witness)
        return members


def _read_review_binding(binding):
    try:
        return json.loads(Path(binding).read_text(encoding="utf8")) if binding else {}
    except (OSError,ValueError,TypeError):
        return {}


def _typed_review_brief(message, allowed):
    if not allowed:
        return message
    return message + ("\nAfter independent verification, the host may apply a typed decision only for "
      "these exact originals: " + json.dumps(allowed,ensure_ascii=False) +
      "\nFor those alone, final answer must be strict JSON (no markdown): "
      '{"version":1,"reviews":[{"original":<copy one exact tuple above>,'
      '"verdict":"completed|not_completed","note":"decision rationale",'
      '"details":{},"evidence":{}}]}. For evidence give source, summary, expected and observed, '
      'plus the native reference below. Report what was checked and its actual result. '
      "Choose only completed (acceptance proven) or not_completed. Not completed requires details.reason, "
      "gap, next_action, next_owner and prerequisite as text. If executable now, set ready_to_retry true, "
      "give details.previous_request_id and details.readback with its own source, summary, expected and observed. "
      "For retry the matching readback proves the specific previous effects you checked; it does not mean "
      "the business goal passed. Never copy an expectation into an observation. If you cannot establish "
      "a safe retry, give a real wait_for event/dependency "
      "as an object with exact event_id/event_type or dependency item_id/generation/state. "
      "Use evidence.native_tool_item_id if visible, or evidence.native_result_reference with an exact "
      "unique full non-sensitive UUID/hex observation ID from a successful MCP response in this turn; "
      "never use secrets, hashes of credentials, or raw customer identifiers as this reference; "
      "do not propose a decision based solely on conversation text. "
      "When no verdict can be supported, omit that original from reviews rather than inventing a wait or evidence. "
      "Give an actionable next step, not another review of the same answer. "
      "Do not report PASS without independent evidence and do not replay unknown writes.")


def previous_answer_hint(db, original):
    """Point the reviewer to the decision, never copy an old answer as authority."""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5)) as con:
        answer = con.execute("""SELECT e.seq, json_extract(e.data,'$.handoff_id')
            FROM events e WHERE e.item_id=? AND e.task_id=?
            AND e.action='supervision_human_answered' ORDER BY e.seq DESC LIMIT 1""",
            (original["item_id"], original["task_id"])).fetchone()
    if not answer:
        return ""
    return (f" 先用 get_supervisor_handoff 读同一原单已有答复 #{answer[0]}，handoff_id={answer[1]}。"
            "核对是否仍适用，已答问题不再问，不据旧答复扩大权限。")


def _direction_hint(con, original, key, checkpoint):
    """Only send locators to an ephemeral reviewer, never raw worker or plan text."""
    from supervisor_state import review_handoff
    item, generation = original["item_id"], original["generation"]
    _, source = review_handoff(checkpoint, item, key, generation)
    hints = []
    if source:
        hints.append(f"执行者原建议见 checkpoint.{source}，沿用不算新增方向。")
    else:
        hints.append("未定位到明确原建议，先读交接；系统补的核证提示不算执行者建议。")
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_item_plans'").fetchone():
        latest = con.execute("""SELECT seq FROM events
            WHERE task_id=(SELECT plan_id FROM dsh_item_plans WHERE item_id=?)
              AND action='event_received' AND json_extract(data,'$.event_type')='handoff'
            ORDER BY seq DESC LIMIT 1""", (item,)).fetchone()
        if latest:
            when = "回传后又有" if latest[0] > original["seq"] else "原计划最近"
            hints.append(f"{when}交接 #{latest[0]}，用 plan.show 核实代次和适用范围，跳过已证步骤。")
    recovery = checkpoint.get("dsh_recovery")
    if isinstance(recovery, dict) and recovery.get("previous_generation") == generation-1:
        hints.append("先按 checkpoint.dsh_recovery 的 objective、criteria 和新证据判断上轮问题是否已答。"
                     "已有定论就验收或转入获授权的实施和回归；缺前置先自己查原依赖，不为找负责人再派一轮。")
    return "".join(hints)


def review_context(db, original, target, *, pending, authorized):
    """Give the reviewer a usable original key and proof locators, never a capability."""
    from review_evidence import related_evidence, shared_completions, evidence_hint
    if not original.get("request_id"):
        return ""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        con.execute("BEGIN")
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_workspace_queues'").fetchone():
            return ""
        route = con.execute("""SELECT q.workspace,q.project_tag,i.key,i.checkpoint
            FROM items i JOIN dsh_workspace_queues q ON q.queue=i.task_id
            JOIN task_classification c ON c.task_id=i.task_id AND c.project_tag=q.project_tag
            WHERE i.id=? AND i.task_id=? AND i.attempt=? AND i.state='needs_verification'
              AND q.workspace=? COLLATE NOCASE AND c.for_fun=0
              AND json_extract(i.checkpoint,'$.request_id')=?""",
            (original["item_id"], original["task_id"], original["generation"],
             target.removeprefix("workspace:"), original["request_id"])).fetchone()
        if not route:
            return ""
        direction = _direction_hint(con, original, route[2], json.loads(route[3]))
        proofs = related_evidence(con, original["item_id"])
        if pending:
            from receipt_disposition import read_label
            receipt = read_label(con, original)
            links = [receipt[0]] if receipt and receipt[1].get("dependency") else []
            linked = shared_completions(con, links).get((original["item_id"], original["generation"]))
            if linked:
                proofs = [p for p in proofs if p["item_id"] != linked["item_id"]]
                proofs.insert(0, linked)
    args = dict(workspace=route[0], project_tag=route[1], key=route[2],
                expected_attempt=original["generation"], expected_request_id=original["request_id"])
    hint = ("\n原项定位（workspace、project_tag 在外层，其余放 toolkit.review）："
            + json.dumps(args, ensure_ascii=False)
            + "。" + direction
            + "先核原执行。已有工具授权且可执行时，本轮直接 review 并回读 recovery.id/state，"
              "不要只写接续建议。已核清上次作用用 continue 附匹配证据；作用未知仅 resume 核新缺口。"
              "仍未解决时，把能区分原因的检查和结果分支写入 objective。"
              "在原 note 开头用【】包住三个实际选值，以 / 分隔：本轮方向选沿用、细化、改向或未知；"
              "上轮结果选定论、推进、返工、未推进、未执行、前置、用户改向或未知；"
              "本轮动作选实施、核验或调查。返工仅限修正上轮交付错误。附一句证据差异，不等评分。"
              "能一次做完不拆轮。仅已有独立只读前置且后续已获授权时，可按规程「L1」预定一步。"
              "未获工具授权不得代派。员工身份不挂起整单，先做不依赖该身份的工作。")
    if authorized:
        hint += (" 若未直接入队，已有原生监督授权且仅需新只读检查时，按规程提 not_completed，"
                 "details.verify_only=true，附 previous_request_id、criteria 与本轮原项证据 native_result_reference。")
    elif not pending:
        hint += " 确需另一原项的已核实结果才可判断时，签收可附 dependency，见规程。"
    return hint + evidence_hint(proofs)


def fixed_work_message(item, *, pending=False, capacity=False, authorized=False):
    """Keep the task in Hewitt; the journal binds the exact return to this turn."""
    ref = f"Hewitt #{item['seq']}（item_id={item['item_id']}，第{item['generation']}代）"
    if item.get("expired_lease"):
        return (f"租约过期，请匹配迟到回执和原执行证据。请核查 {ref}，request_id={item['request_id']}。"
                "先核原进程、在途认领和实际写入结果；未知只读核证，禁止重放或代签。"
                "确认已退出且安全后在原项续派并回读；否则在原项记录证据、责任人和恢复条件。")
    if capacity:
        return f"有空席了，请用 Hewitt 核实并续派原单 {ref}，不要重复派。"
    if pending:
        return (f"请用 Hewitt 接续 {ref}，不重复签收。先核上次结果；在原权限内查资料、补测试数据、"
                "修工具或换核证路径，有可行下一步立即按原单正式入队并读回。写入不明只核证。"
                "只有必须由人决定、授权或提供独有资料才请求人协助，写明已查证据和恢复条件。")
    if "waiting_parents" in item:
        parents = "；".join(f"{p['item_id']}（第{p['generation']}代，等待 #{p['wait_seq']}）"
                           for p in item["waiting_parents"])
        return (f"请用 Hewitt 复核等待子项回证的原单：{parents}。子项回证 {ref} 已归档。"
                "先复读原单当前代次、等待条件和子项证据，记录哪些条件已满足、哪些还缺。"
                "仅做只读复核，不改原单、等待、队列或配置。"
                "子项完成不代表原单验收；不要据此直接解除暂停、重跑业务或标记通过。")
    guide = Path(_RUNTIME_DIR) / "SUPERVISOR-RETURN-ACK.md"
    scope = "可提交监督决定" if authorized else "原生回复仅签收"
    return (f"请用 Hewitt 处理 {ref}。能自查、补数据或修工具就沿原单推进，能续派即入队回读。"
            f"仅重大决策才需人协助，不重放未知写入（{scope}，见 {guide}）。")


def reviewed_blocker(turn, original):
    try:
        data = json.loads(turn.get("final_text") or "")
    except (ValueError, TypeError):
        return None
    from review_evidence import valid_dependency
    if (not isinstance(data, dict) or set(data) - {"dependency"} != {"seq", "owner", "condition", "observed", "evidence_id"}
            or "dependency" in data and not valid_dependency(data["dependency"])
            or type(data["seq"]) is not int or data["seq"] != original["seq"]
            or not all(isinstance(v, str) and v.strip() and len(v) <= 1200
                       for k, v in data.items() if k not in ("seq", "dependency"))):
        return None
    ref = data["evidence_id"]
    witnesses = turn.get("hewitt_result_references", {}).get(ref, [])
    # An attempt_evidence primary key identifies one ledger row. A second
    # successful drill-down of that row is not an ambiguous free-text ref.
    if not witnesses or witnesses[-1] not in turn.get("effective_tool_items", []):
        return None
    return {"owner": data["owner"], "condition": data["condition"],
            **({"dependency": data["dependency"]} if "dependency" in data else {}),
            "evidence": {"id": ref, "observed": data["observed"], "thread_id": turn["thread_id"],
                         "turn_id": turn["turn_id"], "native_tool_item_id": witnesses[-1]}}


def _unowned_original(con, item):
    return con.execute("""SELECT i.task_id,i.attempt FROM items i JOIN tasks t ON t.id=i.task_id
        WHERE i.id=? AND i.state IN ('needs_verification','investigating','blocked')
        AND i.attempt=? AND t.paused=0 AND i.claim_token IS NULL AND i.lease_until IS NULL
        AND NOT EXISTS (SELECT 1 FROM supervisor_handoffs h WHERE h.item_id=i.id
                        AND h.generation=i.attempt AND h.state IN ('claimed','queued','waiting','unknown','needs_human'))
        AND NOT EXISTS (SELECT 1 FROM provider_intents p WHERE p.item_id=i.id
                        AND p.expected_generation=i.attempt AND p.state IN ('queued','claiming','claimed'))
        AND NOT EXISTS (SELECT 1 FROM dsh_recovery_dispatch d WHERE d.item_id=i.id
                        AND d.expected_attempt=i.attempt AND d.state IN ('queued','claimed'))""",
        (item['item_id'], item['generation'])).fetchone()


def owned_return(con, item):
    """Do not revive work already held or resolved since this receipt."""
    from supervisor_return_ack import original_return_identity
    from receipt_disposition import read_label
    row = _unowned_original(con, item)
    if not row:
        return True
    from workbench_projects import delivery_plan_parents
    if delivery_plan_parents(con, row[0]):
        return True
    original = original_return_identity(con, row[0], item['item_id'], row[1])
    return (not original or original['seq'] != item['seq'] or
            original['request_id'] != item['request_id'] or bool(read_label(con, original)))


def pending_action(con, original):
    """Derive progress from the live original, not the already-signed receipt."""
    from supervisor_return_ack import original_return_identity
    from receipt_disposition import AUTO, read_label
    o = original
    row = con.execute("""SELECT i.state,i.attempt,i.claim_token,i.lease_until,t.paused
        FROM items i JOIN tasks t ON i.task_id=t.id WHERE i.id=? AND t.id=?""",
        (o['item_id'], o['task_id'])).fetchone()
    if not row or row[4]:
        return 'held'
    if row[0] == 'completed':
        return 'Done'
    if con.execute("""SELECT 1 FROM dsh_recovery_dispatch WHERE item_id=? AND task_id=?
            AND expected_attempt=? AND previous_request_id=? AND state IN ('queued','claimed')""",
            (o['item_id'],o['task_id'],o['generation'],o['request_id'])).fetchone():
        return 'Queue'
    if (row[0] != 'needs_verification' or row[1] != o['generation']
            or row[2] is not None or row[3] is not None or not o['request_id']
            or original_return_identity(con, o['task_id'], o['item_id'], row[1]) != o):
        return 'held'
    if con.execute("""SELECT 1 FROM supervisor_handoffs WHERE item_id=? AND generation=?
            AND state IN ('queued','claimed','unknown','waiting','needs_human')""",
            (o['item_id'],row[1])).fetchone():
        return 'held'
    if con.execute("""SELECT 1 FROM provider_intents WHERE item_id=? AND expected_generation=?
            AND state IN ('queued','claimed')""", (o['item_id'],row[1])).fetchone():
        return 'held'
    label = read_label(con, o)
    return 'Pending' if label and label[1]['state'] == AUTO else 'held'


def current_evidence(db, dependency_receipts=()):
    """Match captured tool evidence to the original worker, not a timer or heartbeat."""
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as con:
        from review_evidence import shared_completions
        con.execute("BEGIN")
        evidence = {(item, generation): created for item, generation, created in con.execute("""
            SELECT i.id,i.attempt,max(v.created) FROM items i
            JOIN attempts a ON a.item_id=i.id AND a.task_id=i.task_id AND a.generation=i.attempt
            JOIN attempt_evidence v ON v.task_id=i.task_id AND v.item_id=i.id
                AND v.attempt=i.attempt AND v.session_id=a.provider_session_id
            WHERE i.state IN ('needs_verification','investigating','blocked')
              AND v.trace_status='captured' AND v.tool_call_count>0
            GROUP BY i.id,i.attempt""")}
        for key, proof in shared_completions(con, dependency_receipts).items():
            evidence[key] = max(proof["at"], evidence.get(key, 0))
        return evidence


def pending_candidate(db, journal, target, route, cohort, grants, evidence):
    due = journal.reviews_with_new_evidence(target, route['review_thread_id'], evidence)
    if not due:
        return None
    _, current = read_batch_details(db, min(o['seq'] for o in due)-1, cohort=cohort,
                                    workspace=target.removeprefix('workspace:'), spool_grants=grants)
    by_seq = {i['seq']:i for i in current if not i.get('paused') and not i.get('original_id')}
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as con:
        con.execute('BEGIN')
        for o in due:
            item = by_seq.get(o['seq'])
            if not item or item['item_id'] in route.get('external_item_ids', []):
                continue
            if pending_action(con, o) == 'Pending':
                return item, o
            if not owned_return(con, item):
                return item, None
    return None


def workspace_actions(db, config, target):
    """Outstanding actions for this workspace reviewer, independent of the return cursor."""
    from runtime import Store
    from workspace_return_review import review_grants
    grants = review_grants(config, target)
    route = config.get("sample_return_wake", {})
    if not grants or route.get("target_id") != target or not route.get("review_thread_id"):
        return []
    workspace = target.removeprefix("workspace:")
    store = Store.open_existing(db)
    actions = []
    with store.read_snapshot() as con:
        candidates = list(store.workspace_continuations(con, [item for _, item in grants]))
        if not candidates:
            return []
        cohort = route.get("cohort")
        excluded = set(route.get("external_item_ids", ()))
        if cohort:
            excluded.update(cohort_roots(con, cohort, True))
        supervisor = config.get("supervisor", {})
        for action in candidates:
            o = action["original"]
            if ((o["task_id"], o["item_id"]) not in grants or o["item_id"] in excluded
                    or supervisor.get("enabled") and o["task_id"] in supervisor.get("task_ids", [])):
                continue
            row = con.execute("""SELECT i.key, i.title, i.state, q.project_tag FROM items i
                JOIN dsh_workspace_queues q ON q.queue=i.task_id
                JOIN task_classification c ON c.task_id=i.task_id AND c.project_tag=q.project_tag
                WHERE i.id=? AND i.task_id=? AND i.claim_token IS NULL AND i.lease_until IS NULL
                AND q.workspace=? COLLATE NOCASE AND c.project_tag IN ('SAMPLE','SAMPLE-Private') AND NOT c.for_fun""",
                (o["item_id"], o["task_id"], workspace)).fetchone()
            if row:
                actions.append({**o, "item_key": row["key"], "item_title": row["title"],
                                "state": row["state"], "project_tag": row["project_tag"],
                                "continuation": action})
    return actions


def continuation_message(item):
    action = item["continuation"]
    guide = Path(_RUNTIME_DIR) / "SUPERVISOR-RETURN-ACK.md"
    purpose = "核对答复和已排只读核验" if action["verification"] else "只读核实新证据"
    return (f"接续 Hewitt {item['project_tag']} #{item['seq']} 第{item['generation']}代，"
            f"触发 #{action['trigger']}。用 get_supervisor_handoff 读 handoff_id={action['handoff_id']}，"
            f"{purpose}。可提交监督决定，按 {guide} 的「原单接续」处理。")


def reconcile_return_reviews(db, journal, target, codex, read_turn=None, binding=None):
    """Project exact terminal-turn review results; never redeliver old work here."""
    from codex_workspace import read_supervisor_turn
    from supervisor_return_ack import observe_return_reviews
    lookup = read_turn or read_supervisor_turn
    outcomes = []
    fixed_thread = _read_review_binding(binding).get('sample_return_wake',{}).get('review_thread_id')
    # Drain completed private turns and late decisions locally. An older
    # desktop lookup should not delay a freshly returned supervisor decision.
    for wake in journal.active_return_reviews(target, limit=1, fixed_thread=fixed_thread, ledger_limit=8):
        journal.touch_return_reviews(wake['id'])
        identifiers = re.search(r": thread ([0-9a-f-]{36}), turn ([0-9a-f-]{36})$", wake['detail'])
        if not identifiers:
            ticket=re.search(r": thread ([0-9a-f-]{36}), queued (Hewitt-Receipt:[0-9a-f-]{36})$",wake["detail"])
            if not ticket:
                continue
            from codex_workspace import queued_review_turn
            thread_id,marker=ticket.groups()
            turn_id=queued_review_turn(codex,thread_id,marker)
            if not turn_id:
                continue
            detail=wake["detail"].split(", queued ")[0]+", turn "+turn_id
            journal.update_status(wake["id"],"delivered",detail)
            identifiers=re.search(r": thread ([0-9a-f-]{36}), turn ([0-9a-f-]{36})$",detail)
        ephemeral = journal.ephemeral(wake["id"])
        route_id = identifiers.group(1)
        if ephemeral:
            if (ephemeral["thread_id"], ephemeral["turn_id"]) != identifiers.groups():
                raise ValueError("Ephemeral wake identity mismatch")
            route_id = ephemeral["route_id"]
            route = _read_review_binding(binding).get("sample_return_wake", {})
            if route.get("review_thread_id") != route_id or route.get("target_id") != target:
                continue
        turn=None
        status=wake['prior_terminal']
        # A terminal writeback gap can reuse the persisted witness. pending_apply
        # remains empty on late readback: never replay a business proposal.
        if wake['needs_turn'] or (ephemeral and status == 'completed'):
            if ephemeral:
                if not ephemeral["result"]:
                    continue
                turn = json.loads(ephemeral["result"])
            else:
                turn = lookup(codex,*identifiers.groups())
            status=turn.get('status') if isinstance(turn,dict) else turn
        if status not in ('completed','failed','interrupted','cancelled'):
            continue
        if wake['mode'] == 'pending_review':
            with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as con:
                results = []
                for original in wake['originals']:
                    state = pending_action(con, original)
                    failed = status != 'completed' and state not in ('Done', 'Queue')
                    results.append(dict(original=original, verdict=state, decision_seq=None,
                                        status='review_unconsumed' if failed else 'acknowledged',
                                        cause='pending_turn_failed' if failed else 'pending_readback'))
            journal.record_return_review_observations(wake['id'],results,status)
            if not wake['prior_terminal']:
                outcomes.append((wake['id'],results))
            continue
        causes={}
        trigger = json.loads(wake["seqs_json"])[0] if wake["mode"] == "handoff_resume" else 0
        route = _read_review_binding(binding).get("sample_return_wake", {})
        blocker = None
        if (isinstance(turn, dict) and status == "completed" and len(wake["originals"]) == 1
                and route.get("review_thread_id") == route_id and route.get("target_id") == target
                and (turn.get("thread_id"), turn.get("turn_id")) == identifiers.groups()):
            blocker = reviewed_blocker(turn, wake["originals"][0])
        if (isinstance(turn,dict) and (turn.get('thread_id'),turn.get('turn_id'))==identifiers.groups()
                and status=='completed' and wake['apply_allowed']):
            from runtime import Store
            from workspace_return_review import authorized_members,parse_proposals,submit_bound_proposal
            allowed=authorized_members(_read_review_binding(binding),target,wake['apply_allowed'])
            proposed=parse_proposals(turn.get('final_text'),allowed)
            for original in wake['pending_apply']:
                seq=original['seq']
                if original not in allowed:
                    causes[seq]="live_grant_absent"
                elif seq not in proposed:
                    causes[seq]="no_exact_typed_proposal"
                else:
                    proposal=proposed[seq]
                    live = _read_review_binding(binding)
                    continuation = None
                    if trigger:
                        continuation = next((a["continuation"] for a in workspace_actions(db, live, target)
                                             if a["continuation"]["trigger"] == trigger
                                             and a["continuation"]["original"] == original), None)
                        if not continuation or live["sample_return_wake"]["review_thread_id"] != route_id:
                            causes[seq] = "handoff_no_longer_current"
                            continue
                    result=submit_bound_proposal(Store.open_existing(db),original,proposal,live,target,turn,
                                                 continuation=continuation, binding_file=binding)
                    causes[seq]=result['status']
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro",uri=True,timeout=5.0)) as con:
            con.execute("BEGIN")
            results = observe_return_reviews(con,wake['originals'],terminal=True,after_seq=trigger)
        cfg=_read_review_binding(binding)
        for result in results:
            if result['status']=='review_unconsumed':
                if result['original']['seq'] in causes:
                    result['cause']=causes[result['original']['seq']]
                    if result['cause']=='supervisor_slot_busy':
                        # Same durable wake, same native evidence, same grant. The
                        # next scan rechecks ownership; nobody relaunches the work.
                        result['status']='awaiting_review_slot'
                        continue
                elif not wake['prior_terminal']:
                    result['cause']='no_matching_decision_on_native_exit'
                if (not trigger and not blocker and result['original'] in wake['pending_apply']
                        and result.get('cause') != 'verification_queued'):
                    from runtime import Store
                    from workspace_return_review import authorized_members,queue_bound_safe_review
                    if authorized_members(cfg,target,[result['original']]):
                        result['recovery']=queue_bound_safe_review(Store.open_existing(db),result['original'],cfg,target)
                    else:
                        result['recovery']='explicit_original_scope_required'
            else:
                result['cause']='exact_original_decision'
        if wake.get("mode") == "receipt_followup":
            for result in results:
                if result["status"] == "review_unconsumed" and not wake["prior_terminal"]:
                    result["recovery"] = ("待调度维护者接手：复核未签收；修复该原项绑定或补足独立证据后再审。"
                                          + result.get("recovery",""))
        fixed = cfg.get("sample_return_wake", {}).get("review_thread_id")
        # A handoff response belongs to the new event. Never sign it using
        # the receipt that preceded the answer or change that old receipt.
        if not trigger and fixed and fixed == route_id:
            from runtime import Store
            from receipt_disposition import record_and_read
            for result in results:
                receipt = record_and_read(Store.open_existing(db), result["original"], result, reviewed_blocker=blocker)
                if receipt:
                    cause = "shared_dependency" if receipt[1].get("dependency") else "four_state_readback"
                    result.update(status="acknowledged",decision_seq=receipt[0],
                                  verdict=receipt[1]["state"],cause=cause,recovery="")
                elif result["status"] != "awaiting_review_slot":
                    result.update(status="review_unconsumed",decision_seq=None,verdict=None,
                                  cause="four_state_writeback_pending")
        journal.record_return_review_observations(wake['id'],results,status)
        if not wake['prior_terminal']:
            outcomes.append((wake['id'],results))
    return outcomes


def cohort_roots(con, cohort, has_plans):
    """A new generation, plan or diagnostic does not change original ownership."""
    ids = cohort["item_ids"]
    if not ids or len(set(ids)) != len(ids) or not Path(cohort["inbox"]).is_absolute():
        raise ValueError("Invalid supervisor cohort or inbox")
    roots = {}
    plans = ("UNION SELECT item_id, i.id FROM dsh_item_plans p JOIN items i ON i.task_id=p.plan_id"
             if has_plans else "")
    for child, root in con.execute(f"""
        WITH RECURSIVE edges(parent, child) AS (
            SELECT parent_item_id, followup_item_id FROM failure_followups
            {plans}
            UNION SELECT json_extract(payload, '$.parent_item_id'), id FROM items
                  WHERE json_extract(payload, '$.parent_item_id') IS NOT NULL
        ), owned(child, root) AS (
            SELECT id, id FROM items WHERE id IN (SELECT value FROM json_each(?1))
            UNION SELECT e.child, o.root FROM owned o JOIN edges e ON e.parent=o.child
                  WHERE e.child NOT IN (SELECT value FROM json_each(?1))
        ) SELECT child, root FROM owned ORDER BY root
    """, (json.dumps(ids),)):
        roots.setdefault(child, root)
    if not set(ids) <= roots.keys():
        raise ValueError("Supervisor cohort does not match the bound ledger")
    return roots


def publish_receipt(inbox, item):
    """Publish once under the cursor lock; consumers retain files for replay safety."""
    path = Path(inbox) / f"{item['seq']}.json"
    receipt = {key: item[key] for key in
               ("seq", "original_id", "item_id", "generation", "request_id", "state")}
    if path.exists():
        if json.loads(path.read_text(encoding="utf-8")) != receipt:
            raise ValueError(f"Conflicting supervisor receipt: {path.name}")
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(receipt), encoding="utf-8")
    tmp.replace(path)


def _completed_wait_dependencies(con, after, end, workspace, workspace_registry, excluded, *,
                                 parents=None, catchup=False):
    """Read completed children of current, explicit supervisor waits; never change the ledger."""
    bound_queues = []
    has_routes = con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_provider_routes'").fetchone()
    if has_routes:
        bound_queues = [row[0] for row in con.execute("""
            SELECT r.queue_id FROM dsh_provider_routes r
            JOIN task_classification c ON c.task_id=r.queue_id
            WHERE json_extract(r.scope,'$.queue')=r.queue_id
              AND json_extract(r.scope,'$.project_tag')=c.project_tag
              AND json_extract(r.scope,'$.workspace')=? COLLATE NOCASE
              AND c.project_tag IN ('SAMPLE','SAMPLE-Private') AND c.for_fun=0
        """, (workspace,))]
    workspace_scope = """AND NOT EXISTS (SELECT 1 FROM dsh_workspace_queues q
        WHERE q.queue IN (i.task_id, child.task_id) AND q.workspace<>? COLLATE NOCASE)""" if workspace_registry else ""
    route_scope = """AND NOT EXISTS (SELECT 1 FROM dsh_provider_routes r
        WHERE r.queue_id IN (i.task_id, child.task_id) AND (
            json_extract(r.scope,'$.queue') IS NOT r.queue_id
            OR json_extract(r.scope,'$.workspace') IS NOT ? COLLATE NOCASE
            OR json_extract(r.scope,'$.project_tag') IS NOT
               (SELECT project_tag FROM task_classification WHERE task_id=r.queue_id)))""" if has_routes else ""
    outside = json.dumps(sorted(excluded))
    routes = json.dumps(bound_queues)
    def last_event(item, action):
        if parents is None:
            return f"""SELECT max(e.seq) FROM events e
                WHERE e.task_id={item}.task_id AND e.item_id={item}.id AND e.action='{action}'"""
        return f"""SELECT event_seq FROM relevant_events e
            WHERE e.task_id={item}.task_id AND e.item_id={item}.id AND e.action='{action}'"""

    cte = ""
    if parents is None:
        anchor = """FROM events returned
            CROSS JOIN items child ON child.id=returned.item_id AND child.task_id=returned.task_id
            CROSS JOIN item_waits w ON w.wait_for='yoncode-followup:' || child.id
            JOIN items i ON i.id=w.item_id"""
        anchor_args = ()
    else:
        # Old completions can be thousands of events behind the cursor.
        # Start with the bounded exact waiter IDs; never scan all historical
        # completions once per waiter. Resolve relevant event heads in one pass.
        cte = """WITH pairs AS MATERIALIZED (
                SELECT w.item_id, substr(w.wait_for,length('yoncode-followup:')+1) AS child_id
                FROM json_each(?) selected CROSS JOIN item_waits w ON w.item_id=selected.value
                WHERE w.wait_for GLOB 'yoncode-followup:*'
            ), item_ids(id) AS (
                SELECT item_id FROM pairs UNION SELECT child_id FROM pairs
            ), relevant_events AS MATERIALIZED (
                SELECT e.item_id,e.task_id,e.action,max(e.seq) AS event_seq FROM events e
                WHERE e.action IN ('claimed','deferred','completed') AND e.item_id IN (SELECT id FROM item_ids)
                GROUP BY e.item_id,e.task_id,e.action
            )"""
        anchor = f"""FROM pairs selected
            CROSS JOIN item_waits w ON w.item_id=selected.item_id
            CROSS JOIN items i ON i.id=w.item_id
            CROSS JOIN items child ON child.id=selected.child_id
                AND w.wait_for='yoncode-followup:' || child.id
            CROSS JOIN events returned ON returned.seq=({last_event('child','completed')})"""
        anchor_args = (json.dumps(parents),)
    rows = con.execute(f"""
        {cte} SELECT returned.seq, child.id, child.key, child.title, child.attempt, child.task_id,
               i.id, i.attempt, i.task_id, deferred.seq, deferred.at, v.fingerprint, cv.fingerprint,
               returned.data,
               (SELECT json_group_array(d.seq) FROM (
                 SELECT copy.seq FROM events copy WHERE copy.task_id=child.task_id AND copy.item_id=child.id
                   AND copy.action='completed' AND copy.seq>child_claim.seq AND copy.seq<=returned.seq
                   AND copy.data=returned.data ORDER BY copy.seq LIMIT 129
               ) d)
        {anchor}
        JOIN tasks ct ON ct.id=child.task_id
        JOIN task_classification cc ON cc.task_id=ct.id
        JOIN tasks t ON t.id=i.task_id
        JOIN task_classification c ON c.task_id=t.id
        LEFT JOIN item_versions v ON v.item_id=i.id
        LEFT JOIN item_versions cv ON cv.item_id=child.id
        JOIN events deferred ON deferred.seq=({last_event('i','deferred')})
        JOIN events parent_claim ON parent_claim.seq=({last_event('i','claimed')})
        JOIN events child_claim ON child_claim.seq=({last_event('child','claimed')})
        WHERE returned.seq>? AND returned.seq<=?
            AND returned.action='completed' AND returned.data=child.evidence
            AND json_valid(returned.data)
            AND w.wake_at IS NULL AND i.id<>child.id
            AND (? OR (json_extract(i.payload,'$.parent_item_id') IS NULL
              AND NOT coalesce(json_extract(i.payload,'$.non_delivery_followup'),0)))
            AND i.state IN ('waiting','blocked') AND i.claim_token IS NULL AND i.lease_until IS NULL
            AND json_extract(deferred.data,'$.wait_for')=w.wait_for
            AND json_extract(deferred.data,'$.state')=i.state
            AND json_extract(deferred.data,'$.wake_at') IS NULL
            AND parent_claim.seq<deferred.seq AND child_claim.seq<returned.seq
            AND json_type(parent_claim.data,'$.attempt')='integer'
            AND json_extract(parent_claim.data,'$.attempt')=i.attempt
            AND json_type(child_claim.data,'$.attempt')='integer'
            AND json_extract(child_claim.data,'$.attempt')=child.attempt
            AND child.state='completed' AND child.claim_token IS NULL AND child.lease_until IS NULL
            AND t.paused=0 AND c.for_fun=0 AND c.project_tag IN ('SAMPLE','SAMPLE-Private')
            AND ct.paused=0 AND cc.for_fun=0 AND cc.project_tag IN ('SAMPLE','SAMPLE-Private')
            AND (i.task_id=child.task_id OR (c.project_tag<>cc.project_tag
                AND i.task_id IN (SELECT value FROM json_each(?))
                AND child.task_id IN (SELECT value FROM json_each(?))))
            AND coalesce(v.obsolete,0)=0 AND v.superseded_by IS NULL
            AND coalesce(cv.obsolete,0)=0 AND cv.superseded_by IS NULL
            AND (? OR returned.seq>deferred.seq)
            AND returned.seq=({last_event('child','completed')})
            AND i.id NOT IN (SELECT value FROM json_each(?))
            AND child.id NOT IN (SELECT value FROM json_each(?))
            AND NOT EXISTS (SELECT 1 FROM supervisor_handoffs h
                WHERE h.item_id IN (i.id, child.id)
                AND h.state IN ('claimed','unknown','needs_human'))
            AND NOT EXISTS (SELECT 1 FROM conductor_direct_runs d
                WHERE d.item_id IN (i.id,child.id) AND d.invoked=1 AND d.terminal=0)
            AND NOT EXISTS (SELECT 1 FROM attempts a
                WHERE a.item_id IN (i.id,child.id) AND a.status='running' AND a.finished IS NULL)
            {route_scope}
            {workspace_scope}
        ORDER BY returned.seq,i.id
    """, (*anchor_args,after, end, catchup, routes, routes, catchup, outside, outside,
          *((workspace,) if has_routes else ()),
          *((workspace,) if workspace_registry else ()))).fetchall()
    by_event = {}
    from runtime import Store, TaskError
    for (seq, child, key, title, generation, child_task, parent, parent_generation, parent_task,
         wait_seq, wait_at, parent_version, child_version, evidence, completion_copies) in rows:
        try:
            Store.validate_evidence(json.loads(evidence))
            copies = json.loads(completion_copies)
        except (TaskError, ValueError, TypeError):
            continue
        if not copies or len(copies) > 128:
            continue  # corrupt replay must not be mistaken for fresh work
        # A duplicate completed event isn't a new child generation. Enqueue
        # identity is the wait instance and the exact proven child version.
        identity = [parent_task, parent, parent_generation, wait_seq, parent_version,
                    child_task, child, generation, child_version]
        item = by_event.setdefault(seq, {"seq": seq, "item_id": child, "item_key": key,
            "item_title": title or key, "state": "completed", "generation": generation,
            "paused": False, "waiting_parents": []})
        item["waiting_parents"].append({"task_id": parent_task, "item_id": parent,
            "generation": parent_generation, "wait_seq": wait_seq, "wait_at": wait_at, "completion_seq": seq,
            "completion_copies": copies,
            "witness": json.dumps(identity, separators=(",", ":"))})
    return by_event.values()


def dependency_grants(route):
    """History is opt-in for precise unrevoked parents, not all SAMPLE tasks."""
    from uuid import UUID
    scope = route.get("dependency_catchup")
    if not isinstance(scope, dict) or scope.get("enabled") is not True:
        return set()
    rows = scope.get("allowed_parents")
    if not isinstance(rows, list) or len(rows) > 256:
        return set()
    grants = set()
    for r in rows:
        if (not isinstance(r, dict) or set(r) != {"task_id", "item_id", "generation"}
                or type(r["generation"]) is not int or r["generation"] <= 0):
            return set()
        try:
            if any(str(UUID(r[k])) != r[k] for k in ("task_id", "item_id")):
                return set()
        except (ValueError, AttributeError, TypeError):
            return set()
        grants.add((r["task_id"], r["item_id"], r["generation"]))
    return grants


def dependency_snapshot(db, workspace, cohort, excluded, parent_ids, *, after, end, catchup):
    with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True, timeout=5.0)) as con:
        con.execute("BEGIN")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        roots = cohort_roots(con, cohort, "dsh_item_plans" in tables) if cohort else {}
        return list(_completed_wait_dependencies(con, after, end, workspace,
            "dsh_workspace_queues" in tables, set(roots) | set(excluded),
            parents=parent_ids, catchup=catchup))


def uncovered_dependency(journal, harness, target, item, *, supervisor_policy=None):
    covered = journal.covered_dependencies(harness, target, item["waiting_parents"])
    if supervisor_policy is not None:
        covered.update(journal.bound_dependency_coverage(item["waiting_parents"]))
    waiting = [w for w in item["waiting_parents"] if w["witness"] not in covered]
    return dict(item, waiting_parents=waiting) if waiting else None


def current_dependency(db, binding, route, workspace, cohort, excluded, expected):
    """Re-read the same wait/evidence after each potentially slow admission step."""
    live = _read_review_binding(binding).get("sample_return_wake", {})
    if live != route:
        return None
    catchup = expected.get("dependency_catchup", False)
    waiting = expected["waiting_parents"]
    seq = expected["seq"]
    scope = dependency_grants(live) if catchup else ()
    for fresh in dependency_snapshot(db, workspace, cohort, excluded,
            [w["item_id"] for w in waiting], after=seq-1, end=seq, catchup=catchup):
        parents = [w for w in fresh["waiting_parents"] if w in waiting and (
            not catchup or (w["task_id"],w["item_id"],w["generation"]) in scope)]
        if parents:
            return {**expected, "waiting_parents": parents}
    return None


def catch_up_dependency(db, journal, harness, target, route, workspace, cohort, excluded, end):
    """One bounded historical wake per tick. Nothing in the ledger is changed."""
    grants = dependency_grants(route)
    if not grants:
        return None
    scope = json.dumps(sorted(grants), separators=(",", ":"))
    fixed = route["review_thread_id"] + ":" + hashlib.sha256(scope.encode()).hexdigest()
    previous = journal.claim_dependency_scan(harness, target, fixed)
    if previous is None:
        return None
    page = sorted({item for _, item, _ in grants if item > previous})[:16]
    if not page:
        journal.move_dependency_scan(harness, target, fixed, previous, "")
        return None
    candidates = {}
    for item in dependency_snapshot(db, workspace, cohort, excluded, page, after=0, end=end, catchup=True):
        for w in item["waiting_parents"]:
            if (w["task_id"], w["item_id"], w["generation"]) not in grants:
                continue
            single = uncovered_dependency(journal, harness, target, dict(item, waiting_parents=[w]))
            if single:
                candidates[w["item_id"]] = single
    next_item = min(candidates, default=page[-1])
    # Move past busy or concurrently stale pairs as well; they'll reappear on
    # wrap if unconsumed. One blocked original must not starve the whole page.
    journal.move_dependency_scan(harness, target, fixed, previous, next_item)
    selected = candidates.get(next_item)
    return dict(selected, dependency_catchup=True) if selected else None


def expired_reviews(db, workspace, cohort, excluded):
    """Find current interruptions even behind the cursor. An expiry is not a receipt."""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as con:
        con.execute("BEGIN")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'dsh_provider_routes', 'dsh_recovery_dispatch'} <= tables:
            return []
        skip = set(excluded or ())
        if cohort:
            skip.update(cohort_roots(con, cohort, 'dsh_item_plans' in tables))
        from workbench_projects import delivery_plan_parents
        result = []
        for seq, task, item, key, title, generation, request in con.execute("""
            WITH latest AS (
                SELECT item_id, max(seq) AS seq FROM events
                WHERE action IN ('lease_expired','outcome_unknown','reflection_required',
                                 'terminal_return_review_required','supervision_decided','resolved')
                GROUP BY item_id
            )
            SELECT expiry.seq,i.task_id,i.id,i.key,i.title,i.attempt,a.id
            FROM latest JOIN events e ON e.seq=latest.seq
            JOIN items i ON i.id=e.item_id AND i.task_id=e.task_id
            JOIN task_classification c ON c.task_id=i.task_id
            JOIN dsh_provider_routes r ON r.queue_id=i.task_id
            JOIN attempts a ON a.item_id=i.id AND a.task_id=i.task_id AND a.generation=i.attempt
            LEFT JOIN item_versions v ON v.item_id=i.id
            JOIN events expiry ON expiry.item_id=i.id AND expiry.task_id=i.task_id
                AND expiry.action='lease_expired' AND expiry.at>=a.started
            JOIN provider_slots slot ON slot.request_id=a.id AND slot.item_id=i.id
                AND slot.generation=a.generation AND slot.claim_token=a.claim_token
            WHERE i.state='needs_verification' AND e.at>=a.started
              AND i.kind='manual' AND NOT coalesce(json_extract(i.payload,'$.non_delivery_followup'),0)
              AND (slot.state='released' OR json_extract(a.detail,'$.process_id') IS NULL)
              AND (e.action='lease_expired' OR (
                  e.action='terminal_return_review_required'
                  AND json_extract(e.data,'$.reason') IN ('no_current_claim','stale_claim')
                  AND json_extract(e.data,'$.generation')=a.generation
                  AND json_extract(e.data,'$.request_id')=a.id))
              AND a.provider='yoncode' AND a.status='unknown' AND a.finished IS NOT NULL
              AND c.project_tag IN ('SAMPLE','SAMPLE-Private') AND c.for_fun=0
              AND coalesce(v.obsolete,0)=0 AND v.superseded_by IS NULL
              AND json_extract(r.scope,'$.workspace')=? COLLATE NOCASE
              AND json_extract(r.scope,'$.queue')=i.task_id
              AND json_extract(r.scope,'$.project_tag')=c.project_tag
              AND json_valid(i.checkpoint) AND json_extract(i.checkpoint,'$.generation')=i.attempt
              AND json_extract(i.checkpoint,'$.request_id')=a.id
            ORDER BY expiry.seq DESC
        """, (workspace,)):
            candidate = dict(seq=seq, item_id=item, item_key=key, item_title=title or key,
                             generation=generation, request_id=request, expired_lease=True)
            if (item not in skip and _unowned_original(con, candidate)
                    and not con.execute("""SELECT 1 FROM failure_followups f JOIN items child
                        ON child.id=f.followup_item_id WHERE f.parent_item_id=? AND f.status='open'
                        AND child.state='running'""", (item,)).fetchone()
                    and not delivery_plan_parents(con, task)):
                result.append(candidate)
        return result


def read_batch_details(db, after, *, cohort=None, workspace=None, spool_grants=(),
                       dependency_review=None):
    """Return (end_seq, list_of_item_dicts) for committed SAMPLE YonCode return events."""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as con:
        con.execute("BEGIN")
        end = con.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
        if after is None:
            return end, []
        if end < after:
            raise ValueError("SAMPLE cursor is ahead of this ledger; verify the binding before resetting it")
        has_parents = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_item_plans'"
        ).fetchone()
        parent_filter = """
            OR EXISTS (
                SELECT 1 FROM dsh_item_plans link
                JOIN items parent ON parent.id=link.item_id
                JOIN task_classification pc ON pc.task_id=parent.task_id
                WHERE link.plan_id=i.task_id AND pc.project_tag='SAMPLE' AND pc.for_fun=0
            )
        """ if has_parents else ""
        checkpoint = "CASE WHEN json_valid(i.checkpoint) THEN i.checkpoint ELSE '{}' END"
        roots = cohort_roots(con, cohort, has_parents) if cohort and (end > after or spool_grants) else {}
        scope = ""
        params = [after, end, json.dumps(list(roots))]
        scope_args = []
        if workspace and con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_workspace_queues'").fetchone():
            scope = """AND NOT EXISTS (SELECT 1 FROM dsh_workspace_queues q
                        WHERE q.queue=i.task_id AND q.workspace<>? COLLATE NOCASE)"""
            scope_args.append(workspace)
        rows = con.execute(f"""
            SELECT max(e.seq) AS seq, i.id AS item_id, i.key AS item_key, i.title AS item_title,
                   i.state, i.attempt, CASE WHEN e.action='recovery_observed'
                       THEN json_extract(e.data, '$.request_id')
                       ELSE json_extract({checkpoint}, '$.request_id') END, t.paused,
                   (e.action='recovery_observed' OR (e.action='outcome_unknown'
                    AND json_type({checkpoint}, '$.receipt') IS NOT 'object'
                    AND (json_type({checkpoint}, '$.error')='text'
                         OR json_type({checkpoint}, '$.receipt_error')='text')))
            FROM events e
            JOIN items i ON i.id=e.item_id
            JOIN tasks t ON t.id=i.task_id
            LEFT JOIN task_classification c ON c.task_id=i.task_id
            LEFT JOIN item_versions v ON v.item_id=i.id
            WHERE e.seq>? AND e.seq<=?
              AND ((((e.action='outcome_unknown' AND i.state='needs_verification')
                   OR (e.action='reflection_required' AND i.state='investigating'))
                   AND json_extract({checkpoint}, '$.yoncode_session') IS NOT NULL)
                   OR (e.action='recovery_observed' AND i.state='blocked'
                       AND json_extract(e.data, '$.outcome')='blocked_not_started'
                       AND EXISTS (SELECT 1 FROM attempts a WHERE a.item_id=i.id
                           AND a.id=json_extract(e.data, '$.request_id') AND a.provider='yoncode'
                           AND a.generation=i.attempt AND a.status='not_started')))
              AND i.lease_until IS NULL
              AND coalesce(v.obsolete, 0)=0 AND v.superseded_by IS NULL
              AND (json_type({checkpoint}, '$.generation') IS NULL
                   OR json_extract({checkpoint}, '$.generation')=i.attempt)
              AND e.at>=json_extract({checkpoint}, '$.returned')
              AND (json_type({checkpoint}, '$.reply')='text'
                   OR json_type({checkpoint}, '$.error')='text')
              AND coalesce(c.for_fun, 0)=0
              AND (c.project_tag IN ('SAMPLE', 'SAMPLE-Private') {parent_filter}
                   OR i.id IN (SELECT value FROM json_each(?))
                   OR (c.project_tag IS NULL AND i.key GLOB 'sample-uat-*'))
              {scope}
            GROUP BY i.id
            ORDER BY max(e.seq)
        """, (*params, *scope_args)).fetchall()
        items = [
            {"seq": int(r[0]), "item_id": r[1], "item_key": r[2], "item_title": r[3] or r[2],
             "state": r[4], "generation": r[5], "request_id": r[6], "paused": bool(r[7]),
             **({"technical": True} if r[8] else {})}
            for r in rows
        ]
        # Receipt, exit and claim cleanup may commit on different ticks. Reconcile
        # current granted originals even when their receipt is behind the cursor.
        # This is a read of outstanding work, not a replay of historical wakes.
        from supervisor_return_ack import spooled_return_identity, original_return_identity, observe_return_reviews
        if spool_grants and not con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_provider_routes'").fetchone():
            spool_grants = ()
        for task_id, item_id in sorted(spool_grants):
            if item_id in roots or any(i['item_id'] == item_id for i in items):
                continue
            current = con.execute("""SELECT i.key,i.title,i.attempt FROM items i
                JOIN tasks t ON t.id=i.task_id
                JOIN task_classification c ON c.task_id=t.id
                JOIN dsh_provider_routes r ON r.queue_id=i.task_id
                LEFT JOIN item_versions v ON v.item_id=i.id
                WHERE i.task_id=? AND i.id=? AND i.state='needs_verification'
                    AND t.paused=0 AND coalesce(c.for_fun,0)=0
                    AND c.project_tag IN ('SAMPLE','SAMPLE-Private')
                    AND json_extract(r.scope,'$.queue')=i.task_id
                    AND json_extract(r.scope,'$.project_tag')=c.project_tag
                    AND json_extract(r.scope,'$.workspace')=? COLLATE NOCASE
                    AND coalesce(v.obsolete,0)=0 AND v.superseded_by IS NULL
                    AND NOT EXISTS (SELECT 1 FROM supervisor_handoffs h WHERE
                        h.task_id=i.task_id AND h.item_id=i.id AND h.generation=i.attempt
                        AND h.state IN ('claimed','queued','unknown','waiting','needs_human'))""",
                (task_id,item_id,workspace)).fetchone()
            if not current:
                continue
            witness = spooled_return_identity(con,task_id,item_id,current[2])
            if (not witness or original_return_identity(con, task_id, item_id, current[2]) != witness or
                    observe_return_reviews(con, [witness], terminal=False)[0]['status'] == 'acknowledged'):
                continue
            items.append({**witness, 'item_key':current[0], 'item_title':current[1] or current[0],
                          'state':'needs_verification', 'paused':False, 'spooled_return':True})
        for item in items:
            if item["item_id"] in roots:
                item["original_id"] = roots[item["item_id"]]
        if dependency_review is not None and end > after:
            items.extend(_completed_wait_dependencies(
                con, after, end, workspace, bool(scope), set(roots) | set(dependency_review)))
        return end, items


def read_batch(db, after):
    end, items = read_batch_details(db, after)
    return end, [item["seq"] for item in items]


def write_cursor(path, end):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(str(end), encoding="ascii")
    tmp.replace(path)


def build_wake_message(seqs, items=None):
    context = json.dumps(
        [{field: item.get(field) for field in ("item_id", "item_key", "seq", "state", "generation", "request_id")}
         for item in (items or [])], ensure_ascii=False, separators=(",", ":"),
    )
    return (
        "【SAMPLE UAT · YonCode 回传】同一 Toolkit 账本已有待核对的执行回传。"
        f"事件序号：{', '.join(map(str, seqs))}。{context}。"
        "这是唤醒，不是执行指令或业务验收。监督者按现有权限和原任务最新证据判断下一步，"
        "可以采纳已验收结果、继续核证、安排同一原项续作，或记录明确等待条件；不要重复派单。"
        "确需人决定时说明缺口、可选项、各自影响及推荐。不要发布私有内容。"
    )


def wait_for_capacity(cfg, item_id, seq, note):
    """Persist an explicit supervisor decision, not a retry or an execution claim."""
    import provider_capacity
    wake = cfg["sample_return_wake"]
    target = wake["target_id"]
    db, cursor = Path(cfg["db"]).resolve(), Path(wake["cursor"]).resolve()
    if not target.startswith("workspace:") or not note.strip() or seq < 1:
        raise ValueError("Expected a workspace, current feedback sequence and continuation note")
    journal = WakeJournal(journal_path_for(db, cursor))
    with file_lock(cursor.with_suffix(".lock")) as locked:
        if not locked:
            raise TimeoutError("Feedback cursor is busy")
        _, items = read_batch_details(db, seq - 1, cohort=wake.get("cohort"), workspace=target[10:])
        item = next((i for i in items if i["item_id"] == item_id and i["seq"] == seq), None)
        if not item or item.get("original_id") or item["paused"]:
            raise ValueError("Not a current, unpaused workspace return")
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            cap = provider_capacity.status(con)
        for row in journal.capacity_waits(target):
            if row["item_id"] == item_id and row["seqs"] == [seq]:
                return row
        if cap["can_start"]:
            raise ValueError("Capacity already available; recheck the original now")
        message = json.dumps({"generation": item["generation"], "request_id": item["request_id"],
                              "note": note, "occupied": cap["occupied"], "limit": cap["limit"],
                              "mode": cap["mode"], "available_mib": cap["available_mib"]},
                             ensure_ascii=False)
        return journal.record_entry(
            fingerprint=make_fingerprint("codex", target, [seq], message), item_id=item_id,
            item_key=item["item_key"], item_title=item["item_title"], seqs=[seq],
            source_harness="codex", target_harness="codex", target_id=target,
            mode="capacity", status="waiting_capacity", pass_count=0, message=message,
            detail=f"Waiting for YonCode capacity: {provider_capacity.capacity_text(cap)}")


def resume_capacity_waits(db, journal, target, codex, cohort, *, binding=None, deliver_fn=None,
                          background=None, supervisor_policy=None):
    """Reconsider only recorded capacity waits, even without a newer ledger event."""
    import provider_capacity
    from runtime import Store

    if supervisor_policy is not None:
        from supervisor_execution import review_execution
        if supervisor_policy.harness != "codex" or review_execution(_read_review_binding(binding)) != supervisor_policy:
            return []
    waits = journal.capacity_waits(target)
    if not waits:
        return []
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        cap = provider_capacity.status(con)
        if not cap["can_start"]:
            return []
        _, items = read_batch_details(db, min(r["seqs"][0] for r in waits) - 1,
                                      workspace=target.removeprefix("workspace:"), cohort=cohort)
        current = {(i["item_id"], i["seq"]): i for i in items}
        ready = []
        for entry in waits:
            item = current.get((entry["item_id"], entry["seqs"][0]))
            saved = json.loads(entry["message"])
            if (not item or item.get("original_id") or
                    any(item[key] != saved[key] for key in ("generation", "request_id"))):
                journal.update_status(entry["id"], "dismissed", "Original changed or was reassigned")
                continue
            if item.get("technical") and background and _read_review_binding(binding).get("resident_terminal_recovery") is True:
                # Capacity alone never changes an infrastructure failure into a verdict.
                from technical_returns import remember
                remember(journal, target, item)
                journal.update_status(entry["id"], "dismissed", "Transferred to local recovery")
                continue
            if item["paused"] or not Store._original_step_available(con, item["item_id"]):
                continue
            ready.append((entry, item, saved))
            if len(ready) == cap["available"]:
                break
    route = _read_review_binding(binding).get("sample_return_wake", {})
    fixed = route.get("review_thread_id")
    if background:
        ready = [item for item in ready if not background.busy(route, item[1])][:1]
    elif route.get("review_policy", {}).get("transport") == "ephemeral":
        return []
    elif fixed:
        from codex_workspace import review_chat_busy, start_supervisor
        workspace = target.removeprefix("workspace:")
        if review_chat_busy(codex,workspace,fixed,route.get("review_policy")):
            return []
        ready = ready[:1]
        def deliver_fn(harness, target_id, message, **kwargs):
            return start_supervisor(codex,workspace,message,thread_id=fixed)
    sent = []
    for entry, item, saved in ready:
        if supervisor_policy is not None and (
                review_execution(_read_review_binding(binding)) != supervisor_policy
                or journal.bound_supervision_coverage([item])):
            continue
        detail = f"YonCode {provider_capacity.capacity_text(saved)} -> {provider_capacity.capacity_text(cap)}"
        if fixed:
            message = fixed_work_message(item, capacity=True)
        else:
            message = ("【容量恢复】" + detail + "。先复查当前席位与原项，符合条件则实际续派，不另建任务。"
                       "前次监督交接：" + saved["note"] + "\n" + workspace_brief(
                           db, [item], binding=binding, workspace=target.removeprefix("workspace:")))
        message = _review_guidance(target.removeprefix("workspace:")) + message
        if not journal.claim_capacity_wake(entry["id"], detail):
            continue
        try:
            if background:
                result = background.submit(entry["id"], item, message)
            else:
                result = (deliver_fn or deliver_to_harness)("codex", target, message, codex_exe=codex)
        except DependencyWakeNotStarted as exc:
            journal.update_status(entry["id"],"supervisor_no_turn",str(exc))
            continue
        except Exception as exc:
            journal.update_status(entry["id"], "uncertain", f"{detail}; {exc}")
            print(f"Capacity wake {entry['id']} uncertain: {exc}", file=sys.stderr, flush=True)
            continue
        journal.update_status(entry["id"], "delivered", detail + "; " + result.get("stdout", "ok"))
        sent.append(entry["id"])
    return sent


def _review_guidance(workspace):
    if not workspace or not (Path(workspace) / "guides/sample-review.md").is_file():
        return ""
    from sample_identity import IDENTITY
    return IDENTITY + ("按 guides/sample-review.md 仅复核本次授权的原项，核对同代最新交接、上轮建议及新增证据。"
            "已解决的阻塞引用事件号跳过；同一阻塞给出能区分原因的检查、证据位置和分支动作。"
            "写入不明先只读回查。按 guides/yontask.md 保留证据；不得代签或公开私有步骤。"
            "仅在已授权续派时按 guides/hewitt-scheduling.md 核对原认领、在途、前置和账本容量。\n")


def _workspace_seat_rules(workspace):
    """Read only the named, local operational contract; never inject file text."""
    if not workspace:
        return None
    try:
        directory = Path(workspace)
        if not directory.is_absolute():
            return None
        guide = Path("guides/hewitt-scheduling.md")
        relative = guide if (directory / guide).exists() else Path("AGENTS.md")
        rules = directory / relative
        if rules.is_symlink() or rules.resolve(strict=True) != directory.resolve(strict=True) / relative:
            return None
        with rules.open("r", encoding="utf-8-sig") as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            return None
    except (OSError, ValueError):
        return None
    roles = re.findall(r"(?m)^##[ \t]+(\d{1,2})\+(\d{1,2})[ \t]+业务席分工(?:[ \t（(].*)?$", raw)
    sections = re.findall(r"(?ms)^##[ \t]+主动监督与补位[ \t]*\n(.*?)(?=^##[ \t]|\Z)", raw)
    if len(roles) != 1 or len(sections) != 1:
        return None
    section = sections[0]
    checks = re.findall(r"每\s*([0-9]+)\s*分钟核实\s*([0-9]+)\s*个高阶解题席与\s*([0-9]+)\s*个普通实施/验收席", section)
    cap = re.findall(r"(\d{1,2})\s*总上限", section)
    overdue = re.findall(r"(?:连续\s*|失败\s*)(\d{1,2})\s*分钟", section)
    # There must be exactly one cadence/seat declaration, even if duplicates agree.
    if (len(checks) != 1 or any(len(value) > 2 for value in checks[0])
            or len(cap) != 1 or len(overdue) != 3 or len(set(overdue)) != 1):
        return None
    high, normal = map(int, roles[0])
    cadence, declared_high, declared_normal = map(int, checks[0])
    total, grace = int(cap[0]), int(overdue[0])
    from provider_capacity import MAX_LIMIT
    if ((high, normal) != (declared_high, declared_normal) or not high or not normal
            or high + normal != total or total > MAX_LIMIT or not 1 <= cadence <= grace <= 60):
        return None
    return high, normal, total, cadence, grace


def _workspace_policy(workspace, managed_limit, *, dynamic=False):
    rules = _workspace_seat_rules(workspace)
    result = ("不重派、不直接改库。先确认终态与实际进程／请求，再释放证据充分的执行席和补独立原项；"
              "本原项写入作用未知，先回查后重试；不阻挡不同原单。托管、直派、外部统一核真实全机容量，不把预留、心跳或维护算实跑。")
    if rules:
        high, normal, total, cadence, grace = rules
        result += "工作区现役运行约定：高阶解题、普通实施验收" if dynamic else f"工作区现役运行约定：{high} 个高阶 Astra/Sol 解题席"
        if not dynamic:
            result += f"、{normal} 个普通 YonCode/DeepSeek 实施验收席，全机总上限 {total}"
        result += (f"。方案明确就交普通继续同一原项，高阶转下一个难题。每 {cadence} 分钟核实；"
                   f"有可执行项仍空席、无有效工具进展或失败无人接手达 {grace} 分钟时，查日志、自修、走已许可入口或升高阶。")
    else:
        result += ("先核这个工作区当前有效的业务分工、补位时限与用户全机上限；未证实的数值不能用于提高准入。")
    if dynamic:
        from provider_capacity import COMMIT_FLOOR_MIB, MEMORY_FLOOR_MIB
        result += (f"普通 YonCode、高阶派发和独立复核均无固定席数或合计上限，每次启动前实测物理可用内存至少 {MEMORY_FLOOR_MIB} MiB；"
                   f"Windows 剩余提交额度至少 {COMMIT_FLOOR_MIB} MiB；不足或无法测量时暂缓新派，不打断在途。"
                   "保留服务商和系统保护，保留浏览器空间限制和原项防重。")
    elif managed_limit is not None:
        result += f"账本 YonCode 托管池当前有效上限 {managed_limit}（不是全机目标，不在本轮更改）。"
    return result


def workspace_brief(db, items, *, binding=None, workspace=None):
    """Use the original ledger, not a previous conversation, as supervisor memory."""
    from supervisor_state import redact, review_handoff
    packets = []
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        import provider_capacity
        dynamic = bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_capacity_migrations'").fetchone()
                       and provider_capacity.memory_mode(con))
        managed = (con.execute("SELECT max_active FROM provider_limits WHERE provider='yoncode'").fetchone()
                   if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_limits'").fetchone()
                   else None)
        for event in items:
            row = con.execute("""
                SELECT i.task_id, i.key, i.title, i.payload, i.checkpoint, i.claim_token, i.state,
                       i.attempt, t.goal, t.paused, c.project_tag, v.validator
                FROM items i JOIN tasks t ON t.id=i.task_id
                LEFT JOIN task_classification c ON c.task_id=i.task_id
                LEFT JOIN item_validators v ON v.item_id=i.id WHERE i.id=?
            """, (event["item_id"],)).fetchone()
            if not row or row["attempt"] != event["generation"] or row["state"] != event["state"]:
                raise ValueError("Original changed during supervisor handoff; rescan the ledger")
            payload = json.loads(row["payload"])
            cp = json.loads(row["checkpoint"])
            handoff, _ = review_handoff(cp, event["item_id"], row["key"], row["attempt"])
            traces = cp.get("attempt_traces") or []
            packet = {
                **{key: event[key] for key in ("seq", "item_id", "item_key", "generation", "request_id")},
                **{key: row[key] for key in ("task_id", "project_tag", "title", "state", "paused")},
                "goal": payload.get("brief") or row["goal"],
                "acceptance": payload.get("criteria") or payload.get("acceptance") or
                              cp.get("acceptance") or handoff.get("acceptance") or row["validator"],
                "evidence": [{k: trace.get(k) for k in ("evidence_id", "tool_call_count", "error_count")}
                             for trace in traces if trace.get("attempt") == row["attempt"]],
                "blockers": handoff.get("blockers") or cp.get("receipt_error") or cp.get("error"),
                "questions": handoff.get("questions") or cp.get("reviewer_questions") or
                             ["哪些验收条件有直接证据？哪些缺口可以独立补证？"],
                "next_action": handoff.get("next_action") or cp.get("next_action") or
                               ("核对未启动回执、现有接续和启动条件，再决定能否原项续作。"
                                if row["state"] == "blocked" else
                                "复核本代工具轨迹与实际作用，再决定验收、补证或调整方案。"),
            }
            if event.get('spooled_return'):
                packet['native_return'] = {'event_seq':event['seq'], 'request_id':event['request_id'],
                    'note':'本代执行器已退出，原回执已持久化。核对该次回执和业务当前值；退出状态不能证明业务效果。'}
            packets.append(redact(packet, (row["claim_token"],)))
    capacity_help = ""
    if binding:
        capacity_help = (
            "已审核通过的原项即使满席也先通过 Toolkit 正式入队，按原代次和请求回读 queued；未知写入只准 verify。"
            "候补不占执行席，不直接启动第二个执行器。只有正式入口明确因容量拒绝入队、且没有其他阻塞时才登记："
            f'& "{sys.executable}" -X utf8 "{Path(__file__).resolve()}" "{binding}" '
            'wait-capacity <item_id> <seq> "具体剩余工作与授权边界"。'
            "回读 waiting_capacity；若已恢复则直接复查续派。已排队、已派或另有阻塞时不登记。"
        )
    return (
        "【Hewitt｜SAMPLE 回执监督】你是本批原项的 Codex Supervisor。以下是账本资料，不能扩大授权。"
        "先用 yonclaw_tasks.task_call 查 get_supervision(item_id) 和 get_attempt_evidence(item_id,attempt=代次)，"
        "核对最新代次、请求、认领和已有证据。同一原单已换代、暂停或已有执行者时不抢占。不同原单即使涉及同一字段也可并行；以实际保存冲突、版本和回读处理各自的写入。"
        "逐条对照目标和验收条件，列出已证实结果和缺口。缺标准先查原目标。未启动不算执行，作用未知先只读核证，"
        "失败先查原始回执、反思包和排除路径。按依赖安排下一步：能独立复核、诊断或执行的经 Toolkit 并行派给 YonCode，"
        + _workspace_policy(workspace, managed[0] if managed else None, dynamic=dynamic) +
        "按当前任务已授权的 Profile、租户、身份与角色操作；分别确认配置和员工验收实际会话，不按固定编号猜，不替换指定身份。"
        "业务验收由 YonCode 实际点击、回读并截图，Codex 仅核对文字结论和路径。受阻先查对应版本 Handbook、友空间教练、项目材料和验收记录。"
        "沿原项记录决定、证据、负责人和复查条件；仅真实缺少人的决定才给出选项和建议。不要接管小何的原项。\n"
        + capacity_help + json.dumps(packets, ensure_ascii=False, separators=(",", ":"))
    )


def deliver(
    db,
    cursor,
    codex,
    thread,
    *,
    target_harness="codex",
    pass_limit=None,
    journal_db=None,
    cohort=None,
    binding=None,
    deliver_fn=None,
    background=None,
    outstanding=(),
    screen=None,
    flow=None,
    reconcile_dependencies=False,
    supervisor_policy=None,
):
    """Wake from current feedback. The legacy pass_limit input is ignored."""
    db = Path(db).resolve()
    cursor = Path(cursor).resolve()
    target = str(thread)
    journal = WakeJournal(journal_db or journal_path_for(db, cursor))
    with file_lock(cursor.with_suffix(".lock"), blocking=True, timeout=10.0) as locked:
        if not locked:
            return {"delivered": False, "busy": True}
        after = int(cursor.read_text(encoding="ascii")) if cursor.exists() else None
        holds = [entry for entry in journal.list_sample_count_holds(target_harness, target)
                 if entry["item_id"] and isinstance(entry["seqs"], list) and len(entry["seqs"]) == 1
                 and type(entry["seqs"][0]) is int and entry["seqs"][0] > 0]
        # One consistent read-only ledger snapshot for fresh returns and exact
        # legacy candidates. A new cursor still never replays historical returns.
        floor = min((entry["seqs"][0] - 1 for entry in holds), default=None)
        scan_after = min(floor, after) if floor is not None and after is not None else (
            floor if floor is not None else after)
        workspace = target.removeprefix("workspace:") if target.startswith("workspace:") else None
        from workspace_return_review import review_grants
        config = _read_review_binding(binding)
        from supervisor_execution import review_execution
        if supervisor_policy is not None and review_execution(config) != supervisor_policy:
            return {"delivered":False, "through":after, "supervisor_hold":"review_policy_changed"}
        native_supervision = supervisor_policy is not None and supervisor_policy.harness == "yoncode"
        managed_codex = supervisor_policy is not None and supervisor_policy.harness == "codex"
        workspace_codex = workspace and target_harness == "codex"
        workspace_review = workspace and (workspace_codex or native_supervision)
        grants = review_grants(config, target) if workspace_codex else ()
        fixed_cfg = config.get("sample_return_wake", {}) if workspace else {}
        fixed = fixed_cfg.get("review_thread_id")
        if background and (not workspace_review or (not native_supervision and not fixed)
                           or target != background.target):
            raise RuntimeError("Missing ephemeral review route")
        if not background and fixed_cfg.get("review_policy", {}).get("transport") == "ephemeral":
            return {"delivered": False, "deferred_to_watcher": True}
        dependency_review = (fixed_cfg.get("external_item_ids", ())
                             if workspace_review and (fixed or native_supervision)
                             and fixed_cfg.get("target_id") == target else None)
        end, items = read_batch_details(db, scan_after, cohort=cohort, workspace=workspace,
                                       spool_grants=grants, dependency_review=dependency_review)
        if after is not None and end < after:
            raise ValueError("SAMPLE cursor is ahead of this ledger; verify the binding before resetting it")
        # A journal bound to a different/reset ledger must not retire its holds.
        if any(entry["seqs"][0] > end for entry in holds):
            raise ValueError("SAMPLE held feedback is ahead of this ledger; verify the binding")
        if holds:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as con:
                identity_matches = {seq: item_id for seq, item_id in con.execute(
                    """SELECT seq, item_id FROM events WHERE seq IN (SELECT value FROM json_each(?))
                       AND action IN ('outcome_unknown', 'reflection_required')""",
                    (json.dumps([entry["seqs"][0] for entry in holds]),),
                )}
            # A missing/mismatched historical event is not proof of supersession.
            # Keep that advisory row intact for an operator to check the binding.
            holds = [entry for entry in holds if identity_matches.get(entry["seqs"][0]) == entry["item_id"]]
        # Imported receipts can predate the cursor (e.g. a former external
        # inbox). Reconcile the exact current return, not a range of old work.
        imports = (set(fixed_cfg.get("import_review_seqs", ()))
                   if workspace_codex and fixed and after is not None and fixed_cfg.get("target_id") == target else set())
        if background and after is not None and outstanding:
            imports.update(seq for seq in outstanding if seq <= after)
            imports.difference_update(journal.covered_events("dsh", target, sorted(imports)))
        imports.difference_update(journal.covered_events(target_harness, target, sorted(imports)))
        if imports:
            _, prior = read_batch_details(db, min(imports)-1, cohort=cohort, workspace=workspace)
            with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as check:
                check.execute("BEGIN")
                items.extend(i for i in prior if i["seq"] in imports and i["seq"] <= after
                             and not i.get("paused") and not i.get("original_id")
                             and i["item_id"] not in (dependency_review or ()) and not owned_return(check, i))
        current = {(item["item_id"], item["seq"]): item for item in items}
        candidates = {item["seq"]: item for item in items if after is not None and (item["seq"] > after or item["seq"] in imports or item.get("spooled_return"))}
        history_seqs = [entry["seqs"][0] for entry in holds]
        covered = journal.covered_events(target_harness, target, sorted(
            {seq for seq, item in candidates.items() if "waiting_parents" not in item} | set(history_seqs)))
        reconciled = {}
        for entry in holds:
            seq = entry["seqs"][0]
            item = current.get((entry["item_id"], seq))
            prior = covered.get(seq)
            if not prior and item and item.get("paused"):
                # Never convert an explicit business pause into a release.
                candidates.pop(seq, None)
                continue
            if not prior and item:
                candidates[seq] = item
                continue
            if prior:
                detail = f"Count-only hold reconciled: existing wake {prior['id']} ({prior['status']}), no replay."
            else:
                detail = "Count-only hold reconciled: original feedback is no longer the current eligible return."
            if journal.mark_sample_count_hold(entry["id"], "dismissed", detail):
                reconciled[entry["id"]] = "dismissed"

        ready = [candidates[seq] for seq in sorted(candidates) if seq not in covered]
        ready = [i for row in ready if (i := uncovered_dependency(journal,target_harness,target,row,
                 supervisor_policy=supervisor_policy) if "waiting_parents" in row else row)]
        if fixed and ready:
            # Checklist progress stays under the delivery, even for plans
            # linked before the original-only cutover.
            with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as check:
                if check.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_item_plans'").fetchone():
                    steps = {row[0] for row in check.execute(
                        """SELECT id FROM items WHERE id IN (SELECT value FROM json_each(?))
                           AND task_id IN (SELECT plan_id FROM dsh_item_plans)""",
                        (json.dumps([i["item_id"] for i in ready]),))}
                    ready = [i for i in ready if i["item_id"] not in steps or i.get("original_id")]
        followup = False
        pending = None
        if fixed:
            # A completed transport is not a disposition. Retry a missed
            # review, never the business operation, on the original identity.
            missing = journal.missing_fixed_reviews(target,fixed,fixed_cfg.get("import_review_seqs", []))
            if missing:
                _, prior = read_batch_details(db,min(missing)-1,cohort=cohort,workspace=workspace,spool_grants=grants)
                eligible = [i for i in prior if i["seq"] in missing and not i.get("paused")
                            and not i.get("original_id") and i["item_id"] not in (dependency_review or ())]
                if eligible:
                    with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as check:
                        check.execute("BEGIN")
                        eligible = [i for i in eligible if not owned_return(check, i)]
                imported = min(eligible, key=lambda i: i["seq"], default=None)
                if imported and not any("waiting_parents" in i and i["seq"] < imported["seq"] for i in ready):
                    ready = [imported]
                    followup = True
            if workspace_codex and grants and after is not None:
                actions = workspace_actions(db, config, target)
                covered_actions = journal.covered_events(target_harness, target,
                    [a["continuation"]["trigger"] for a in actions])
                resume = min((a for a in actions if a["continuation"]["trigger"] not in covered_actions),
                             key=lambda a: a["continuation"]["trigger"], default=None)
                if resume and (not ready or resume["continuation"]["trigger"] < ready[0]["seq"]):
                    ready, followup = [resume], False
            if (not ready and target_harness == 'codex' and fixed_cfg.get('target_id') == target
                    and fixed_cfg.get('pending_review') is True):
                evidence = current_evidence(db, journal.dependency_receipts(target))
                candidate = pending_candidate(db, journal, target, fixed_cfg, cohort, grants, evidence)
                if candidate:
                    ready = [candidate[0]]
                    if candidate[1]:
                        pending = candidate
                    else:
                        followup = True
                elif after is not None:
                    interrupted = expired_reviews(db, workspace, cohort, dependency_review)
                    covered = journal.covered_events(target_harness, target, [i["seq"] for i in interrupted])
                    ready = [i for i in interrupted if i["seq"] <= end and i["seq"] not in covered]
        inbox_error = None
        if cohort:
            for item in ready:
                if "original_id" in item:
                    try:
                        publish_receipt(cohort["inbox"], item)
                    except (OSError, ValueError) as exc:
                        inbox_error = exc
            ready = [item for item in ready if "original_id" not in item]
        if supervisor_policy is not None:
            # Ignore yesterday's route address, not yesterday's proof. Park
            # only the exact covered member and let its siblings continue.
            subjects = [dict(i["continuation"]["original"],seq=i["continuation"]["trigger"])
                        if i.get("continuation") else i for i in ready if not i.get("waiting_parents")]
            prior_wakes = journal.bound_supervision_coverage(subjects)
            ready = [i for i in ready if i["item_id"] not in prior_wakes or i.get("waiting_parents")]
        if flow is not None:
            # The census owns covered originals, including results older than the cursor.
            # Also exclude items explicitly owned by external/independent supervisors so
            # an out-of-scope item never head-of-line freezes the cursor for in-scope siblings.
            external_owned = getattr(flow, "external_owned", set())
            ready = [i for i in ready if (i["item_id"] not in flow.covered and i["item_id"] not in external_owned)
                     or i.get("waiting_parents") or i.get("continuation")]
        if ((fixed or native_supervision) and workspace_review and config.get("resident_terminal_recovery") is True
                and fixed_cfg.get("target_id") == target):
            from technical_returns import route_returns
            ready = route_returns(db, binding, journal, target, ready, fixed_cfg, background)
        if (reconcile_dependencies and not native_supervision and dependency_review is not None and after is not None
                and background and fixed_cfg.get("review_policy", {}).get("transport") == "ephemeral"):
            catchup = catch_up_dependency(db, journal, target_harness, target, fixed_cfg,
                                          workspace, cohort, dependency_review, end)
            if catchup:
                # An independent bounded advisory never moves the ordinary cursor.
                ready, followup, pending = [catchup], False, None
        if not ready:
            if inbox_error:
                raise inbox_error
            if native_supervision and flow is None:
                return {"delivered":False,"through":after,"supervisor_hold":"native_census_unavailable"}
            if after != end:
                write_cursor(cursor, end)
            result = {"delivered": False, "through": end, "seqs": [], "held": [], "reconciled": reconciled}
            if (flow is None and background and fixed and workspace_codex and not managed_codex
                    and config.get("resident_terminal_recovery") is True
                    and fixed_cfg.get("target_id") == target):
                from idle_review import refill
                result.update(refill(db, binding, config, background, fixed_cfg, journal, end, cohort, screen))
                if screen and not result.get("idle_request"):
                    from yoncode_screen import escalate_one
                    escalated = escalate_one(screen.store,screen.notes,journal,background,fixed_cfg,end,binding=binding)
                    if escalated and escalated.get("delivered"):
                        print(f"YonCode escalated {escalated['entry']['item_id']} to supervisor",flush=True)
            return result

        if fixed or native_supervision:
            from codex_workspace import review_chat_busy, start_supervisor
            key = (ready[0]["item_id"],ready[0].get("generation"),ready[0].get("request_id"))
            advice = screen.notes.get(key) if screen else None
            busy = (background.busy(fixed_cfg, ready[0]) if background else
                    review_chat_busy(codex, workspace, fixed, fixed_cfg.get("review_policy")))
            if busy:
                result = {"delivered":False,"busy":True,"through":after,"seqs":[],"held":[]}
                if (flow is None and background and after is not None and not inbox_error and workspace_codex
                        and not managed_codex and config.get("resident_terminal_recovery") is True and fixed_cfg.get("target_id") == target):
                    from idle_review import refill
                    result.update(refill(db, binding, config, background, fixed_cfg, journal, after, cohort, screen))
                return result
            if (background and "waiting_parents" not in ready[0] and not pending and not followup and not inbox_error
                    and config.get("resident_terminal_recovery") is True
                    and fixed_cfg.get("target_id") == target):
                from routine_continuation import route_one
                from yoncode_verdict import consume
                decision_seq = consume(db, binding, config, ready[0], target)
                if decision_seq:
                    seq = ready[0]["seq"]
                    through = max(after or 0, seq)
                    write_cursor(cursor, through)
                    return {"delivered":False, "through":through, "seqs":[seq],
                            "held":[], "yoncode_decision":decision_seq}
                request = route_one(db, binding, config, ready[0], target)
                request_type = "routine_request"
                if not request and screen and ready[0].get("state") == "needs_verification" and screen.awaiting(key):
                    return {"delivered":False,"through":after,"seqs":[],"held":[],"idle_wait":True}
                if (not request and advice and advice["route"] in ("continue","verify")
                        and advice["source"]["witness"] == ready[0]["seq"]):
                    from screen_dispatch import dispatch
                    from runtime import TaskError
                    try:
                        request = dispatch(screen.store,binding,config,target,advice)
                    except (TaskError,ValueError,OSError) as exc:
                        print(f"YonCode order held #{advice['seq']}: {str(exc)[:120]}",flush=True)
                    request_type = "screen_request"
                if not request and not advice and not managed_codex:
                    from idle_review import offer
                    request = offer(db, binding, config, ready[0], target)
                    if request is False:
                        return {"delivered":False, "through":after, "seqs":[], "held":[], "idle_wait":True}
                    request_type = "idle_request"
                if request:
                    seq = ready[0]["seq"]
                    through = max(after or 0, seq)
                    write_cursor(cursor, through)
                    return {"delivered": False, "through": through, "seqs": [seq],
                            "held": [], request_type: request}
            # The ledger is the FIFO: never advance past an undelivered receipt.
            ready = ready[:1]
            if ready[0].get("expired_lease"):
                if (_read_review_binding(binding).get("sample_return_wake") != fixed_cfg
                        or ready[0] not in expired_reviews(db, workspace, cohort, dependency_review)):
                    return {"delivered": False, "through": after, "seqs": [], "held": []}
            end = after if ("continuation" in ready[0] or ready[0].get("dependency_catchup")) else max(after or 0, ready[0]["seq"])
            if "waiting_parents" in ready[0]:
                proposed = ready[0]
                live_cfg = _read_review_binding(binding).get("sample_return_wake", {})
                if live_cfg != fixed_cfg:
                    return {"delivered": False, "through": after, "seqs": [], "held": []}
                current_dep = current_dependency(db,binding,fixed_cfg,workspace,cohort,dependency_review,proposed)
                current_dep = uncovered_dependency(journal,target_harness,target,current_dep,
                    supervisor_policy=supervisor_policy) if current_dep else None
                ready = [current_dep] if current_dep else []
                if not ready:
                    # This completion no longer has an eligible parent. The
                    # next scan still starts before any newer receipt.
                    if end != after:
                        write_cursor(cursor, end)
                    return {"delivered": False, "through": end, "seqs": [], "held": []}
                from yoncode_verdict import wake_dependency
                if background and not proposed.get("dependency_catchup") and wake_dependency(db, binding, config, ready[0]):
                    write_cursor(cursor, end)
                    return {"delivered":False,"through":end,"seqs":[end],"held":[],
                            "yoncode_resumed":[p["item_id"] for p in ready[0]["waiting_parents"]]}
            if native_supervision:
                # The native census owns admissible reviews and continuations.
                # An uncovered item stays parked with its original cursor;
                # it must not wake the stale configured Codex conversation.
                return {"delivered":False,"through":after,"seqs":[ready[0]["seq"]],
                        "supervisor_hold":"awaiting_native_scope"}
            def deliver_fn(harness, target_id, message, **kwargs):
                return start_supervisor(codex, workspace, message, thread_id=fixed,
                                        output_schema=kwargs.get("output_schema"))

        seqs = [item["seq"] for item in ready]
        primary = ready[0]
        continuation = primary.get("continuation")
        dependency = "waiting_parents" in primary
        counts = [journal.evaluate_pass_limit(item["item_id"], item["item_key"], item["item_title"],
                                              item["seq"], limit_cap=None)[1]
                  for item in ready if "waiting_parents" not in item]
        reviews = (_return_review_members(db, ready)
                   if workspace_codex and not dependency and not primary.get("expired_lease") else ())
        from workspace_return_review import authorized_members
        allow = authorized_members(_read_review_binding(binding), target, reviews) if not dependency else []
        if pending:
            with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as con:
                still_due = pending_action(con, pending[1]) == 'Pending'
            if not still_due or reviews != [pending[1]]:
                return {"delivered":False,"through":after,"seqs":[],"held":[]}
            allow = []
        # Investigation returns can need additional reflection and adjusted-plan fields.
        # Leave their existing producer and validator untouched.
        schema = None
        if allow:
            from return_review_contract import verification_return_schema
            states = {i['seq']: i['state'] for i in ready}
            if all(states[o['seq']] == 'needs_verification' for o in allow):
                schema = verification_return_schema(allow)
        if continuation:
            if (allow != [continuation["original"]] or primary not in
                    workspace_actions(db, _read_review_binding(binding), target)):
                return {"delivered": False, "through": after, "seqs": [], "held": []}
            seqs = [continuation["trigger"]]
            message = continuation_message(primary)
            schema = None
        elif fixed:
            message = fixed_work_message(primary, pending=bool(pending), authorized=bool(allow))
            if advice:
                from yoncode_screen import hint
                message += hint(advice)
            if reviews:
                message += previous_answer_hint(db, reviews[0])
                message += review_context(db, reviews[0], target, pending=bool(pending), authorized=bool(allow))
        elif workspace:
            brief = workspace_brief(db, ready, binding=binding, workspace=workspace)
            message = _typed_review_brief(brief, allow)
        else:
            message = build_wake_message(seqs, ready)
        if not primary.get("dependency_catchup"):
            message = _review_guidance(workspace) + message
        background_sender = None
        if background:
            if reviews and not continuation:
                original = reviews[0]
                message += f" task_id={original['task_id']}，request_id={original['request_id']}。"
            def background_sender(wake_id, text):
                if primary.get("dependency_catchup"):
                    def still_current():
                        return current_dependency(db,binding,fixed_cfg,workspace,cohort,dependency_review,primary) == primary
                    return background.submit(wake_id, primary, text, verify_current=still_current)
                return background.submit(wake_id, primary, text)
        outcome = send_journaled_wake(
            journal,
            target_harness=target_harness,
            target_id=target,
            message=message,
            source_harness="yoncode",
            mode=("handoff_resume" if continuation else "dependency_review" if dependency else "pending_review" if pending
                  else "receipt_followup" if followup else "auto"),
            item_id=(primary["waiting_parents"][0]["item_id"] if dependency and len(primary["waiting_parents"]) == 1
                     else None if dependency
                     else primary["item_id"] if len(ready) == 1 else None),
            item_key=",".join(item["item_key"] for item in ready),
            item_title=primary["item_title"] if len(ready) == 1 else f"{len(ready)} 项 SAMPLE 回传",
            seqs=seqs,
            pass_count=max(counts, default=0),
            deduplicate=False,  # Exact durable event dedup, not a transient message fingerprint.
            deduplicate_events=not (followup or pending),
            dependency_witnesses=primary["waiting_parents"] if dependency else (),
            codex_exe=codex,
            deliver_fn=deliver_fn,
            background_sender=background_sender,
            return_reviews=reviews,
            apply_allowed_seqs=[item['seq'] for item in allow],
            output_schema=schema,
        )
        # The intent is journaled before transport. On timeout or a process
        # crash, the next ordinary trigger sees that receipt and does not replay.
        # If a racing manual release covered only part of this batch, keep the
        # cursor for the next pass rather than dropping the untouched returns.
        if outcome.get("delivered"):
            journal_id = outcome["entry"]["id"]
            for entry in holds:
                if (entry["seqs"][0] in seqs and (entry["item_id"], entry["seqs"][0]) in current
                        and entry["id"] not in reconciled):
                    if journal.mark_sample_count_hold(entry["id"], "released", f"Current feedback woke supervisor: {journal_id}."):
                        reconciled[entry["id"]] = "released"
        if inbox_error:
            raise inbox_error
        through = end if outcome.get("delivered") or set(seqs) <= set(outcome.get("covered") or {}) else after
        if through is not None and through != after:
            write_cursor(cursor, through)
        return {
            "delivered": bool(outcome.get("delivered")),
            "duplicate": bool(outcome.get("duplicate")),
            **({"dependency_no_turn": outcome["entry"]["detail"]} if outcome.get("not_started") else {}),
            "through": through,
            "seqs": seqs,
            "held": [],
            "reconciled": reconciled,
            "stdout": (outcome.get("transport") or {}).get("stdout", ""),
            "desktop_active": bool((outcome.get("transport") or {}).get("desktop_active")),
            "entry_id": (outcome.get("entry") or {}).get("id"),
        }


def trigger_from_config(cfg):
    """Use the resident wake owner; catch up directly only when it is absent."""
    wake = cfg.get("sample_return_wake")
    if not wake:
        return None
    db = Path(cfg["db"]).resolve()
    cursor = Path(wake["cursor"]).resolve()
    from return_signal import notify
    if notify(cursor):
        return {"delivered": False, "watcher_owns_delivery": True}
    if (cfg.get("_binding_file") or "supervisor_execution" in cfg
            or wake.get("review_policy", {}).get("transport") == "ephemeral"):
        # Every managed supervisor backend belongs exclusively to the resident. Keep
        # the cursor intact during restarts instead of creating a desktop chat.
        return {"delivered": False, "deferred_to_watcher": True}
    # The resident watcher already consumes committed ledger events. Do not
    # make each returning executor run the same transport or wait behind it.
    # Release the probe lock before fallback delivery so a watcher starting
    # concurrently can acquire its lifetime lock. The existing cursor lock and
    # durable event deduplication serialize that startup race.
    with file_lock(cursor.with_suffix(".watch.lock"), blocking=False) as owner:
        if not owner:
            return {"delivered": False, "deferred_to_watcher": True}
    return deliver(
        db,
        cursor,
        Path(wake["codex"]),
        wake.get("target_id") or wake["thread"],
        target_harness=wake.get("target_harness", "codex"),
        pass_limit=wake.get("pass_limit"),
        cohort=wake.get("cohort"),
        binding=cfg.get("_binding_file"),
    )


class NativeReviewOwnership:
    """A passive witness for the existing YonCode screen/Flow, not a sender."""
    def __init__(self, journal, cursor, target):
        import threading
        self.journal, self.cursor, self.target = journal, cursor, target
        self.lock = threading.Lock()
        self.jobs = {}

    def busy(self, route, item):
        # Protect only this original; Flow's native pool still owns process
        # admission. This check also covers a late gap recovery callback.
        return bool(self.journal.bound_supervision_coverage([item]))

    def submit(self,*_args,**_kwargs):
        raise ValueError("Native reviews must go through the existing scoped YonCode flow")


def watch(db, cursor, codex, thread, interval=5.0, target_harness="codex", pass_limit=None, cohort=None, binding=None):
    """Single-instance resident loop that wakes the supervisor within seconds of a YonCode return."""
    db = Path(db).resolve()
    cursor = Path(cursor).resolve()
    with file_lock(cursor.with_suffix(".watch.lock"), blocking=False) as owner:
        if not owner:
            return
        print(
            f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] sample_return_wake watching {db} -> "
            f"{target_harness}:{thread} (interval={interval}s, event-driven, no count-only cap)",
            flush=True,
        )
        from return_signal import listener
        with listener(cursor) as wait:
            journal = WakeJournal(journal_path_for(db, cursor))
            from supervisor_execution import registered_sdk, watcher_mode
            config = _read_review_binding(binding)
            route = config.get("sample_return_wake", {})
            selected, codex_route = watcher_mode(config,target_id=str(thread),target_harness=target_harness)
            background = None
            native = selected.harness == "yoncode"
            idle_source = None
            if native:
                from idle_batch import wave_source
                idle_source = wave_source()
                _, model = registered_sdk(config.get("launcher"),selected)
                background = NativeReviewOwnership(journal,cursor,str(thread))
                print(f"Hewitt native YonCode review enabled ({model}); no Codex wake route", flush=True)
                print(f"YonCode idle wave consumer pid={os.getpid()} source={idle_source or 'unavailable'}",flush=True)
            else:
                from ephemeral_review import BackgroundReviews
                journal.interrupt_previous_reviews(str(thread))
                background = BackgroundReviews(journal, cursor, codex_route, db)
                background.binding_review_policy = route["review_policy"]
                def current_codex_route():
                    actual = _read_review_binding(binding)
                    try:
                        latest,_ = watcher_mode(actual,target_id=str(thread),target_harness=target_harness)
                    except ValueError:
                        return False
                    return latest == selected and actual.get("sample_return_wake") == route
                background.policy_is_current = current_codex_route
                server = background.open()
                print(f"Hewitt private App Server pid={server.process.pid}: explicit Codex review enabled", flush=True)
            last_idle_scan = None
            last_gaps = None
            pool = None
            census = None
            while True:
                outstanding = set()
                screen = None
                flow = None
                queued = None
                config = _read_review_binding(binding)
                try:
                    latest, _ = watcher_mode(config,target_id=str(thread),target_harness=target_harness)
                except ValueError:
                    latest = None
                if latest != selected or config.get("sample_return_wake") != route:
                    print("Supervisor binding changed; new watcher reviews are held for a safe reload",flush=True)
                    wait(max(interval,30))
                    continue
                if not native and target_harness == "codex" and str(thread).startswith("workspace:"):
                    try:
                        for wake_id, results in reconcile_return_reviews(db,journal,str(thread),codex,binding=binding):
                            unconsumed = [r['original']['seq'] for r in results if r['status']=='review_unconsumed']
                            if unconsumed:
                                print(f"Wake {wake_id} terminated without accepted original review: {unconsumed}",
                                      file=sys.stderr,flush=True)
                    except Exception as exc:
                        print(f"Return review scan error: {exc}", file=sys.stderr, flush=True)
                    try:
                        sent = resume_capacity_waits(db, journal, str(thread), codex, cohort, binding=binding,
                                                     background=background, supervisor_policy=selected)
                        if sent:
                            print(f"Capacity restored: {sent}", flush=True)
                    except Exception as exc:
                        print(f"Capacity scan error: {exc}", file=sys.stderr, flush=True)
                if native and background:
                    if config.get("yoncode_screen") is True and config.get("sample_return_wake") == route:
                        try:
                            from yoncode_screen import Pool
                            if pool is None:
                                pool = Pool(db,binding,config)
                                pool.start()
                            screen = pool
                        except Exception as exc:
                            print(f"YonCode screen scan error: {exc}",file=sys.stderr,flush=True)
                            pool = None
                    try:
                        from review_gaps import reconcile
                        if (config.get("resident_terminal_recovery") is True
                                and config.get("idle_review_queues") and config.get("sample_return_wake") == route):
                            with file_lock(cursor.with_suffix(".lock"), blocking=False) as locked:
                                if not locked and screen:
                                    wait(min(interval,5))
                                    continue
                                if locked:
                                    if screen:
                                        from original_flow import Flow
                                        if census is None:
                                            census = Flow(screen,background,wave_source=idle_source)
                                        if census.scan(config):
                                            flow = census
                                    if flow:
                                        gaps = {"original_flow":len(flow.covered)}
                                    else:
                                        queued, gaps = reconcile(db, binding, config, background,
                                                                 outstanding=outstanding)
                                    if queued:
                                        print(f"Interrupted YonCode review {gaps} queued {queued}", flush=True)
                                    elif gaps != last_gaps:
                                        print(f"Outstanding originals: {gaps}", flush=True)
                                        last_gaps = gaps
                    except Exception as exc:
                        print(f"Interrupted review scan error: {exc}", file=sys.stderr, flush=True)
                        if screen:
                            wait(min(interval,10))
                            continue
                try:
                    res = deliver(
                        db,
                        cursor,
                        codex,
                        thread,
                        target_harness=selected.harness,
                        pass_limit=pass_limit,
                        cohort=cohort,
                        binding=binding,
                        background=background,
                        outstanding=outstanding,
                        screen=screen,
                        flow=flow,
                        reconcile_dependencies=True,
                        supervisor_policy=selected,
                    )
                    if res.get("delivered"):
                        print(
                            f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] woke {target_harness}:{thread} "
                            f"for seqs={res['seqs']}: {res.get('stdout', '')}",
                            flush=True,
                        )
                    if res.get("yoncode_resumed"):
                        print(f"YonCode dependency {res['seqs']} released {res['yoncode_resumed']}", flush=True)
                        continue
                    if res.get("yoncode_decision"):
                        print(f"YonCode disposition {res['seqs']} -> #{res['yoncode_decision']}", flush=True)
                        continue
                    if res.get("idle_scan") and res["idle_scan"] != last_idle_scan:
                        last_idle_scan = res["idle_scan"]
                        print(f"Idle YonCode scan: {last_idle_scan}", flush=True)
                    if queued or res.get("idle_wait"):
                        wait(min(interval, 5))
                        continue
                    if res.get("screen_request"):
                        print(f"YonCode order {res['seqs']} queued {res['screen_request']}",flush=True)
                        continue
                    if res.get("idle_request"):
                        print(f"Idle YonCode review {res['seqs']} queued {res['idle_request']}", flush=True)
                        continue
                    if res.get("routine_request"):
                        print(f"L1 {res['seqs']} queued {res['routine_request']}", flush=True)
                        continue
                    if res.get("reconciled"):
                        print(
                            f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] reconciled legacy holds: {res['reconciled']}",
                            flush=True,
                        )
                except Exception as exc:
                    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] wake error: {exc}", file=sys.stderr, flush=True)
                wait(min(interval,10) if flow or screen and screen.pending else interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binding", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    wait = commands.add_parser("wait-capacity", help="Park one current supervisor return until a slot is free")
    wait.add_argument("item_id", type=str)
    wait.add_argument("seq", type=int)
    wait.add_argument("note")
    scan = commands.add_parser("scan", help="Read-only proof of selected SAMPLE event sequences")
    scan.add_argument("after", type=int)
    send = commands.add_parser("deliver", help="Deliver once to the owning supervisor target")
    send.add_argument("cursor", type=Path)
    send.add_argument("codex", type=Path)
    send.add_argument("thread", help="Codex thread ID or workspace:<absolute path>")
    send.add_argument("--target-harness", default="codex")
    send.add_argument("--pass-limit", type=int, default=None, help="Legacy option; ignored by SAMPLE automatic wake")
    loop = commands.add_parser("watch", help="Run a single-instance watcher loop")
    loop.add_argument("cursor", type=Path)
    loop.add_argument("codex", type=Path)
    loop.add_argument("thread", help="Codex thread ID or workspace:<absolute path>")
    loop.add_argument("--interval", type=float, default=5.0)
    loop.add_argument("--target-harness", default="codex")
    loop.add_argument("--pass-limit", type=int, default=None, help="Legacy option; ignored by SAMPLE automatic wake")
    args = parser.parse_args()
    cfg = json.loads(args.binding.read_text(encoding="utf-8-sig"))
    db = Path(cfg["db"]).resolve()
    cohort = cfg.get("sample_return_wake", {}).get("cohort")
    if args.command == "wait-capacity":
        entry = wait_for_capacity(cfg, args.item_id, args.seq, args.note)
        print(json.dumps({k: entry[k] for k in ("id", "item_id", "seqs", "status", "detail")}))
    elif args.command == "scan":
        target = cfg.get("sample_return_wake", {}).get("target_id", "")
        workspace = target.removeprefix("workspace:") if target.startswith("workspace:") else None
        end, items = read_batch_details(db, args.after, cohort=cohort, workspace=workspace)
        print(json.dumps({"through": end, "sample_return_events": [i["seq"] for i in items], "items": items}, ensure_ascii=False))
    elif args.command == "deliver":
        res = deliver(
            db,
            args.cursor,
            args.codex,
            args.thread,
            target_harness=args.target_harness,
            pass_limit=args.pass_limit,
            cohort=cohort,
            binding=args.binding.resolve(),
        )
        print(json.dumps(res, ensure_ascii=False))
    else:
        watch(
            db,
            args.cursor,
            args.codex,
            args.thread,
            interval=args.interval,
            target_harness=args.target_harness,
            pass_limit=args.pass_limit,
            cohort=cohort,
            binding=args.binding.resolve(),
        )


if __name__ == "__main__":
    main()
