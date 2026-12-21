"""Report business, execution and sign-off separately for the bound Excel issue log."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
from zipfile import BadZipFile

def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")


def workbook_rows(binding):
    path = Path(binding["path"])
    expected = binding.get("file_id")
    source = {"kind":"drive_desktop_copy", "file_id":expected, "sheet":"Issue log", "status":"unavailable"}
    if not expected:
        source["reason"] = "No authoritative Drive file ID configured"
        return source, []
    try:
        from issue_sync import issue_fields, prepare
        from lxml.etree import XMLSyntaxError
    except ModuleNotFoundError as exc:
        if exc.name != "lxml":
            raise
        source["reason"] = "The workbook reader needs lxml in the configured DSH Python environment"
        return source, []
    try:
        identity = Path(str(path) + ":user.drive.id")
        if identity.read_text(encoding="utf-8").strip() != expected:
            raise ValueError("Drive file ID differs from the project binding")
        before = path.stat()
        _, book, rows = prepare(path)
        after = path.stat()
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size) or identity.read_text(encoding="utf-8").strip() != expected:
            raise ValueError("Workbook changed during the read")
        entries = []
        for row in rows:
            name, status, task_id = (book.value(row,c).strip() for c in ("A","B","Z"))
            if not any((name, status, task_id, book.value(row,"F"), book.value(row,"D"))):
                continue
            entries.append({**issue_fields(book,row), "row":int(row.get("r")), "task_id":task_id,
                            "status":status, "progress":book.value(row,"C"), "sync_note":book.value(row,"H")})
        source.update(status="read", modified_at=utc(after.st_mtime), read_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        return source, entries
    except (OSError, ValueError, BadZipFile, KeyError, XMLSyntaxError) as exc:
        source["reason"] = str(exc)
        return source, []


def issue_view(store, scope):
    """Only join by the workbook's Task ID. A business status never writes an execution verdict."""
    binding = scope.get("issue_log")
    if not binding:
        return None
    source, rows = workbook_rows(binding)
    task_ids = {scope["queue"], binding["intake"], *scope.get("plan_sources", [])}
    if scope.get("dispatch_plan"):
        from dispatch import load_plan
        task_ids.add(load_plan(scope)["task"])
    ids = ",".join("?" for _ in task_ids)
    with store.tx() as con:
        items = con.execute(f"""SELECT i.id,i.key,i.title,i.state,i.evidence,i.task_id FROM items i
            JOIN task_classification c USING(task_id) WHERE c.project_tag=? AND i.task_id IN ({ids})""",
            (scope["board_project_tag"],*task_ids)).fetchall()
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        mirrored = {r[0] for r in con.execute("SELECT item_id FROM dsh_issue_details")} if "dsh_issue_details" in tables else set()
        decisions = {}
        if "dsh_member_reviews" in tables:
            for r in con.execute("SELECT item_id,id,decision,actor,at FROM dsh_member_reviews ORDER BY event_seq"):
                decisions[r["item_id"]] = {"receipt_id":r["id"],"decision":r["decision"],"actor":r["actor"],"at":utc(r["at"])}
    by_key = {(r["key"] if r["task_id"] == binding["intake"] and r["key"].startswith("intake:") else r["id"]):r for r in items}
    counts = Counter(r["task_id"] for r in rows)
    issues, unresolved, seen = [], [], set()

    def record(item, business, attention):
        evidence = json.loads(item["evidence"]) if item["evidence"] else None
        signoff = decisions.get(item["id"])
        if business:
            from issue_sync import STATES
            status = business["status"].casefold()
            verified = status in ("verified","accepted")
            if business["sync_note"]:
                attention.append("workbook_sync_note")
            if status not in STATES:
                attention.append("unknown_workbook_status")
            if verified and item["state"] != "completed":
                attention.append("business_verified_execution_open")
            elif not verified and item["state"] == "completed":
                attention.append("execution_completed_business_open")
            if verified and not evidence:
                attention.append("no_item_evidence")
            if status == "accepted" and (not signoff or signoff["decision"] != "accept"):
                attention.append("no_acceptance_receipt")
            if signoff and signoff["decision"] == "accept" and status != "accepted":
                attention.append("signed_acceptance_differs_from_sheet")
        return {"item_id":item["id"], "key":item["key"], "title":(business or {}).get("title") or item["title"],
                "business":business, "execution":{"state":item["state"], "evidence":evidence},
                "member_review":signoff, "attention":attention}

    for row in rows:
        key = row["task_id"]
        item = by_key.get(key)
        if not key:
            reason = "no_task_id"
        elif counts[key] > 1:
            reason = "duplicate_task_id"
        elif not item:
            reason = "no_scoped_item"
        else:
            seen.add(item["id"])
            issues.append(record(item, row, []))
            continue
        unresolved.append({**row, "reason":reason})
    for key,item in by_key.items():
        if item["id"] in seen or not (item["id"] in mirrored or item["task_id"] == binding["intake"]):
            continue
        reason = "source_unavailable" if source["status"] != "read" else ("duplicate_task_id" if counts[key]>1 else "missing_workbook_row")
        issues.append(record(item,None,[reason]))
    return {"source":source, "items":issues, "unresolved_rows":unresolved}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",type=Path,default=Path.home()/".dsh"/"yonclaw-tasks.json")
    parser.add_argument("--sheet",type=Path,help="Read a Drive mount of the same bound file")
    parser.add_argument("--db",type=Path,help="Expected installed Toolkit ledger")
    parser.add_argument("--apply",action="store_true",help="Mirror the configured authority through the regular sync path")
    args=parser.parse_args()
    from bridge import load
    cfg,store=load(args.config)
    if args.db and args.db.resolve()!=Path(cfg["db"]).resolve():
        parser.error("Choose the configuration that owns this ledger")
    if args.sheet:
        cfg["issue_log"]={**cfg["issue_log"],"path":str(args.sheet)}
    if args.apply:
        source, _ = workbook_rows(cfg["issue_log"])
        if source["status"] != "read":
            parser.error(source["reason"])
        cloud=cfg.get("member_board",{}).get("cloud")
        if cloud:
            from member_sync import _remote,receive_cloud
            receive_cloud(store,cfg,json.loads(_remote(cfg,["cat","--",cloud["feedback"]])))
        else:
            from issue_sync import sync
            sync(store,cfg)
    result=issue_view(store,cfg)
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result and result["source"]["status"]=="read" and not result["unresolved_rows"] else 2


if __name__=="__main__":
    raise SystemExit(main())
