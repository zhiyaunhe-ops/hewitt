"""Extract compact SAMPLE work facts from human Codex rollout events.

Only lifecycle timestamps, stage labels, result categories, and a short local
thread title leave this reader. Never index prompts, answers, or tool payloads.
"""
from dataclasses import dataclass, field
from datetime import datetime
import json
import re

from codex_turns import first_original, human_session, human_start


SAMPLE = re.compile(r"(?<![a-z0-9])sample(?:uat)?(?![a-z0-9]|\.net\b)|示例(?:二期|项目|费控)", re.I)
PROJECT_PATH = re.compile(r"(?:^|[\\/])(?:sampleuat[-_]|sample[-_](?:uat|phase|tail|config|finance)|sample[\\/])", re.I)
BUSINESS = re.compile(
    r"费用|费控|报销|借款|还款|预付|垫付|发票|票据|凭证|押金|退款|核销|报账|佣金|单据|工单模板|"
    r"差旅|出差|礼品篮|福利单|探亲|加班餐|合同租期|月租|交易类型|审批流|加签|贴签|组织架构|"
    r"汇率|供应商付款|预提税|代扣税|兜底税|税额|限额|预算控制|银企直连|蓝图|培训|讲义|"
    r"(?<![a-z])(?:uat|wht|vat|payment|invoice|expense|reimbursement|commission|workflow|"
    r"advance request|workshop|business development|otm01|ent01|trvl01|rbsm\d+|ses_comm\d+)(?![a-z])", re.I)
TOOLING = re.compile(
    r"(?<![a-z])(?:hewitt|hud|tailscale|billion.context|harness|eval|supervisor|github|pending issue)(?![a-z])|"
    r"调度|派工|接管|自动解阻|传输层|任务状态|后台管理|评估机制|没合并|插件|频繁退出|验收逻辑|"
    r"快速通道|快车道|MCP.{0,4}执行层|商业化|对外售卖|兜售|yoncode.{0,8}进度|进度.{0,6}yoncode|"
    r"(?:优化|评估|排查|升级|安装).{0,14}(?:MCP|Dots|浏览器)|MCP.{0,12}(?:性能|适配|瓶颈)", re.I)
REOPEN = re.compile(
    r"(?:还是|仍然?|依旧|又|照样|并没|并未).{0,8}(?:不行|没好|有问题|报错|没生效|失败|不对|没修好|没解决)|"
    r"(?:没|未|没有)(?:彻底)?(?:解决|修好|修复)(?:这个|问题|呀|啊|[了，。！\s]|$)|"
    r"(?:回归|验收|复测)(?:失败|没过|不通过)|\bstill (?:broken|fail\w*|not working)\b", re.I)
REQUEST_FIX = re.compile(r"修复|改掉|修好|修一下|解决|实施|修改|修正|调整|配置好|发布到|\bfix\b", re.I)
DIAGNOSE = re.compile(r"排查|查明|确认|核对|定位|为什么|怎么回事|原因|怎么配|检查|查一下|查找|\b(?:why|diagnose|find)\b", re.I)
DELEGATED = re.compile(r"派给|派单|交给|转给|安排.{0,12}去|(?:让|叫).{0,8}(?:YonCode|Dots)|(?:YonCode|Dots).{0,9}(?:验收|复测|验证)", re.I)
VERIFY = re.compile(r"验收|回归|复测|复验|实测|实单验证|员工端验证|实际验证|\b(?:acceptance test|retest|regression|verify|validate)\b", re.I)
NO_VERIFY = re.compile(r"(?:不用|无需|不必|不要|不需要|别再|不做|不走|没做|未做).{0,10}(?:验收|验证|回归|实测|复测)|"
                       r"不验收|未验收|待验收|没有验收|验收报告|验收逻辑|不用测试")
