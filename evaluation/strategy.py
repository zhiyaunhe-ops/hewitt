"""Measure routes from YonCode transcript evidence, independently of skill usage."""
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
import supervisor_review

HKT = timezone(timedelta(hours=8))
LABELS = {"ui": "模板显隐／必填", "script": "前端脚本同步", "workflow": "审批步骤英文名",
          "kit": "Ego Kit", "handbook": "Handbook", "knowledge": "已有路径／知识查询",
          "native": "原生产品工具"}
LANES = {"ui", "script", "workflow"}
PYTHON = r'(?im)(?:^|[;&|]\s*)\s*(?:&\s*)?["\x27]?(?:[^\s"]*[/\\])?python(?:3|\.exe)?["\x27]?\s+(?:-X\s*utf8\s+)?'
LANE = re.compile(PYTHON + r'["\x27]?(?:[^\n;|]*?[/\\])?config-sync[/\\]lane\.py["\x27]?\s+(scan|refresh|plan|preview|apply)\b')
NCC_LANE = re.compile(r'(?i)\bnode(?:\.exe)?\s+[^\n;|]*ncc-local-lane\.mjs\s+(status|lookup|diff|plan)\b')
KIT = re.compile(r"""(?:import\s*\(|from\s+|require\s*\()\s*['"][^'"]*yonbip-ego-kit\.mjs['"]""", re.I)
NCC_PROMPT = re.compile(r"高级版|NC\s*Cloud|acc\.hongkongair|\bHKC\b|\bCMH\b|ncc_(?:core|config|opening|master)", re.I)
NCC_ROUTES = (
    "ncc_config.baseline_read",
    "ncc_config.baseline_diff",
    "ncc_config.snapshot",
    "ncc_config.snapshot.select",
    "ncc_config.preview",
    "ncc_config.apply",
    "ncc_core.open",
    "ncc_core.search",
    "ncc_core.inspect",
    "ncc_core.ajax",
    "ncc_opening",
    "ncc_master",
    "ncc_local_lane",
)


def task_brief(prompt):
    # Exclude handoff notes and injected tool catalogues from the task intent.
    body = prompt.split("\n\n", 1)[-1] if prompt.startswith("Work ") else prompt
    brief = re.split(r"\n(?:Prior work |Execution mode:|Task context|Verified reusable paths|Relevant knowledge)", body)[0]
    return brief.split("\nOriginal item: ")[-1].lower()


def eligible(prompt, start, since):
    brief = task_brief(prompt)
    brief = re.sub(r"不改生产|禁止生产|不得改生产|不涉及生产", "", brief)
    routes = set()
    if re.search(r"(?:查阅|查询|检索|先查|查|核对|依据|引用).{0,14}(?:handbook|产品手册)|(?:consult|search|check) (?:the )?handbook", brief):
        routes.add("handbook")
    if re.search(r"(?:查询|回读|读取|列出|核对).{0,18}(?:设计器字段|模板字段|字段元数据)|审批预测|workflow_bill_predict", brief):
        routes.add("native")
    if re.search(r"(?:查阅|查询|检索|先查|复用).{0,10}(?:已有路径|历史经验|知识库|verified_paths|knowledge lookup)", brief):
        routes.add("knowledge")
    if re.search(r"只读|仅验|不改配置|不得修改|read.only|生产|排查|诊断|根因|故障|investigat|production", brief):
        return routes
    if re.search(r"审批流|工作流|workflow|审批.{0,10}(?:步骤|节点)", brief):
        if (re.search(r"步骤|节点|环节|steps?|nodes?", brief)
                and re.search(r"英文|去掉?人名|english|rename|去姓名", brief)
                and not re.search(r"条件|人员|阈值|分支|路由|审批人|绑定|启停|新增|删除|condition|branch|assignee|routing", brief)):
            routes.add("workflow")
    else:
        if re.search(r"模板|字段|文本域|template|field", brief) and re.search(
                r"隐藏.{0,16}(?:字段|控件)|(?:设为|改为|取消|移除|配置|调整|改成|设置).{0,12}(?:必填|可见|隐藏|显示|可选)|字段.{0,12}(?:改隐藏|设隐藏)|\bhide\b|make .{0,24}required", brief):
            routes.add("ui")
        if re.search(r"前端脚本|ui js|frontend script", brief) and re.search(r"同步|更新|发布|部署|sync|deploy", brief):
            routes.add("script")
    return {r for r in routes if r not in LANES or (r in since and start >= datetime.fromisoformat(since[r]))}


