"""Read-only discovery for an explicitly identified legacy history import."""

import json
import os
from pathlib import PureWindowsPath


SAMPLE_HISTORY_TASK = os.getenv('HEWITT_HISTORY_TASK', '00000000-0000-4000-8000-000000000001')
SAMPLE_HISTORY_GOAL = 'Retain historic dispatch references without re-executing them.'
ARCHIVE_REASON = '仅保留旧派工记录，不属于当前任务。'


def legacy_references(payload):
    try:
        value = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    directory, files = value.get('source_dir'), value.get('source_files')
    if (isinstance(directory, str) and PureWindowsPath(directory).name.casefold() == 'legacy-queue'
            and isinstance(files, list) and files and all(isinstance(path, str) and path for path in files)):
        return {'source_dir': directory, 'source_files': files}
    return None


def archive_record(con, task_id=SAMPLE_HISTORY_TASK):
    # The import predates archive metadata: verify its exact identity, explicit
    # retention goal, and create→pause trail. Never classify by title or pause.
    # If real ownership/activity ever appears, prefer showing it, not hiding it.
    if task_id != SAMPLE_HISTORY_TASK:
        return None
    task = con.execute('SELECT id,title,goal,created FROM tasks WHERE id=? AND goal=? AND paused=1',
                       (task_id, SAMPLE_HISTORY_GOAL)).fetchone()
    if task is None:
        return None
    first = con.execute('SELECT action,item_id,seq,at FROM events WHERE task_id=? ORDER BY seq LIMIT 2',
                        (task_id,)).fetchall()
    if [(r['action'], r['item_id']) for r in first] != [('created', None), ('paused', None)]:
        return None
    if con.execute("""SELECT 1 FROM events WHERE task_id=?
                       AND seq>? AND action<>'item_added' LIMIT 1""", (task_id, first[1]['seq'])).fetchone():
        return None
    if con.execute("""SELECT 1 FROM items WHERE task_id=? AND (kind<>'manual'
                       OR state NOT IN ('pending','superseded') OR attempt<>0 OR worker IS NOT NULL
                       OR claim_token IS NOT NULL OR lease_until IS NOT NULL) LIMIT 1""", (task_id,)).fetchone():
        return None
    records = con.execute('SELECT payload FROM items WHERE task_id=?', (task_id,)).fetchall()
    if not records or not all(legacy_references(row[0]) for row in records):
        return None
    return {**dict(task), 'state': 'archived', 'archived': True, 'archived_at': first[1]['at'],
            'record_count': len(records), 'reason': ARCHIVE_REASON, 'provenance': 'sample_legacy_history_import'}


def archived_task_ids(con):
    record = archive_record(con)
    return {record['id']} if record else set()


def archive_presentation(ident, subject_type):
    return {'code': 'archived', 'label': '已归档', 'disposition': 'archived',
            'reason': ARCHIVE_REASON, 'requires_human': False, 'next_action': None,
            'subject_id': ident, 'subject_type': subject_type}


def archive_detail(con, record):
    """Explicit audit scope. Ledger values are not operational presentation."""
    records = []
    for row in con.execute('''SELECT id,key,title,state AS recorded_state,payload FROM items
        WHERE task_id=? ORDER BY rowid''', (record['id'],)):
        item = dict(row)
        source = legacy_references(item.pop('payload'))
        records.append({**item, 'state': 'archived', 'references': source})
    events = [dict(row) for row in con.execute('''SELECT seq,action,at,item_id
        FROM events WHERE task_id=? ORDER BY seq''', (record['id'],))]
    return {**record, 'records': records, 'events': events}
