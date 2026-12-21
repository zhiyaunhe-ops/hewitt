"""Route executor faults to the existing DSH verifier, never to a model verdict."""
import json
from pathlib import Path
import re

from hud_wake import make_fingerprint
from runtime import Store, TaskError
from supervisor_return_ack import original_return_identity

NOTE = "Technical interruption: reconcile the original read-only. Do not repeat any operation."


def remember(journal, target, item):
    seqs = [item["seq"]]
    identity = {key: item[key] for key in ("item_id", "request_id", "generation", "seq")}
    message = json.dumps(identity, sort_keys=True)
    journal.record_entry(
        fingerprint=make_fingerprint("dsh", target, seqs, message),
        item_id=item["item_id"], item_key=item["item_key"], item_title=item["item_title"],
        seqs=seqs, source_harness="yoncode", target_harness="dsh", target_id=target,
        mode="technical_return", status="technical_wait", pass_count=0, message=message,
        detail="inspect_exit", deduplicate_events=True)


def check_original(store, con, original):
    """Repeat the ownership checks inside the existing enqueue transaction."""
    from sample_return_wake import owned_return
    from planning import latest_review
    item = store.row(con, "items", original["item_id"])
    cp = json.loads(item["checkpoint"])
    if (item["state"] != "needs_verification" or item["kind"] != "manual"
            or cp.get("reuse_only") or cp.get("receipt")
            or not (cp.get("error") or cp.get("receipt_error"))
            or cp.get("request_id") != original["request_id"]
            or cp.get("generation") != original["generation"]
            or owned_return(con, original) or store._is_obsolete(con, item["id"])
            or not store._original_step_available(con, item["id"])):
        raise TaskError("Original is held, owned or no longer current")
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='dsh_member_reviews'").fetchone():
        review = latest_review(con, item["id"])
        if review and review["decision"] == "accept":
            raise TaskError("Original already accepted")


def failure_kind(store, attempt, cp):
    """Error strings can restrict recovery, never establish a safe business retry."""
    error = str(cp.get("error", ""))
    records = store.get_attempt_evidence(attempt["item_id"], attempt["generation"],
                                         include_events=False)["attempts"]
    for record in records:
        if not record["trace_path"] or record["session_id"] != attempt["provider_session_id"]:
            continue
        path = Path(record["trace_path"]).resolve()
        parent = Path(store.db).resolve().parent / "attempt-evidence" / attempt["item_id"]
        if path.parent != parent or path.suffix != ".jsonl":
            return "trace_unavailable"
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                event = json.loads(line)
                if event.get("kind") == "error":
                    error += " " + str(event.get("message", ""))
    error = error.lower()
    if re.search(r"\b403\b", error) or any(word in error for word in ("forbidden", "permission denied", "无权限", "权限不足")):
        return "permission"
    if re.search(r"\b401\b", error) or any(word in error for word in ("登录", "unauthorized", "authentication required")):
        return "login"
    if "already bound" in error or ("connect: 400" in error and "truncated" not in error):
        return "configuration"
    if "truncated" in error or "http_500" in error or "retriable" in error or "本轮执行失败（unknown）" in error:
        return "transport"
    if cp.get("receipt_error"):
        return "invalid_receipt"
    return "executor"


def last_success(con, task):
    # Check task-scoped success first, then workspace-wide YonCode success so a
    # single-item task cannot deadlock waiting for a nonexistent sibling turn.
    task_ok = con.execute("""SELECT max(started) FROM attempts a
        WHERE a.task_id=? AND provider='yoncode' AND finished IS NOT NULL
          AND json_extract(detail,'$.status')='finished'
          AND json_extract(detail,'$.turn_returned_at') IS NOT NULL
          AND json_extract(detail,'$.error') IS NULL""", (task,)).fetchone()[0] or 0
    if task_ok:
        return task_ok
    return con.execute("""SELECT max(started) FROM attempts a
        WHERE provider='yoncode' AND finished IS NOT NULL
          AND json_extract(detail,'$.status')='finished'
          AND json_extract(detail,'$.turn_returned_at') IS NOT NULL
          AND json_extract(detail,'$.error') IS NULL""").fetchone()[0] or 0