def file_key(path):
    return str(path).replace("\\", "/").lower().removeprefix("file:///").removeprefix("d:/work/").removeprefix("./")


UI_CALL = re.compile(r"\bui\s*\.\s*(?:click|fill|waitFor)\s*\(")
BIP_CALL = re.compile(r"\bbip\s*\.\s*\w+\s*\(")
FIXED_WAIT = re.compile(r"\b(?:waitForTimeout|sleep|delay)\s*\(\s*\d|\bsetTimeout\s*\(\s*\w+\s*,\s*\d")
JS_LITERAL = re.compile(r"""//[^\n]*|/\*[\s\S]*?\*/|(["'`])(?:\\.|(?!\1)[^\\])*\1""")


def browser_receipt(block, execution_ids, outcomes):
    try:
        data = block.get("output")
        if isinstance(data, str):
            data = json.loads(data)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    data = data.get("data", data)
    if not isinstance(data, dict):
        return
    if data.get("executionId"):
        execution_ids[block["toolUseId"]] = data["executionId"]
    for entry in [data, *(data.get("executions") or [])]:
        if not isinstance(entry, dict) or not entry.get("executionId"):
            continue
        state = entry.get("state")
        if state in ("failed", "succeeded"):
            result = entry.get("result")
            ok = state == "succeeded" and not (isinstance(result, dict) and result.get("ok") is False)
            if not ok or entry["executionId"] not in outcomes:
                outcomes[entry["executionId"]] = ok


def browser_summary(rows):
    groups = defaultdict(list)
    for row in rows:
        if row.get("edition") != "高级版" and row.get("browser"):
            groups[row["key"]].append(row)
    scripts = [call for group in groups.values() for row in group for call in row["browser"]]
    known = [c for c in scripts if c["visible"]]
    first = [min(group, key=lambda r: r["started"])["browser"][0]["ok"] for group in groups.values()]
    # Session wall time includes reasoning; a session boundary is not a business acceptance.
    durations = [r["ms"] for g in groups.values() for r in g if r["ms"] is not None and r["complete"]]
    spans = {}
    for key, group in groups.items():
        if all(r["complete"] and r["ms"] is not None for r in group):
            spans[key] = round(max(r["started"]*1000+r["ms"] for r in group) - min(r["started"]*1000 for r in group))
    return dict(task_span_ms=spans, tasks=len(groups), scripts=len(scripts), visible=len(known),
                wrapped=sum(c["ui"] or c["bip"] or c["kit"] for c in known),
                mdf=sum(c.get("mdf", False) for c in known),
                ui=sum(c["ui"] for c in known), bip=sum(c["bip"] for c in known),
                waits=sum(c["waits"] for c in known), first_ok=first.count(True),
                first_known=len(first)-first.count(None), median_session_ms=median(durations) if durations else None,
                mcp_by_key={k: sum(r["mcp_calls"] for r in g) for k,g in groups.items()})