VERIFY_REQUEST = re.compile(
    r"^(?:(?:好|行|好的|继续|那|现在|再|先|就|请|帮我|你|去|来|做|跑|一下|一下子|重新|直接|自己|实际|按原流程|[ ，,。])+)?"
    r"(?:验收|复测|复验|回归|实测|验证|测试一下)|"
    r"(?:请|你|帮我|再|重新|跑|做|都|去|给我|开始).{0,30}(?:验收|复测|回归|验证一下|实测一下)|"
    r"^(?:please\s+)?(?:verify|retest|validate|run (?:the )?regression)\b", re.I)
CHECK_START = re.compile(
    r"(?:现在|接下来|下一步|开始|转到|转入|进入|准备|继续|随后|再来|正在|下面|我来|我去).{0,22}"
    r"(?:验收|回归|复测|复验|实测|实际验证|员工端验证|跑.{0,6}实际单据)|"
    r"(?:已修复|已更新|已发布|已改好).{0,14}(?:再|然后|去).{0,8}(?:验收|复测|回归|实测)|"
    r"(?:starting|now running|next.{0,6}run).{0,12}(?:acceptance test|retest|regression)", re.I)
FIX_START = re.compile(r"(?:现在|接下来|转回|回到|重新|继续|正在|开始).{0,12}(?:修复|修改|调整|排查|修正|改脚本|改配置|实施)")
ACCEPT_RUN = re.compile(r"验收|回归|复测|复验|实测|(?:员工|实际|发布后|保存后|原单).{0,18}(?:验证|测试|重开)|"
                        r"验证.{0,10}(?:生效|修复|流程|原单|保存|弹窗)|\b(?:verify|retest|regression)\b", re.I)

# Scope is the personal worklog. No pattern here constitutes business acceptance.
UNRESOLVED = re.compile(
    r"(?:未|还没|没有|尚不能|并非|无法|不能|暂时没法|没能|并没有).{0,5}(?:修复|改好|修好|解决|完成修改|完成配置|生效|成功保存|改动)|"
    r"(?:修复|解决|保存|配置|修改)(?:仍然?|暂时)?(?:失败|未完成|受阻|待处理)|"
    r"尚未完成[，。]|仍未完成|未能完成|没找到|未找到|没法复现|未能复现|没有复现|未复现|"
    r"(?:错误|问题|报错)(?:依然|仍然?|还)(?:存在|出现|在)|尚未发布|还没发布|未确认修改|现在停了|"
    r"\b(?:not (?:yet )?(?:fixed|resolved|implemented)|unresolved|fix (?:pending|failed)|still broken)\b", re.I)
STATUS_ONLY = re.compile(
    r"已(?:重新|经|成功|分别)?(?:登记|派发|派单|派给|安排|排队|交给|转交|转给|接单|入账|建单|启动|续派|追加实施项)|"
    r"正在(?:定位|排查|修复|处理|执行|运行)|待你确认|需要你(?:先|决定|确认|提供)|等你(?:确认|决定)|"
    r"我(?:将|会|打算|准备)|(?:建议|计划|准备|下一步|接下来)(?:先|把|改|是|做|按|用|如下|：)|"
    r"^(?:please confirm|i will|i'll|pending|blocked)\b", re.I)