def recover(store, cfg, target, saved, successes):
    from bridge import inherited_execution_scope, supervisor_route_scope
    from recovery_dispatch import enqueue
    from provider_capacity import memory_admission, memory_mode
    with store.read_snapshot() as con:
        item = store.row(con, "items", saved["item_id"])
        task = item["task_id"]
        original = original_return_identity(con, task, item["id"], saved["generation"])
        if item["attempt"] != saved["generation"] or item["state"] == "completed":
            return "superseded", True
        if original != dict(saved, task_id=task) or not saved["request_id"]:
            return "identity_pending", False
        existing = con.execute("""SELECT id,state,revision,previous_request_id FROM dsh_recovery_dispatch
            WHERE item_id=? AND expected_attempt=?""", (item["id"], item["attempt"])).fetchone()
        replace_args = {}
        if existing and existing["previous_request_id"] == saved["request_id"]:
            if existing["state"] != "rejected":
                return existing["state"] + ":" + existing["id"], True
            # A rejected recovery row never executed; allow re-enqueuing via CAS replacement
            # instead of falsely closing the technical wait as 'technical_closed'.
            replace_args = {"replace_request_id": existing["id"], "expected_request_revision": existing["revision"]}
        # A not-started receipt is not permission to retry a binding failure.
        # The resident admission owner already handles proven memory deferrals.
        if item["state"] == "blocked":
            return "not_started:check_binding", False
        check_original(store, con, original)
        attempt = store.row(con, "attempts", saved["request_id"])
        cp = json.loads(item["checkpoint"])
        if attempt["provider"] != "yoncode" or not attempt["finished"]:
            return "exit_pending", False
        scope = supervisor_route_scope(cfg, store, task, snapshot=con)
        if (Path(scope["workspace"]) != Path(target.removeprefix("workspace:"))
                or scope.get("project_tag") not in ("SAMPLE", "SAMPLE-Private")
                or (scope.get("_supervisor_route") and item["id"] not in scope.get("supervisor_item_ids", []))):
            return "route_hold", False
        if memory_mode(con) and memory_admission()[1]:
            return "memory", False
        # A fresh, successful provider turn is independent evidence of recovery.
        # A failed verification must not create an unbounded verify -> verify loop.
        if task not in successes:
            successes[task] = last_success(con, task)
        healthy = successes[task] > attempt["finished"]
    detail = json.loads(attempt["detail"])
    kind = failure_kind(store, attempt, cp)
    if kind in ("configuration", "permission", "trace_unavailable"):
        return kind, False
    if "acknowledgement pending" in str(cp.get("error", "")):
        return "ledger_ack_pending", False
    if detail.get("status") not in ("finished", "failed") or type(detail.get("returncode")) is not int:
        return "exit_pending", False
    if not healthy and (kind in ("login", "transport") or detail.get("recovery_purpose") == "verify"):
        import time as _time
        binding_file = Path(cfg["_binding_file"]) if cfg.get("_binding_file") else None
        login_blocked = bool(binding_file and binding_file.with_suffix(".login-required").exists())
        cooldown_elapsed = (_time.time() - float(attempt["finished"] or 0)) >= 300
        # Allow bounded read-only recovery after cooldown when host login is not blocked,
        # preventing a single-item task from deadlocking forever awaiting another turn.
        if login_blocked or not cooldown_elapsed:
            return kind + ":await_provider_recovery", False
    request = enqueue(store, task, item["id"], saved["generation"], NOTE,
                      cfg=inherited_execution_scope(cfg, scope), purpose="verify",
                      expected_request_id=saved["request_id"], technical_return=original,
                      **replace_args)
    return request["state"] + ":" + request["id"], True


def route_returns(db, binding, journal, target, ready, route, background):
    business = []
    for item in ready:
        if item.get("technical"):
            remember(journal, target, item)
        else:
            business.append(item)
    waits = journal.technical_waits(target)
    if not waits:
        return business
    cfg = json.loads(Path(binding).read_text(encoding="utf-8-sig"))
    cfg["_binding_file"] = str(Path(binding).resolve())
    if (cfg.get("sample_return_wake") != route or Path(cfg["db"]).resolve() != db
            or not cfg.get("resident_terminal_recovery")):
        return business
    store = Store.open_existing(db)
    successes = {}
    for entry in waits:
        saved = json.loads(entry["message"])
        if saved["item_id"] in route.get("external_item_ids", ()):
            continue
        if background and background.busy(route, saved):
            continue
        try:
            reason, closed = recover(store, cfg, target, saved, successes)
        except (TaskError, ValueError, OSError) as exc:
            reason, closed = "held: " + type(exc).__name__, False
        if closed or reason != entry["detail"]:
            journal.update_status(entry["id"], "technical_closed" if closed else "technical_wait", reason)
            print(f"Technical return #{saved['seq']}: {reason}", flush=True)
    return business
