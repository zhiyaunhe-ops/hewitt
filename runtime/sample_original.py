"""SAMPLE diagnostics belong to the business original. Other projects keep their own policy."""
import json
import time

PROJECTS = ("SAMPLE", "SAMPLE-Private")
ATTACHED = "sample_diagnostic_attached"


def sample_task(con, task_id):
    row = con.execute("SELECT project_tag FROM task_classification WHERE task_id=?", (task_id,)).fetchone()
    return bool(row and row[0] in PROJECTS)


def diagnostic(payload):
    return bool(payload.get("parent_item_id") or payload.get("non_delivery_followup")
                or payload.get("followup_mode") in ("diagnose","execute"))


def reject_child(con, task_id, payload):
    if diagnostic(payload) and sample_task(con,task_id):
        from runtime import TaskError
        raise TaskError("SAMPLE uses one business original. Record diagnosis with plan.note on the original; "
                        "use review or investigate on that item to continue.")


def ancestry(con, item):
    """Follow legacy edges only within the same queue. Never import another queue's authority."""
    payload = item["payload"]
    if isinstance(payload,str):
        payload = json.loads(payload)
    if not diagnostic(payload) or not sample_task(con,item["task_id"]):
        return []
    seen = {item["id"]}
    chain = []
    while payload.get("parent_item_id"):
        parent = payload["parent_item_id"]
        if parent in seen:
            return []
        seen.add(parent)
        row = con.execute("SELECT id,attempt,payload FROM items WHERE task_id=? AND id=?",
                          (item["task_id"],parent)).fetchone()
        if not row:
            return []
        chain.append(dict(item_id=parent,generation=row["attempt"],linked_generation=payload.get("parent_attempt")))
        payload = json.loads(row["payload"])
    return chain


def original_id(con, item):
    payload = item["payload"]
    if isinstance(payload,str):
        if not any(k in payload for k in ("parent_item_id","non_delivery_followup","followup_mode")):
            return None
        payload = json.loads(payload)
    if not diagnostic(payload) or not sample_task(con,item["task_id"]):
        return None
    chain = ancestry(con,item)
    # An external reference is not an independent delivery or a local migration target.
    return chain[-1]["item_id"] if chain else payload.get("parent_item_id") or item["id"]


def ensure_original(con, item):
    ident = original_id(con,item)
    if ident:
        from runtime import TaskError
        raise TaskError(f"Historical SAMPLE diagnosis is read-only. Continue the original item {ident}.")


def history(con, task_id, ident):
    """Keep the original evidence in place and expose stable references from the root."""
    if not sample_task(con,task_id):
        return []
    attached = [dict(json.loads(r["data"]),seq=r["seq"]) for r in con.execute(
        "SELECT data,seq FROM events WHERE task_id=? AND item_id=? AND action=? ORDER BY seq",
        (task_id,ident,ATTACHED))]
    seen = {entry["followup_item_id"] for entry in attached}
    # Previously merged records keep their original receipts. Only project the
    # evidence path; do not synthesize a new decision on their behalf.
    for row in con.execute("""WITH RECURSIVE linked(id) AS (
            SELECT ? UNION SELECT f.followup_item_id FROM failure_followups f JOIN linked p
            ON f.parent_item_id=p.id WHERE f.task_id=?)
        SELECT i.id,i.title,i.attempt,i.state FROM linked JOIN items i ON i.id=linked.id
        WHERE i.id<>? AND i.task_id=?""",(ident,task_id,ident,task_id)):
        if row["id"] not in seen:
            attached.append(dict(followup_item_id=row["id"],title=row["title"],
                                 source_state=row["state"],source_generation=row["attempt"]))
    return attached


def pending_links(con):
    return con.execute("""SELECT f.id,f.task_id,f.followup_item_id FROM failure_followups f
        JOIN task_classification c ON c.task_id=f.task_id JOIN tasks t ON t.id=f.task_id
        WHERE f.status='open' AND c.project_tag IN ('SAMPLE','SAMPLE-Private') AND NOT c.for_fun
        AND NOT t.paused ORDER BY f.created""").fetchall()


def attach_locked(store, con, link_id, root, excluded):
    """Consume an idle legacy relationship, not the child's claim, receipt or business outcome."""
    link = con.execute("SELECT * FROM failure_followups WHERE id=? AND status='open'",(link_id,)).fetchone()
    if not link or link["task_id"]!=root["task_id"] or not sample_task(con,link["task_id"]):
        return False
    child = store.row(con,"items",link["followup_item_id"])
    chain = ancestry(con,child)
    if (not chain or child["task_id"]!=link["task_id"] or chain[0]["item_id"]!=link["parent_item_id"]
            or chain[-1]["item_id"]!=root["id"] or chain[-1]["generation"]!=root["attempt"]
            or any(p["item_id"] in excluded for p in chain) or child["id"] in excluded):
        return False
    if (store.row(con,"tasks",link["task_id"])["paused"] or child["claim_token"]
            or child["state"]=="running" or child["lease_until"] is not None):
        return False
    ident = child["id"]
    if con.execute("""SELECT 1 FROM provider_slots WHERE item_id=?1 AND state NOT IN ('unknown','released')
          UNION ALL SELECT 1 FROM provider_intents WHERE item_id=?1 AND state IN ('queued','claiming')
          UNION ALL SELECT 1 FROM dsh_recovery_dispatch WHERE item_id=?1 AND state='queued'
          UNION ALL SELECT 1 FROM conductor_direct_runs WHERE item_id=?1 AND invoked=1 AND terminal=0""",
          (ident,)).fetchone():
        return False
    jobs = con.execute("""SELECT * FROM supervisor_handoffs WHERE item_id=?
        AND state IN ('claimed','unknown','waiting','queued','needs_human')""",(ident,)).fetchall()
    if any(j["state"] not in ("queued","waiting") or j["claim_token"] or j["lease_until"]
           or j["provider_started"] and not j["provider_terminal"]
           or json.loads(j["details"]).get("human_answer_pending") for j in jobs):
        return False
    attempt = con.execute("""SELECT a.id,s.state FROM attempts a LEFT JOIN provider_slots s ON s.request_id=a.id
                  WHERE a.item_id=? AND a.generation=? ORDER BY a.started DESC LIMIT 1""",
                  (ident,child["attempt"])).fetchone()
    source = con.execute("""SELECT max(seq) FROM events WHERE task_id=? AND item_id=?""",
                         (link["task_id"],ident)).fetchone()[0]
    entry = dict(outcome="history_attached",followup_id=link_id,followup_item_id=ident,
                 original_item_id=root["id"],generation=root["attempt"],path=chain,
                 source_generation=child["attempt"],source_state=child["state"],source_seq=source,
                 source_request=attempt[0] if attempt else None,source_slot=attempt[1] if attempt else None,
                 mode=link["mode"],title=child["title"],hypothesis=link["hypothesis"],
                 evidence_needed=link["evidence_needed"],handoffs=[j["id"] for j in jobs],
                 same_generation=all(p["generation"]==p["linked_generation"] for p in chain),
                 merged_at=time.time())
    if link["result_summary"]:
        entry["previous_summary"] = link["result_summary"]
    for job in jobs:
        con.execute("UPDATE supervisor_handoffs SET state='stale',updated=? WHERE id=?",
                    (entry["merged_at"],job["id"]))
    con.execute("""UPDATE failure_followups SET status='merged',result_summary=?,merged_at=?
                   WHERE id=? AND status='open'""",
                (json.dumps(entry,ensure_ascii=False),entry["merged_at"],link_id))
    store.event(con,link["task_id"],root["id"],ATTACHED,entry)
    return True
