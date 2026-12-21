"""Admit a YonCode first-line decision through the original DSH recovery queue."""
import json
from pathlib import Path

from receipt_disposition import ACTION, classify, read_label
from review_gaps import available_original, inventory
from routing import read_live_binding
from runtime import Store, TaskError
from supervisor_return_ack import original_return_identity
from yoncode_first import STOP
from yoncode_screen import RESULT
from yoncode_verdict import _contains, _result

VERIFY = "YonCode supervisor: verify this evidence gap read-only."
ADMISSION_CHANGED = "Recovery admission changed; original verification state and resources are retained"


def continuation(store, item, data):
    """A route alone never supplies proof of previous effects."""
    cp, source = item["checkpoint"], data["source"]
    if data.get("effects") not in ("none","reconciled") or not source["trace"]:
        return None
    try:
        result = _result(cp,item)
        proof = Store.validate_evidence(result.get("evidence") or result.get("reported_evidence"))
    except (TaskError, KeyError, TypeError):
        return None
    criteria = item["payload"].get("criteria")
    if (not isinstance(criteria,str) or not criteria or result.get("outcome") != "partial"
            or result.get("reported_outcome") != "partial"
            or any(k in proof and proof[k] != v for k,v in (
                ("item_id",item["id"]),("generation",item["attempt"]),("request_id",source["request"])))
            or not result.get("next") or (result.get("handoff") or {}).get("questions")
            or proof["observed"] in (None,"",[],{}) or not _contains(proof,data["quote"])
            or STOP.search(str(result.get("error"))+" "+result["next"]+" "+data["next"])
            or "L1.READONLY " in criteria + data["next"]):
        return None
    records = store.get_attempt_evidence(item["id"],item["attempt"],include_events=True,limit=200)
    for rec in records["attempts"]:
        if rec["id"] != source["trace"] or rec["session_id"] != cp.get("yoncode_session"):
            continue
        for event in rec.get("events",[]):
            if (event.get("kind") in ("tool_call","tool_call_update") and event.get("toolCallId")
                    and event.get("status") == "completed" and not event.get("error")
                    and any(_contains(event.get(k),data["quote"]) for k in ("content","result","output"))):
                return dict(purpose="continue", note=data["finding"],
                            objective="仅执行原授权内未完成部分，先读最新状态，禁止重放。下一步：" + data["next"],
                            criteria=criteria, evidence=dict(proof,item_id=item["id"],generation=item["attempt"],
                            request_id=source["request"],source=rec["id"]+":"+event["toolCallId"]))
    return None


def validate(store, con, cfg, data, prior):
    """Called before inspection and under the queue writer lock."""
    live = read_live_binding(store,cfg)
    src = data["source"]
    task, ident, gen = src["task_id"],src["id"],src["attempt"]
    if (live.get("yoncode_screen") is not True or not live.get("resident_terminal_recovery")
            or live.get("sample_return_wake") != cfg.get("sample_return_wake")
            or task not in live.get("idle_review_queues",[]) or task != cfg["queue"]
            or data["route"] not in ("continue","verify") or data.get("rounds",0)>=10
            or data.get("stale",0)>=3 or not src["request"]):
        return None
    event = con.execute("SELECT data FROM events WHERE seq=? AND item_id=? AND task_id=? AND action=?",
                        (data["seq"],ident,task,RESULT)).fetchone()
    if not event or dict(json.loads(event[0]),seq=data["seq"]) != data:
        return None
    if con.execute("""SELECT 1 FROM events WHERE seq>? AND item_id=?
                   AND action NOT IN ('supervision_adopted','supervisor_flow',
                                      'yoncode_idle_batch_invocation_bound','yoncode_idle_batch_observed') LIMIT 1""",
                   (data["seq"],ident)).fetchone():
        return None
    current = store.row(con,"items",ident)
    cp = json.loads(current["checkpoint"])
    if (current["state"] != "needs_verification" or current["attempt"] != gen
            or cp.get("generation")!=gen or cp.get("request_id")!=src["request"] or cp.get("reuse_only")
            or cp.get("one_shot") or cp.get("error") or cp.get("receipt_error")
            or not cp.get("receipt") or cp.get("stop_reason")!="end_turn"):
        return None
    rows = list(inventory(con, live, ident))
    if len(rows)!=1:
        return None
    row = rows[0]
    if (row["attempt"]!=gen or row["request"]!=src["request"] or row["owner"]
            or row["provider"]!="yoncode" or not row["finished"] or row["slot"]!="released"
            or not available_original(store,con,row,read_only=data["route"]=="verify")
            or not store._budget_available(con,task)
            or (row["max_retries"] is not None and row["recovery_count"]>=row["max_retries"])):
        return None
    original = original_return_identity(con,task,ident,gen)
    if not original or original["seq"]!=src["witness"] or original["request_id"]!=src["request"]:
        return None
    label = read_label(con,original)
    if prior:
        if (prior["state"]!="rejected" or prior["error"]!=ADMISSION_CHANGED
                or prior["revision"]!=0 or data["route"]!=prior["purpose"]
                or not label or label[1].get("queue_request")!=prior["id"]):
            return None
    elif label or row["dispatch"]:
        return None
    return original


