"""Task-scoped scheduler maintenance under the already-owned typed writer.

This module starts no polling loop, model, executable or additional scheduler.
The current resident owner decides cadence and supplies the existing scope.
"""
import json
import time

from ledger_commands import CommandHandler
from ledger_pause_route import operation_uuid


# Unbound reservations are ledger-only. Never settle an attempted provider
# here, or infer anything about a held current generation from lease age.
_RETIRED = """
    FROM provider_slots s JOIN items i ON i.id=s.item_id
    WHERE s.provider='yoncode' AND s.state='reserved' AND s.request_id IS NULL
      AND (s.generation<i.attempt OR (s.generation=i.attempt AND i.state IN ('completed','superseded')))
      AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.item_id=i.id
                      AND (a.generation=s.generation OR a.claim_token=s.claim_token))
"""

_DUE_SQL = """
    SELECT task_id, next_at AS due_at FROM schedules WHERE enabled=1 AND next_at<=?
    UNION ALL
    SELECT i.task_id, w.wake_at AS due_at FROM item_waits w JOIN items i ON i.id=w.item_id
       WHERE w.wake_at<=? AND i.state IN ('waiting','blocked')
    UNION ALL
    SELECT task_id, COALESCE(lease_until, 0) AS due_at FROM items WHERE state='running' AND (lease_until IS NULL OR lease_until<=?)
    UNION ALL
    SELECT a.task_id, a.started AS due_at FROM attempts a JOIN items i ON i.id=a.item_id
       WHERE a.status='running' AND i.state<>'running' AND i.task_id=a.task_id
    UNION ALL
    SELECT p.task_id, p.authorization_expires AS due_at FROM provider_intents p
       LEFT JOIN items i ON i.id=p.item_id
       WHERE p.state='queued' AND ((p.authorization_expires>0 AND p.authorization_expires<=?) OR i.id IS NULL OR i.attempt<>p.expected_generation OR i.state IN ('completed','superseded'))
    UNION ALL
    SELECT i.task_id, s.reserved_at AS due_at """ + _RETIRED


def _retire_reservations(store, con, task, now, limit):
    rows = con.execute("SELECT s.item_id,s.generation " + _RETIRED +
                       " AND i.task_id=? ORDER BY s.reserved_at LIMIT ?", (task, limit)).fetchall()
    for row in rows:
        detail = dict(status="reservation_retired", generation=row["generation"],
                      reason="terminal_or_superseded_unbound")
        con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
                       WHERE provider='yoncode' AND item_id=? AND generation=?""",
                    (now, json.dumps(detail), row["item_id"], row["generation"]))
        store.event(con, task, row["item_id"], "unbound_reservation_retired", detail)


def due_scheduler_tasks(store, allowed_task_ids, *, limit=32):
    """Pure observation; never wake, recover, or manufacture availability."""
    tasks=frozenset(allowed_task_ids)
    if not tasks:
        return ()
    if len(tasks)>512 or not all(operation_uuid(t) for t in tasks) or type(limit) is not int or not 1<=limit<=64:
        raise ValueError('Explicit bounded scheduler task scope required')
    tasks=tuple(sorted(tasks))
    now=time.time()
    placeholders=','.join('?' for _ in tasks)
    with store.read_snapshot() as con:
        rows=con.execute(f'''WITH due AS ({_DUE_SQL})
            SELECT task_id,MIN(due_at) AS first_due FROM due WHERE task_id IN ({placeholders})
            GROUP BY task_id ORDER BY first_due,task_id LIMIT ?''',(now,now,now,now,*tasks,limit))
        return tuple(row['task_id'] for row in rows)


def build_scheduler_maintenance_handler(store, *, authorize):
    """Advance only existing logical timers/leases of the one authorized task."""
    def apply(con, _authority, cmd):
        params=cmd.params
        if (not operation_uuid(cmd.operation_id) or cmd.item_id is not None or cmd.request_id is not None
                or cmd.expected_generation is not None or set(params) != {'limit'}
                or type(params['limit']) is not int or not 1<=params['limit']<=64):
            raise ValueError('One current task and bounded maintenance evaluation required')
        task_id=cmd.task_id
        now=time.time()
        # No caller-chosen timestamp and no change to the prior paused flag.
        # Existing guard still prevents pending item dispatch while paused.
        recovered=store._recover_scoped_locked(con,task_id,now,params['limit'])
        _retire_reservations(store,con,task_id,now,params['limit'])
        ticks=store._tick_locked(con,now,task_id=task_id,limit=params['limit'])
        if hasattr(store, '_retire_stale_intents_locked'):
            store._retire_stale_intents_locked(con, task_id=task_id, now=now)
        more=con.execute(f'''WITH due AS ({_DUE_SQL})
            SELECT 1 FROM due WHERE task_id=? LIMIT 1''',(now,now,now,now,task_id)).fetchone() is not None
        return {'task_id':task_id,'recovered':recovered,'schedule_events':ticks,'more_due':more}

    return CommandHandler(apply=apply,authorize=authorize)