OUTCOMES = (
    ("修复", re.compile(r"已(?:经)?[^，,。；！\n未没]{0,24}?(?:修复|修正|解决|修好|改好|消除|恢复|纠正|改回)|"
                      r"(?:修好|改好|修复|解决|修正|问题解决|问题处理)(?:了|完成|完毕|成功)|"
                      r"已不再(?:报错|出现|拦截)|\b(?:fixed|resolved|corrected|repaired)\b", re.I)),
    ("配置", re.compile(r"已(?:经)?[^，,。；！\n未没]{0,24}?(?:配置完成|更新|配置到|配置好|配置并|改为|改成|调整|修改|生效|上线|"
                      r"启用|停用|替换|隐藏|移除|取消|删除|统一|发布|同步到|保存成功|跑通|开启|切换为|改完|部署)|"
                      r"(?:配置|修改|调整|更新|发布|同步|设置|改动|替换|配置项)(?:已)?(?:完成|成功|生效|好了)|"
                      r"(?:已配置|已同步|已改)(?:[，。！\s]|$)|\b(?:configured|updated|implemented|deployed|removed|enabled)\b", re.I)),
    ("交付", re.compile(r"已[^，,。；！\n未没]{0,15}(?:交付|生成|整理好|上传|发出|发给|群发|补发|修订|写好|做好|补齐|补进|补全|补上|准备好|整理完成|发送)|"
                      r"设计(?:方案)?已(?:出|提交|完成)|方案已制定|"
                      r"(?:交付|上传|生成|制作|编写|整理)(?:完成|成功|好了)|\b(?:delivered|uploaded|prepared|sent)\b", re.I)),
    ("定位", re.compile(r"根因(?:是|已|为|[:：])|原因(?:是|已查明|[:：])|查清(?:了|楚了)|查到了|找到了|"
                      r"(?:已|已经).{0,8}(?:查明|定位|查清)|(?:root cause|cause) (?:is|identified)", re.I)),
)
COMPLETE = re.compile(r"^(?:进度[:：]?\s*)?(?:[1-9]\d*/[1-9]\d*\s*)?(?:已完成|已经完成|完成了|已处理|完成修改|搞定了|搞定|全部完成|done|completed)(?:[。！!，,:：\s]|$)", re.I)
PRIVATE = re.compile(r"密码|验证码|密钥|口令|账号[:：]|凭据|[a-z]:[\\/]|https?://|[/\\]|@|(?:api.?key|secret|bearer|password)\b|"
                     r"\d{7,}|[a-z0-9_-]{24,}|[<>]", re.I)
TOPICS = (
    ("项目周报", r"周报|weekly report"), ("项目迁移", r"迁移|切换生产|cutover"),
    ("单据模板", r"ui\s*模板|列表态|电脑版"), ("页面脚本", r"\bjs\b|加载|脚本"),
    ("部门与 BU", r"\bbu\b|业务单元"), ("UAT 启动会", r"启动会"),
    ("审批流程", r"审批流|加签|贴签|workflow|审批节点|审批条件"), ("差旅报销", r"差旅|出差|trvl01|travel"),
    ("招待费", r"招待费|礼品篮|ent01|entertainment"), ("加班餐", r"加班餐|otm01|overtime meal"),
    ("佣金", r"佣金|commission"), ("押金退款", r"押金|deposit refund"), ("员工福利", r"福利|探亲"),
    ("发票", r"发票|invoice|选票"), ("费用报销", r"报销|费用单|expense|reimbursement"),
    ("借还款", r"借款|还款|advance request|loan"), ("税额", r"vat|wht|预提税|代扣税|税额"),
    ("组织架构", r"组织架构|分管领导|部门负责人"), ("汇率", r"汇率|exchange rate"),
    ("预算", r"预算|budget"), ("供应商付款", r"供应商付款|supplier payment"),
    ("业务蓝图", r"蓝图|blueprint"), ("培训材料", r"培训|workshop|培训课件|讲义"),
    ("UAT", r"\buat\b|测试案例"),
)
ISSUE_TOPICS = tuple((title, re.compile(pattern, re.I)) for title, pattern in TOPICS)


def _plain(text):
    text = text.split("<oai-mem-citation>", 1)[0].split("<environment_context>", 1)[0]
    text = re.sub(r"\[([^\]]{1,100})\]\([^\n)]*\)", r"\1", text)
    return re.sub(r"[*#\x60✅✔️]", "", text).strip()


def topic(text):
    labels = [label for label, pattern in ISSUE_TOPICS if pattern.search(text)]
    if len(labels)>1 and "UAT" in labels:
        labels.remove("UAT")
    return " · ".join(labels[:2])


def safe_title(title):
    label = " ".join(title.split()) if isinstance(title, str) else ""
    if not label or len(label) > 80 or PRIVATE.search(label) or label.startswith(("=", "+", "-", "@")):
        return ""
    return label