def analyze(path, first, last, since):
    calls = {}
    execution_ids, outcomes, rejected = {}, {}, set()
    browser = []
    mcp_calls = 0
    ended = {}
    ended_at = {}
    denied = {}
    prompt = ""
    finish = None
    invalid = []
    with path.open(encoding="utf-8") as source:
        for line, raw in enumerate(source, 1):
            if line > 1 and prompt and not any(tag in raw for tag in (
                    '"tool_use"', '"tool_ended"', '"session_ended"', '"tool_result"')):
                continue
            event = json.loads(raw)
            if line == 1:
                start = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).astimezone(HKT)
                if not first <= start < last:
                    return None
            meta = event.get("metadata") or {}
            if event["type"] == "session_ended":
                finish = meta
            elif event["type"] == "tool_ended":
                ended[meta["toolUseId"]] = meta.get("isError")
                ended_at[meta["toolUseId"]] = event.get("timestamp")
            msg = event.get("message") or {}
            for block in msg.get("content") or []:
                if block["type"] == "tool_result" and "executionId" in raw:
                    browser_receipt(block, execution_ids, outcomes)
                if block["type"] == "tool_result" and block.get("isError"):
                    result = str(block.get("output"))
                    if (result.startswith("Missing required field:") or "Input validation error" in result
                            or "EGO_PROGRAM_CONTRACT" in result or "Blocked by hook:" in result):
                        rejected.add(block["toolUseId"])
                    if "Blocked by hook:" in result:
                        reason = "YONBIP_MCP_REQUIRED" if "YONBIP_MCP_REQUIRED" in result else "hook"
                        denied[block["toolUseId"]] = dict(reason=reason, line=line)
                if not prompt and msg.get("role") == "USER" and block["type"] == "text":
                    prompt = block["text"]
                if msg.get("role") == "ASSISTANT" and block["type"] == "tool_use":
                    data = block["input"]
                    try:
                        if isinstance(data, str):
                            data = json.loads(data)
                        if block["toolName"] == "mcp" and isinstance(data.get("arguments"), str):
                            data["arguments"] = json.loads(data["arguments"])
                    except json.JSONDecodeError:
                        invalid.append(line)
                        continue
                    calls[block["toolUseId"]] = (line, block["toolName"], data or {}, event.get("timestamp"))
    if not prompt:
        return None
    is_ncc = bool(NCC_PROMPT.search(task_brief(prompt)))
    routes = eligible(prompt, start, since)
    hits = defaultdict(list)
    files = {}
    searches = set()
    repeated = []
    opaque = False
    lane_calls = []
    product_calls = []
    ncc_calls = []
    raw_browser_runs = 0
    raw_browser_errors = 0
    stages = Counter()
    for prior, (cid, (line, name, args, when)) in enumerate(calls.items()):
        if name == "mcp":
            name = 'mcp__' + str(args.get("server_name")) + '__' + str(args.get("tool_name"))
            args = args.get("arguments") or {}
        if name.startswith("mcp__"):
            mcp_calls += 1
        if name == "mcp__browser-ai__run_begin" and args.get("domain_tag") == "高级版":
            is_ncc = True
        if name == "Write" and ended.get(cid) is False:
            files[file_key(args.get("file_path"))] = str(args.get("content"))
        if name == "Edit":
            files.pop(file_key(args.get("file_path")), None)
        if name in ("PowerShell", "Bash"):
            command = str(args.get("command", ""))
            for stage in LANE.findall(command):
                stages[stage] += 1
                status = ("blocked" if cid in denied else "error" if ended.get(cid) is True
                          else "returned" if ended.get(cid) is False else "unknown")
                lane_calls.append(dict(stage=stage, line=line, status=status, denial=denied.get(cid)))
                if status != "blocked":
                    hits["lane"].append(line)
            for stage in NCC_LANE.findall(command):
                ncc_calls.append(dict(route="ncc_local_lane", stage=stage, line=line, error=ended.get(cid)))
            if re.search(PYTHON + r'[^;\n|]*handbook[/\\][^;\n|]*search[_\w]*\.py\b', command):
                hits["handbook"].append(line)
        if name == "skill" and args.get("name") == "handbook":
            hits["handbook"].append(line)
        if name == "mcp__browser-ai__browser_run":
            raw_browser_runs += 1
            if ended.get(cid) is True:
                raw_browser_errors += 1
            routes.add("kit")
            code = args.get("code") or files.get(file_key(args.get("codeFile")))
            native_mdf = isinstance(args.get("mdf"), dict)
            if native_mdf:
                code = ""
            elif not isinstance(code, str) or not code:
                opaque = True
                code = ""
            source = JS_LITERAL.sub(" ", code)
            bip = native_mdf or bool(BIP_CALL.search(source))
            kit = bool(KIT.search(code))
            ok = False if cid in rejected else outcomes.get(execution_ids.get(cid))
            browser.append(dict(line=line, visible=native_mdf or bool(code.strip()), mdf=native_mdf,
                                ui=bool(UI_CALL.search(source)), bip=bip, kit=kit,
                                waits=len(FIXED_WAIT.findall(source)), ok=ok, rejected=cid in rejected))
            if kit or bip:
                hits["kit"].append(line)
        op = args.get("operation")
        route = None
        if name == "mcp__browser-ai__run_begin" and args.get("configSnapshot"):
            route = "run_begin.configSnapshot"
        elif name == "mcp__browser-ai__product_tools":
            action = args.get("action")
            payload = args.get("args")
            ncc_route = None
            if action == "config_sync":
                if op in ("snapshot", "preview", "apply"):
                    route = "snapshot.select" if op == "snapshot" and isinstance(payload, dict) and payload.get("select") else op
                else:
                    route = "catalog" if op is None and payload is None else "invalid"
            elif action == "cli" and op == "yonbuilder_cli" and isinstance(payload, dict):
                argv = payload.get("argv") or []
                if argv[:3] == ["yonbuilder", "ui", "fields"]:
                    route = "cli.fields"
            elif action == "ncc_config" or str(op or "").startswith(("ncc_config_", "ncc_baseline_")):
                if op == "ncc_config_snapshot":
                    ncc_route = "ncc_config.snapshot.select" if isinstance(payload, dict) and payload.get("select") else "ncc_config.snapshot"
                elif op == "ncc_config_preview":
                    ncc_route = "ncc_config.preview"
                elif op == "ncc_config_apply":
                    ncc_route = "ncc_config.apply"
                elif op == "ncc_baseline_read":
                    ncc_route = "ncc_config.baseline_read"
                elif op == "ncc_baseline_diff":
                    ncc_route = "ncc_config.baseline_diff"
            elif action == "ncc_core" or op in ("ncc_open", "ncc_search_node", "ncc_inspect", "ncc_ajax"):
                if op == "ncc_open":
                    ncc_route = "ncc_core.open"
                elif op == "ncc_search_node":
                    ncc_route = "ncc_core.search"
                elif op == "ncc_inspect":
                    ncc_route = "ncc_core.inspect"
                elif op == "ncc_ajax":
                    ncc_route = "ncc_core.ajax"
            elif action == "ncc_opening" or op in ("ncc_gl_opening_totals", "ncc_fa_cards_summary", "ncc_arap_opening_summary"):
                if op:
                    ncc_route = "ncc_opening"
            elif action == "ncc_master" or op == "ncc_master_query":
                if op:
                    ncc_route = "ncc_master"
            if ncc_route:
                ncc_calls.append(dict(route=ncc_route, line=line, error=ended.get(cid)))
        if route:
            call = dict(route=route, line=line, error=ended.get(cid), prior_calls=prior)
            if when and ended_at.get(cid):
                sent = datetime.fromisoformat(when.replace("Z", "+00:00"))
                end = datetime.fromisoformat(ended_at[cid].replace("Z", "+00:00"))
                if start <= sent <= end:
                    call.update(before_ms=round((sent-start).total_seconds()*1000),
                                elapsed_ms=round((end-sent).total_seconds()*1000))
            product_calls.append(call)
        if name == "mcp__browser-ai__product_tools" and op:
            if args.get("action") == "fields" or op == "workflow_bill_predict":
                hits["native"].append(line)
            if op in ("memory_search", "yonbuilder_design_knowledge"):
                hits["knowledge"].append(line)
        if name == "mcp__yonclaw_tasks__toolkit" and "lookup" in str(args.get("knowledge") or ""):
            hits["knowledge"].append(line)
        if name in ("Grep", "Glob", "tool_search", "session_search"):
            query = (name, json.dumps(args, sort_keys=True))
            if query in searches:
                repeated.append(line)
            if ended.get(cid) is False:
                searches.add(query)
    if not is_ncc and not ncc_calls and not re.search(r"SAMPLE\b|SAMPLE_|YonBIP|YonBuilder|config-sync", prompt, re.I):
        return None
    changes = [c["line"] for c in lane_calls if c["stage"] in ("plan", "preview", "apply")
               and c["status"] != "blocked"]
    if changes and len(routes & LANES) == 1:
        for route in routes & LANES:
            hits[route] = changes
    key = re.search(r'"results"\s*:\s*\[\s*\{\s*"key"\s*:\s*"([^"]+)"', prompt)
    total = (finish or {}).get("totalTokens") or {}
    return dict(browser=browser, mcp_calls=mcp_calls, started=start.timestamp(), day=start.date().isoformat(), session=path.stem, key=key[1] if key else path.stem,
                edition="高级版" if is_ncc or ncc_calls else "旗舰版/其他",
                hints="Verified reusable paths (" in prompt, invalid=invalid, complete=bool(finish), outcome=(finish or {}).get("outcome"), ms=(finish or {}).get("durationMs"),
                input=total.get("inputTokens"), output=total.get("outputTokens"), routes=sorted(routes),
                hits=dict(hits), product_calls=product_calls, ncc_calls=ncc_calls,
                raw_browser_runs=raw_browser_runs, raw_browser_errors=raw_browser_errors,
                opaque=opaque, stages=dict(stages), lane_calls=lane_calls, searches=len(searches), repeated=repeated)