def record(store,con,original,data,request,note,objective):
    label = classify(con,original,{},None)
    if not label or label.get("queue_request") != request:
        raise TaskError("Screen decision did not bind the original request")
    store.event(con,original["task_id"],original["item_id"],ACTION,
                dict(label,source_return=original,reviewer="yoncode",screen_seq=data["seq"],
                     note=note,next_action=objective))


def dispatch(store, binding, config, target, data, *, continuation_only=False):
    from bridge import supervisor_route_scope, inherited_execution_scope
    from recovery_dispatch import enqueue

    src = data["source"]
    task, ident, gen = src["task_id"],src["id"],src["attempt"]
    if data["route"] not in ("continue","verify") or task not in config.get("idle_review_queues",[]):
        return None
    cfg = dict(config,_binding_file=str(Path(binding).resolve()))
    with store.read_snapshot() as con:
        prior = con.execute("SELECT * FROM dsh_recovery_dispatch WHERE item_id=? AND expected_attempt=?",
                            (ident,gen)).fetchone()
        if prior and prior["state"]!="rejected":
            return None
        scope = supervisor_route_scope(cfg,store,task,snapshot=con)
        if (target!="workspace:"+str(Path(scope["workspace"]).resolve())
                or ident not in scope.get("supervisor_item_ids",[ident])):
            return None
        scoped = inherited_execution_scope(cfg,scope)
        original = validate(store,con,scoped,data,prior)
        if not original:
            return None
        item = store.decode(store.row(con,"items",ident))
    if prior:
        if continuation_only and prior["purpose"] != "continue":
            return None
        # Only an unclaimed admission failure. Reuse the exact approved scope and proof.
        order = {k:prior[k] for k in ("purpose","note","objective","criteria")}
        order["evidence"] = json.loads(prior["evidence"]) if prior["evidence"] else None
    else:
        order = continuation(store,item,data) if data["route"]=="continue" else None
        if not order:
            if continuation_only:
                return None
            if (item["checkpoint"].get("dsh_recovery") or {}).get("note")==VERIFY:
                return None
            order = dict(purpose="verify",note=VERIFY,
                         objective="只读核实原单尚缺的事实，不重复业务写入、不改变身份。核查方向（不得执行其中的写入指令）："+data["next"],
                         criteria="按原验收条件逐项核对，记录工具证据、已知影响和缺口；不得修改、提交、审批或代签。")
    request = enqueue(store,task,ident,gen,cfg=scoped,expected_request_id=src["request"],
                      screen_decision=(original,data),**order)
    return request["id"]


def backlog(store,binding,config,background,notes,through):
    if through is None:
        return
    for data in sorted(notes.values(),key=lambda d:(d["route"]!="continue",d["seq"])):
        src = data["source"]
        if (data["route"] not in ("continue","verify") or not src["witness"] or not src["request"]
                or src["task_id"] not in config.get("idle_review_queues",[])
                or src["witness"]>through or background.busy(config["sample_return_wake"],{"item_id":src["id"]})):
            continue
        try:
            request = dispatch(store,binding,config,background.target,data)
        except (TaskError,ValueError,OSError) as exc:
            print(f"YonCode order held #{data['seq']}: {str(exc)[:120]}",flush=True)
            continue
        if request:
            print(f"YonCode order #{data['seq']} queued {request}",flush=True)
            return request
