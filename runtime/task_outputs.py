"""A durable output location agreed before a task starts."""
from dataclasses import dataclass
from pathlib import Path
import json
import re
import time
import uuid


SCHEMA = '''
CREATE TABLE IF NOT EXISTS task_output_folders (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), path TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS task_output_history (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), record TEXT NOT NULL, reviewed_at REAL NOT NULL);
'''

OUTPUT_INSTRUCTIONS = ('Save newly generated deliverable files in output_folder and retain that folder. '
    'Record their actual paths in checkpoint.deliveries. Existing project source files may be edited in place; '
    'links and environment-only results need no artificial file. Do not silently change the agreed folder.')


def output_folder(con, task_id):
    row = con.execute('SELECT path FROM task_output_folders WHERE task_id=?', (task_id,)).fetchone()
    return row['path'] if row else None


@dataclass(frozen=True)
class PreparedClaimOutput:
    """Trusted local preflight input; never deserialize from an IPC request."""
    db: str
    task_id: str
    expected_path: str | None
    path: str


def output_history(con, task_id):
    row = con.execute('SELECT record,reviewed_at FROM task_output_history WHERE task_id=?', (task_id,)).fetchone()
    if not row:
        return None
    result = json.loads(row['record'])
    result['reviewed_at'] = row['reviewed_at']
    for entry in result['directories']:
        entry['available'] = Path(entry['path']).is_dir()
    result['needs_attention'] = result['status'] != 'linked' or any(not d['available'] for d in result['directories'])
    return result


def _normalize(value):
    return re.sub(r'/+', '/', value.replace('\\', '/')).casefold()


def _source_value(con, task_id, proof):
    from runtime import TaskError, text
    source = text(proof.get('source'), 'source')
    parts = source.split(':')
    allowed = {'tasks': ('goal',), 'items': ('checkpoint', 'evidence', 'payload'), 'events': ('data',)}
    if len(parts) != 3 or parts[0] not in allowed or parts[2] not in allowed[parts[0]]:
        raise TaskError('Use an existing task, item or event evidence locator')
    table, ident, column = parts
    key = 'seq' if table == 'events' else 'id'
    owner = 'id' if table == 'tasks' else 'task_id'
    row = con.execute(f'SELECT {column} AS value FROM {table} WHERE {key}=? AND {owner}=?', (ident, task_id)).fetchone()
    if not row:
        raise TaskError('Output evidence does not belong to this task')
    value = row['value'] if table == 'tasks' else json.loads(row['value'] or '{}')
    pointer = proof.get('pointer', '')
    if not isinstance(pointer, str) or pointer and not pointer.startswith('/'):
        raise TaskError('Evidence pointer must be a JSON pointer')
    try:
        for part in pointer.split('/')[1:] if pointer else []:
            part = part.replace('~1', '/').replace('~0', '~')
            value = value[int(part)] if isinstance(value, list) else value[part]
    except (KeyError, IndexError, ValueError, TypeError):
        raise TaskError('Output evidence pointer was not found')
    if not isinstance(value, str):
        raise TaskError('Output evidence must point to a recorded path string')
    return value


