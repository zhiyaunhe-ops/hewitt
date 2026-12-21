"""Host-only, scoped corrections to legacy supervision. No business execution or claim.

Input is a local operator-reviewed list of event references, never a SQL selector.
The preview and apply paths run the same checks; apply repeats them in a writer.
"""
import argparse
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

from sample_original import ensure_original
from planning import latest_review
from process_identity import identity_exited, observe_process
from readback_evidence import native_turn
from runtime import Store, TaskError, packed
from supervisor_flow import originals, PROBE
from task_archive import archive_record


def require(ok, reason):
    if not ok:
        raise TaskError(reason)


def _event(con, seq, action):
    row = con.execute("SELECT * FROM events WHERE seq=? AND action=?", (seq, action)).fetchone()
    require(row is not None, f"Expected {action} #{seq}")
    return row, json.loads(row["data"])


def _review_turn(con, cfg, ref):
    source, flow = _event(con, ref["review"], "supervisor_flow")
    require(flow["phase"] == "active" and flow["route"] == "review" and source["item_id"]
            and flow["basis"]["id"] == source["item_id"], "Expected an active native review")
    owners = con.execute("""SELECT * FROM provider_external_processes WHERE label=?
                           AND registered_at<=? AND (released_at IS NULL OR released_at>=?)""",
                         (PROBE+source["item_id"], source["at"], source["at"])).fetchall()
    require(len(owners) == 1 and owners[0]["released_at"], "Ambiguous or live review process")
    owner = owners[0]
    end = json.loads(owner["terminal_detail"])
    require(end["status"] == "local_process_exited"
            and identity_exited(owner["identity"], owner["pid"], end["observation"])
            and identity_exited(owner["identity"], owner["pid"], observe_process(owner["pid"])),
            "Original reviewer exit unconfirmed")
    final, calls = native_turn(cfg["workspace"], flow["session"])
    require(final.strip(), "The original review has no final answer")
    return source, flow, calls, owner


def _claim_witness(con, cfg, ref):
    """The exact capability was returned to a different original's completed model turn."""
    source, flow, calls, owner = _review_turn(con, cfg, ref)
    target, claim = _event(con, ref["claim"], "supervision_claimed")
    require(source["seq"] < target["seq"] and target["at"] <= owner["released_at"]
            and source["item_id"] != target["item_id"] and source["task_id"] == target["task_id"],
            "Not a cross-original review claim")
    for tool, call, output in calls:
        args = call.get("arguments") or {}
        if not isinstance(args, dict):
            continue
        params = args.get("arguments") or {}
        if not (isinstance(params, dict) and call.get("server_name") == "yonclaw_tasks" and call.get("tool_name") == "task_call"
                and args.get("action") == "claim_supervision" and params.get("worker") == claim["worker"]
                and target["task_id"] in params.get("task_ids", [])):
            continue
        result = json.loads(output)
        if (result.get("handoff_id") == claim["handoff_id"] and result.get("state") == "claimed"
                and result.get("item_id") == target["item_id"] and not result.get("provider_receipt")
                and not result.get("provider_started") and not result.get("provider_terminal")):
            return result, dict(review_seq=source["seq"], claim_seq=target["seq"],
                                session=flow["session"], tool=tool)
    raise TaskError("No matching successful legacy MCP claim in the bound review session")


def _resume_witness(con, cfg, ref):
    source, flow, calls, owner = _review_turn(con, cfg, ref)
    claim, data = _event(con, ref["resume"], "claimed")
    expiry, _ = _event(con, ref["expired"], "lease_expired")
    require(source["item_id"] == claim["item_id"] == expiry["item_id"] == ref["item_id"]
            and source["seq"] < claim["seq"] < expiry["seq"] and claim["at"] <= owner["released_at"]
            and flow["basis"]["attempt"] + 1 == data["attempt"], "Unmatched review reservation")
    for tool, call, output in calls:
        args = call.get("arguments")
        if not (call.get("server_name") == "yonclaw_tasks" and call.get("tool_name") == "task_call"
                and isinstance(args, dict) and args.get("action") == "resume_item"):
            continue
        result = json.loads(output)
        if (result.get("id") == claim["item_id"] and result.get("attempt") == data["attempt"]
                and result.get("state") == "running" and result.get("session_id") is None
                and result.get("claim_receipt") == data):
            return result, dict(ref, session=flow["session"], tool=tool, pid=owner["pid"],
                                generation=data["attempt"], status="review_process_exited")
    raise TaskError("No matching manual resume receipt")