def cohort(rows):
    def mid(field):
        values = [r[field] for r in rows if r[field] is not None]
        return {"n": len(values), "median": median(values) if values else None}
    return dict(n=len(rows), success=sum(r["outcome"] == "SUCCESS" for r in rows),
                ms=mid("ms"), input=mid("input"), output=mid("output"))


def summarize(rows):
    rows = [r for r in rows if r["edition"] != "高级版"]
    metrics = {}
    for route in LABELS:
        groups = defaultdict(list)
        for row in rows:
            if route in row["routes"]:
                groups[row["key"]].append(row)
        used, missed, unknown, blocked = [], [], [], []
        for group in groups.values():
            if any(route in r["hits"] for r in group):
                used.append(group)
            elif route in LANES and any(c["denial"] for r in group for c in r["lane_calls"]):
                blocked.append(group)
            elif any(r["invalid"] or not r["complete"] or (route == "kit" and r["opaque"]) for r in group):
                unknown.append(group)
            else:
                missed.append(group)
        metrics[route] = dict(used=len(used), blocked=len(blocked), missed=len(missed), unknown=len(unknown),
                              with_route=cohort([r for g in used for r in g if r["complete"] and route in r["hits"]]),
                              without_route=cohort([r for g in missed for r in g]),
                              examples=[g[0]["session"] for g in missed[:5]])
    return metrics


