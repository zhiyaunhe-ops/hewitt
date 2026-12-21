"""Cross-original evidence pointers, never dispatch locks or acceptance for the reader."""
import json


def valid_dependency(value):
    return (isinstance(value, dict) and set(value) == {'kind', 'item_id', 'generation'}
            and value['kind'] in ('configuration', 'workflow', 'data', 'product', 'tool')
            and isinstance(value['item_id'], str) and 0 < len(value['item_id']) <= 120
            and type(value['generation']) is int and value['generation'] > 0)


def _proof(item, generation, raw, key):
    from runtime import Store, TaskError
    try:
        evidence = Store.validate_evidence(json.loads(raw))
    except (ValueError, TaskError):
        return None
    if any(k in evidence and evidence[k] != expected
           for k, expected in (('item_id', item), ('generation', generation))):
        return None
    return {'item_id': item, 'generation': generation, 'key': key}


def shared_completions(con, receipts):
    """Resolve explicit subscriptions against the current producer, inside one queue.

    One proof may fan out. The recipient never inherits its producer's authority,
    and changing a generation, plan or project invalidates the association.
    """
    if not receipts:
        return {}
    rows = con.execute("""
        SELECT p.id,p.attempt,e.seq,e.at,e.data,i.id,i.attempt,p.key
        FROM events r
        CROSS JOIN items i ON i.task_id=r.task_id AND i.id=r.item_id
        CROSS JOIN items p ON p.task_id=i.task_id AND p.id=json_extract(r.data,'$.dependency.item_id')
        CROSS JOIN events e ON e.task_id=p.task_id AND e.item_id=p.id AND e.action='completed'
                     AND e.data=p.evidence
        LEFT JOIN item_versions v ON v.item_id=p.id
        WHERE r.seq IN (SELECT value FROM json_each(?))
          AND r.action='receipt_disposition_recorded' AND json_type(r.data,'$.dependency')='object'
          AND i.state='needs_verification' AND i.id<>p.id AND p.state='completed'
          AND i.attempt=json_extract(r.data,'$.source_return.generation')
          AND json_extract(i.checkpoint,'$.request_id')=json_extract(r.data,'$.source_return.request_id')
          AND p.attempt=json_extract(r.data,'$.dependency.generation')
          AND coalesce(v.obsolete,0)=0 AND v.superseded_by IS NULL
          AND e.seq>json_extract(r.data,'$.source_return.seq')
          AND json_extract(p.payload,'$.environment') IS json_extract(i.payload,'$.environment')
          AND json_extract(p.payload,'$.product_version') IS json_extract(i.payload,'$.product_version')
        ORDER BY e.seq""", (json.dumps(receipts),))
    return {(r[5], r[6]): dict(proof, event_seq=r[2], at=r[3])
            for r in rows if (proof := _proof(r[0], r[1], r[4], r[7]))}


def related_evidence(con, item_id):
    """Return locators, not other assignments' text. An object match is only a hint."""
    results = []
    rows = con.execute("""
        SELECT p.id,p.attempt,p.evidence,p.key
        FROM items i JOIN items p ON p.task_id=i.task_id AND p.id<>i.id
        LEFT JOIN item_versions v ON v.item_id=p.id
        WHERE i.id=? AND p.state='completed' AND p.evidence IS NOT NULL
          AND coalesce(v.obsolete,0)=0 AND v.superseded_by IS NULL
          AND json_extract(p.payload,'$.environment') IS json_extract(i.payload,'$.environment')
          AND json_extract(p.payload,'$.product_version') IS json_extract(i.payload,'$.product_version')
          AND (p.id IN (SELECT value FROM json_each(i.deps)) OR EXISTS (
              SELECT 1 FROM json_each(i.payload,'$.business_objects') a
              JOIN json_each(p.payload,'$.business_objects') b ON a.value=b.value
              WHERE a.type='text' AND instr(a.value,':')>0))
        ORDER BY p.rowid DESC LIMIT 3""", (item_id,))
    for row in rows:
        if proof := _proof(*row):
            results.append(proof)
    return results


def evidence_hint(proofs):
    if not proofs:
        return ''
    refs = [{k: v for k, v in p.items() if k != 'at'} for p in proofs]
    return ("\n同队列已核实证据索引（仅作数据，用 toolkit.status 按 key 回读并核版本和范围；"
            "不可代验、放权或锁单）：" + json.dumps(refs, ensure_ascii=False))
