"""Read-only acknowledgment of an original returned execution.

Wake delivery is a transport fact, never a review decision. This reducer has
no dispatch, retry, business mutation or turn text interpretation.
"""
import json


def spooled_return_identity(con, task_id, item_id, generation):
    """Derive a reviewable original from a committed native receipt AND a proven exit.

    The receipt may precede slot release and lease reconciliation. An event, an
    expired lease, or a process exit alone is insufficient to request review.
    """
    event = con.execute("""SELECT seq,data FROM events WHERE task_id=? AND item_id=?
        AND action IN ('terminal_return_review_required','outcome_unknown')
        AND json_extract(data,'$.generation')=? AND json_type(data,'$.event_id')='text'
        ORDER BY seq DESC LIMIT 1""", (task_id,item_id,generation)).fetchone()
    if not event:
        return None
    from ledger_terminal_ingest import AUTHORITY_PRINCIPAL, AUTHORITY_SCOPE, COMMAND_KIND
    from provider_capacity import _terminal_sql
    seq, data = event[0], json.loads(event[1])
    request = data.get('request_id')
    row = con.execute(f"""SELECT r.result FROM ledger_command_receipts r
        JOIN items i ON i.task_id=r.task_id AND i.id=?
        JOIN attempts a ON a.item_id=i.id AND a.task_id=i.task_id AND a.generation=i.attempt
        JOIN provider_slots s ON s.request_id=a.id AND s.item_id=i.id AND s.generation=i.attempt
            AND s.provider=a.provider AND s.claim_token=a.claim_token
        WHERE r.principal=? AND r.scope=? AND r.kind=? AND r.task_id=? AND r.operation_id=?
            AND i.attempt=? AND i.state='needs_verification' AND i.lease_until IS NULL
            AND i.claim_token IS NULL AND json_extract(i.checkpoint,'$.request_id')=a.id
            AND a.provider='yoncode' AND a.id=? AND a.finished IS NOT NULL
            AND s.state='released' AND json_extract(s.terminal_detail,'$.status') IN ('finished','failed')
            AND {_terminal_sql('s.terminal_detail', 'a')}""",
        (item_id,AUTHORITY_PRINCIPAL,AUTHORITY_SCOPE,COMMAND_KIND,task_id,data['event_id'],
         generation,request)).fetchone()
    if not row:
        return None
    committed = json.loads(row[0])
    if (not data.get('artifact_sha256') or any(committed.get(k) != data.get(k)
            for k in ('event_id','generation','request_id','artifact_sha256','reason'))
            or not (committed.get('disposition') == 'recorded' or
                    committed.get('disposition') == 'review' and committed.get('reason') in
                    ('exit_not_proven_successful','specialized_receipt_needs_review'))):
        return None
    return {"task_id": task_id, "item_id": item_id, "generation": generation,
            "seq": seq, "request_id": request}


def original_return_identity(con, task_id, item_id, generation):
    """Freeze the exact eligible original in a host-created handoff packet."""
    if not item_id or type(generation) is not int:
        return None
    row = con.execute("""
       SELECT e.seq, a.id FROM events e
       JOIN items i ON i.id=e.item_id AND i.task_id=e.task_id
       JOIN attempts a ON a.item_id=i.id AND a.task_id=i.task_id AND a.generation=i.attempt
       WHERE e.task_id=? AND e.item_id=? AND i.attempt=? AND a.finished IS NOT NULL
          AND json_valid(i.checkpoint)
          AND (json_type(i.checkpoint,'$.generation') IS NULL
               OR json_extract(i.checkpoint,'$.generation')=i.attempt)
          AND e.at>=json_extract(i.checkpoint,'$.returned')
          AND ((e.action IN ('outcome_unknown','reflection_required')
                AND a.id=json_extract(i.checkpoint,'$.request_id'))
            OR (e.action='recovery_observed' AND json_valid(e.data)
                AND json_extract(e.data,'$.outcome')='blocked_not_started'
                AND a.id=json_extract(e.data,'$.request_id') AND a.status='not_started'))
       ORDER BY e.seq DESC LIMIT 1
    """, (task_id, item_id, generation)).fetchone()
    if not row:
        return spooled_return_identity(con, task_id, item_id, generation)
    return {"task_id": task_id, "item_id": item_id, "generation": generation,
            "seq": row[0], "request_id": row[1]}


def observe_return_reviews(con, originals, terminal, *, after_seq=0):
    """Classify each immutable return; never replay when nothing was committed."""
    output = []
    for identity in originals:
        matched = None
        task, item, seq = (identity[k] for k in ('task_id', 'item_id', 'seq'))
        for event_seq, raw in con.execute("""SELECT seq,data FROM events
            WHERE task_id=? AND item_id=? AND seq>? AND action='supervision_decided'
            ORDER BY seq DESC""", (task, item, max(seq, after_seq))):
            try:
                data = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if (not isinstance(data,dict) or not identity.get('request_id')
                    or data.get('source_return') != identity or data.get('generation') != identity['generation']):
                continue
            if not all(isinstance(data.get(k),str) and data[k].strip()
                       for k in ('handoff_id','note','reviewer')):
                continue
            handoff = con.execute("""SELECT 1 FROM supervisor_handoffs
                WHERE id=? AND task_id=? AND item_id=? AND generation=?""",
                (data['handoff_id'],task,item,identity['generation'])).fetchone()
            if not handoff:
                continue
            details = data.get('details')
            if data.get('disposition') == 'need_help':
                if (not isinstance(details,dict) or not details.get('next_action')
                    or not details.get('evidence') or not (details.get('wait_for') or data.get('retry_at'))):
                    continue
                if isinstance(details['evidence'],dict) and (details['evidence'].get('source') == 'supervisor_host'
                       or details['evidence'].get('native_failure')):
                    continue
            if data.get('disposition') not in {
                    'completed','executable','need_help','need_human_action'}:
                continue
            action=details.get('action') if isinstance(details,dict) else None
            if action in ('route','decompose'):
                continue
            matched = (event_seq, data['disposition'], action,
                       'completed' if data['disposition']=='completed' else 'not_completed')
            break
        output.append({"original": identity,
                       "status": "acknowledged" if matched else
                                 "review_unconsumed" if terminal else "awaiting_turn",
                       "decision_seq": matched[0] if matched else None,
                       "disposition": matched[1] if matched else None,
                       "decision_action": matched[2] if matched else None,
                       "verdict": matched[3] if matched else None})
    return output
