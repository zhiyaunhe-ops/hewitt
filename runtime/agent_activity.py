"""Deterministic claim telemetry. Reading this projection never runs a provider."""
import json
import time
from pathlib import Path


def item_deliveries(item):
    checkpoint = item.get('checkpoint') or {}
    evidence = item.get('evidence') or {}
    seen = set()
    for entries in (evidence.get('deliveries'), checkpoint.get('deliveries')):
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                value = entry.strip()
                if value.startswith(('https://', 'http://')):
                    entry = {'url': value}
                else:
                    entry = {'path': value}
            if not isinstance(entry, dict):
                continue
            location = entry.get('path') or entry.get('url')
            if isinstance(location, str) and location:
                if location in seen:
                    continue
                seen.add(location)
                if not entry.get('title'):
                    entry = {**entry, 'title': Path(location).name if entry.get('path') else location}
            yield entry


SCHEMA = '''
CREATE TABLE IF NOT EXISTS claim_activity (
 item_id TEXT NOT NULL REFERENCES items(id), generation INTEGER NOT NULL,
 last_contact REAL NOT NULL, heartbeat_at REAL, lease_until REAL NOT NULL,
 PRIMARY KEY(item_id,generation));
CREATE INDEX IF NOT EXISTS events_activity_by_task ON events(task_id,seq);
'''


def record_contact(con, item, lease_until, *, heartbeat=False):
    """Keep one small row per claim, rather than appending every heartbeat."""
    now = time.time()
    con.execute('''INSERT INTO claim_activity VALUES(?,?,?,?,?)
        ON CONFLICT(item_id,generation) DO UPDATE SET last_contact=excluded.last_contact,
        heartbeat_at=COALESCE(excluded.heartbeat_at,claim_activity.heartbeat_at),
        lease_until=excluded.lease_until''',
        (item['id'], item['attempt'], now, now if heartbeat else None, lease_until))


def _message(value):
    if not isinstance(value, dict):
        return ''
    for key in ('progress', 'summary', 'note', 'next_step', 'next', 'phase', 'outcome'):
        text = value.get(key)
        if isinstance(text, str) and text.strip():
            return ' '.join(text.split())[:300]
    return ''


def task_activity(store, task, now=None):
    """Project recorded ownership and time, without inferring actual model activity.

    Claim time includes thinking/tools and is not CPU time. Heartbeats establish
    contact only; checkpoints establish reported progress, not verified delivery.
    """
    now = time.time() if now is None else now
    with store.read_snapshot() as con:
        events = con.execute('''SELECT item_id,action,
            CASE WHEN action IN ('claimed','deferred') THEN data ELSE '{}' END AS data,at
            FROM events WHERE task_id=?
            AND action IN ('claimed','checkpoint','deferred','completed','outcome_unknown',
                           'lease_expired','resolved') ORDER BY seq''', (task['id'],)).fetchall()
        contacts = {(r['item_id'], r['generation']): dict(r) for r in con.execute('''
            SELECT a.* FROM claim_activity a JOIN items i ON i.id=a.item_id WHERE i.task_id=?''', (task['id'],))}
        attempts = {}
        for row in con.execute('SELECT * FROM attempts WHERE task_id=? ORDER BY started,id', (task['id'],)):
            attempts[(row['item_id'], row['generation'])] = dict(row)
    histories = {}
    for event in events:
        if not event['item_id']:
            continue
        history = histories.setdefault(event['item_id'], [])
        data = json.loads(event['data'])
        if event['action'] == 'claimed':
            if history and history[-1]['ended_at'] is None:
                history[-1]['ended_at'] = event['at']
            history.append({'attempt': data.get('attempt'), 'worker': data.get('worker'),
                            'started_at': event['at'], 'ended_at': None,
                            'last_progress_at': None, 'message': ''})
        elif history:
            current = history[-1]
            if event['action'] == 'checkpoint':
                current['last_progress_at'] = event['at']
            elif current['ended_at'] is None:
                current['ended_at'] = event['at']
                current['end_reason'] = event['action']
                if event['action'] == 'deferred':
                    current['last_progress_at'] = event['at']
                    current['message'] = _message(data) or current['message']
    rows = []
    current_items = task['items'] + [i for i in task.get('historical_items', [])
                                     if i['state'] in ('running', 'needs_verification')]
    for item in current_items:
        history = histories.get(item['id'], [])
        if not history and not item.get('worker') and not item.get('attempt'):
            continue
        latest = history[-1] if history else {}
        generation = item['attempt']
        contact = contacts.get((item['id'], generation), {})
        provider = attempts.get((item['id'], generation), {})
        lease = item.get('lease_until')
        if lease is None:
            lease = contact.get('lease_until')
        live = item['state'] == 'running' and lease is not None and lease > now
        elapsed, total, total_known = None, 0, True
        for turn in history:
            end = turn['ended_at']
            saved = contacts.get((item['id'], turn['attempt']), {})
            cap = saved.get('lease_until')
            if turn is latest and item['state'] == 'running':
                cap = lease
            if cap is None and (turn.get('end_reason') == 'lease_expired' or end is None and not live):
                total_known = False
                continue
            if end is None:
                # Unknown end time must never accumulate indefinitely.
                end = min(now, cap) if cap is not None else turn['started_at']
            elif cap is not None:
                end = min(end, cap)
            seconds = max(0, end - turn['started_at'])
            total += seconds
            if turn is latest:
                elapsed = seconds
        last_contact = contact.get('last_contact')
        # Older runtimes recorded checkpoints, but not heartbeat timestamps.
        if last_contact is None:
            last_contact = latest.get('last_progress_at') or latest.get('started_at')
        responded = live and bool(contact) and now - contact['last_contact'] <= 45
        contact_state = ('recent' if responded else 'unconfirmed' if live else
                         'expired' if item['state'] == 'running' or latest.get('end_reason') == 'lease_expired'
                         else 'inactive')
        bound = item.get('session_id')
        provider_session = provider.get('provider_session_id')
        rows.append({'item_id': item['id'], 'title': item['title'], 'state': item['state'],
            'worker': item.get('worker') or latest.get('worker'), 'attempt': generation,
            'provider': provider.get('provider'), 'session_id': bound or provider_session,
            'session_source': 'claim_binding' if bound else 'provider' if provider_session else None,
            'started_at': latest.get('started_at'), 'ended_at': latest.get('ended_at'),
            'elapsed_seconds': elapsed, 'total_seconds': total if history and total_known else None,
            'last_contact_at': last_contact, 'last_heartbeat_at': contact.get('heartbeat_at'),
            'last_progress_at': latest.get('last_progress_at'),
            'deliveries': list(item_deliveries(item)),
            'message': (_message(item.get('checkpoint')) or latest.get('message', ''))
                       if latest.get('last_progress_at') else '',
            'contact_state': contact_state, 'claim_live': live, 'lease_until': lease})
    rows.sort(key=lambda r: (not r['claim_live'], -(r['started_at'] or 0)))
    return {'observed_at': now, 'source': 'local_task_events', 'items': rows,
            'claimed_count': sum(row['claim_live'] for row in rows),
            'responding_count': sum(row['contact_state'] == 'recent' for row in rows)}
