"""Deterministic, safety-preserving cutover of legacy and deadlocked Hewitt states.

Transitions stuck/old-version rows cleanly into the deadlock-free state graph
without EVER blindly replaying an uncertain business write or forging business
completion without independent verification.
"""
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from human_decision_gate import classify_escalation
from process_identity import host_boot_time, process_exited
from state_graph import audit_ledger_deadlocks, proven_uninvoked_for_cutover
from business_acceptance import readback_only


def _has_table(con, name):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _safe_json(raw, default):
    if not raw:
        return default
    try:
        val = json.loads(raw)
        return val if isinstance(val, type(default)) else default
    except (TypeError, ValueError):
        return default


def _relink_superseded_deps_locked(con, store):
    """Rewire same-task deps pointing to superseded items that have a live replacement."""
    if not _has_table(con, "item_versions"):
        return []
    superseded_map = {
        r["item_id"]: r["superseded_by"]
        for r in con.execute(
            "SELECT item_id, superseded_by FROM item_versions WHERE superseded_by IS NOT NULL"
        )
    }
    if not superseded_map:
        return []

    def resolve_target(ident):
        seen = set()
        cur = ident
        while cur in superseded_map and cur not in seen:
            seen.add(cur)
            cur = superseded_map[cur]
        return cur

    changed = []
    for row in con.execute("SELECT id, task_id, deps FROM items WHERE state IN ('pending','waiting','blocked')"):
        deps = _safe_json(row["deps"], [])
        if not deps:
            continue
        new_deps = []
        mutated = False
        for dep in deps:
            target = resolve_target(dep)
            if target != dep:
                target_row = con.execute("SELECT task_id, state FROM items WHERE id=?", (target,)).fetchone()
                if target_row and target_row["task_id"] == row["task_id"] and target != row["id"]:
                    mutated = True
                    if target not in new_deps:
                        new_deps.append(target)
                    continue
            if dep not in new_deps:
                new_deps.append(dep)
        if mutated:
            con.execute("UPDATE items SET deps=? WHERE id=?", (json.dumps(new_deps, ensure_ascii=False), row["id"]))
            store.event(con, row["task_id"], row["id"], "legacy_cutover_deps_relinked",
                        {"before": deps, "after": new_deps})
            changed.append(row["id"])
    return changed


def cutover_wake_journal(wake_db, *, now=None, boot_time=None, dry_run=False):
    """Retire legacy wake_journal rows that poison original_flow / deliver coverage."""
    path = Path(wake_db)
    if not path.is_file():
        return {"released": [], "wake_db": str(path), "missing": True}
    now = time.time() if now is None else float(now)
    boot = host_boot_time() if boot_time is None else boot_time
    released = []
    con = sqlite3.connect(str(path), timeout=30)
    con.row_factory = sqlite3.Row
    try:
        if not _has_table(con, "wake_journal"):
            return {"released": [], "wake_db": str(path)}
        rows = con.execute(
            "SELECT id, item_id, status, mode, updated_at, detail FROM wake_journal "
            "WHERE status IN ('held','failed','technical_closed','uncertain')"
        ).fetchall()
        for r in rows:
            reason = None
            if r["status"] == "held":
                reason = "legacy_pass_limit_hold_retired"
            elif r["status"] == "failed":
                reason = "failed_wake_released"
            elif r["status"] == "technical_closed" and str(r["detail"] or "").startswith("rejected:"):
                reason = "rejected_technical_recovery_reopened"
            elif r["status"] == "uncertain" and boot is not None and (r["updated_at"] or 0) < boot - 5:
                reason = "pre_boot_uncertain_wake_released"
            if not reason:
                continue
            released.append({"id": r["id"], "item_id": r["item_id"], "previous": r["status"], "reason": reason})
            if not dry_run:
                con.execute(
                    "UPDATE wake_journal SET status='released', updated_at=?, detail=? WHERE id=?",
                    (now, reason, r["id"]),
                )
                if r["status"] == "held" and r["item_id"] and _has_table(con, "pass_counters"):
                    con.execute(
                        "UPDATE pass_counters SET consecutive_passes=0, held_reason=NULL, human_reset_at=? WHERE item_id=?",
                        (now, r["item_id"]),
                    )
        if not dry_run and released:
            con.commit()
    finally:
        con.close()
    return {"released": released, "wake_db": str(path)}


