"""Original-item execution on the existing DSH's explicitly routed high-tier lane."""
import json
from pathlib import Path
import time

from recovery import same_original_item

WORKER = "DSH / Conductor direct"


def _receipt(row):
    if not row["request_id"] or not row["artifact_dir"]:
        return None
    try:
        path = Path(row["artifact_dir"]) / "run.json"
        with path.open("rb") as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            return None
        run = json.loads(data.decode("utf-8-sig"))
    except (OSError, ValueError):
        return None
    if (not isinstance(run, dict) or run.get("request_id") != row["request_id"]
            or run.get("provider") != row["provider"]):
        return None
    if (row["process_id"] is None and run.get("status") == "not_started"
            and run.get("process_id") is None and run.get("returncode") is None
            and isinstance(run.get("finished_at"), (float, int))):
        return {"status": "not_started"}
    if (run.get("status") in ("finished", "failed", "cancelled")
            and run.get("process_exited") is not False and type(run.get("returncode")) is int
            and type(run.get("process_id")) is int and run["process_id"] > 0
            and row["process_id"] in (None, run["process_id"])):
        return {k: run.get(k) for k in ("status", "returncode", "process_id", "provider_session_id")}
    return None


def active_direct(store, con):
    rows = con.execute("""SELECT d.*,i.task_id,i.attempt,i.state,i.lease_until
        FROM conductor_direct_runs d JOIN items i ON i.id=d.item_id WHERE d.terminal=0""").fetchall()
    active = []
    for row in rows:
        claimed = (row["attempt"] == row["generation"] and row["state"] == "running"
                   and (row["lease_until"] or 0) > time.time())
        receipt = _receipt(row)
        if not claimed and (receipt or not row["invoked"]):
            con.execute("UPDATE conductor_direct_runs SET terminal=1 WHERE item_id=? AND generation=?",
                        (row["item_id"], row["generation"]))
            store.event(con, row["task_id"], row["item_id"], "conductor_direct_terminal",
                        {"generation": row["generation"], "request_id": row["request_id"],
                         "proof": receipt or {"status": "not_invoked"}})
        else:
            active.append(dict(row))
    return active


def _routed_items(store, con, task_id, direct_ids, exact, provider_workspace):
    if not isinstance(exact, dict) or exact.get("queue", task_id) != task_id:
        return []
    allowed = exact.get("item_ids")
    if not isinstance(allowed, list) or any(not isinstance(ident, str) for ident in allowed):
        return []
    row = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (task_id,)).fetchone()
    if not row:
        return []
    try:
        registered = json.loads(row["scope"])
        configured_path = Path(exact["workspace"])
        if not configured_path.is_absolute() or not configured_path.is_dir():
            return []
        tag = store._classification(con, task_id)["project_tag"]
        if (not isinstance(registered, dict) or registered.get("queue") != task_id
                or registered.get("project_tag") != tag or exact.get("project_tag") != tag
                or Path(registered["workspace"]).resolve() != configured_path.resolve()
                or configured_path.resolve() != Path(provider_workspace).resolve()):
            return []
    except (OSError, ValueError, TypeError, KeyError):
        return []
    approved = registered.get("supervisor_item_ids", allowed)
    if not isinstance(approved, list) or any(not isinstance(ident, str) for ident in approved):
        return []
    candidates = [ident for ident in direct_ids if ident in allowed and ident in approved]
    if "supervisor_item_ids" not in registered and con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_issue_details'").fetchone():
        # Merely putting an intake item in config cannot stand in for its
        # separately applied original-item authorization.
        candidates = [ident for ident in candidates if not con.execute(
            "SELECT 1 FROM dsh_issue_details WHERE item_id=?", (ident,)).fetchone()]
    return candidates


