"""Idle-only upgrade for the existing pair of Windows Hewitt owners."""
import argparse
import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import shutil
import subprocess
import sys
import time

import psutil
from idle_handoff import busy, interrupt_isolated_owner, workers, launch, register, verify


def check_mcp(root, db):
    for attempt in range(3):
        try:
            return read_state(root, db)
        except (KeyError, RuntimeError, subprocess.TimeoutExpired):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def read_state(root, db):
    commands = [
        ("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "idle-check", "version": "1"}}),
        ("tools/list", {}),
        ("tools/call", {"name": "task_state", "arguments": {"limit": 1}}),
    ]
    raw = ''.join(json.dumps(dict(jsonrpc="2.0", method=m, params=p, id=i)) + "\n"
                  for i, (m,p) in enumerate(commands))
    proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(root/"runtime/app.py"),
                           "--db", str(db), "mcp", "--profile", "compact"],
                          input=raw.encode(), capture_output=True, check=True, timeout=90)
    init, tools, reply = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
    names = {t["name"] for t in tools["tools"]}
    if not {"toolkit","task_state"} <= names or reply.get("isError"):
        raise RuntimeError("Original ledger MCP unavailable")
    state = reply.get("structuredContent") or json.loads(reply["content"][0]["text"])
    return dict(tools=len(names), originals=state["open_tasks"], queued=state["queued_recovery"],
                slots=state["provider_capacity"]["states"])


def replace(path, previous, data):
    if path.read_bytes() != previous:
        raise RuntimeError(f"Concurrent change to {path.name}")
    tmp = path.with_suffix(path.suffix + ".handoff")
    with tmp.open("xb") as f:
        f.write(data)
    os.replace(tmp, path)


def transfer(config, retain, db):
    wake = config["sample_return_wake"]
    cohort = wake["cohort"]
    ids = set(cohort["item_ids"])
    retained = set(retain) | set(wake.get("external_item_ids", []))
    if not set(retain) <= ids:
        raise ValueError("Retained original is outside this binding")
    # Only migrate roots on the registered workspace, not a derived tag,
    # follow-up or unrelated historical queue. Do not grant new capabilities.
    roots = {r[0] for r in db.execute("""SELECT i.id FROM items i
        JOIN tasks t ON t.id=i.task_id JOIN task_classification c ON c.task_id=t.id
        JOIN dsh_provider_routes r ON r.queue_id=t.id
        WHERE t.paused=0 AND c.project_tag IN ('SAMPLE','SAMPLE-Private') AND NOT c.for_fun
        AND json_extract(r.scope,'$.workspace')=? COLLATE NOCASE
        AND json_extract(r.scope,'$.project_tag')=c.project_tag
        AND i.id IN (SELECT value FROM json_each(?))
        AND NOT EXISTS (SELECT 1 FROM dsh_item_plans p WHERE p.plan_id=i.task_id)""",
        (config["workspace"],json.dumps(sorted(ids))))} - retained
    if not roots:
        raise ValueError("No scoped originals available")
    imported = set(wake.get("import_review_seqs", []))
    for path in Path(cohort["inbox"]).glob("*.json"):
        receipt = json.loads(path.read_text(encoding="utf8"))
        if receipt["item_id"] not in roots or receipt["original_id"] != receipt["item_id"]:
            continue
        if db.execute("""SELECT 1 FROM events e JOIN items i ON i.id=e.item_id
                WHERE e.seq=? AND e.item_id=? AND i.attempt=? AND i.state='needs_verification'
                AND e.action='outcome_unknown' AND json_extract(i.checkpoint,'$.request_id')=?
                AND e.seq=(SELECT max(seq) FROM events WHERE item_id=i.id AND action='outcome_unknown')""",
                (receipt["seq"],receipt["item_id"],receipt["generation"],receipt["request_id"])).fetchone():
            imported.add(receipt["seq"])
    wake["import_review_seqs"] = sorted(imported)
    cohort["item_ids"] = [i for i in cohort["item_ids"] if i not in roots]
    if not cohort["item_ids"]:
        del wake["cohort"]
    print("Transferred roots", len(roots), "review references", sorted(imported), flush=True)


def check_local_storage(db, backup):
    if sqlite3.sqlite_version_info < (3, 51, 3):
        raise RuntimeError("A current SQLite build is required for local WAL")
    local = {Path(p.mountpoint) for p in psutil.disk_partitions()
             if p.fstype.upper() == "NTFS" and "fixed" in p.opts.split(",")}
    for path in (db, backup):
        if (Path(path.resolve().anchor) not in local or
                shutil.disk_usage(path.parent).free < 2 * db.stat().st_size):
            raise RuntimeError("Need local fixed NTFS storage and backup headroom")