def classify_answer(text, question):
    """Return a delivered result type, not a successful turn-end or a plan."""
    answer = _plain(text[:1800])
    if not answer:
        return ""
    # A missing or deferred check must not veto a delivered solution.
    lead = re.sub(r"(?:暂时|尚|还)?(?:未|没|没有|无需|不用)(?:单独|进行|完成|通过|做|走|业务|员工端|独立|正式|实际|过|跑|做过)*"
                  r"(?:验收|验证|回归|实测|测试|复测|复核|核验)", "", answer[:260])
    if UNRESOLVED.search(lead[:130]):
        return ""
    if re.search(r"自动解阻|调度机制|浏览器插件|Hewitt (?:已|原单)|执行器已|独立切换|续派|实际派工|派工进度", lead[:85], re.I):
        return ""
    if re.match(r"^(?:已(?:经|分别|成功)?(?:派单|派给|安排|交给|转交|登记|排队|启动)|正在|我会|接下来|计划|还没有[。！])", lead):
        return ""
    for line in re.split(r"[，。；\n!！]|(?<=\.)\s", lead):
        line = line.strip()
        if not line or STATUS_ONLY.search(line) or UNRESOLVED.search(line):
            continue
        if re.search(r"已完成\s*[0-9]+\s*/\s*[0-9]+|(?:将|待|需|要|还要|准备|尝试)修复|未确认修改", line):
            continue
        for label, pattern in OUTCOMES:
            if label == "定位" and (not DIAGNOSE.search(question) or REQUEST_FIX.search(question)):
                continue
            if pattern.search(line):
                return label
        if COMPLETE.search(line):
            return "完成"
    return ""


def _millis(stamp):
    if isinstance(stamp, str):
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if when.tzinfo is None:
            raise ValueError("Rollout timestamp must have a timezone")
        return round(when.timestamp()*1000)
    if type(stamp) in (int, float) and stamp > 0:
        return round(stamp if stamp > 1e11 else stamp*1000)
    raise ValueError("Missing event time")


def _text(item):
    return "\n".join(p["text"] for p in item.get("content", [])
                     if isinstance(p, dict) and p.get("type") in ("text", "Text") and isinstance(p.get("text"), str))


def _verify_request(q):
    return bool(VERIFY_REQUEST.search(q) and not any(regex.search(q) for regex in
                (NO_VERIFY, DELEGATED, REQUEST_FIX, REOPEN)))


