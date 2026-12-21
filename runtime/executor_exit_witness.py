"""Read the host's committed zero-survivor census receipt, not a worker report."""
import json
import math


def local_exit_witness(con, attempt):
    if (attempt["provider"] != "yoncode" or attempt["status"] != "unknown"
            or attempt["finished"] is None or attempt["provider_session_id"] is not None):
        return None
    row = con.execute("""SELECT s.terminal_detail,s.released_at FROM provider_slots s
        JOIN provider_execution_identity e ON e.request_id=s.request_id
        WHERE s.item_id=? AND s.generation=? AND s.request_id=? AND s.claim_token=?
          AND s.provider='yoncode' AND s.state='released' AND s.released_at IS NOT NULL
          AND e.invocation_possible=1 AND e.conflict=0 AND e.process_id IS NULL
          AND e.session_id IS NULL AND e.process_identity IS NULL""",
        (attempt["item_id"],attempt["generation"],attempt["id"],attempt["claim_token"])).fetchone()
    if not row:
        return None
    try:
        proof = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    if (not isinstance(proof,dict) or proof.get("status") != "past_local_executor_boundary"
            or proof.get("business_effects") != "unknown" or proof.get("request_id") != attempt["id"]
            or type(proof.get("generation")) is not int or proof["generation"] != attempt["generation"]
            or type(proof.get("possible_survivors")) is not int or proof["possible_survivors"] != 0
            or type(proof.get("snapshot_live_native")) is not int or proof["snapshot_live_native"] < 0):
        return None
    stamps = [proof.get(k) for k in ("original_started","adapter_returned","successor_confirmed")]
    if (any(type(t) not in (float,int) or not math.isfinite(t) for t in stamps)
            or not (stamps[0] == attempt["started"] <= attempt["finished"] <= stamps[1] < stamps[2] <= row[1])):
        return None
    # Both the physical seat and the event were committed by the census owner.
    # A free seat, a note, an OS error, or zero tool calls proves neither fact.
    events = con.execute("""SELECT seq,data FROM events WHERE task_id=? AND item_id=?
        AND action='historical_local_executor_fenced' AND at>=?
        AND json_extract(data,'$.request_id')=?
        AND (SELECT count(*)=1 AND max(e.at)=? AND max(json_extract(e.data,'$.status'))='unknown'
             FROM events e WHERE e.task_id=events.task_id AND e.item_id=events.item_id
             AND e.action='provider_finished' AND json_extract(e.data,'$.request_id')=?)""",
        (attempt["task_id"],attempt["item_id"],row[1],attempt["id"],stamps[1],attempt["id"])).fetchall()
    if len(events) != 1 or json.dumps(json.loads(events[0][1]), sort_keys=True) != json.dumps(proof, sort_keys=True):
        return None
    return {"basis":"host_process_census","event_seq":events[0][0],"released_at":row[1],
            "census":proof,"request_id":attempt["id"],"generation":attempt["generation"],"business_effects":"unknown"}