def ledger_counts(con):
    return con.execute("""SELECT (SELECT count(*) FROM items),
        (SELECT count(*) FROM attempts), (SELECT count(*) FROM events),
        (SELECT max(seq) FROM events)""").fetchone()


def enable_local_wal(db, backup):
    """Only called during the idle handoff with both old owners stopped."""
    check_local_storage(db, backup)
    with closing(sqlite3.connect(db.as_uri()+"?mode=rw", uri=True, timeout=10)) as guard:
        mode = guard.execute("PRAGMA journal_mode").fetchone()[0]
        if mode == "wal":
            return False
        if mode != "delete":
            raise RuntimeError("Unexpected ledger journal mode")
        guard.execute("BEGIN IMMEDIATE")
        if busy(guard, db):
            raise RuntimeError("New work before offline backup")
        # Keep other writers out while backing up through a separate reader.
        with backup.open("xb"):
            pass
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(backup)) as target:
            source.backup(target)
        with closing(sqlite3.connect(backup.as_uri()+"?mode=ro", uri=True)) as check:
            if (check.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                    or ledger_counts(guard) != ledger_counts(check)):
                raise RuntimeError("Offline snapshot failed independent verification")
        guard.commit()
        if guard.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
            raise RuntimeError("WAL was not enabled")
        return True


def restore_delete_journal(db):
    # Revert only journal policy. Never restore a snapshot over later events.
    with closing(sqlite3.connect(db.as_uri()+"?mode=rw", uri=True, timeout=10)) as con:
        if busy(con, db) or con.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise RuntimeError("Cannot restore journal policy while the ledger is busy")


def configure(config, args, con):
    if not args.new_defaults:
        return transfer(config, args.retain, con)
    config['auto_dispatch_new_tasks'] = [None, 'SAMPLE', 'SAMPLE-Private', 'Toolkit-Infra']
    if args.local_profile:
        if (not config.get("resident_terminal_recovery")
                or "ordinary" not in config.get("resident_dispatch_lanes", [])
                or not config["supervisor"]["enabled"]):
            raise ValueError("Expected the registered resident ordinary and supervisor lanes")
        from provider_capacity import memory_mode
        if not memory_mode(con):
            if con.execute("SELECT * FROM provider_limits WHERE provider='yoncode'").fetchone() != ("yoncode", 10):
                raise ValueError("Expected the registered ten-seat ordinary limit")
            config["supervisor"]["max_parallel"] = 5
    if not args.private_original:
        return
    queue, item = args.private_original
    supervisor = config['supervisor']
    if queue in supervisor['routes'] or con.execute(
            "SELECT 1 FROM dsh_provider_routes WHERE queue_id=?", (queue,)).fetchone():
        raise ValueError("Original already routed")
    if not con.execute('''SELECT 1 FROM items i JOIN tasks t ON i.task_id=t.id
            JOIN task_classification c ON c.task_id=t.id
            WHERE i.task_id=? AND i.id=? AND i.attempt=0 AND i.state='pending'
            AND NOT t.paused AND NOT c.for_fun AND c.project_tag='SAMPLE-Private'
            AND NOT EXISTS (SELECT 1 FROM dsh_item_plans p WHERE p.plan_id=t.id)''',
            (queue, item)).fetchone():
        raise ValueError('Original changed; recheck its ownership')
    supervisor['routes'][queue] = dict(workspace=config['workspace'], project_tag='SAMPLE-Private', item_ids=[item])
    if queue not in supervisor['task_ids']:
        supervisor['task_ids'].append(queue)
    config['resident_terminal_task_ids'].append(queue)
    print('Verified original', queue, item, flush=True)