def collect(config, start, end):
    roots_raw = config.get("transcript_roots") or [config["transcripts"]]
    if isinstance(roots_raw, str):
        roots_raw = [roots_raw]
    primary = Path(config["transcripts"]).expanduser() if config.get("transcripts") else None
    files = []
    seen = set()
    roots = [Path(item).expanduser() for item in roots_raw]
    if primary:
        roots.insert(0, primary)
    for root in dict.fromkeys(roots):
        if not root.exists():
            continue
        for path in sorted(root.glob("*.jsonl")):
            if path.stem not in seen:
                seen.add(path.stem)
                files.append(path)
    rows, errors = [], []
    for path in files:
        try:
            row = analyze(path, start, end, config["since"])
            if row and (not primary or path.parent == primary or row["edition"] == "高级版"):
                rows.append(row)
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
            errors.append([path.stem, type(error).__name__])
    report = dict(start=start.date().isoformat(), end=(end-timedelta(days=1)).date().isoformat(),
                  files=len(files), errors=errors, metrics=summarize(rows), browser_summary=browser_summary(rows), rows=rows)
    if config.get("supervisor_binding"):
        report["supervisor"] = supervisor_review.collect(config["supervisor_binding"], start, end)
    return report


def rate(n, d):
    return f"{n}/{d} ({n/d:.1%})" if d else "—"


