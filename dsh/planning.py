"""A delivery's working plan belongs to the Toolkit. Only its step titles and states are public."""
from contextlib import nullcontext
import json
import time
from uuid import UUID

from runtime import text

STEP_STATES = {"completed":"Verified", "running":"In progress", "needs_verification":"Needs review",
               "investigating":"Investigating", "blocked":"Blocked", "waiting":"Waiting", "pending":"Planned"}


def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS dsh_item_plans (
        item_id TEXT PRIMARY KEY REFERENCES items(id), plan_id TEXT UNIQUE REFERENCES tasks(id))""")
    con.execute("""CREATE TABLE IF NOT EXISTS dsh_member_reviews (
        id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES items(id), revision INTEGER NOT NULL,
        decision TEXT NOT NULL, note TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL,
        event_seq INTEGER NOT NULL, UNIQUE(item_id,revision))""")


def allowed_parent(scope, task_id):
    if task_id == scope.get("queue") or task_id == scope.get("issue_log",{}).get("intake") or task_id in scope.get("plan_sources", []):
        return True
    if scope.get("dispatch_plan"):
        from dispatch import load_plan
        return task_id == load_plan(scope)["task"]
    return False


def linked(store, scope, item_id, create=False, *, snapshot=None):
    if create and snapshot is not None:
        raise ValueError("A read-only inspection cannot create a plan link")
    with (nullcontext(snapshot) if snapshot is not None else store.tx()) as con:
        if snapshot is None:
            schema(con)
        item = store.decode(store.row(con,"items",item_id))
        if not allowed_parent(scope, item["task_id"]) or item["payload"].get("source_files"):
            parent_row = con.execute(
                "SELECT item_id FROM dsh_item_plans WHERE plan_id=?",
                (item["task_id"],),
            ).fetchone()
            if parent_row:
                parent = store.decode(store.row(con, "items", parent_row[0]))
                parent_tag = store._classification(con, parent["task_id"])["project_tag"]
                raise ValueError(
                    f"Select a delivery in this workspace and project "
                    f"(item_id={item_id!r} is plan step key={item['key']!r}; "
                    f"pass parent delivery item_id={parent['id']!r}, key={parent['key']!r}, project_tag={parent_tag!r})"
                )
            item_tag = store._classification(con, item["task_id"])["project_tag"]
            scope_tag = scope.get("project_tag", scope.get("board_project_tag"))
            hint = f"; pass project_tag={item_tag!r}" if item_tag and item_tag != scope_tag else ""
            raise ValueError(
                f"Select a delivery in this workspace and project "
                f"(item project_tag={item_tag!r}, requested project_tag={scope_tag!r}{hint})"
            )
        row = con.execute("SELECT plan_id FROM dsh_item_plans WHERE item_id=?", (item_id,)).fetchone()
        if row or not create:
            return row[0] if row else None
        # Keep per-delivery working plan tasks unlabelled so internal steps never leak onto the member board.
        plan = store._create_task_locked(con, item["title"], item["payload"].get("criteria") or item["title"])
        con.execute("INSERT INTO dsh_item_plans VALUES(?,?)",(item_id,plan))
        return plan


def latest_review(con, ident):
    return con.execute("SELECT * FROM dsh_member_reviews WHERE item_id=? ORDER BY event_seq DESC LIMIT 1",(ident,)).fetchone()


def human_accepted(store, item_id):
    with store.tx() as con:
        schema(con)
        row = latest_review(con,item_id)
        return bool(row and row["decision"] == "accept")


def _require(args, key, op_label, required_keys):
    if key not in args or args[key] is None:
        raise ValueError(f"Missing required field '{key}' for {op_label} (required={list(required_keys)})")
    return args[key]


def action(store, scope, name, args):
    item_id = str(UUID(_require(args, "item_id", name, ["item_id", "operation"])))
    op = _require(args, "operation", name, ["item_id", "operation"])
    if name == "plan" and op == "show" and scope.get("_resident_owner"):
        with store.read_snapshot() as con:
            plan = linked(store, scope, item_id, snapshot=con)
            facts = _plan_review_facts(con, item_id, plan)
        return _plan_review_view(store, args, item_id, plan, facts)
    if name == "plan" and op in ("set","input") and human_accepted(store,item_id):
        raise ValueError("This delivery has been signed off. Create a new delivery for a change in scope.")
    if not (name=="plan" and op=="show"):
        from sample_original import ensure_original
        with store.read_snapshot() as con:
            ensure_original(con,store.row(con,"items",item_id))
    plan = linked(store,scope,item_id,create=(name=="plan" and op in ("set","input","note")))
    if name == "plan" and op == "show":
        with store.tx() as con:
            schema(con)
            facts = _plan_review_facts(con, item_id, plan)
        return _plan_review_view(store, args, item_id, plan, facts)
    if not plan:
        raise ValueError("Set a plan for this delivery first")
    if name == "plan":
        if op == "set":
            req = ("item_id", "operation", "change_id", "expected_revision", "steps")
            if type(args.get("expected_revision")) is not int:
                raise ValueError(f"Read the current plan revision first (0 for a new plan) (required={list(req)})")
            steps = _require(args, "steps", "plan.set", req)
            change_id = _require(args, "change_id", "plan.set", req)
            if args.get("basis") and steps:
                steps = [dict(s) for s in steps]
                steps[0]["payload"] = {**steps[0].get("payload",{}),"member_basis":text(args["basis"],"basis")}
            return store.set_plan(plan, change_id, steps, args["expected_revision"])
        if op == "input":
            req = ("item_id", "operation", "source_key", "change_id", "content", "expected_revision")
            return store.update_input(
                plan,
                _require(args, "source_key", "plan.input", req),
                _require(args, "change_id", "plan.input", req),
                _require(args, "content", "plan.input", req),
                _require(args, "expected_revision", "plan.input", req),
            )
        if op == "note":
            req = ("item_id", "operation", "change_id", "note", "worker")
            return store.ingest_event(
                plan,
                "handoff:"+plan+":"+text(_require(args, "change_id", "plan.note", req),"change_id"),
                "handoff",
                {"note":text(_require(args, "note", "plan.note", req),"note"),
                 "worker":text(_require(args, "worker", "plan.note", req),"worker")},
            )
    if name != "step":
        raise ValueError("Unknown plan operation")
    if human_accepted(store,item_id):
        raise ValueError("This delivery has been signed off")
    current = store.get_plan(plan)
    step_key = _require(args, "key", f"step.{op}", ("item_id", "operation", "key"))
    with store.tx() as con:
        member = next((m for m in current["members"] if m["logical_key"]==step_key),None)
        if not member:
            raise ValueError("Unknown step in the current plan")
        step = store.row(con,"items",member["item_id"])
    if op == "claim":
        req = ("item_id", "operation", "key", "worker")
        return {"claim":store.claim_plan_step(item_id,plan,_require(args, "worker", "step.claim", req),args.get("lease_seconds",600),item_key=step["key"])}
    if op == "checkpoint":
        req = ("item_id", "operation", "key", "claim_token", "checkpoint")
        return store.checkpoint(step["id"],_require(args, "claim_token", "step.checkpoint", req),_require(args, "checkpoint", "step.checkpoint", req),args.get("lease_seconds",600))
    if op == "complete":
        req = ("item_id", "operation", "key", "claim_token", "evidence")
        return store.complete(step["id"],_require(args, "claim_token", "step.complete", req),_require(args, "evidence", "step.complete", req))
    if op == "wait":
        req = ("item_id", "operation", "key", "claim_token", "note")
        fr = args.get("failure_receipt")
        use_inv = isinstance(fr, dict) and (fr.get("failure_level", "path_failure") == "path_failure" or fr.get("continuable") is True)
        return store.defer(step["id"],_require(args, "claim_token", "step.wait", req),args.get("checkpoint",{}),_require(args, "note", "step.wait", req),
                           wait_for=None if use_inv else "handoff",blocked=not use_inv,
                           investigating=use_inv,failure_receipt=fr)
    if op == "investigate":
        req = ("item_id", "operation", "key", "claim_token", "note")
        return store.defer(step["id"],_require(args, "claim_token", "step.investigate", req),args.get("checkpoint",{}),_require(args, "note", "step.investigate", req),
                           investigating=True,failure_receipt=args.get("failure_receipt"))
    raise ValueError("Unknown step operation")


def _plan_review_facts(con, item_id, plan):
    review = latest_review(con, item_id)
    intake = None
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_issue_details'").fetchone():
        data = con.execute("SELECT details FROM dsh_issue_details WHERE item_id=?", (item_id,)).fetchone()
        if data:
            intake = json.loads(data[0])
    notes = [json.loads(r[0]) for r in con.execute("""SELECT payload FROM inbox WHERE task_id=?
        AND event_type='handoff' ORDER BY rowid DESC LIMIT 20""", (plan,))]
    return notes, intake, ({k: review[k] for k in ("decision","note","at","actor")} if review else None)


def _plan_review_view(store, args, item_id, plan, facts):
    notes, intake, review = facts
    return {"item_id": item_id, "plan":store.get_plan(plan,args.get("revision")) if plan else None,
            "handoffs": notes, "issue_details": intake, "member_review": review}


_TECHNICAL_FILTER = " AND action NOT IN ('issue_details_updated','issue_status_changed','member_review')"


def revision(con, ident, plan, *, technical_only=False):
    # Exclude private notes, liveness and unrelated queue work; all comparisons use
    # the ledger's monotonic sequence, not clock precision or a client timestamp.
    exclude = _TECHNICAL_FILTER if technical_only else ""
    return con.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE (item_id=?" + exclude + """) OR
        (task_id=? AND (item_id IS NOT NULL OR action='plan_revised'))""",(ident,plan)).fetchone()[0]


def board_revisions(con, *, technical_only):
    # Aggregate both sides of revision() once per snapshot. A per-row OR query
    # otherwise walks the event history backwards for every inactive delivery.
    exclude = _TECHNICAL_FILTER if technical_only else ""
    items, plans = {}, {}
    for item, task, item_seq, task_seq in con.execute(f"""
        SELECT item_id, task_id, MAX(seq) FILTER (WHERE item_id IS NOT NULL{exclude}), MAX(seq)
        FROM events NOT INDEXED WHERE item_id IS NOT NULL OR action='plan_revised'
        GROUP BY item_id, task_id"""):
        if item_seq is not None:
            items[item] = max(items.get(item, 0), item_seq)
        plans[task] = max(plans.get(task, 0), task_seq)
    return items, plans


def decorate(store, board, *, technical_only=False, snapshot_only=False):
    if snapshot_only and not technical_only:
        raise ValueError("Legacy local workflow decoration still performs explicit obsolete-report cleanup")
    with (store.read_snapshot() if snapshot_only else store.tx()) as con:
        if not snapshot_only:
            schema(con)
        item_seq, plan_seq = board_revisions(con, technical_only=technical_only)
        for row in board["rows"]:
            if row["group"] != "Delivery":
                continue
            ident = row["id"]
            plan_row = con.execute("SELECT plan_id FROM dsh_item_plans WHERE item_id=?",(ident,)).fetchone()
            plan = plan_row[0] if plan_row else None
            steps = []
            if plan:
                members = con.execute("""SELECT i.id,i.title,i.state,i.deps,i.payload FROM task_versions v
                    JOIN plan_members m ON (m.task_id=v.task_id AND m.revision=v.plan_revision)
                    JOIN items i ON i.id=m.item_id WHERE v.task_id=? ORDER BY i.rowid""",(plan,)).fetchall()
                done = {m["id"] for m in members if m["state"]=="completed"}
                for m in members:
                    basis = json.loads(m["payload"]).get("member_basis")
                    if basis:
                        row["basis"] = basis
                    status = STEP_STATES.get(m["state"],"Needs review")
                    if m["state"]=="pending" and not set(json.loads(m["deps"]))<=done:
                        status = "Waiting"
                    steps.append({"title":m["title"],"state":status})
            row["reviewRevision"] = max(item_seq.get(ident, 0), plan_seq.get(plan, 0) if plan else 0)
            row["steps"] = [] if board["project"] == "SAMPLE" else steps
            row["progress"] = {"done":sum(s["state"]=="Verified" for s in steps),"total":len(steps)}
            if row["state"] == "Accepted":
                row["state"] = "Verified"
            if technical_only:
                continue
            if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_issue_workflow'").fetchone():
                report = con.execute("SELECT native_state,state FROM dsh_issue_workflow WHERE item_id=?",(ident,)).fetchone()
                if report and report["native_state"] == row["state"]:
                    row["state"] = report["state"]
                elif report:
                    # A new technical verdict supersedes an older reported workflow state.
                    con.execute("DELETE FROM dsh_issue_workflow WHERE item_id=?",(ident,))
            review = latest_review(con,ident)
            if review and (review["decision"]=="accept" or review["event_seq"]==row["reviewRevision"]):
                row["humanReview"] = {"decision":review["decision"],"at":review["at"]}
                row["state"] = "Accepted" if review["decision"]=="accept" else "Changes needed"
    return board


def apply_receipt(store, cfg, r, *, committed_by_cloud=False):
    """Consume a server-authenticated receipt. There is intentionally no agent tool for this."""
    rid, ident = str(UUID(r["id"])), str(UUID(r["itemId"]))
    actor = text(r["actor"],"reviewer").strip().casefold()
    if actor not in cfg["member_board"]["reviewers"] or r["decision"] not in ("accept","changes"):
        raise ValueError("Unrecognised reviewer or decision")
    note = r["note"]
    if not isinstance(note,str) or len(note)>4000 or (r["decision"]=="changes" and not note.strip()):
        raise ValueError("Invalid review note")
    with store.tx() as con:
        schema(con)
        previous = con.execute("SELECT * FROM dsh_member_reviews WHERE id=?",(rid,)).fetchone()
        if previous:
            if (previous["item_id"],previous["revision"],previous["decision"],previous["actor"],previous["note"]) != (
                    ident,r["revision"],r["decision"],actor,note):
                raise ValueError("Receipt ID already belongs to another decision")
            return "applied"
        item = con.execute("""SELECT i.*,c.project_tag FROM items i JOIN task_classification c ON
            c.task_id=i.task_id WHERE i.id=?""",(ident,)).fetchone()
        if not item or item["project_tag"] != cfg["board_project_tag"]:
            return "stale"
        payload = json.loads(item["payload"])
        if payload.get("source_files") or payload.get("covers") and payload.get("source_task"):
            return "stale"
        link = con.execute("SELECT plan_id FROM dsh_item_plans WHERE item_id=?",(ident,)).fetchone()
        plan = link[0] if link else None
        review = latest_review(con,ident)
        mirrored = committed_by_cloud and bool(cfg["member_board"].get("cloud"))
        if (review and review["decision"]=="accept") or (not mirrored and revision(con,ident,plan)!=r["revision"]):
            return "stale"
        msg = {"item_id":ident,"decision":r["decision"],"note":note,"actor":actor,"receipt":rid}
        store._ingest_locked(con,item["task_id"],"member:"+rid,"member_review",msg,time.time())
        store.event(con,item["task_id"],ident,"member_review",{"receipt":rid})
        seq = revision(con,ident,plan)
        con.execute("INSERT INTO dsh_member_reviews VALUES(?,?,?,?,?,?,?,?)",
                    (rid,ident,r["revision"],r["decision"],note,actor,r["at"],seq))
        return "applied"