def cutover_ledger(store, *, wake_db=None, now=None, boot_time=None, dry_run=False, reclaim_technical_human=True):
    """Safely cut over stuck/legacy rows in `store` into the deadlock-free state graph.

    Safety invariants preserved unconditionally:
      - Never blindly replays an uncertain write (`needs_verification` with a started attempt stays `needs_verification`).
      - Never marks an unverified item `completed`.
      - Never touches genuine major business decisions in `needs_human`.
    """
    now = time.time() if now is None else float(now)
    boot = host_boot_time() if boot_time is None else boot_time

    if dry_run:
        with store.read_snapshot() as con:
            wake_con = None
            try:
                if wake_db and Path(wake_db).is_file():
                    wake_con = sqlite3.connect(f"file:{Path(wake_db)}?mode=ro", uri=True)
                    wake_con.row_factory = sqlite3.Row
                audit = audit_ledger_deadlocks(con, wake_con=wake_con, now=now, boot_time=boot)
            finally:
                if wake_con is not None:
                    wake_con.close()
        return {"dry_run": True, "applied": {}, "audit_before": audit}

    applied = {
        "expired_running": [],
        "requeued_uninvoked": [],
        "released_slots": [],
        "cancelled_intents": [],
        "retired_recoveries": [],
        "resolved_handoffs": [],
        "recovered_unknown_handoffs": [],
        "unblocked_waiting_handoffs": [],
        "reclaimed_technical_human": [],
        "closed_investigations": [],
        "woken_stale_waits": [],
        "relinked_deps": [],
        "reopened_incidents": [],
    }

    with store.tx() as con:
        has_attempts = _has_table(con, "attempts")
        has_slots = _has_table(con, "provider_slots")
        has_exec_id = _has_table(con, "provider_execution_identity")
        has_intents = _has_table(con, "provider_intents")
        has_rec_disp = _has_table(con, "dsh_recovery_dispatch")
        has_handoffs = _has_table(con, "supervisor_handoffs")
        has_waits = _has_table(con, "item_waits")
        has_iv = _has_table(con, "item_versions")
        has_inv = _has_table(con, "investigations")
        has_rec_receipts = _has_table(con, "recovery_receipts")

        # C2: Expire running items with expired or NULL lease
        stale_running = con.execute(
            "SELECT id, task_id, worker, claim_token, attempt FROM items "
            "WHERE state='running' AND (lease_until IS NULL OR lease_until <= ?)",
            (now,),
        ).fetchall()
        if stale_running:
            store._expire_claim_rows_locked(con, stale_running)
            applied["expired_running"] = [r["id"] for r in stale_running]

        # C4: Release provably dead / historical / pre-boot provider_slots
        # (never changes needs_verification to pending on uncertain writes!)
        if has_slots:
            for s in con.execute("SELECT * FROM provider_slots WHERE state<>'released'").fetchall():
                item = con.execute("SELECT state, attempt, claim_token, lease_until FROM items WHERE id=?", (s["item_id"],)).fetchone()
                reason = None
                if item is None or item["state"] in ("completed", "superseded"):
                    reason = "item_terminal"
                elif item["attempt"] > s["generation"]:
                    reason = "superseded_generation"
                elif s["request_id"] is None and item["state"] != "running":
                    reason = "unbound_prelaunch_not_running"
                elif has_exec_id and s["request_id"]:
                    ei = con.execute("SELECT * FROM provider_execution_identity WHERE request_id=?", (s["request_id"],)).fetchone()
                    if ei and ei["process_identity"] and ei["process_id"] and process_exited(ei["process_identity"], ei["process_id"]):
                        reason = "local_process_exited"
                if reason is None and boot is not None and s["reserved_at"] < boot - 5:
                    if not (item and item["state"] == "running" and (item["lease_until"] or 0) > now):
                        reason = "past_local_executor_boundary"
                if reason:
                    if has_exec_id and s["request_id"]:
                        con.execute("UPDATE provider_execution_identity SET conflict=0 WHERE request_id=? AND conflict=1",
                                    (s["request_id"],))
                    detail = json.dumps({
                        "status": "past_local_executor_boundary" if reason == "past_local_executor_boundary" else reason,
                        "cutover_at": now,
                        "reason": reason,
                    }, ensure_ascii=False, sort_keys=True)
                    con.execute(
                        "UPDATE provider_slots SET state='released', released_at=?, terminal_detail=? "
                        "WHERE provider=? AND item_id=? AND generation=? AND state<>'released'",
                        (now, detail, s["provider"], s["item_id"], s["generation"]),
                    )
                    if item is not None:
                        task_row = con.execute("SELECT task_id FROM items WHERE id=?", (s["item_id"],)).fetchone()
                        if task_row:
                            store.event(con, task_row["task_id"], s["item_id"], "legacy_cutover_slot_released",
                                        {"provider": s["provider"], "generation": s["generation"],
                                         "request_id": s["request_id"], "reason": reason})
                    applied["released_slots"].append(f"{s['provider']}:{s['item_id']}:{s['generation']}")

        # C3: Requeue only proved non-invocation; retain unknowns for readback.
        if has_attempts:
            for r in con.execute("""SELECT i.id,i.task_id,i.attempt,i.checkpoint,t.paused
                                    FROM items i JOIN tasks t ON t.id=i.task_id
                                    WHERE i.state='needs_verification'""").fetchall():
                proof = proven_uninvoked_for_cutover(con, r)
                if not proof or readback_only(con, r):
                    continue
                obsolete = store._is_obsolete(con, r["id"])
                new_state = "superseded" if obsolete else "pending"
                con.execute(
                    "UPDATE items SET state=?, worker=NULL, claim_token=NULL, lease_until=NULL WHERE id=?",
                    (new_state, r["id"]),
                )
                if has_waits:
                    con.execute("DELETE FROM item_waits WHERE item_id=?", (r["id"],))
                if has_rec_receipts:
                    con.execute(
                        "INSERT INTO recovery_receipts VALUES(?,?,?,?,?,?,?)",
                        (str(uuid4()), r["task_id"], r["id"], None,
                         "superseded" if obsolete else "requeued_prelaunch_never_invoked",
                         json.dumps({"generation": r["attempt"], "reason": proof}, sort_keys=True),
                         now),
                    )
                store.event(con, r["task_id"], r["id"], "legacy_cutover_requeued",
                            {"from_state": "needs_verification", "to_state": new_state, "generation": r["attempt"],
                             "reason": proof})
                applied["requeued_uninvoked"].append(r["id"])

        # C5: Retire stale / expired provider_intents
        if has_intents:
            for p in con.execute("SELECT * FROM provider_intents WHERE state IN ('queued','claiming')").fetchall():
                item = con.execute("SELECT state, attempt FROM items WHERE id=?", (p["item_id"],)).fetchone()
                obsolete = has_iv and con.execute(
                    "SELECT 1 FROM item_versions WHERE item_id=? AND (obsolete=1 OR superseded_by IS NOT NULL)",
                    (p["item_id"],),
                ).fetchone()
                reason = None
                if not item or item["state"] in ("completed", "superseded") or obsolete:
                    reason = "original_terminal_or_obsolete"
                elif item["attempt"] != p["expected_generation"]:
                    reason = "generation_changed"
                elif p["authorization_expires"] and p["authorization_expires"] <= now:
                    reason = "authorization_expired"
                if reason:
                    con.execute(
                        "UPDATE provider_intents SET state='cancelled', decided_at=?, route_gate=? WHERE id=?",
                        (now, reason, p["id"]),
                    )
                    store.event(con, p["task_id"], p["item_id"], "legacy_cutover_intent_cancelled",
                                {"intent_id": p["id"], "reason": reason})
                    applied["cancelled_intents"].append(p["id"])

        # C6: Retire stale queued dsh_recovery_dispatch rows
        if has_rec_disp:
            for d in con.execute("SELECT * FROM dsh_recovery_dispatch WHERE state='queued'").fetchall():
                item = con.execute("SELECT state, attempt FROM items WHERE id=?", (d["item_id"],)).fetchone()
                obsolete = has_iv and con.execute(
                    "SELECT 1 FROM item_versions WHERE item_id=? AND (obsolete=1 OR superseded_by IS NOT NULL)",
                    (d["item_id"],),
                ).fetchone()
                if not item or item["state"] != "needs_verification" or item["attempt"] != d["expected_attempt"] or obsolete:
                    con.execute(
                        "UPDATE dsh_recovery_dispatch SET state='rejected', decided_at=?, error='legacy_cutover_stale' "
                        "WHERE id=? AND state='queued'",
                        (now, d["id"]),
                    )
                    store.event(con, d["task_id"], d["item_id"], "legacy_cutover_recovery_retired",
                                {"recovery_id": d["id"], "expected_attempt": d["expected_attempt"]})
                    applied["retired_recoveries"].append(d["id"])

        # C7: Clean up stuck / legacy supervisor_handoffs
        if has_handoffs:
            for h in con.execute("SELECT * FROM supervisor_handoffs WHERE state NOT IN ('resolved','stale')").fetchall():
                details = _safe_json(h["details"], {})
                item = con.execute("SELECT state, attempt FROM items WHERE id=?", (h["item_id"],)).fetchone() if h["item_id"] else None
                if item and item["state"] in ("completed", "superseded"):
                    con.execute(
                        "UPDATE supervisor_handoffs SET state='resolved', disposition=?, retry_at=NULL, "
                        "claim_token=NULL, lease_until=NULL, updated=? WHERE id=?",
                        (item["state"], now, h["id"]),
                    )
                    store.event(con, h["task_id"], h["item_id"], "legacy_cutover_handoff_resolved",
                                {"handoff_id": h["id"], "item_state": item["state"]})
                    applied["resolved_handoffs"].append(h["id"])
                    continue
                if h["item_id"] is None and con.execute(
                    "SELECT 1 FROM items WHERE task_id=? AND state<>'superseded' LIMIT 1", (h["task_id"],)
                ).fetchone():
                    con.execute(
                        "UPDATE supervisor_handoffs SET state='resolved', disposition='executable', retry_at=NULL, "
                        "claim_token=NULL, lease_until=NULL, updated=? WHERE id=?",
                        (now, h["id"]),
                    )
                    applied["resolved_handoffs"].append(h["id"])
                    continue
                if h["state"] == "unknown":
                    identity_stale = item is not None and item["attempt"] != h["generation"]
                    prov_receipt = _safe_json(h["provider_receipt"], {})
                    pid = prov_receipt.get("process_id")
                    pident = prov_receipt.get("process_identity")
                    exited = bool(pid and pident and process_exited(pident, pid))
                    pre_boot = bool(boot is not None and (h["updated"] or 0) < boot - 5)
                    no_launch = (not h["provider_started"] and not pid and not pident
                                 and prov_receipt.get("launch_attempted") is False)
                    if no_launch or exited or pre_boot or identity_stale:
                        if identity_stale:
                            con.execute(
                                "UPDATE supervisor_handoffs SET state='stale', retry_at=NULL, claim_token=NULL, "
                                "lease_until=NULL, provider_terminal=1, updated=? WHERE id=?",
                                (now, h["id"]),
                            )
                        else:
                            details.pop("_host_lease_check", None)
                            con.execute(
                                "UPDATE supervisor_handoffs SET state='waiting', retry_at=?, claim_token=NULL, "
                                "lease_until=NULL, provider_terminal=1, details=?, updated=? WHERE id=?",
                                (now, json.dumps(details, ensure_ascii=False, sort_keys=True), now, h["id"]),
                            )
                        store.event(con, h["task_id"], h["item_id"], "legacy_cutover_unknown_handoff_recovered",
                                    {"handoff_id": h["id"], "identity_stale": identity_stale})
                        applied["recovered_unknown_handoffs"].append(h["id"])
                        continue
                if h["state"] == "waiting" and details.get("_host_retry_gate") == "unchanged" and h["retry_at"] is None:
                    details.pop("_host_retry_gate", None)
                    con.execute(
                        "UPDATE supervisor_handoffs SET retry_at=?, details=?, updated=? WHERE id=?",
                        (now, json.dumps(details, ensure_ascii=False, sort_keys=True), now, h["id"]),
                    )
                    store.event(con, h["task_id"], h["item_id"], "legacy_cutover_waiting_unblocked",
                                {"handoff_id": h["id"]})
                    applied["unblocked_waiting_handoffs"].append(h["id"])
                    continue
                if h["state"] == "needs_human" and reclaim_technical_human:
                    verdict = classify_escalation(details)
                    if not verdict["allowed"]:
                        details["reclaimed_from_needs_human"] = verdict["reason"]
                        con.execute(
                            "UPDATE supervisor_handoffs SET state='queued', disposition='need_help', retry_at=NULL, "
                            "claim_token=NULL, lease_until=NULL, details=?, updated=? WHERE id=?",
                            (json.dumps(details, ensure_ascii=False, sort_keys=True), now, h["id"]),
                        )
                        store.event(con, h["task_id"], h["item_id"], "legacy_technical_escalation_reclaimed",
                                    {"handoff_id": h["id"], "reason": verdict["reason"]})
                        applied["reclaimed_technical_human"].append(h["id"])

        # C8: Close orphaned investigations, relink superseded deps, wake stale followup waits
        if has_inv:
            for inv in con.execute(
                "SELECT v.id, v.task_id, v.item_id, i.state FROM investigations v JOIN items i ON i.id=v.item_id "
                "WHERE v.status='open' AND i.state IN ('completed','superseded')"
            ).fetchall():
                decision = "effect_verified" if inv["state"] == "completed" else "superseded"
                con.execute(
                    "UPDATE investigations SET status='resolved', decision=?, resolved_at=? WHERE id=?",
                    (decision, now, inv["id"]),
                )
                applied["closed_investigations"].append(inv["id"])

        applied["relinked_deps"] = _relink_superseded_deps_locked(con, store)

        if has_waits:
            for w in con.execute(
                "SELECT i.id, i.task_id, w.wait_for FROM items i JOIN item_waits w ON w.item_id=i.id "
                "WHERE i.state='waiting' AND w.wait_for LIKE 'yoncode-followup:%'"
            ).fetchall():
                prod_id = w["wait_for"].split(":", 1)[1]
                prod = con.execute("SELECT state FROM items WHERE id=?", (prod_id,)).fetchone()
                if prod is None or prod["state"] in ("completed", "superseded"):
                    note = f"Producer {prod_id[:8]} is {prod['state'] if prod else 'missing'}; waking for continuation/recheck."
                    store._wake_locked(con, w["id"], note)
                    applied["woken_stale_waits"].append(w["id"])

        # C9a: Reopen legacy supervisor_flow phase='incident' heads
        if _has_table(con, "events"):
            for row in con.execute("""
                WITH latest AS (
                    SELECT item_id, max(seq) seq FROM events WHERE action='supervisor_flow' GROUP BY item_id
                )
                SELECT e.seq, e.task_id, e.item_id, e.data, i.state
                FROM latest l JOIN events e ON e.seq=l.seq JOIN items i ON i.id=e.item_id
                WHERE i.state NOT IN ('completed','superseded')
                  AND json_extract(e.data,'$.phase')='incident'
            """).fetchall():
                data = _safe_json(row["data"], {})
                reopened = {
                    **{k: v for k, v in data.items() if k not in ("seq", "at")},
                    "phase": "queued",
                    "route": "review",
                    "due": now,
                    "reopened_from_incident": row["seq"],
                    "next": "从旧版 incident 切回自动复核队列，核对最新证据与可行路径。",
                }
                store.event(con, row["task_id"], row["item_id"], "supervisor_flow", reopened)
                applied["reopened_incidents"].append(row["item_id"])

    wake_result = cutover_wake_journal(wake_db, now=now, boot_time=boot, dry_run=False) if wake_db else None
    with store.read_snapshot() as con:
        wake_con = None
        try:
            if wake_db and Path(wake_db).is_file():
                wake_con = sqlite3.connect(f"file:{Path(wake_db)}?mode=ro", uri=True)
                wake_con.row_factory = sqlite3.Row
            audit_after = audit_ledger_deadlocks(con, wake_con=wake_con, now=now, boot_time=boot)
        finally:
            if wake_con is not None:
                wake_con.close()

    return {
        "dry_run": False,
        "applied": applied,
        "wake_journal": wake_result,
        "audit_after": audit_after,
    }