def markdown(data):
    rows = [r for r in data["rows"] if r["edition"] != "高级版"]
    ncc_rows = [r for r in data["rows"] if r["edition"] == "高级版"]
    lines = [f'## YonCode 执行策略 · {data["start"]} 至 {data["end"]} HKT', "",
             f'主会话文件 {data["files"]}，窗口内 SAMPLE / YonBIP 样本 {len(rows)}，解析异常 {len(data["errors"])}。按会话开始日归属。',
             "按派工 key 去重，缺 key 按会话计。命中指发起调用，未命中只作绕路复核候选；被拦截和未知不进入比例。— 表示无可判定样本。", "",
             "| 路径 | 命中率 | 未命中率 | 被拦截 | 未知 |", "|---|---:|---:|---:|---:|"]
    for route, m in data["metrics"].items():
        n = m["used"] + m["missed"]
        lines.append(f'| {LABELS[route]} | {rate(m["used"],n)} | {rate(m["missed"],n)} | {m["blocked"]} | {m["unknown"]} |')
    if "supervisor" in data:
        lines.extend(supervisor_review.markdown(data["supervisor"]))
    b = browser_summary(rows)
    if b["tasks"]:
        counts = list(b["mcp_by_key"].values())
        spans = list(b["task_span_ms"].values())
        duration = median(spans) if spans else None
        elapsed = f"{duration/1000:.1f} 秒" if duration is not None else "—"
        lines += ["", "### 浏览器脚本（按可见源码估算）", "",
                  f"封装使用 {rate(b['wrapped'], b['visible'])}（ui {b['ui']}、bip {b['bip']}，其中免脚本 MDF {b['mdf']}，含旧库去重）；"
                  f"固定等待 {b['waits']} 处，源码未知 {b['scripts']-b['visible']} 次。",
                  f"首次 browser_run 成功 {rate(b['first_ok'], b['first_known'])}，终态未知 {b['tasks']-b['first_known']} 项。"
                  f"每项 MCP 调用中位数 {median(counts):g}，窗口内首末会话跨度中位数 {elapsed}（{len(spans)} 项）。",
                  "仅统计含 browser_run 的会话，参数校验和 Hook 拒绝计失败，其余按 executionId 追至回执。脚本成功不代表业务验收。"]
    if not data["files"]:
        lines.insert(2, "**未找到 YonCode 会话文件，无法判断使用情况。**")
    lines.extend(["", "实际调用会话数（不要求命中适用规则）：" + "，".join(
        f"{LABELS[k]} {sum(k in r['hits'] for r in rows)}" for k in ("kit","handbook","native","knowledge")),
        f"参数损坏 {sum(len(r['invalid']) for r in rows)} 次；未捕获脚本内容或会话未结束，不能据此判为漏用。"])
    lines += ["", "### MCP 配置调用（仅 YonCode 主会话，不重复计服务端内部 CLI）", "",
              "| 操作 | 发起 | 工具报错 | 回执未知 |", "|---|---:|---:|---:|"]
    for route in ("run_begin.configSnapshot", "catalog", "invalid", "snapshot", "snapshot.select", "preview", "apply", "cli.fields"):
        calls = [c for r in rows for c in r["product_calls"] if c["route"] == route]
        lines.append(f'| {route} | {len(calls)} | {sum(c["error"] is True for c in calls)} | {sum(c["error"] is None for c in calls)} |')
    for route in ("run_begin.configSnapshot", "snapshot.select"):
        first = [next((c for c in row["product_calls"] if c["route"] == route and c["error"] is False), None)
                 for row in rows]
        timed = [c for c in first if c and "elapsed_ms" in c]
        if timed:
            lines += ["", f'{route} 各会话首次无工具错误的调用（{len(timed)} 个样本，中位数）：'
                      f'从开场到发起 {median(c["before_ms"] for c in timed)/1000:.2f} 秒，'
                      f'此前调用 {median(c["prior_calls"] for c in timed):g} 次，'
                      f'工具耗时 {median(c["elapsed_ms"] for c in timed)/1000:.2f} 秒。开场时间包含其他任务步骤。']
    if ncc_rows:
        ncc_total = sum(len(r.get("ncc_calls", [])) for r in ncc_rows)
        raw_total = sum(r.get("raw_browser_runs", 0) for r in ncc_rows)
        raw_errs = sum(r.get("raw_browser_errors", 0) for r in ncc_rows)
        lines += ["", "### 高级版 MCP 快车道与本地基线调用", "",
                  f"高级版样本会话 {len(ncc_rows)}，快车道调用 {ncc_total} 次，裸 `browser_run` {raw_total} 次（报错 {raw_errs}），快车道占比 {rate(ncc_total, ncc_total + raw_total)}。", "",
                  "| 操作 | 发起 | 工具报错 | 回执未知 |", "|---|---:|---:|---:|"]
        for route in NCC_ROUTES:
            calls = [c for r in ncc_rows for c in r.get("ncc_calls", []) if c["route"] == route]
            if calls:
                lines.append(f'| {route} | {len(calls)} | {sum(c["error"] is True for c in calls)} | {sum(c["error"] is None for c in calls)} |')
    lines += ["", "目录、参数错误和只读核对均不算写入。以下为本地 Python 快车道：", ""]
    stages = Counter()
    for row in rows:
        stages.update(row["stages"])
    searched = [r for r in rows if r["complete"] and r["searches"]]
    statuses = Counter(c["status"] for row in rows for c in row["lane_calls"])
    lines.append(f'快车道回执：被拦截 {statuses["blocked"]}，工具报错 {statuses["error"]}，无工具错误 {statuses["returned"]}，未知 {statuses["unknown"]}。')
    hinted = [r for r in searched if r["hints"]]
    lines += ["", "快车道只把 plan / preview / apply 算作进入变更流程；scan / refresh 仅作准备。", "快车道尝试（含被拦截及适用范围外）：" + "，".join(f"{k} {stages[k]}" for k in ("scan","refresh","plan","preview","apply")),
              f'已返回无工具错误的检索后再发相同查询：{rate(sum(bool(r["repeated"]) for r in searched),len(searched))} 个完结检索会话。仅为重复探索线索。',
              f'其中收到已验证路径提示后仍重复检索：{rate(sum(bool(r["repeated"]) for r in hinted),len(hinted))}。提示是否适用须核对原任务。',
              "", "### 同一路径适用样本的会话对比", "",
              "仅完结会话。成功按 YonCode SUCCESS，不代表业务验收；中位数后括号为样本数。输入、输出取原生计数，缓存另计。不同任务难度不作因果推断。", "",
              "| 路径 | 使用 | 成功 | 秒 | 输入 Token | 输出 Token |", "|---|---|---:|---:|---:|---:|"]
    for route, m in data["metrics"].items():
        for label, group in (("是",m["with_route"]),("否",m["without_route"])):
            if not group["n"]:
                continue
            cells = []
            for field in ("ms","input","output"):
                v = group[field]
                scale = 1000 if field=="ms" else 1
                cells.append(f'{v["median"]/scale:,.0f} ({v["n"]})' if v["n"] else "—")
            lines.append(f'| {LABELS[route]} | {label} | {rate(group["success"],group["n"])} | ' + " | ".join(cells) + " |")
    lines += ["", "### 未命中复核 · 会话 ID（各取前 5 条）", ""]
    for route, m in data["metrics"].items():
        if m["examples"]:
            lines.append(f'- {LABELS[route]}：' + "、".join(m["examples"]))
    lines += ["", "### 快车道命令定位", ""]
    for row in rows:
        for call in row["lane_calls"]:
            denial = call["denial"]
            detail = f'{denial["reason"]}（回执行 {denial["line"]}）' if denial else call["status"]
            lines.append(f'- {row["session"]}.jsonl · 行 {call["line"]} · {call["stage"]} · {detail}')
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    from evaluation_config import load_config, output_dir
    _, config = load_config()
    end = datetime.now(HKT).replace(hour=0,minute=0,second=0,microsecond=0)
    report = collect(config["yoncode_strategy"], end-timedelta(days=7), end)
    folder = output_dir(config) / "strategy"
    folder.mkdir(parents=True, exist_ok=True)
    for offset in range(1, 8):
        day = (end - timedelta(days=offset)).date().isoformat()
        daily = [r for r in report["rows"] if r["day"] == day]
        snapshot = dict(report, start=day, end=day, rows=daily, metrics=summarize(daily), browser_summary=browser_summary(daily))
        if "days" in report.get("supervisor", {}):
            snapshot["supervisor"] = report["supervisor"]["days"][day]
        (folder / (day + ".md")).write_text(markdown(snapshot), encoding="utf8")
    for ext, content in (("json",json.dumps(report,ensure_ascii=False)),("md",markdown(report))):
        draft = folder / ("latest." + ext + ".tmp")
        draft.write_text(content,encoding="utf8")
        draft.replace(folder / ("latest." + ext))
    print(folder, len(report["rows"]), len(report["errors"]))
