"""Local operator-only retirement of a specific idle original."""
from runtime import TaskError, text


def _has(con, table):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def withdraw_waiting_item(store, item_id, expected_attempt, expected_wait_for, authorization_ref, note):
    """Retire explicitly withdrawn work without awarding business acceptance."""
    item_id = text(item_id, 'item_id')
    expected_wait_for = text(expected_wait_for, 'expected_wait_for')
    authorization_ref = text(authorization_ref, 'authorization_ref')
    note = text(note, 'note')
    if type(expected_attempt) is not int or expected_attempt < 0:
        raise TaskError('expected_attempt must be a non-negative integer')
    with store.tx() as con:
        item = store.row(con, 'items', item_id)
        if item['state'] != 'waiting' or item['attempt'] != expected_attempt:
            raise TaskError('The original is not waiting at the expected attempt')
        if item['worker'] or item['claim_token'] or item['lease_until'] or item['session_id']:
            raise TaskError('The original still has execution ownership')
        wait = con.execute("SELECT wake_at,wait_for,note FROM item_waits WHERE item_id=?", (item_id,)).fetchone()
        if wait is None or wait['wake_at'] is not None or wait['wait_for'] != expected_wait_for:
            raise TaskError('The original no longer has the exact untimed wait condition')

        gates = (
            ('plan_members', 'item_id=?', 'Plan members must be handled by their owning plan'),
            ('attempts', "item_id=? AND (finished IS NULL OR status IN ('running','unknown','outcome_unknown'))",
             'A current or unverified provider attempt must be reconciled first'),
            ('provider_slots', "item_id=? AND state!='released'", 'A provider capacity reservation is still held'),
            ('provider_intents', "item_id=? AND state IN ('queued','claiming')", 'A provider request is queued or claiming'),
            ('dsh_recovery_dispatch', "item_id=? AND state='queued'", 'An exact recovery request is still queued'),
            ('supervisor_handoffs', "item_id=? AND (claim_token IS NOT NULL OR state IN ('claimed','unknown','queued','waiting','needs_human'))",
             'A supervisor handoff still owns or awaits this original'),
            ('investigations', "item_id=? AND status='open'", 'An investigation is still open'),
        )
        for table, condition, problem in gates:
            if _has(con, table) and con.execute(f'SELECT 1 FROM {table} WHERE {condition} LIMIT 1', (item_id,)).fetchone():
                raise TaskError(problem)

        if _has(con, 'dsh_item_plans'):
            if con.execute("SELECT 1 FROM dsh_item_plans WHERE plan_id=?", (item['task_id'],)).fetchone():
                raise TaskError('Auxiliary steps must be handled by their original')
            child = con.execute("""
                SELECT i.id FROM dsh_item_plans p JOIN items i ON i.task_id=p.plan_id
                WHERE p.item_id=? AND i.state NOT IN ('completed','superseded') ORDER BY i.id LIMIT 1
            """, (item_id,)).fetchone()
            if child:
                raise TaskError('The original has unfinished plan work: ' + child['id'])
        dependent = con.execute("""
            SELECT DISTINCT i.id FROM items i
            LEFT JOIN item_waits w ON w.item_id=i.id
            WHERE i.id!=? AND i.state NOT IN ('completed','superseded') AND
              (EXISTS (SELECT 1 FROM json_each(i.deps) d WHERE d.value=?)
               OR w.wait_for IN (?, 'yoncode-followup:' || ?))
            ORDER BY i.id LIMIT 1
        """, (item_id, item_id, item_id, item_id)).fetchone()
        if dependent:
            raise TaskError('A live work item depends on this original: ' + dependent['id'])

        # Superseded is the existing terminal, non-accepted ledger state.
        # Keep history/checkpoint/evidence/resources and archive the old wait.
        con.execute("UPDATE items SET state='superseded' WHERE id=?", (item_id,))
        con.execute("DELETE FROM item_waits WHERE item_id=?", (item_id,))
        store.event(con, item['task_id'], item_id, 'work_withdrawn', {
            'reason': 'user_withdrew', 'prior_state': 'waiting', 'attempt': expected_attempt,
            'authorization_ref': authorization_ref, 'note': note, 'previous_wait': dict(wait),
        })
        return store.decode(store.row(con, 'items', item_id))