class OutputMixin:
    def prepare_claim_output(self, task_id):
        """Create a known task folder before, never inside, the owner queue."""
        from runtime import TaskError
        try:
            if str(uuid.UUID(task_id)) != task_id:
                raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise TaskError('Expected a canonical existing task ID') from exc
        with self.read_snapshot() as con:
            self.row(con, 'tasks', task_id)
            current = output_folder(con, task_id)
        candidate = current if current is not None else str((Path(self.db).parent / 'outputs' / task_id).resolve())
        Path(candidate).mkdir(parents=True, exist_ok=True)
        return PreparedClaimOutput(self.db,task_id,current,candidate)

    def _commit_prepared_claim_output_locked(self, con, task_id, prepared):
        from runtime import TaskError
        if (not isinstance(prepared,PreparedClaimOutput) or (prepared.db,prepared.task_id) != (self.db,task_id)
                or output_folder(con,task_id) != prepared.expected_path):
            raise TaskError('output_folder_binding_changed: prepare the current task folder before claiming')
        if prepared.expected_path is None:
            con.execute('INSERT INTO task_output_folders VALUES(?,?,?)', (task_id,prepared.path,time.time()))
        return prepared.path
    def record_output_history(self, task_id, directories, unresolved=None, note='', primary_path=None):
        """Associate observed old output locations without replaying any task work."""
        from runtime import TaskError, text
        unresolved = [] if unresolved is None else unresolved
        if not isinstance(directories, list) or not isinstance(unresolved, list):
            raise TaskError('directories and unresolved must be lists')
        if not isinstance(note, str):
            raise TaskError('note must be text')
        linked, seen = [], set()
        with self.tx() as con:
            self.row(con, 'tasks', task_id)
            for entry in directories:
                if not isinstance(entry, dict):
                    raise TaskError('Each historical directory must be an object')
                folder = Path(text(entry.get('path'), 'directory path')).expanduser()
                if not folder.is_absolute() or not folder.is_dir():
                    raise TaskError('Historical output directory must already exist')
                folder = folder.resolve()
                proofs = entry.get('sources')
                role = entry.get('role', 'deliverable')
                if role not in ('deliverable', 'evidence') or not isinstance(proofs, list) or not proofs:
                    raise TaskError('Historical directories require a role and recorded evidence')
                saved = []
                for proof in proofs:
                    if not isinstance(proof, dict):
                        raise TaskError('Each historical evidence locator must be an object')
                    value = _source_value(con, task_id, proof)
                    recorded = text(proof.get('recorded_path'), 'recorded_path')
                    if _normalize(recorded) not in _normalize(value):
                        raise TaskError('Historical path is absent from its recorded evidence')
                    original = Path(recorded).expanduser()
                    base = proof.get('base_dir')
                    if not original.is_absolute():
                        if not base or not Path(base).is_absolute():
                            raise TaskError('Relative evidence requires an explicit absolute base_dir')
                        original = Path(base) / original
                    actual = Path(text(proof.get('resolved_path'), 'resolved_path')).expanduser()
                    if not actual.is_absolute() or original.resolve() != actual.resolve() or not actual.exists():
                        raise TaskError('Historical output evidence must resolve to an existing file or directory')
                    if not actual.resolve().is_relative_to(folder):
                        raise TaskError('Historical evidence is outside the linked directory')
                    saved.append({**proof, 'resolved_path': str(actual.resolve())})
                if str(folder) not in seen:
                    linked.append({'path': str(folder), 'role': role, 'sources': saved})
                    seen.add(str(folder))
            missing = unresolved or []
            if any(not isinstance(v, dict) or not isinstance(v.get('reason'), str) or not v['reason'].strip() for v in missing):
                raise TaskError('Unresolved paths require a readable reason')
            record = {'status': 'partial' if linked and missing else 'linked' if linked else 'missing',
                      'directories': linked, 'unresolved': missing, 'note': note.strip()}
            packed = json.dumps(record, ensure_ascii=False, sort_keys=True)
            old = con.execute('SELECT record FROM task_output_history WHERE task_id=?', (task_id,)).fetchone()
            current = output_folder(con, task_id)
            if primary_path is not None:
                requested = str(Path(primary_path).expanduser().resolve())
                if requested not in seen:
                    raise TaskError('Primary output folder must be one of the evidenced directories')
                if current is not None and Path(current).resolve() != Path(requested):
                    raise TaskError('An existing fixed output folder cannot be replaced by historical backfill')
                if current is None:
                    con.execute('INSERT INTO task_output_folders VALUES(?,?,?)', (task_id, requested, time.time()))
            if not old or old['record'] != packed:
                con.execute('INSERT INTO task_output_history VALUES(?,?,?) ON CONFLICT(task_id) DO UPDATE '
                            'SET record=excluded.record,reviewed_at=excluded.reviewed_at', (task_id, packed, time.time()))
                self.event(con, task_id, None, 'output_history_recorded', record)
            return {'task_id': task_id, 'output_folder': output_folder(con, task_id),
                    'output_history': output_history(con, task_id), 'changed': not old or old['record'] != packed}

    def _ensure_output_folder(self, con, task_id):
        value = output_folder(con, task_id)
        if value is None:
            value = str((Path(self.db).parent / 'outputs' / task_id).resolve())
            Path(value).mkdir(parents=True, exist_ok=True)
            con.execute('INSERT INTO task_output_folders VALUES(?,?,?)', (task_id, value, time.time()))
        else:
            Path(value).mkdir(parents=True, exist_ok=True)
        return value

    def set_output_folder(self, task_id, path):
        from runtime import TaskError, text
        folder = Path(text(path, 'path')).expanduser()
        if not folder.is_absolute():
            raise TaskError('Output folder must be an absolute path')
        value = str(folder.resolve())
        with self.tx() as con:
            self.row(con, 'tasks', task_id)
            current = output_folder(con, task_id)
            started = con.execute("SELECT 1 FROM items WHERE task_id=? AND attempt>0", (task_id,)).fetchone()
            if current is not None and current != value and started:
                raise TaskError('Output folder is fixed after the first claim; keep the recorded folder')
            folder.mkdir(parents=True, exist_ok=True)
            if current != value:
                con.execute('INSERT INTO task_output_folders VALUES(?,?,?) ON CONFLICT(task_id) '
                            'DO UPDATE SET path=excluded.path', (task_id, value, time.time()))
                self.event(con, task_id, None, 'output_folder_set', {'path': value})
        return {'task_id': task_id, 'output_folder': value}

    @staticmethod
    def _require_output_deliveries(con, item, evidence):
        from runtime import TaskError
        folder = output_folder(con, item['task_id'])
        import json
        checkpoint = json.loads(item['checkpoint']) if isinstance(item['checkpoint'], str) else item['checkpoint']
        entries = []
        for values in ((checkpoint or {}).get('deliveries', []), evidence.get('deliveries', [])):
            if not isinstance(values, list):
                raise TaskError('Deliveries must be a list of actual files or links')
            entries.extend(values)
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get('path'):
                continue
            if not folder:
                raise TaskError('Assign an output folder before delivering files')
            path = Path(entry['path']).expanduser()
            # A relative deliverable path is relative to the agreed output folder.
            path = path if path.is_absolute() else Path(folder) / path
            if not path.resolve().is_relative_to(Path(folder).resolve()) or not path.is_file():
                raise TaskError('Deliverable files must exist in the agreed output folder: ' + folder)


ACTIONS = {'set_output_folder': ('Set the task output directory before the first claim; retain it for later review.',
                               {'task_id': 'string', 'path': 'string'}, ['task_id', 'path']),
           'record_output_history': ('Link existing historical output directories from recorded evidence, or mark missing paths.',
               {'task_id': 'string', 'directories': 'array', 'unresolved': 'array', 'note': 'string', 'primary_path': 'string'},
               ['task_id', 'directories'])}
