"""Route work packets to existing deliverables without counting the packets as deliveries."""
from pathlib import Path
import json
import time

from runtime import text

STATES = {"pending":"Queued", "running":"With YonCode", "needs_verification":"Returned for review",
          "investigating":"Investigating", "completed":"Reviewed", "blocked":"Blocked", "waiting":"Waiting", "superseded":"Superseded"}


def load_plan(cfg):
    return json.loads(Path(cfg["dispatch_plan"]).read_text(encoding="utf-8-sig"))


def packet_for(plan, cfg, item):
    payload = item["payload"]
    if (plan and item["task_id"] == cfg["queue"] and payload.get("batch") == plan["batch"]
            and payload.get("source_task") == plan["task"]):
        return next((p for p in plan["packets"] if p["reference"] == item["key"]), None)


def authorized_browser_scope(cfg, item):
    if not cfg.get("dispatch_plan"):
        return None
    plan = load_plan(cfg)
    # Current local packets omit the duplicate browser_scope field. Their
    # exact queue/source/batch/reference still binds them to this saved plan.
    scope = plan.get("browser_scope")
    if packet_for(plan,cfg,item) and item["payload"].get("browser_scope",scope) == scope:
        return scope


def packet_brief(plan, packet, originals):
    return (plan["brief"]+"\n"+"\n".join(packet["instructions"][i["key"]] for i in originals),
            "\n".join(i["key"]+": "+i["payload"]["criteria"] for i in originals))


def release(store, cfg, batch):
    from planning import latest_review, schema
    plan = load_plan(cfg)
    if batch != plan["batch"]:
        raise ValueError("Not the configured dispatch batch")
    receipts = []
    # Read the source scope and metadata under the same write
    # transaction that makes packets claimable. No nested Store transaction.
    with store.tx() as con:
        schema(con)
        store.recover_locked(con)
        task = store.row(con, 'tasks', plan['task'])
        store.row(con, 'tasks', cfg['queue'])
        if store._classification(con, task['id'])['project_tag'] != store._classification(con, cfg['queue'])['project_tag']:
            raise ValueError("Delivery ledger and dispatch queue have different project labels")
        originals = {row['key']: store.decode(row) for row in
                     con.execute('SELECT * FROM items WHERE task_id=?', (task['id'],))}
        queue = {row['key']: store.decode(row) for row in
                 con.execute('SELECT * FROM items WHERE task_id=?', (cfg['queue'],))}
        claimed, references, packets = set(), set(), []
        for packet in plan['packets']:
            ref = text(packet['reference'], 'reference')
            covers = packet['covers']
            if (ref in references or not isinstance(covers, list) or not covers or
                    any(not isinstance(key, str) or not key.strip() for key in covers)):
                raise ValueError('Dispatch references must be unique and covers must contain delivery keys')
            references.add(ref)
            for key in covers:
                if key not in originals or key in claimed:
                    raise ValueError('Invalid or repeated deliverable: ' + key)
                claimed.add(key)
            packets.append((ref, packet, covers))

        def open_delivery(key):
            review = latest_review(con, originals[key]['id'])
            return originals[key]['state'] != 'completed' and not (review and review['decision'] == 'accept')

        def resource_union(keys):
            return {row['resource'] for key in keys for row in con.execute(
                'SELECT resource FROM item_resources WHERE item_id=?', (originals[key]['id'],))}

        for ref, packet, covers in packets:
            if ref in queue:
                item = queue[ref]
                payload = item['payload']
                if payload.get('batch') != batch or payload.get('source_task') != task['id']:
                    raise ValueError('Dispatch reference is already in use: ' + ref)
                actual_covers = payload.get('covers')
                if (not isinstance(actual_covers, list) or not actual_covers or
                        any(key not in covers for key in actual_covers) or
                        any(open_delivery(key) and key not in actual_covers for key in covers)):
                    raise ValueError('Dispatch coverage changed; preserve the existing packet and use a new reference: ' + ref)
                # Once claimed, the packet retains its original scope. A label
                # change cannot invalidate it or roll back unrelated packets.
                if item['state'] == 'pending':
                    required = resource_union(actual_covers)
                    existing = {row['resource'] for row in con.execute(
                        'SELECT resource FROM item_resources WHERE item_id=?', (item['id'],))}
                    if required - existing:
                        store._set_resources_locked(con, item['id'], sorted(existing | required))
            else:
                open_keys = [key for key in covers if open_delivery(key)]
                if not open_keys:
                    continue
                brief, criteria = packet_brief(plan, packet, [originals[key] for key in open_keys])
                item = store._add_item_locked(con, cfg['queue'], ref, packet['title'], payload={
                    'batch': batch, 'source_task': task['id'], 'covers': open_keys,
                    'brief': brief, 'criteria': criteria,
                    'browser_scope': plan.get('browser_scope'), 'supervisor': plan['supervisor']},
                    resources=sorted(resource_union(open_keys)))
            receipts.append({key: item[key] for key in ('key', 'id', 'state', 'attempt')})
    return {"batch":batch,"assignments":receipts}


