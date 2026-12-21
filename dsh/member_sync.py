"""Publish the member board and collect sign-offs from its authenticated portal."""
import base64
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from uuid import UUID

from publish import publish


def _reviews(cfg, *args):
    cli = cfg["member_board"]["review_cli"]
    if not PurePosixPath(cli).is_absolute():
        raise ValueError("The member review CLI path must be absolute")
    return _remote(cfg,["python3",cli,*args])


def _remote(cfg,command):
    pub = cfg["publisher"]
    # Windows shell relays may transcode native UTF-8 stdout. Carry the payload
    # as ASCII over that hop, then decode the original bytes locally.
    encode = "import base64, subprocess, sys; sys.stdout.buffer.write(base64.b64encode(subprocess.check_output(sys.argv[1:])))"
    remote = shlex.join(["python3", "-c", encode, *command])
    proc = subprocess.run(
        ["pwsh.exe", "-NoProfile", "-File", pub["sshx"], "-Target", pub["host"],
         "-Action", "exec", "-Command", remote],
        capture_output=True, timeout=45, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode:
        raise OSError(proc.stderr.decode(errors="replace").strip() or "Member review SSH command failed")
    return base64.b64decode(proc.stdout.strip(), validate=True)


def receive_cloud(store,cfg,feedback):
    from issue_sync import store_details
    from planning import apply_receipt
    if feedback["project"]!=cfg["board_project_tag"]:raise ValueError("Unexpected feedback project")
    intake=cfg["issue_log"]["intake"]
    for row in feedback["rows"]:
        ident=str(UUID(row["id"])); data=row.get("details")
        with store.tx() as con:
            item=con.execute("SELECT i.key,c.project_tag FROM items i JOIN task_classification c ON c.task_id=i.task_id WHERE i.id=?",(ident,)).fetchone()
        if not item and row["key"]=="intake:"+ident:
            store.add_item(intake,row["key"],row["title"],payload={"criteria":(data or {}).get("description","")},item_id=ident)
        elif not item or item["project_tag"]!=cfg["board_project_tag"] or item["key"]!=row["key"]:
            raise ValueError("Remote issue does not match a local delivery")
        if data is not None:store_details(store,ident,data)
        with store.tx() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS dsh_issue_workflow(
                item_id TEXT PRIMARY KEY REFERENCES items(id),native_state TEXT NOT NULL,state TEXT NOT NULL)""")
            old=con.execute("SELECT native_state,state FROM dsh_issue_workflow WHERE item_id=?",(ident,)).fetchone()
            if not row["state"]:
                con.execute("DELETE FROM dsh_issue_workflow WHERE item_id=?",(ident,))
            elif not old or tuple(old)!=(row["native"],row["state"]):
                con.execute("INSERT OR REPLACE INTO dsh_issue_workflow VALUES(?,?,?)",(ident,row["native"],row["state"]))
                if not old or old["state"]!=row["state"]:
                    store.event(con,store.row(con,"items",ident)["task_id"],ident,"issue_status_changed",{"state":row["state"],"source":"member_board"})
    for receipt in feedback["receipts"]:
        if apply_receipt(store,cfg,receipt,committed_by_cloud=True)!="applied":
            raise ValueError("Committed member decision could not be mirrored")


def pull_once(store, cfg):
    from planning import apply_receipt

    rows = json.loads(_reviews(cfg, "pending"))
    if not isinstance(rows, list):
        raise ValueError("The member review queue must return an array")
    counts = {"applied": 0, "stale": 0}
    failures = []
    for row in rows:
        try:
            receipt_id = str(UUID(row["id"]))
            state = apply_receipt(store, cfg, row)
            if state not in counts:
                raise ValueError("Unknown member review disposition")
            # The portal retains this receipt until its committed local decision is acknowledged.
            _reviews(cfg, "ack", receipt_id, state)
            counts[state] += 1
        except Exception as exc:
            failures.append(str(exc))
    if failures:
        raise RuntimeError("; ".join(failures))
    return counts


def publish_once(store, cfg, *, previous=None):
    from bridge import public_board
    from planning import decorate

    cloud=cfg["member_board"].get("cloud")
    technical = bool(cloud)
    board = decorate(store, public_board(store, cfg), technical_only=technical,
                     snapshot_only=technical and cfg.get("resident_terminal_recovery") is True)
    if previous != board:
        pub = dict(cfg["publisher"], path=cloud["source"] if cloud else cfg["member_board"]["path"])
        if pub["path"] == cfg["publisher"]["path"]:
            raise ValueError("The member board and legacy board need distinct publication paths")
        publish({"publisher": pub}, {**board, "asOf": time.time()})
    return board


def serve(store, cfg):
    from bridge import worker_lock

    db = Path(cfg["db"])
    with worker_lock(db.with_name(db.stem + "-member-board.lock")) as owner:
        if not owner:
            return
        previous = None
        last_feedback = None
        published = 0
        while True:
            try:
                cloud=cfg["member_board"].get("cloud")
                if cloud:
                    feedback=_remote(cfg,["cat","--",cloud["feedback"]])
                    if feedback!=last_feedback:
                        receive_cloud(store,cfg,json.loads(feedback))
                        last_feedback=feedback
                else:
                    pull_once(store, cfg)
            except Exception as exc:
                print("Member sign-off:", str(exc), file=sys.stderr, flush=True)
            try:
                refresh = time.monotonic() - published >= 300
                board = publish_once(store, cfg, previous=None if refresh else previous)
                if refresh or board != previous:
                    published = time.monotonic()
                previous = board
            except Exception as exc:
                print("Member board:", str(exc), file=sys.stderr, flush=True)
            time.sleep(15)