def claim_direct(store, items_by_task, provider, max_parallel, lease_seconds,
                 *, configured_routes, provider_workspace):
    from provider_capacity import status
    with store.tx() as con:
        ordinary = status(con)
        if ordinary["limit"] is not None and max(ordinary["limit"], ordinary["occupied"]) > 10:
            return None
        store.recover_locked(con)
        direct = active_direct(store, con)
        review = con.execute("""SELECT task_id,item_id FROM supervisor_handoffs
                            WHERE state IN ('claimed','unknown')""").fetchall()
        if ordinary["mode"] == "memory":
            if not ordinary["can_start"]:
                return None
        elif len(direct) + len(review) >= max_parallel:
            return None
        for task_id, ids in items_by_task.items():
            if not isinstance(configured_routes, dict):
                return None
            ids = _routed_items(store, con, task_id, ids, configured_routes.get(task_id), provider_workspace)
            for item_id in ids:
                item = con.execute("SELECT * FROM items WHERE id=? AND task_id=? AND state='pending'",
                                   (item_id, task_id)).fetchone()
                if not item or item["kind"] != "manual":
                    continue
                if any(same_original_item(con, item_id, r["item_id"])
                       for r in [*direct, *review]):
                    continue
                if con.execute("""SELECT 1 FROM provider_intents WHERE item_id=? AND state IN
                                  ('queued','claiming','claimed')""", (item_id,)).fetchone():
                    continue
                # Host-labelled manual originals require a configured verifier;
                # generic successful provider output cannot self-attest a result.
                candidate = store.decode(item)
                if (candidate["payload"].get("browser_required") is not False
                        or candidate["checkpoint"].get("reuse_only")):
                    continue
                if not con.execute("SELECT 1 FROM item_validators WHERE item_id=?", (item_id,)).fetchone():
                    continue
                claim = store._claim_locked(con, task_id, WORKER, lease_seconds,
                                           item_key=item["key"])
                if not claim:
                    continue
                con.execute("""INSERT INTO conductor_direct_runs(item_id,generation,provider)
                    VALUES(?,?,?)""", (item_id, claim["attempt"], provider))
                return claim
    return None


def _binding(store, item, request_id=None, artifact_dir=None):
    with store.tx() as con:
        store.owned(con, item["id"], item["claim_token"])
        if request_id is not None and artifact_dir is None:
            cur = con.execute("""UPDATE conductor_direct_runs SET invoked=1,request_id=?
                WHERE item_id=? AND generation=? AND invoked=0 AND terminal=0""",
                              (request_id, item["id"], item["attempt"]))
        else:
            cur = con.execute("""UPDATE conductor_direct_runs SET artifact_dir=COALESCE(artifact_dir,?)
                WHERE item_id=? AND generation=? AND request_id=? AND terminal=0
                  AND (artifact_dir IS NULL OR artifact_dir=?)""",
                              (artifact_dir,item["id"],item["attempt"],request_id,artifact_dir))
        if cur.rowcount != 1:
            raise RuntimeError("Conductor lost the exact original execution binding")


def run_direct(store, item, provider, timeout):
    from daemon import run_claimed
    from runtime import TaskError

    class VerifiedStore:
        def __getattr__(self, name):
            return getattr(store, name)

        def complete(self, item_id, token, evidence):
            verified = store.verify_item(item_id)
            if not verified["configured"] or not verified["verified"]:
                raise TaskError("Conductor direct requires independent validator readback before completion")
            return store.complete(item_id, token, verified["evidence"])

    def after_event(request, event):
        if event.get("type") == "provider.prepared" and event.get("artifact_dir"):
            _binding(store, item, request, event["artifact_dir"])
        if event.get("type") == "provider.started" and type(event.get("process_id")) is int:
            with store.tx() as con:
                cur = con.execute("""UPDATE conductor_direct_runs SET process_id=?
                    WHERE item_id=? AND generation=? AND request_id=? AND terminal=0
                      AND (process_id IS NULL OR process_id=?)""",
                    (event["process_id"], item["id"], item["attempt"], request, event["process_id"]))
                if cur.rowcount != 1:
                    raise TaskError("Conflicting Conductor process identity")

    def verify_transport(request):
        with store.tx() as con:
            row = con.execute("""SELECT * FROM conductor_direct_runs
                WHERE item_id=? AND generation=? AND request_id=?""",
                              (item["id"], item["attempt"], request)).fetchone()
            receipt = _receipt(row) if row else None
            if not receipt or receipt.get("status") == "not_started":
                raise TaskError("Missing exact terminal original execution receipt")

    def adjust_context(context):
        context.pop("claim_token", None)
        context["item"].pop("claim_token", None)
        context["conductor"] = {"scope": "authorized non-browser tools only",
            "instructions": "Execute this original within its recorded scope. Do not call a browser, "
                            "edit the ledger, grant permissions or contact third parties. Host independently verifies completion."}

    return run_claimed(VerifiedStore(), provider, item, timeout=timeout,
                       before_provider=lambda req: _binding(store, item, req), after_event=after_event,
                       adjust_context=adjust_context, verify_transport=verify_transport)