@dataclass
class Turn:
    key: str
    start: int
    question: str = ""
    final: str = ""
    project_goal: bool = False
    project_edit: bool = False
    changes: list = field(default_factory=list)

    def stage(self, at, name, reason):
        if not self.changes or self.changes[-1][1] != name:
            self.changes.append((max(at, self.changes[-1][0] if self.changes else self.start), name, reason))

    def observe(self, item, at):
        kind = item["type"]
        if kind == "UserMessage":
            question = _plain(_text(item)[:2000])
            if not question:
                return
            if not self.question:
                checking = _verify_request(question)
                self.stage(self.start, "check" if checking else "solve", "验收请求" if checking else "用户提问")
            elif _verify_request(question):
                self.stage(at, "check", "追问验收")
            elif REQUEST_FIX.search(question) or REOPEN.search(question):
                self.stage(at, "solve", "补充修改")
            self.question += "\n" + question
        elif kind == "AgentMessage" and item.get("phase") == "final_answer":
            self.final = _text(item)[:1800]
        elif kind == "AgentMessage" and item.get("phase") == "commentary":
            note = _text(item)[:400]
            if FIX_START.search(note):
                self.stage(at, "solve", "继续处理")
            elif CHECK_START.search(note) and not (NO_VERIFY.search(note) or DELEGATED.search(note)):
                self.stage(at, "check", "转入验收")
        elif kind == "FileChange" and item.get("status") in ("completed", "succeeded"):
            self.project_edit |= any(PROJECT_PATH.search(p) for p in item.get("changes", {}))
            self.stage(at, "solve", "修改文件")
        elif kind == "McpToolCall" and item.get("server") == "browser-ai" and item.get("tool") == "run_begin":
            args = item.get("arguments") or {}
            goal = str(args.get("goal") or "")[:400]
            self.project_goal |= bool(SAMPLE.search(goal))
            if item.get("status") != "completed":
                return
            if args.get("browserRole") == "configuration":
                self.stage(at, "solve", "配置操作")
            elif (ACCEPT_RUN.search(goal) or args.get("browserRole") == "employee") and not (
                    DELEGATED.search(goal) or NO_VERIFY.search(goal) or REQUEST_FIX.search(goal)):
                self.stage(at, "check", "验收操作")

    def finish(self, end=None, *, aborted=False, duration_ms=None):
        if not self.question:
            return None
        if end is not None and type(duration_ms) is int and 0 < duration_ms <= end:
            # task_started can reach the transcript seconds after execution
            # began. Anchor the native active duration to the completion time.
            self.start = end - duration_ms
            self.changes[0] = (self.start, *self.changes[0][1:])
        if end is not None and end < self.start:
            raise ValueError("Invalid Codex turn duration")
        stages = []
        if end is not None:
            for i, (at, stage, reason) in enumerate(self.changes):
                at = max(at, self.start)
                stop = min(end, self.changes[i+1][0]) if i+1 < len(self.changes) else end
                if stop > at:
                    stages.append([at, stop, stage, reason])
        answer = _plain(self.final)
        state = "open" if end is None else "aborted" if aborted else "complete"
        result = classify_answer(answer, self.question) if state == "complete" else ""
        if self.changes and all(s[1] == "check" for s in self.changes):
            result = ""
        return {"turn": self.key, "start": self.start, "end": end, "state": state, "stages": stages,
                "result": result, "reopen": bool(REOPEN.search(self.question[:350])),
                "mentions_check": bool(VERIFY.search(answer) and not NO_VERIFY.search(answer[:160])),
                "project": bool(SAMPLE.search(self.question)), "browser": self.project_goal, "edit": self.project_edit,
                "answer_sample": bool(SAMPLE.search(self.final.split("<oai-mem-citation>",1)[0])), "domain": bool(BUSINESS.search(self.question)),
                "answer_domain": bool(BUSINESS.search(answer)), "tooling": bool(TOOLING.search(self.question[:160])),
                "topic": topic(self.question) or topic(answer)}

# A rollout has many large tool and model events. Check the envelope first;
# neither reasoning, tool output nor token accounting determines a work result.
ITEMS = (b'"UserMessage"', b'"AgentMessage"', b'"FileChange"')
TERMINALS = ("task_complete", "task_completed", "turn_aborted")
EVENTS = (b'"task_started"', b'"task_complete"', b'"task_completed"', b'"turn_aborted"')
SESSION_KEY = re.compile(r"[a-zA-Z0-9_-]{1,100}")


