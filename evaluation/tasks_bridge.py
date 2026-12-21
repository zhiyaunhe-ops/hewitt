"""Turn a daily evaluation report into durable triage items in the task runtime.

The evaluator owns measurement; the runtime owns durable work. This bridge is the only
place that knows both, so neither side gains a dependency on the other's internals:
it reads a finished `report.json` and calls the runtime's public CLI.

    python -X utf8 tasks_bridge.py --date 2026-10-26            # plan only
    python -X utf8 tasks_bridge.py --date 2026-10-26 --apply    # write items

Items are idempotent: the business key is `triage-<skill>-<date>` and the payload is
built deterministically, so re-running the same report never duplicates or mutates work.
Without `--apply` nothing is written, because "no automatic task" is a standing preference.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_RUNTIME = HERE.parent / "runtime"
DEFAULT_TASK = "每日 skill 评估机制（skill-evaluation）"
MAX_IDS = 10


def load_report(path):
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(report.get("skills"), list):
        raise SystemExit(f"not an evaluation report: {path}")
    return report


def call_ids_by_skill(report):
    """Map skill -> failing call IDs, using the report's own per-call ledger."""
    index = {}
    for call in report.get("tool_calls", []):
        if call.get("status") != "failed" and not call.get("error_type"):
            continue
        for skill in call.get("skills") or []:
            index.setdefault(skill, []).append({
                "call_id": call.get("call_id"),
                "locator": f"{call.get('file')}:{call.get('line')}",
                "file": call.get("file") or "",
                "line": call.get("line") or 0,
                "error_type": call.get("error_type"),
                "name": call.get("name"),
            })
    return index


def plan_items(report, date, min_failures):
    calls = call_ids_by_skill(report)
    planned = []
    for skill in report["skills"]:
        failures = skill.get("failures") or 0
        if failures < max(1, min_failures):
            continue
        evidence = sorted(calls.get(skill["name"], []),
                          key=lambda row: (row["file"], row["line"], row["call_id"] or ""))
        planned.append({
            "key": f"triage-{skill['name']}-{date}",
            "title": f"归因 {skill['name']} {date} 的 {failures} 个失败调用",
            "payload": {
                "date": date,
                "skill": skill["name"],
                "failures": failures,
                "unknown": skill.get("unknown") or 0,
                "error_types": skill.get("error_types") or {},
                "report": f"data/{date}/report.json",
                "call_count": len(evidence),
                "calls": [{k: row[k] for k in ("call_id", "locator", "error_type")} for row in evidence[:MAX_IDS]],
                "note": ("逐组给出可复现的回归用例或明确排除理由；证据取 report.json 的 file:line 与 call ID，"
                         "不要重放业务写操作。归因完成后本项才算完成，不能以“已看过”结案。"),
            },
        })
    planned.sort(key=lambda item: (-item["payload"]["failures"], item["key"]))
    return planned


def runtime_call(runtime, db, action, args):
    command = [sys.executable, "-X", "utf8", str(Path(runtime) / "app.py")]
    if db:
        command += ["--db", str(db)]
    command += ["call", action]
    result = subprocess.run(command, input=json.dumps(args, ensure_ascii=False),
                            text=True, encoding="utf-8", capture_output=True)
    if result.returncode:
        raise SystemExit(f"runtime {action} failed: {result.stderr.strip() or result.stdout.strip()}")
    return json.loads(result.stdout)["data"]


def resolve_task(runtime, db, title, apply):
    if not apply:
        # A plan-only run must not create a database file as a side effect.
        target = Path(db) if db else Path(runtime) / "data" / "tasks.sqlite3"
        if not target.exists():
            return None, False
    tasks = runtime_call(runtime, db, "list_tasks", {})
    for task in tasks:
        if task["title"] == title:
            return task["id"], False
    if not apply:
        return None, True
    created = runtime_call(runtime, db, "create_task", {
        "title": title,
        "goal": "每个有独立仓库的 skill 都能按天产出可复核报告；报告中每个失败调用都有归因结论与回归用例，"
                "并据此证明下一日的失败率变化"})
    return created["id"], True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date", required=True)
    parser.add_argument("--report", help="default data/<date>/report.json")
    parser.add_argument("--runtime", default=str(DEFAULT_RUNTIME))
    parser.add_argument("--db", help="task database; default to the runtime's own data/tasks.sqlite3")
    parser.add_argument("--task-title", default=DEFAULT_TASK)
    parser.add_argument("--min-failures", type=int, default=1)
    parser.add_argument("--apply", action="store_true", help="write items; omitted means plan only")
    args = parser.parse_args(argv)

    path = Path(args.report) if args.report else HERE / "data" / args.date / "report.json"
    if not path.exists():
        raise SystemExit(f"report not found: {path}")
    report = load_report(path)
    planned = plan_items(report, args.date, args.min_failures)
    task_id, created_task = resolve_task(args.runtime, args.db, args.task_title, args.apply)

    created, existing, drifted = [], [], []
    if args.apply and task_id:
        task = runtime_call(args.runtime, args.db, "get_task", {"task_id": task_id})
        known = {item["key"]: item for item in task["items"]}
        for item in planned:
            current = known.get(item["key"])
            if current:
                if current.get("payload") == item["payload"]:
                    existing.append(item["key"])
                else:
                    drifted.append(item["key"])
                continue
            runtime_call(args.runtime, args.db, "add_item", {
                "task_id": task_id, "key": item["key"], "title": item["title"],
                "kind": "manual", "payload": item["payload"]})
            created.append(item["key"])

    print(json.dumps({
        "ok": True,
        "applied": bool(args.apply),
        "date": args.date,
        "report": str(path),
        "task_id": task_id,
        "task_created": created_task,
        "planned": [{"key": item["key"], "failures": item["payload"]["failures"],
                     "calls_with_locators": item["payload"]["call_count"]} for item in planned],
        "created": created,
        "already_present": existing,
        "content_changed_since_first_run": drifted,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
