"""Harness-neutral file tickets backed by a dedicated instance of the task runtime."""
import base64
from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time

from providers import _usage
from runtime import Store, TaskError, packed, text
from task_efficiency import HKT, build_report


MAX_FILE = 8 * 1024 * 1024


class SharedStore(Store):
    def __init__(self, db):
        path = Path(db).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Mark before initializing Store, so pointing this service at an existing
        # task database fails before Store can alter any of its tables.
        with closing(sqlite3.connect(path, isolation_level=None)) as con:
            con.execute('BEGIN IMMEDIATE')
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and 'shared_operations_v1' not in tables:
                raise TaskError('Use a dedicated shared-ticket database')
            con.execute('''CREATE TABLE IF NOT EXISTS shared_operations_v1 (
                id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL)''')
            con.commit()
        self._request = threading.local()
        super().__init__(path)
        with self.tx() as con:
            con.execute('''CREATE TABLE IF NOT EXISTS shared_tickets (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id), item_id TEXT UNIQUE REFERENCES items(id),
                creator TEXT NOT NULL, filename TEXT NOT NULL, required_host TEXT,
                sequence INTEGER NOT NULL DEFAULT 0, sha256 TEXT, size INTEGER)''')

    @contextmanager
    def tx(self):
        # A mutation and its receipt share the existing Store transaction, including
        # nested claim, evidence and provider calls. Other request threads use their own.
        active = getattr(self._request, 'connection', None)
        if active is not None:
            yield active
        else:
            with super().tx() as con:
                self._request.connection = con
                try:
                    yield con
                finally:
                    del self._request.connection

    def mutate(self, operation_id, action, args):
        operation_id = text(operation_id, 'operation_id')
        actions = {'create': self._create, 'claim': self._claim, 'checkpoint': self._checkpoint,
                   'deliver': self._deliver, 'uncertain': self._uncertain}
        if action not in actions or not isinstance(args, dict):
            raise TaskError('Unknown shared ticket action or invalid arguments')
        digest = hashlib.sha256(packed([action, args]).encode()).hexdigest()
        with self.tx() as con:
            row = con.execute('SELECT digest,result FROM shared_operations_v1 WHERE id=?', (operation_id,)).fetchone()
            if row:
                if row['digest'] != digest:
                    raise TaskError('Operation ID already used for a different request')
                return json.loads(row['result'])
            result = actions[action](con, **args)
            con.execute('INSERT INTO shared_operations_v1 VALUES(?,?,?)', (operation_id, digest, packed(result)))
            return result

    def _create(self, con, title, goal, filename, host_id, expected_sha256=None, acceptance=None,
                required_host=None, project_tag='Shared tickets'):
        filename = text(filename, 'filename')
        if filename in ('.', '..') or re.search(r'[\\/:*?"<>|\x00-\x1f]', filename):
            raise TaskError('filename must be a single portable file name')
        if (acceptance is None) == (expected_sha256 is None):
            raise TaskError('Supply expected_sha256 or one acceptance validator')
        spec = acceptance if acceptance is not None else {'type': 'file_sha256', 'expected': expected_sha256}
        if not isinstance(spec, dict) or spec.get('type') not in ('file_sha256', 'json_file', 'xlsx_range'):
            raise TaskError('Unsupported file acceptance validator')
        host_id = text(host_id, 'host_id')
        if required_host is not None:
            required_host = text(required_host, 'required_host')
        task_id = self._create_task_locked(con, title, goal, project_tag)
        path = Path(self._ensure_output_folder(con, task_id)) / filename
        item = self._add_item_locked(con, task_id, 'delivery', title, validator={**spec, 'path': str(path)})
        con.execute('INSERT INTO shared_tickets(task_id,item_id,creator,filename,required_host) VALUES(?,?,?,?,?)',
                    (task_id, item['id'], host_id, filename, required_host))
        return {'task_id': task_id, 'item_id': item['id']}

    @staticmethod
    def _ticket(con, task_id):
        row = con.execute('SELECT * FROM shared_tickets WHERE task_id=?', (task_id,)).fetchone()
        if row is None:
            raise TaskError('Unknown shared ticket')
        return row

    def _claim(self, con, task_id, worker, host_id, harness, lease_seconds=300):
        ticket = self._ticket(con, task_id)
        host_id, harness = text(host_id, 'host_id'), text(harness, 'harness')
        if ticket['required_host'] and ticket['required_host'] != host_id:
            return None
        item = self.claim(task_id, worker, lease_seconds=lease_seconds, item_key='delivery')
        if item is None:
            return None
        token = item['claim_token']
        attempt = self.attempt_start(item['id'], token, harness)
        self.attempt_event(attempt['id'], {'host_id': host_id})
        goal = self.row(con, 'tasks', task_id)['goal']
        return {'task_id': task_id, 'item_id': item['id'], 'claim_token': token, 'attempt_id': attempt['id'],
                'goal': goal, 'filename': ticket['filename'], 'lease_until': item['lease_until'],
                'sequence': ticket['sequence'], 'checkpoint': item['checkpoint']}

    def _checkpoint(self, con, item_id, claim_token, sequence, checkpoint, lease_seconds=300):
        item = self.owned(con, item_id, claim_token)
        ticket = self._ticket(con, item['task_id'])
        if type(sequence) is not int or sequence != ticket['sequence'] + 1:
            raise TaskError('Checkpoint sequence must immediately follow the stored sequence')
        row = self.checkpoint(item_id, claim_token, checkpoint, lease_seconds)
        con.execute('UPDATE shared_tickets SET sequence=? WHERE item_id=?', (sequence, item_id))
        return {'sequence': sequence, 'lease_until': row['lease_until']}

    @staticmethod
    def _attempt_id(con, item_id, claim_token):
        return con.execute('SELECT id FROM attempts WHERE item_id=? AND claim_token=?',
                           (item_id, claim_token)).fetchone()[0]

    def _uncertain(self, con, item_id, claim_token, note, session_id=None, usage=None):
        self.owned(con, item_id, claim_token)
        attempt = self._attempt_id(con, item_id, claim_token)
        self.abandon(item_id, claim_token, note)
        self.attempt_finish(attempt, 'unknown', {'provider_session_id': session_id, 'note': note}, _usage(usage))
        return {'item_id': item_id, 'state': 'needs_verification'}

    def stage_file(self, item_id, data):
        if len(data) > MAX_FILE:
            raise TaskError('File exceeds 8 MiB')
        spec = self._configured_validator(item_id)
        path = Path(spec['path'])
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        try:
            checks = self._check_validator({**spec, 'path': str(temporary)})
            if not all(check['passed'] for check in checks):
                raise TaskError('Uploaded file failed the ticket acceptance check')
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return path, hashlib.sha256(data).hexdigest()

    def _deliver(self, con, item_id, claim_token, content_b64, session_id=None, usage=None):
        item = self.owned(con, item_id, claim_token)
        ticket = self._ticket(con, item['task_id'])
        try:
            data = base64.b64decode(content_b64, validate=True)
        except (ValueError, TypeError) as error:
            raise TaskError('Invalid base64 file data') from error
        attempt = self._attempt_id(con, item_id, claim_token)
        usage = _usage(usage)
        if session_id is not None:
            self.bind_session(item_id, claim_token, session_id)
        path, digest = self.stage_file(item_id, data)
        self.complete(item_id, claim_token, {'summary': 'Uploaded file verified', 'source': str(path),
                                            'expected': digest, 'observed': digest})
        self.attempt_finish(attempt, 'done', {'provider_session_id': session_id}, usage)
        con.execute('UPDATE shared_tickets SET sha256=?,size=? WHERE item_id=?', (digest, len(data), item_id))
        return {'item_id': item_id, 'state': 'completed', 'sha256': digest, 'name': ticket['filename']}

    def tickets(self):
        with self.tx() as con:
            self.recover_locked(con)
            return [dict(row) for row in con.execute('''SELECT t.id AS task_id,t.title,s.creator,
                s.required_host,i.state FROM shared_tickets s JOIN tasks t ON t.id=s.task_id
                JOIN items i ON i.id=s.item_id ORDER BY t.created DESC''')]

    def view(self, task_id):
        with self.read_snapshot() as con:
            ticket = self._ticket(con, task_id)
            task = self._task_snapshot(con, task_id)
            item = task['items'][0]
            state = item["state"]
            if state == "running" and item["lease_until"] <= time.time():
                # Read-only view: expired effects are unknown, never active or
                # retryable. The next actual claim reconciles this under lock.
                state = "needs_verification"
            attempts = []
            for entry in self.list_attempts(task_id):
                attempts.append({**{k: entry[k] for k in ('id','provider','provider_session_id','started','finished',
                                                          'duration','status','usage')},
                                 'host_id': entry['detail'].get('host_id')})
            artifact = None
            if ticket['sha256']:
                artifact = {'name': ticket['filename'], 'sha256': ticket['sha256'], 'size': ticket['size'],
                            'url': f'/tickets/{task_id}/artifact'}
            return {'task_id': task_id, 'item_id': item['id'], 'title': task['title'], 'goal': task['goal'],
                    'creator': ticket['creator'], 'required_host': ticket['required_host'], 'state': state,
                    'sequence': ticket['sequence'], 'checkpoint': item['checkpoint'], 'attempts': attempts,
                    'evidence': item['evidence'], 'artifact': artifact, 'eval_url': f'/tickets/{task_id}/eval'}

    def artifact(self, task_id):
        view = self.view(task_id)
        if view['artifact'] is None:
            raise TaskError('No accepted file is available')
        data = Path(self._configured_validator(view['item_id'])['path']).read_bytes()
        if hashlib.sha256(data).hexdigest() != view['artifact']['sha256']:
            raise TaskError('Stored artifact differs from accepted bytes')
        return view['artifact']['name'], data

    def evaluation(self, task_id):
        view = self.view(task_id)
        with self.tx() as con:
            finished = con.execute("SELECT max(at) FROM events WHERE item_id=? AND action='completed'",
                                   (view['item_id'],)).fetchone()[0]
        day = datetime.fromtimestamp(finished, HKT) if finished else datetime.now(HKT)
        report = build_report(self.db, day.date().isoformat())
        item = next((i for i in report['items'] if i['item_id'] == view['item_id']), None)
        return {'task_id': task_id, 'date_hkt': report['date'], 'item': item, 'attempts': view['attempts']}