def read_session(path):
    """Read one live or archived rollout. An unfinished last line can grow."""
    pending, turns = {}, {}
    skipped = 0
    with path.open("rb") as stream:
        header = json.loads(stream.readline())
        if header.get("type") != "session_meta":
            return None, 0
        meta = header["payload"]
        if not human_session(meta):
            return None, 0
        sid = meta["id"]
        if not SESSION_KEY.fullmatch(sid):
            raise ValueError("Invalid session identifier")
        first = first_original(meta)
        for ordinal, line in enumerate(stream, 1):
            if ordinal < first or not line.endswith(b"\n"):
                continue
            prefix = line[:420]
            if b'"event_msg"' not in prefix:
                continue
            if b'"item_completed"' in prefix:
                if not any(k in prefix for k in ITEMS) and b'"run_begin"' not in prefix:
                    continue
            elif not any(k in prefix for k in EVENTS):
                continue
            try:
                row = json.loads(line)
                if row["type"] != "event_msg":
                    continue
                event = row["payload"]
                if event.get("thread_id", sid) != sid:
                    continue
                key = event["turn_id"]
                if not isinstance(key, str) or not SESSION_KEY.fullmatch(key):
                    raise ValueError("Invalid turn identifier")
                kind = event["type"]
                if kind == "task_started" and human_start(event):
                    pending[key] = Turn(key, _millis(row.get("timestamp") or event["started_at"]))
                elif key in pending and kind == "item_completed":
                    item = event["item"]
                    # Time an explicit validation run from the start of its call.
                    when = event.get("started_at_ms") if item["type"] in ("McpToolCall","FileChange") else None
                    pending[key].observe(item, _millis(when or row.get("timestamp") or event.get("completed_at_ms")))
                elif key in pending and kind in TERMINALS:
                    turn = pending.pop(key)
                    when = _millis(row.get("timestamp") or event.get("completed_at"))
                    final = event.get("last_agent_message")
                    if isinstance(final, str) and final.strip():
                        turn.final = final[:1800]
                    done = turn.finish(when, aborted=kind == "turn_aborted", duration_ms=event.get("duration_ms"))
                    if done:
                        turns[key] = done
            except (KeyError, ValueError, OverflowError, TypeError, AttributeError):
                skipped += 1
    for key, turn in pending.items():
        if turn.question and key not in turns:
            turns[key] = turn.finish()
    if not turns:
        return None, skipped
    return {"id":sid, "directory":bool(PROJECT_PATH.search(str(meta.get("cwd") or "") + "/")),
            "turns":list(turns.values())}, skipped


def _project(turns, title, directory):
    """A mention in a HUD or tooling discussion isn't an SAMPLE delivery."""
    first = turns[0]
    if TOOLING.search(title) or (not title and first["tooling"]):
        return None
    if SAMPLE.search(title) or any(t["project"] for t in turns):
        return "用户或标题提到 SAMPLE"
    if directory or any(t["edit"] for t in turns):
        return "SAMPLE 项目目录"
    if any(t["browser"] for t in turns) and (
            BUSINESS.search(title) or any(t["domain"] or t["answer_domain"] for t in turns)):
        return "SAMPLE 操作与业务关键词"
    if (BUSINESS.search(title) or first["domain"]) and any(t["answer_sample"] for t in turns):
        return "业务关键词与 SAMPLE 回复"
    return None


def work_session(copies, name, previous=None):
    """Fold archive duplicates by thread and turn, preferring a terminal receipt."""
    turns = {}
    for session in copies:
        for t in session["turns"]:
            prior = turns.get(t["turn"])
            if not prior or (t["end"] or 0, bool(t["result"])) > (prior["end"] or 0, bool(prior["result"])):
                turns[t["turn"]] = t
    ordered = sorted(turns.values(), key=lambda t:(t["start"], t["turn"]))
    label = safe_title(name)
    reason = _project(ordered, label, any(s["directory"] for s in copies))
    if previous:
        # A compacted or moved transcript can omit early turns. Their already
        # observed milestones survive without retaining the original messages.
        reason = reason or previous["match"]
        label = label or previous["title"]
        for t in previous["turns"]:
            prior = turns.get(t["turn"])
            if not prior or (t["end"] and not prior["end"]):
                turns[t["turn"]] = t
        ordered = sorted(turns.values(), key=lambda t:(t["start"], t["turn"]))
    if not reason:
        return None
    if not label:
        label = next((t["topic"] for t in ordered if t["topic"]), None) or "SAMPLE 项目工作"
    keep = ("turn","start","end","state","stages","result","reopen","mentions_check")
    return {"id":copies[0]["id"], "title":label, "match":reason,
            "turns":[{k:t[k] for k in keep} for t in ordered]}


def solution_index(session):
    """A later explicit failure reopens a problem; a follow-up or review does not."""
    solved = None
    for i, turn in enumerate(session["turns"]):
        if turn["reopen"]:
            solved = None
        if solved is None and turn["result"]:
            solved = i
    return solved