def _release_reservation(store, con, item, witness, apply):
    result, proof = witness
    row = con.execute("""SELECT * FROM provider_slots s WHERE s.provider='yoncode' AND s.item_id=?
        AND s.generation=? AND s.state='reserved' AND s.request_id IS NULL AND s.released_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.item_id=s.item_id
                        AND (a.generation=s.generation OR a.claim_token=s.claim_token))
        AND NOT EXISTS (SELECT 1 FROM provider_managed_prelaunch m WHERE m.item_id=s.item_id
                        AND m.generation=s.generation)""", (item["id"], item["attempt"])).fetchone()
    require(row and item["state"] == "needs_verification" and not item["lease_until"]
            and item["attempt"] == proof["generation"] and row["claim_token"] == result["claim_token"],
            "Not the same abandoned reviewer reservation")
    if apply:
        con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
                       WHERE provider='yoncode' AND item_id=? AND generation=?""",
                    (time.time(), packed(proof), item["id"], item["attempt"]))
        store.event(con, item["task_id"], item["id"], "manual_resume_capacity_released", proof)


def _correct_claim(store, con, item, witness, apply):
    result, source = witness
    job, current = store._validate_supervision_locked(con, result["handoff_id"], result["claim_token"],
                                                     require_live=False)
    require(job["state"] == "unknown" and not current["paused"] and job["item_id"] == item["id"]
            and (job["lease_until"] or 0) <= time.time() and not job["provider_receipt"]
            and not job["provider_started"] and not job["provider_terminal"]
            and job["details"].get("_host_lease_check", {}).get("reason") == "claim_without_provider_receipt"
            and not job["worker"].startswith("DSH supervisor / ")
            and all(job[k] == result[k] for k in ("task_id", "generation", "execution_count",
                                                  "target_provider", "worker", "goal_revision", "plan_revision")),
            "Supervisor ownership or provider receipt changed")
    require(not con.execute("""SELECT 1 FROM supervisor_observations WHERE handoff_id=? AND observed>=?""",
                            (job["id"], result["updated"])).fetchone(), "Provider observation appeared")
    if not apply:
        return
    # No scheduler launch can follow the expired foreign capability. Do not
    # infer anything about the separate business executor or its effects.
    now = time.time()
    receipt = dict(last_event="not_started", launch_attempted=False, source="foreign_review_claim",
                   provider=job["target_provider"], observed_at=now, **source)
    con.execute("""UPDATE supervisor_handoffs SET state='waiting',retry_at=?,updated=?,claim_token=NULL,
                   lease_until=NULL,provider_terminal=1,provider_receipt=?,
                   details=json_remove(details,'$._host_lease_check') WHERE id=?""",
                (now, now, packed(receipt), job["id"]))
    store.event(con, item["task_id"], item["id"], "supervision_lease_recovered",
                dict(handoff_id=job["id"], generation=item["attempt"], provider_outcome="not_started", **source))


def _reopen(store, con, item, ref, apply):
    from business_acceptance import require_completion
    completed, proof = _event(con, ref["completed"], "completed")
    reviewed, decision = _event(con, ref["resolved"], "resolved")
    require(item["state"] == "completed" and item["attempt"] == ref["generation"]
            and completed["item_id"] == reviewed["item_id"] == item["id"]
            and completed["seq"] < reviewed["seq"] and decision.get("decision") == "verified"
            and item["evidence"] == completed["data"] and ref["gap"].strip(),
            "Completion, generation or review changed")
    require(not con.execute("""SELECT 1 FROM events WHERE item_id=? AND seq>?
                AND action IN ('completed','resolved','claimed','member_review','delivery_review',
                               'supervision_decided','checkpoint','business_review_reopened')""",
                (item["id"], reviewed["seq"])).fetchone(), "A later review or execution exists")
    require(not latest_review(con, item["id"]), "Preserve signed member review")
    try:
        require_completion(con, item, proof)
    except TaskError as error:
        reason = str(error)
    else:
        raise TaskError("The supplied receipt was not rejected by the current acceptance contract")
    if not apply:
        return
    # Keep immutable completion, resolution and checkpoint evidence. Invalidate
    # only the derived pass. No automatic retry and no new attempt or task.
    con.execute("UPDATE items SET state='needs_verification', evidence=NULL WHERE id=?", (item["id"],))
    store.event(con, item["task_id"], item["id"], "business_review_reopened",
                dict(ref, reason=reason, disposition="readback_only"))


def reconcile(store, cfg, plan, *, apply=False):
    from original_flow import exclusion, scope_ok
    require(Path(store.db).resolve() == Path(cfg["db"]).resolve()
            and plan["workspace"] == cfg["workspace"], "Ledger or workspace mismatch")
    with store.read_snapshot() as con:
        claims = [(r, _claim_witness(con, cfg, r)) for r in plan["claims"]]
        claims += [(r, _resume_witness(con, cfg, r)) for r in plan.get("reservations", [])]
    report = []
    with (store.tx() if apply else store.read_snapshot()) as con:
        excluded = exclusion(con, cfg)
        rows = {r["id"]: r for r in originals(con, cfg)}
        for ref, witness in claims + [(r, None) for r in plan["reopen"]]:
            row = rows.get(ref["item_id"])
            require(row and row["project_tag"] == plan["project_tag"] and row["task_id"] == plan["task_id"]
                    and not row["paused"] and not row["claimed"] and not row["dispatch"]
                    and not row["intent"] and not row["conductor"] and not row.get("active_child")
                    and row["state"] != "running" and scope_ok(store, con, cfg, row)
                    and not archive_record(con, row["task_id"]), "Outside current original scope or active owner")
            item = store.row(con, "items", row["id"])
            ensure_original(con, item)
            if "resume" in ref:
                _release_reservation(store, con, item, witness, apply)
                action = "manual_resume_capacity_released"
            elif witness:
                _correct_claim(store, con, item, witness, apply)
                action = "supervision_lease_recovered"
            else:
                require(row["id"] not in excluded and not row["jobs"] and row["slot"] in (None, "released")
                        and not row["verdict"], "Preserve external, unsettled or reviewed work")
                _reopen(store, con, item, ref, apply)
                action = "business_review_reopened"
            report.append(dict(item_id=row["id"], generation=row["attempt"],
                               action=action,
                               event=con.execute("SELECT last_insert_rowid()").fetchone()[0] if apply else None))
    return report


if __name__ == "__main__":
    from bridge import load
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binding", type=Path)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--apply", action="store_true")
    options = parser.parse_args()
    config, ledger = load(options.binding, snapshot_only=True)
    print(json.dumps(reconcile(ledger, config, json.loads(options.plan.read_text("utf-8-sig")),
                               apply=options.apply)))