def main(args):
    before, after = [json.loads(p.read_text(encoding="utf-8-sig")) for p in (args.previous,args.prepared)]
    old,new = [Path(r["release"]) for r in (before,after)]
    binding,db = Path(after["binding"]),Path(after["db"])
    if before["db"] != str(db) or before["binding"] != str(binding):
        raise ValueError("Ledger or binding changed")
    verify(new, after["commit"], after["manifest_sha256"])
    sys.path.insert(0,str(new/"runtime"))
    from hud_wake import file_lock, journal_path_for
    cfg_bytes = binding.read_bytes()
    config = json.loads(cfg_bytes)
    cursor = Path(config["sample_return_wake"]["cursor"])
    journal = journal_path_for(db,cursor)
    server = Path(config["sample_return_wake"]["review_policy"]["executable"])
    modes = ["serve","sample_return_wake"]
    owners = []
    for prefix,mode in zip(["","watcher_"],modes):
        try:
            p = psutil.Process(before[prefix+"pid"])
        except psutil.NoSuchProcess:
            if mode == "serve":
                if any((proc.info["cmdline"] or [])[-2:]==[str(binding),mode]
                       for proc in psutil.process_iter(["cmdline"])):
                    raise RuntimeError("Dispatcher replaced during handoff")
                owners.append(None)
                continue
            with file_lock(cursor.with_suffix(".watch.lock"),blocking=False) as free:
                if not free or any((proc.info["cmdline"] or [])[-2:]==[str(binding),mode]
                                   for proc in psutil.process_iter(["cmdline"])):
                    raise RuntimeError("Watcher replaced during handoff")
            owners.append(None)
            continue
        if (p.create_time()!=before[prefix+"created"] or Path(p.exe())!=Path(sys.executable)
                or p.cmdline()[5:]!=[str(old/"dsh/bridge.py"),str(binding),mode]):
            raise ValueError("Running owner changed")
        owners.append(p)
    owner,watcher = owners
    # The old handoff left both children ignoring CTRL_C. Only the known
    # affected release needs CTRL_BREAK, behind the same idle/console guards.
    legacy_ignore = old.name == "hewitt-seat-782bbc9"
    replacements = []
    for path in (Path.home()/".codex/config.toml",Path.home()/".yoncode/mcp.json"):
        prior = path.read_bytes()
        if prior.count(args.client.encode())!=1:
            raise ValueError("Client registration changed")
        replacements.append((path,prior,prior.replace(args.client.encode(),new.name.encode())))
    backup = args.prepared.with_suffix(".pre-wal.sqlite3")
    if args.local_profile:
        if not args.new_defaults or args.private_original:
            raise ValueError("Local upgrade must preserve the existing assignment scope")
        check_local_storage(db, backup)
    if args.preview:
        print("Verified new MCP",check_mcp(new,db),flush=True)
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=60)) as con:
            configure(config,args,con)
        return
    while (owner is None or owner.is_running()) and (watcher is None or watcher.is_running()):
        children = workers(owner) if owner else []
        if children:
            print("Draining", [p.pid for p in children],flush=True)
            psutil.wait_procs(children)
            continue
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=60)) as con:
            if busy(con,db):
                time.sleep(5)
                continue
        with file_lock(cursor.with_suffix(".lock"),blocking=True) as locked:
            if not locked:
                continue
            with closing(sqlite3.connect(journal.as_uri()+"?mode=ro",uri=True)) as j:
                # Keep the intake gate closed while the asynchronous result
                # threads finish. Reopening on each check admits another review.
                while j.execute("SELECT 1 FROM ephemeral_reviews WHERE result IS NULL LIMIT 1").fetchone():
                    time.sleep(2)
            if watcher is None:
                with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=60)) as snapshot:
                    configure(config,args,snapshot)
                break
            detached = workers(watcher)
            if len(detached)!=1 or Path(detached[0].exe())!=server.resolve():
                raise RuntimeError("Unexpected watcher children")
            with closing(sqlite3.connect(db.as_uri()+"?mode=rw",uri=True,timeout=60)) as con:
                con.execute("BEGIN IMMEDIATE")
                if busy(con,db) or (owner and workers(owner)):
                    continue
                configure(config,args,con)
                if any(p.read_bytes()!=prev for p,prev,_ in replacements) or binding.read_bytes()!=cfg_bytes:
                    raise RuntimeError("Concurrent registration or binding update")
                interrupt_isolated_owner(watcher, detached_server=detached[0], legacy_ignore=legacy_ignore)
            watcher.wait()
            try:
                detached[0].wait(30)
            except psutil.TimeoutExpired:
                launch(old,binding,args.prepared.with_suffix(".review.log"),modes[1])
                raise
            break
    else:
        raise RuntimeError("Owner exited during drain")
    log = args.prepared.with_suffix(".serve.log")
    review = args.prepared.with_suffix(".review.log")
    changed = []
    migrated = False
    try:
        with closing(sqlite3.connect(db.as_uri()+"?mode=rw",uri=True,timeout=60)) as con:
            con.execute("BEGIN IMMEDIATE")
            if busy(con,db) or (owner and workers(owner)):
                raise RuntimeError("New claim during drain")
            if owner:
                interrupt_isolated_owner(owner, legacy_ignore=legacy_ignore)
        if owner:
            owner.wait()
        if args.local_profile:
            migrated = enable_local_wal(db, backup)
            with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as check:
                if (check.execute("PRAGMA journal_mode").fetchone() != ("wal",)
                        or check.execute("PRAGMA synchronous").fetchone()[0] < 2):
                    raise RuntimeError("Ledger durability readback failed")
            print("Local WAL verified; offline snapshot:", backup if migrated else "already WAL", flush=True)
        replacements.append((binding,cfg_bytes,json.dumps(config,indent=2,ensure_ascii=False).encode()))
        for change in replacements:
            replace(*change)
            changed.append(change)
        if args.new_defaults and args.private_original:
            sys.path.insert(0, str(new/'dsh'))
            from routing import supply_configured_originals
            from runtime import Store
            queue, item = args.private_original
            if supply_configured_originals(Store.open_existing(db), dict(config, _binding_file=str(binding)), queue) != [item]:
                raise RuntimeError('Original no longer eligible for host intake')
        new_owner = launch(new,binding,log)
    except Exception:
        for path,prior,current in reversed(changed):
            replace(path,current,prior)
        try:
            if migrated:
                restore_delete_journal(db)
        finally:
            if not owner or not owner.is_running():
                launch(old,binding,log)
            launch(old,binding,review,modes[1])
        raise
    try:
        new_watch = launch(new,binding,review,modes[1])
    except Exception:
        launch(old,binding,review,modes[1])
        raise
    for ident,mode,name,purpose,schedule,output in [
            ("toolkit-yoncode-dispatch",modes[0],"Hewitt · YonCode 任务派发","仅按原单派工，步骤仅作清单，退出自动补位。",
             "单实例 serve；普通上限 10，高阶上限 %s；回传补位，空闲 2 秒复查。" % config["supervisor"].get("max_parallel", 1),log),
            ("hewitt-sample-return-wake",modes[1],"Hewitt · 后台独立审查","原单回传接续、未签收复查与前置唤醒。",
             "sample_return_wake；事件唤醒和60秒兜底，最多两条独立复核。",review)]:
        entry = str(new/"dsh/bridge.py")
        register("-Id",ident,"-Name",name,"-Harness","Codex","-Kind","常驻","-Purpose",purpose,
                 "-Workspace",str(new),"-Entry",entry,"-Log",str(output),"-Schedule",schedule,
                 "-StopHint","原单执行及后台复核均退出后按空闲交接流程切换。")
        result = register("-List","-Id",ident)
        if entry not in result or mode not in result:
            raise RuntimeError("Registration readback mismatch: "+ident)
    for mode, expected in zip(modes,[new_owner,new_watch]):
        live = [proc.pid for proc in psutil.process_iter(["name","cmdline"])
                if (proc.info["name"] or "").lower()=="python.exe" and
                (proc.info["cmdline"] or [])[-2:]==[str(binding),mode]]
        if live != [expected.pid] or Path(expected.cmdline()[5])!=new/"dsh/bridge.py":
            raise RuntimeError("Owner readback mismatch: "+mode)
    if any(path.read_bytes()!=data for path,_,data in replacements[:2]):
        raise RuntimeError("Client registration readback mismatch")
    receipt = dict(after,activated=True,pid=new_owner.pid,created=new_owner.create_time(),
                   watcher_pid=new_watch.pid,watcher_created=new_watch.create_time(),**check_mcp(new,db))
    args.prepared.with_suffix(".activated.json").write_text(json.dumps(receipt,indent=2),encoding="utf8")
    print(receipt,flush=True)
    register("-Remove","-Id","hewitt-idle-handoff")
    if "hewitt-idle-handoff" in register("-List"):
        raise RuntimeError("One-shot registration still present")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("previous",type=Path)
    parser.add_argument("prepared",type=Path)
    parser.add_argument("--client",required=True)
    parser.add_argument("--retain",action="append",default=[])
    parser.add_argument("--new-defaults", action="store_true")
    parser.add_argument("--private-original", nargs=2)
    parser.add_argument("--local-profile", action="store_true",
                        help="Switch the idle ledger to WAL; apply 5+10 only under fixed admission")
    parser.add_argument("--preview",action="store_true")
    main(parser.parse_args())