def local_tracking(store,cfg, *, plan=None, queue_snapshot=None):
    linked = {}
    if not cfg.get("dispatch_plan"):
        return linked
    plan = load_plan(cfg) if plan is None else plan
    source = store.get_task(cfg["queue"]) if queue_snapshot is None else queue_snapshot
    queue = {i["key"]:i for i in source["items"]}
    for p in plan["packets"]:
        ref = p["reference"]
        item = queue.get(ref)
        track = {"owner":"Local YonCode", "reference":ref, "status":"Awaiting supervisor dispatch"}
        keys = p["covers"]
        if item:
            cp = item["checkpoint"]
            keys = item["payload"]["covers"]
            track["status"] = STATES.get(item["state"],item["state"])
            if item["state"] == "needs_verification" and (cp.get("error") or not cp.get("returned")):
                track["status"] = "Interrupted · verify before retry"
            if cp.get("reuse_only"):
                track.update(owner="DSH supervisor",status=("Existing evidence reviewed" if item["state"]=="completed"
                                                           else "Reviewing existing evidence"),updatedAt=cp["handed_off_at"])
            if cp.get("returned") or cp.get("started"):
                track["updatedAt"] = cp.get("returned") or cp["started"]
        for key in keys:
            linked.setdefault((plan["task"],key),[]).append(track)
    return linked


def record_review(store,cfg,args):
    plan = load_plan(cfg)
    task = store.get_task(plan["task"])
    key = args["key"]
    if task["project_tag"] != store.get_task(cfg["queue"])["project_tag"] or not any(key in p["covers"] for p in plan["packets"]):
        raise ValueError("Not an original deliverable in this batch")
    item = next(i for i in task["items"] if i["key"]==key)
    verdict, note = args["verdict"],text(args["note"],"note")
    source = text(args["source"],"source")
    if verdict not in ("accepted","partial","blocked","changes_needed","needs_review"):
        raise ValueError("Unknown verdict")
    if item["state"] == "completed" and verdict != "accepted":
        raise ValueError("Existing acceptance cannot be overwritten")
    if verdict == "accepted" and item["state"] != "completed":
        proof = store.validate_evidence({"source":source,"summary":note,
                                         "expected":args["expected"],"observed":args["observed"]})
        if item["state"] == "needs_verification":
            store.resolve(item["id"],"verified",note,proof)
        else:
            if item["state"] in ("blocked","waiting"):
                store.wake_item(item["id"],note)
            claim = store.claim(task["id"],"DSH acceptance review",item_key=key)
            if not claim:
                raise ValueError("Original item has an active owner or is not eligible for acceptance")
            try:
                store.complete(item["id"],claim["claim_token"],proof)
            except Exception:
                store.abandon(item["id"],claim["claim_token"],"Review not accepted; inspect evidence")
                raise
    with store.tx() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS dsh_delivery_reviews (
            item_id TEXT PRIMARY KEY REFERENCES items(id), verdict TEXT, note TEXT, source TEXT, updated REAL)""")
        old = con.execute("SELECT verdict,note,source FROM dsh_delivery_reviews WHERE item_id=?",(item["id"],)).fetchone()
        if not old or tuple(old)!=(verdict,note,source):
            con.execute("INSERT OR REPLACE INTO dsh_delivery_reviews VALUES(?,?,?,?,?)",
                        (item["id"],verdict,note,source,time.time()))
            store.event(con,task["id"],item["id"],"delivery_review",{"verdict":verdict,"note":note,"source":source})
    return {"key":key,"verdict":verdict,"source":source}
