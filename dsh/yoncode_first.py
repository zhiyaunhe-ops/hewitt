"""Self-review within one authorized YonCode session, before the terminal receipt."""
import json
import re
import time

from providers import _write_json
from sample_identity import IDENTITY
from work_handoff import read_receipt

GUIDE = IDENTITY + """
新原单试点：你是第一层 Supervisor。先执行原目标，能直接完成就完成。
每轮回传前核证据、排除已失败路径、选择下一项判别检查。不得为试点刻意分轮。
仅当尚未完成且本轮纯读取、无待核副作用，下一步是原权限内可立即执行的不同检查，
可在 toolkit.return.v1 的唯一 partial result 中附加
"self_review":{"route":"inspect","effects":"none","fact":"从本轮成功工具输出逐字摘取的一条非敏感业务事实（无新事实填空串）"}。
同时填 error、next；next 必须给出对照对象、判据和下一动作。不要用时间或随机 ID 当事实。
有写入、权限/登录、未知结果、版本冲突、等待外部条件、需人判断或最终验收时，直接按原协议交接，不填 self_review。
"""
FOLLOW = """你仍是同一原单的 YonCode 第一层 Supervisor。独立复核刚才提出的下一步，
在原授权内完成它及可直接推进的剩余工作。不得扩大目标、复做已有检查、重放写入或忽略真实阻塞。
保留前轮关键证据和未决事项，按最初相同的 assignment_id、key 和完整回执协议返回。
本次已返回 {count} 轮，连续 {stale} 轮未核到新事实。没有新的判别检查立即交接。"""
STOP = re.compile(r"权限|授权|登录|验证码|版本冲突|写入|待核|超时|审批|人工|等待|拒绝|"
                  r"\b(401|403|denied|forbidden|permission|login|approval|timeout|unknown|conflict|pending)\b", re.I)


def eligible(con, cfg, item, keys):
    fence = cfg.get("yoncode_first_after_seq")
    if (type(fence) is not int or fence < 0 or item["attempt"] != 1 or len(keys) != 1
            or cfg.get("project_tag") not in ("SAMPLE", "SAMPLE-Private")
            or item.get("_one_shot_intent") or item.get("_dsh_recovery_request")
            or any(item["payload"].get(k) for k in ("parent_item_id", "source_task",
                    "related_original_item_id", "non_delivery_followup", "track_only", "intake"))):
        return False
    return bool(con.execute("""SELECT 1 FROM events WHERE action='item_added'
        AND task_id=? AND item_id=? AND seq>?""", (item["task_id"], item["id"], fence)).fetchone())


class FirstReview:
    def __init__(self, item, keys, request, folder):
        self.item, self.keys = item, keys
        self.path = folder / "yoncode-first.json"
        self.log = dict(item=item["id"], task=item["task_id"], request=request, rounds=[])
        self.seen = set()
        self.stale = 0
        self.reset()

    def reset(self):
        self.started = time.time()
        self.outputs = []
        self.failed = False

    def observe(self, event):
        if event.get("sessionUpdate") == "error":
            self.failed = True
        if event.get("sessionUpdate") not in ("tool_call", "tool_call_update"):
            return
        status = event.get("status")
        if status in ("failed", "cancelled", "canceled"):
            self.failed = True
        if status == "completed":
            result = event.get("rawOutput") or event.get("result") or event.get("content")
            if result:
                self.outputs.append(str(result)[:32000])

    def review(self, reply, stop, active):
        try:
            receipt = read_receipt(reply, self.item["id"], self.keys)
        except ValueError:
            receipt = {}
        entries = receipt.get("results") or []
        entry = entries[0] if len(entries) == 1 else {}
        review = entry.get("self_review")
        review = review if isinstance(review, dict) else {}
        fact = review.get("fact")
        fact = fact.strip() if isinstance(fact, str) else ""
        identity = re.sub(r"\s+|[0-9a-f]{8}-[0-9a-f-]{27}|\d{10,}", "", fact.lower())
        gained = (8 <= len(identity) and len(fact) <= 240 and identity not in self.seen
                  and any(fact in output for output in self.outputs))
        if gained:
            self.seen.add(identity)
        self.stale = 0 if gained else self.stale + 1
        rounds = self.log["rounds"]
        outcome = entry.get("outcome")
        if outcome == "observed":
            decision = "acceptance_review"
        elif (stop != "end_turn" or active or self.failed or receipt.get("receipt_issues")
              or outcome != "partial" or entry.get("failure_receipt")
              or entry.get("reported_outcome") != "partial"
              or review.get("route") != "inspect" or review.get("effects") != "none"
              or not isinstance(entry.get("next"), str) or not entry["next"].strip()
              or STOP.search(str(entry.get("error")) + " " + entry["next"])):
            decision = "standard_review"
        elif self.stale >= 3:
            decision = "stalled"
        elif len(rounds) + 1 >= 10:
            decision = "limit"
        else:
            decision = "continue"
        rounds.append(dict(start=self.started, end=time.time(), outcome=outcome,
                           gained=gained, stale=self.stale, decision=decision))
        _write_json(self.path, self.log)
        return decision
