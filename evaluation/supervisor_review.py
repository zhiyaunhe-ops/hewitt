"""Observe original YonCode returns without writing to the ledger or running a review."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3
from statistics import median


TAG = re.compile(r"^【(沿用|细化|改向|未知)/(定论|推进|返工|未推进|未执行|前置|用户改向|未知)(?:/(实施|核验|调查))?】")
RETURNS = {"outcome_unknown", "reflection_required", "terminal_return_review_required"}


def review_turns(binding, end):
    """A wake is not a model call. Only match an actual ephemeral turn to its original."""
    route = binding.get("sample_return_wake") or {}
    if not route.get("cursor"):
        return None
    journal = Path(route["cursor"]).resolve().with_suffix(".sqlite3")
    calls = defaultdict(dict)
    try:
        with closing(sqlite3.connect(journal.as_uri()+"?mode=ro", uri=True)) as con:
            for seq, raw, at, turn, model in con.execute("""
                    SELECT r.seq,r.original_json,w.created_at,e.turn_id,json_extract(e.result,'$.model')
                    FROM wake_return_reviews r JOIN ephemeral_reviews e ON e.wake_id=r.wake_id
                    JOIN wake_journal w ON w.id=r.wake_id
                    WHERE w.target_id=? AND w.created_at<? AND e.turn_id<>''""",
                    (route["target_id"], end.timestamp())):
                o = json.loads(raw)
                if o.get("seq") == seq:
                    calls[o["task_id"],o["item_id"],o["generation"],o["request_id"],seq][turn] = (at,model)
    except (sqlite3.Error, ValueError, KeyError, OSError):
        return None
    return calls


def _read(con, start, end, calls=None):
    """Keep only linkage fields. A current item checkpoint may be many turns newer."""
    attempts = {}
    history = defaultdict(list)
    for request, task, item, generation, session, started in con.execute("""
            SELECT id, task_id, item_id, generation, provider_session_id, started FROM attempts
            WHERE provider='yoncode' AND started<?""", (end.timestamp(),)):
        attempts[request] = (task, item, generation, session)
        if session:
            history[task,item].append((generation,started))
    reviews = defaultdict(dict)
    for (task,item,gen,request,_), turns in (calls or {}).items():
        if request in attempts and attempts[request][:3] == (task,item,gen):
            reviews[task,item].update(turns)

    traces = {}
    for task, item, generation, session, created, tool_count, repeats in con.execute("""
            SELECT task_id,item_id,attempt,session_id,created,tool_call_count,
                   json_extract(summary,'$.repeat_episodes') FROM attempt_evidence
            WHERE trace_status='captured' AND session_id IS NOT NULL AND created<?""", (end.timestamp(),)):
        traces[task, item, generation, session] = (created, tool_count, repeats)

    dispatches = {}
    for key, task, item, generation, previous, objective, note, revision in con.execute("""
            SELECT id,task_id,item_id,expected_attempt,previous_request_id,objective,
                   substr(note,1,16),revision FROM dsh_recovery_dispatch WHERE created_at<?""", (end.timestamp(),)):
        tag = TAG.match(note or "")
        dispatches[key] = (task, item, generation, previous, objective, tag.groups() if tag else (None, None, None), revision)

    # A checkpoint can precede the left edge; only the return determines inclusion.
    events = con.execute("""
        SELECT seq,task_id,item_id,action,at,
          CASE WHEN action='checkpoint' THEN json_extract(data,'$.request_id','$.generation',
               '$.returned','$.dsh_recovery.id','$.dsh_recovery.previous_request_id','$.dsh_recovery.objective',
               '$.attempt_traces[#-1].attempt','$.attempt_traces[#-1].evidence_id','$.yoncode_first')
               ELSE data END
        FROM events WHERE at<? AND (action IN ('checkpoint','dsh_recovery_queued','dsh_recovery_claimed')
            OR (at>=? AND action IN
            ('outcome_unknown','reflection_required','terminal_return_review_required',
             'receipt_disposition_recorded','dsh_recovery_replaced',
             'provider_started','provider_finished','attempt_evidence_recorded',
             'completed','recovery_observed')))
        ORDER BY seq""", (end.timestamp(), start.timestamp()))
    checkpoints, returns, receipts, queued, claimed, starts, completed = {}, {}, {}, {}, {}, {}, {}
    finished, evidence = {}, {}
    routine, first_reviews = {}, {}
    gaps = []
    for seq, task, item, action, at, raw in events:
        data = json.loads(raw)
        original = (task, item)
        if action == "checkpoint":
            request, generation, returned, queue, previous, objective, turn, trace_id, first = data
            # Older interrupted turns have no request in the checkpoint. Require
            # the exact finish → evidence → retained trace, not just a nearby ID.
            if not request and trace_id and evidence.get(original) == (turn, trace_id):
                request, generation = finished.get(original), turn
            if request in attempts and attempts[request][:3] == (task, item, generation):
                checkpoints[original] = (request, returned)
                if generation == 1 and returned and isinstance(first, dict):
                    first_reviews[request] = first
                if request in starts and queue in dispatches:
                    dispatch = dispatches[queue]
                    if (dispatch[:4] == (task, item, generation-1, previous)
                            and objective and objective == dispatch[4]):
                        starts[request].setdefault("target", (queue, seq, at))
            else:
                checkpoints.pop(original, None)
            continue
        key = data.get("request_id")
        if action == "provider_started":
            checkpoints.pop(original, None)
            finished.pop(original, None)
            evidence.pop(original, None)
            if key in attempts and attempts[key][:2] == original:
                starts[key] = dict(seq=seq, at=at)
        elif action == "provider_finished":
            finished[original] = key
            evidence.pop(original, None)
        elif action == "attempt_evidence_recorded":
            evidence[original] = data.get("attempt"), data.get("evidence_id")
        elif action in RETURNS or (action == "recovery_observed" and data.get("outcome") == "blocked_not_started"):
            if not key:
                key, returned = checkpoints.get(original, (None, None))
                if not isinstance(returned, (float, int)) or returned > at:
                    # A failure investigation can open before the adapter even
                    # commits the return. It is not another Pending receipt.
                    if action == "reflection_required":
                        continue
                    key = None
            if (key not in attempts or attempts[key][:2] != original
                    or data.get("generation", attempts[key][2]) != attempts[key][2]):
                gaps.append((seq, at))
                continue
            returns[key] = (seq, at, action == "recovery_observed")
            receipts.pop(key, None)
        elif action == "receipt_disposition_recorded":
            source = data.get("source_return") or {}
            request = source.get("request_id")
            if (request in returns and returns[request][0] == source.get("seq")
                    and (source.get("task_id"), source.get("item_id")) == original
                    and attempts[request][:3] == (task, item, source.get("generation"))):
                receipts[request] = (seq, at)
        elif action in ("dsh_recovery_queued", "dsh_recovery_replaced"):
            if key in dispatches and dispatches[key][:3] == (task, item, data.get("expected_attempt")):
                previous = dispatches[key][3]
                queued[previous] = (seq, at, key, data.get("revision", 0))
                source = data.get("source_return") or {}
                if (data.get("route") == "L1" and source.get("request_id") == previous
                        and (source.get("task_id"), source.get("item_id"), source.get("generation"))
                        == dispatches[key][:3]):
                    routine[key] = source["seq"]
                else:
                    routine.pop(key, None)
        elif action == "dsh_recovery_claimed":
            if (key in dispatches and dispatches[key][:2] == original
                    and data.get("actual_generation") == dispatches[key][2]+1):
                claimed[key] = (seq, at)
        elif action == "completed":
            completed[task, item, data.get("generation")] = (seq, at)
    by_generation = {attempts[k][:3]: k for k in starts}
    direct = defaultdict(list)
    for key in routine.keys() & claimed.keys():
        direct[dispatches[key][:2]].append((dispatches[key][2]+1, claimed[key][1]))

    def closed_items(left, right):
        # Include earlier turns of an original closed in this window, even if
        # its last return preceded midnight. Only count actual provider sessions.
        closed = {}
        for (task,item,gen), (seq,at) in completed.items():
            if not left <= at < right or type(gen) is not int:
                continue
            runs = [(g,t) for g,t in history[task,item] if g<=gen and t<=at]
            if not any(g==gen for g,_ in runs):
                continue
            first = min(t for _,t in runs)
            models = [model for t,model in reviews[task,item].values() if first <= t <= at]
            l1 = any(t<=at and any(g==stage and began>=t for g,began in runs)
                     for stage,t in direct[task,item])
            known = bool(calls is not None and (models or l1) and all(models))
            astra = sum("astra" in m.lower() for m in models if m)
            closed[task,item] = dict(seq=seq, rounds=len(runs), seconds=at-first, turns=len(models),
                                     astra=astra if known else None,
                                     cohort="L1" if l1 else "Astra" if astra else "other")
        return list(closed.values())

    def measure(start, end):
        left, right = start.timestamp(), end.timestamp()
        rows, indexed = [], {}
        for request, (seq, at, not_started) in returns.items():
            if not left <= at < right:
                continue
            task, item, generation, _ = attempts[request]
            row = dict(seq=seq, item=item, generation=generation, not_started=not_started,
                       day=datetime.fromtimestamp(at, start.tzinfo).date().isoformat())
            rows.append(row)
            indexed[request] = row
            if request in first_reviews:
                row["yoncode_first"] = first_reviews[request]
            turns = (calls or {}).get((task,item,generation,request,seq), {})
            models = [m for t,m in turns.values() if at <= t < right]
            if calls is not None:
                row["review_turns"] = len(models)
                row["astra_turns"] = sum("astra" in m.lower() for m in models if m)
                row["unknown_model"] = sum(not m for m in models)
            trace = traces.get(attempts[request])
            if trace and trace[0] < right:
                row["repeat_episodes"] = trace[2]
            ack = receipts.get(request)
            if ack and ack[1] < right:
                row["ack"] = ack[0]
            done = completed.get((task, item, generation))
            if done and seq < done[0] and done[1] < right:
                row["completed"] = done[0]
            queue = queued.get(request)
            if not queue or not (seq < queue[0] and at <= queue[1] < right):
                continue
            qseq, when, key, revision = queue
            row.update(queue=qseq, queue_seconds=round(when-at, 3))
            if routine.get(key) == seq:
                row["route"] = "L1"
            elif any(m and "astra" in m.lower() and at <= t <= when for t,m in turns.values()):
                row["route"] = "Astra"
            if revision == dispatches[key][6]:
                row["direction"], row["previous_result"], row["phase"] = dispatches[key][5]
            claim = claimed.get(key)
            if not claim or not (qseq < claim[0] and when <= claim[1] < right):
                continue
            row.update(claim=claim[0], claim_seconds=round(claim[1]-when, 3))
            following = by_generation.get((task, item, generation+1))
            launch = starts.get(following)
            if not launch or not (claim[0] < launch["seq"] and claim[1] <= launch["at"] < right):
                continue
            row["start"] = launch["seq"]
            row["start_seconds"] = round(launch["at"]-at, 3)
            target = launch.get("target")
            if target and target[0] == key and target[2] < right:
                row["target"] = target[1]
                if row.get("previous_result")=="定论":
                    row["after_conclusion"] = True
            trace = traces.get(attempts[following])
            if trace and launch["at"] <= trace[0] < right:
                row["tools"] = trace[1]
            subsequent = returns.get(following)
            if subsequent and launch["seq"] < subsequent[0] and subsequent[1] < right:
                row["next_return"] = subsequent[0]
                if row.get("route") == "Astra" and row.get("target"):
                    row["after_astra_seconds"] = round(subsequent[1]-at, 2)
                if "target" in row and left <= subsequent[1]:
                    row["result"] = following
        for row in rows:
            if "result" in row:
                row["result"] = indexed[row["result"]].get("previous_result")
        for row in rows:
            row.pop("previous_result", None)
        report = summarize(rows, [seq for seq, at in gaps if left <= at < right])
        report["efficiency"] = efficiency(rows, closed_items(left,right), calls is not None)
        return report
    return measure


def efficiency(rows, closed, journal):
    def stats(items):
        tagged = [r["astra"] for r in items if r["astra"] is not None]
        return dict(closed=len(items), known=len(tagged),
                    astra_per_close=round(sum(tagged)/len(tagged),2) if tagged else None,
                    rounds=median(r["rounds"] for r in items) if items else None,
                    seconds=round(median(r["seconds"] for r in items),1) if items else None)

    result = dict(journal=journal, total=stats(closed), closed_items=closed,
                  astra_turns=sum(r.get("astra_turns",0) for r in rows),
                  review_turns=sum(r.get("review_turns",0) for r in rows),
                  unknown_model=sum(r.get("unknown_model",0) for r in rows))
    decided = [r for r in rows if r.get("after_conclusion")]
    result["after_conclusion"] = dict(Counter(r.get("phase") or "未标注" for r in decided))
    times = [r["start_seconds"] for r in decided if r.get("phase")=="实施"]
    result["to_implementation_seconds"] = round(median(times),1) if times else None
    for label in ("L1", "Astra"):
        group = [r for r in rows if r.get("route")==label]
        linked = [r for r in group if "target" in r]
        evaluated = [r for r in linked if r.get("result") in ("定论","推进","未推进","返工")]
        result[label] = dict(stats([r for r in closed if r["cohort"]==label]),
                             queued=len(group), linked=len(linked), evaluated=len(evaluated),
                             rework=sum(r["result"]=="返工" for r in evaluated))
    return result


def summarize(rows, gaps):
    def latency(field):
        values = [r[field] for r in rows if field in r]
        return round(median(values), 1) if values else None

    items = Counter(r["item"] for r in rows)
    closed = {r["item"] for r in rows if "completed" in r}
    counts = {k: sum(k in r for r in rows) for k in
              ("ack", "queue", "claim", "start", "target", "next_return")}
    return dict(rows=rows, unmatched=gaps, originals=len(items), completed=len(closed),
                recurrent=[r["seq"] for r in rows if items[r["item"]] >= 3 and r["item"] not in closed],
                not_started=sum(r["not_started"] for r in rows),
                no_queue=sum("queue" not in r and "completed" not in r for r in rows),
                tool_evidence=sum(bool(r.get("tools")) for r in rows),
                covered=sum(r.get("repeat_episodes") is not None for r in rows),
                repeated=[r["seq"] for r in rows if r.get("repeat_episodes")],
                queue_seconds=latency("queue_seconds"), claim_seconds=latency("claim_seconds"), **counts)


def collect(binding, start, end):
    try:
        path = Path(binding).expanduser()
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        db = Path(config["db"]).expanduser()
        calls = review_turns(config, end)
        with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True)) as con:
            con.execute("BEGIN")
            measure = _read(con, start, end, calls)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
        return dict(error=type(error).__name__)
    result = measure(start, end)
    if end-start > timedelta(days=1):
        result["days"] = {}
        day = start
        while day < end:
            result["days"][day.date().isoformat()] = measure(day, min(end, day+timedelta(days=1)))
            day += timedelta(days=1)
    return result


def markdown(report):
    lines = ["", "### Supervisor · 原项接续与方向", ""]
    if "error" in report:
        return lines + [f"原账本不可用（{report['error']}），请核对本机绑定；本次无可判定数据。"]
    rows = report["rows"]
    pilot = [r for r in rows if "yoncode_first" in r]
    if pilot:
        lines += ["#### 新单试点：YonCode 自审 → Astra 介入",
                  "前段是 YonCode 首次执行至交接；后段从交接到下一次回传，含复核、排队和执行。"
                  "只在匹配真实 Astra 调用且目标送达后列后段。— 表示暂无证据，不能推断节省时间。",
                  "", "| 原项 | 自审轮数 | 交接原因 | 前段秒 | Astra 方向 | 后段秒 | 后续结果 |",
                  "|---|---:|---|---:|---|---:|---|"]
        for row in pilot:
            p = row["yoncode_first"]
            reason = {"stalled":"连续三轮无新证据","limit":"十轮上限",
                      "standard_review":"常规复核","acceptance_review":"待验收"}.get(p["decision"], "未知")
            direction = row.get("direction") if row.get("route") == "Astra" else None
            result = row.get("result") if "after_astra_seconds" in row else None
            lines.append(f"| {row['item'][:8]} | {p['rounds']} | {reason} | {p['seconds']} | "
                         f"{direction or '—'} | {row.get('after_astra_seconds','—')} | {result or '—'} |")
        lines.append("")
    def seconds(field):
        return "—" if report[field] is None else f"{report[field]:.1f} 秒"

    lines += [
        f"窗口内 {len(rows)} 次待复核回传（含 {report['not_started']} 次未启动），来自 {report['originals']} 个原项。"
        f"有匹配签收 {report['ack']} 次，未入接续队列且未结项 {report['no_queue']} 次。另有无法匹配的事件 {len(report['unmatched'])} 条。",
        f"原项入队 {report['queue']} → 领取 {report['claim']} → 启动 {report['start']}。"
        f"回传至入队中位数 {seconds('queue_seconds')}，入队至领取 {seconds('claim_seconds')}，仅计窗口内成对事件。",
        f"下轮检查点目标与派工一致 {report['target']}，有工具轨迹 {report['tool_evidence']}，再次回传 {report['next_return']}。"
        f"窗口内技术结项 {report['completed']} 个原项。目标一致和工具调用都不代表业务通过。",
        f"已覆盖连续同结果检测 {report['covered']} 次，命中 {len(report['repeated'])} 次。未覆盖的历史轨迹不计为未命中。"]
    known = [r for r in rows if r.get("direction") and r["direction"] != "未知"]
    if known:
        lines += ["", "复核自述，按下一次同原项回传核对；待核或无记录不计作无效。", "",
                  "| 方向 | 入队 | 定论 | 推进 | 未推进（含返工） | 未执行／前置／用户改向 | 待核 |", "|---|---:|---:|---:|---:|---:|---:|"]
        for label in ("沿用", "细化", "改向"):
            counts = Counter(r.get("result") for r in known if r["direction"] == label)
            other = sum(counts[k] for k in ("未执行", "前置", "用户改向"))
            lines.append(f"| {label} | {sum(counts.values())} | {counts['定论']} | {counts['推进']} | "
                         f"{counts['未推进']+counts['返工']} | {other} | {counts[None]+counts['未知']} |")
        lines.append("")
    lines.append(f"有方向标注 {len(known)}/{report['queue']}，不从速度或调用次数推断复核贡献。")
    for title, refs in [("同结果重复", report["repeated"]), ("同原项至少三次回传仍未结项", report["recurrent"]),
                        ("未入队且未结项", [r["seq"] for r in rows if "queue" not in r and "completed" not in r])]:
        if refs:
            lines.append(f"- {title}（最近回传）：" + "、".join(f"#{n}" for n in refs[-5:]))
    if "efficiency" in report:
        lines += efficiency_lines(report["efficiency"])
    return lines


def efficiency_lines(data):
    def duration(seconds):
        return f"{seconds/60:.1f} 分钟" if seconds is not None else "—"

    total = data["total"]
    avg = total["astra_per_close"]
    phases = data["after_conclusion"]
    lines = ["", "### 直续与结项效率", "",
             f"本期技术结项 {total['closed']} 项（含跨日回传），首次 YonCode 启动至结项中位数 "
             f"{duration(total['seconds'])}，执行轮数中位数 {total['rounds'] or '—'}。"
             f"每项已记录 Astra 复核均值 {avg if avg is not None else '—'}（可归因 {total['known']} 项）。"]
    if data["journal"]:
        known = data["review_turns"] - data["unknown_model"]
        count = data["astra_turns"] if known else "—"
        lines.append(f"本期回传匹配到后台复核 {data['review_turns']} 轮，已确认 Astra {count} 轮，"
                     f"模型未记录 {data['unknown_model']} 轮。")
    else:
        lines.append("复核日志不可用，无法归因模型次数。")
    if phases:
        lines.append("定论后已带目标启动：" + "，".join(f"{k} {v}" for k,v in phases.items())
                     + f"。回传至实施启动中位数 {duration(data['to_implementation_seconds'])}。")
    lines += ["", "| 接续方式 | 入队 | 目标传达 | 返工率 | 结项原项 | 全程耗时中位数 |",
              "|---|---:|---:|---:|---:|---:|"]
    for label in ("L1","Astra"):
        g = data[label]
        n, count = g["evaluated"], g["rework"]
        rate = f"{count}/{n} ({count/n:.1%})" if n else "—"
        lines.append(f"| {label} | {g['queued']} | {g['linked']} | {rate} | {g['closed']} | {duration(g['seconds'])} |")
    lines.append("\n返工率只计有结果标注的下一轮。结项按原项去重，用过直续的归 L1，其余有明确 Astra 记录的归 Astra。"
                 "未结项不计耗时，缺记录不判为零。两组任务难度不同，不推断因果。")
    return lines


if __name__ == "__main__":
    import argparse
    from evaluation_config import load_config
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", required=True, type=datetime.fromisoformat)
    args = parser.parse_args()
    if args.since.tzinfo is None:
        parser.error("Include the UTC offset in --since")
    _, config = load_config()
    end = datetime.now(args.since.tzinfo)
    data = collect(config["yoncode_strategy"]["supervisor_binding"], args.since, end)
    print(args.since.isoformat(), "→", end.isoformat())
    print("\n".join(markdown(data)))
    if "error" in data:
        raise SystemExit(1)
    for row in data["rows"]:
        print(json.dumps(row, ensure_ascii=False))
