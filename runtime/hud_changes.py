"""Review only the typed fields of committed configuration snapshots."""
from collections import defaultdict
from datetime import datetime
from task_efficiency import HKT
from pathlib import Path
import json
import re
import subprocess
import sys

from hud_operations import connect
from contextlib import closing

BASE = 'sampleuat-config/snapshot/'


def git(root, *args, data=None):
    return subprocess.run(['git', '-C', str(root), *args], input=data,
                          capture_output=True, timeout=20, check=True,
                          creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0).stdout


def records(blob, workflow):
    doc = json.loads(blob)
    fields = {}
    duplicates = set()
    if workflow:
        flow = json.loads(doc['content'])
        title = flow.get('modelName') or '审批流'
        pending = list(flow.get('childShapes', []))
        while pending:
            shape = pending.pop()
            pending.extend(shape.get('childShapes') or [])
            props = shape.get('properties') or {}
            if shape.get('resourceId') and props.get('name'):
                fields[shape['resourceId']] = {'步骤名称': props['name']}
    else:
        title = f"{doc['billNo']} · {doc['tplId']}"
        for row in doc['fields']:
            name = row.get('fieldName')
            if not name:
                continue
            key = (row.get('dataSource'), name)
            if key in fields:
                duplicates.add(key)
            fields[key] = {label: row.get(key) for label, key in
                           [('标题','caption'), ('显示','visible'), ('必填','required'), ('可编辑','editable')]}
    for key in duplicates:
        del fields[key]
    return title, fields


def changes(before, after, workflow):
    _, old = records(before, workflow)
    title, new = records(after, workflow)
    rows = []
    for key, values in new.items():
        if key not in old:
            continue
        for label, value in values.items():
            previous = old[key][label]
            if previous != value:
                field = label if workflow else f"{key[1]} · {label}"
                rows.append([field, previous, value])
    return title, rows


def review(root, db):
    if not root or not (Path(root) / BASE).is_dir():
        return []
    objects, sources = set(), []
    for folder in ('workflows', 'templates'):
        history = git(root, 'log', '-3', '--format=%H %cs', '--no-renames', '--no-abbrev',
                      '--diff-filter=M', '--raw', '--', BASE + folder).decode()
        for line in history.splitlines():
            if not line:
                continue
            if not line.startswith(':'):
                commit, day = line.split()
                continue
            info, name = line.split('\t', 1)
            if not re.fullmatch(r'sampleuat-config/snapshot/(workflows/[\da-f-]+|templates/[\w-]+/\d+)\.json', name):
                continue
            before, after = info.split()[2:4]
            objects.update((before, after))
            sources.append((commit[:9], day, name, before, after, folder == 'workflows'))
    if not sources:
        return []
    output = git(root, 'cat-file', '--batch', data=('\n'.join(objects)+'\n').encode())
    pos, blobs = 0, {}
    while pos < len(output):
        end = output.index(b'\n', pos)
        oid, kind, size = output[pos:end].decode().split()
        pos = end + 1
        blobs[oid] = output[pos:pos+int(size)]
        pos += int(size) + 1
    links = defaultdict(list)
    with closing(connect(db)) as con:
        for ident, title, cp, evidence in con.execute(
                "SELECT id,title,checkpoint,evidence FROM items WHERE checkpoint LIKE '%sampleuat-config%' OR evidence LIKE '%sampleuat-config%'"):
            refs = set(re.findall(r'sampleuat-config/snapshot/[\w./-]+\.json', (cp or '') + (evidence or '')))
            for ref in refs:
                links[ref].append({'id': ident, 'title': title})
    groups = []
    for commit, day, name, before, after, workflow in sources:
        title, rows = changes(blobs[before], blobs[after], workflow)
        if rows:
            groups.append({'commit': commit, 'date': day, 'object': title, 'file': name,
                           'kind': '审批流' if workflow else '模板', 'rows': rows, 'links': links[name]})
    return sorted(groups, key=lambda g:g['date'], reverse=True)


def improvements():
    root = Path(__file__).resolve().parent.parent
    if not (root / '.git').exists():
        return []
    lines = git(root, 'log', '--no-merges', '-100', '--format=%h%x09%ct%x09%s',
                '--', 'runtime', 'evaluation').decode('utf-8').splitlines()
    entries = []
    per_day = defaultdict(int)
    for line in lines:
        commit, stamp, subject = line.split('\t', 2)
        day = datetime.fromtimestamp(int(stamp), HKT).date()
        # Sample across dates so a busy release day cannot hide every mature window.
        if per_day[day] < 3:
            entries.append({'commit': commit, 'date': day.isoformat(), 'title': subject})
            per_day[day] += 1
    return entries
