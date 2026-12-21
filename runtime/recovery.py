"""Inspect durable outcomes and verify business effects without replaying providers."""
import hashlib
import json
import provider_capacity
from executor_exit_witness import local_exit_witness
import math
import time
import uuid
from pathlib import Path
from urllib.parse import quote
from xlsx_range import check_range, normalize_range, retry_hold


def same_original_item(con, item_id, other_item_id):
    if not item_id or not other_item_id:
        return False
    return item_id == other_item_id or con.execute('''SELECT 1 FROM item_versions mine
        JOIN plan_members prior ON prior.task_id=mine.task_id AND prior.logical_key=mine.logical_key
        WHERE mine.item_id=? AND prior.item_id=? LIMIT 1''',
        (item_id, other_item_id)).fetchone() is not None


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def bad(message):
    from runtime import TaskError
    raise TaskError(message)


def required(value, name):
    if not isinstance(value, str) or not value.strip():
        bad(f'{name} must be nonempty text')
    return value.strip()


def reject_nonfinite(value):
    raise ValueError(f'Non-finite JSON constant: {value}')


def finite_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f'JSON number overflow: {value}')
    return parsed


SCHEMA = '''
CREATE TABLE IF NOT EXISTS item_validators (
 item_id TEXT PRIMARY KEY REFERENCES items(id), validator TEXT NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS item_resources (
 item_id TEXT NOT NULL REFERENCES items(id), resource TEXT NOT NULL, PRIMARY KEY(item_id,resource));
CREATE INDEX IF NOT EXISTS resources_by_key ON item_resources(resource,item_id);
CREATE TABLE IF NOT EXISTS item_recovery (
 item_id TEXT PRIMARY KEY REFERENCES items(id), max_retries INTEGER NOT NULL DEFAULT 2,
 backoff_seconds REAL NOT NULL DEFAULT 30, recovery_count INTEGER NOT NULL DEFAULT 0,
 next_retry_at REAL, next_check_at REAL);
CREATE TABLE IF NOT EXISTS recovery_receipts (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), item_id TEXT NOT NULL REFERENCES items(id),
 request_id TEXT, outcome TEXT NOT NULL, facts TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS recovery_by_item ON recovery_receipts(item_id,at);
'''


class RecoveryMixin:
    @staticmethod
    def _validator_spec(validator):
        if not isinstance(validator, dict):
            bad('validator must be an object')
        if 'validators' in validator:
            children = validator['validators']
            if not isinstance(children, list) or not children:
                bad('validators must be a nonempty array')
            return {'validators': [RecoveryMixin._validator_spec(child) for child in children]}
        kind = validator.get('type')
        if kind not in ('file_sha256', 'json_file', 'xlsx_range'):
            bad('validator.type must be file_sha256, json_file or xlsx_range')
        path = str(Path(required(validator.get('path'), 'validator.path')).expanduser().resolve())
        if kind == 'xlsx_range':
            try:
                return {'type': kind, 'path': path, **normalize_range(validator)}
            except ValueError as error:
                bad(str(error))
        if kind == 'file_sha256':
            expected = validator.get('expected', validator.get('expected_sha256', validator.get('sha256')))
            if not isinstance(expected, str) or len(expected) != 64 or any(c not in '0123456789abcdefABCDEF' for c in expected):
                bad('file_sha256 expected must be a 64-character SHA-256 hex digest')
            return {'type': kind, 'path': path, 'expected': expected.lower()}
        if 'expected' not in validator:
            bad('json_file requires an expected JSON value')
        try:
            pack(validator['expected'])
        except (TypeError, ValueError):
            bad('validator.expected must be finite JSON data')
        selector = validator.get('json_path', validator.get('dot_path', ''))
        if not isinstance(selector, str):
            bad('validator.json_path must be a dot path string')
        if selector.startswith('$.'):
            selector = selector[2:]
        if selector == '$':
            selector = ''
        if selector and any(not part for part in selector.split('.')):
            bad('validator.json_path must not contain empty components')
        return {'type': kind, 'path': path, 'expected': validator['expected'], 'json_path': selector}

    def _set_validator_locked(self, con, item_id, validator):
        item = self.row(con, 'items', item_id)
        spec = self._validator_spec(validator)
        encoded = pack(spec)
        old = con.execute('SELECT validator FROM item_validators WHERE item_id=?', (item_id,)).fetchone()
        if old and old['validator'] != encoded and item['state'] in ('running', 'needs_verification', 'completed'):
            bad('An active or completed item keeps its validator; create a new item version')
        if not old or old['validator'] != encoded:
            con.execute('''INSERT INTO item_validators VALUES(?,?,?) ON CONFLICT(item_id)
                DO UPDATE SET validator=excluded.validator,updated=excluded.updated''', (item_id, encoded, time.time()))
            self.event(con, item['task_id'], item_id, 'validator_configured', spec)
        return {'item_id': item_id, 'validator': spec}

    def set_validator(self, item_id, validator):
        with self.tx() as con:
            return self._set_validator_locked(con, item_id, validator)

    def _set_resources_locked(self, con, item_id, resources):
        item = self.row(con, 'items', item_id)
        if not isinstance(resources, list):
            bad('resources must be an array of nonempty resource keys')
        requested = {required(resource, 'resource') for resource in resources}
        existing = {r['resource'] for r in con.execute('SELECT resource FROM item_resources WHERE item_id=?', (item_id,))}
        requested |= {resource for resource in existing if resource.startswith('logical-step:')}
        if requested != existing:
            if item['state'] in ('running', 'needs_verification', 'investigating'):
                bad('Resources cannot change while work is running or its effects are unknown')
            con.execute('DELETE FROM item_resources WHERE item_id=?', (item_id,))
            con.executemany('INSERT INTO item_resources VALUES(?,?)', [(item_id, value) for value in sorted(requested)])
            self.event(con, item['task_id'], item_id, 'resources_configured', {'resources': sorted(requested)})
        return {'item_id': item_id, 'resources': sorted(requested)}

    def set_resources(self, item_id, resources):
        with self.tx() as con:
            return self._set_resources_locked(con, item_id, resources)

    @staticmethod
    def _original_step_available(con, item_id):
        """Fence canonical plan revisions and a live run of this exact original."""
        if con.execute('''SELECT 1 FROM conductor_direct_runs
                          WHERE item_id=? AND invoked=1 AND terminal=0 LIMIT 1''',
                       (item_id,)).fetchone():
            return False
        return con.execute('''SELECT 1 FROM item_versions mine
            JOIN plan_members prior ON prior.task_id=mine.task_id
                AND prior.logical_key=mine.logical_key AND prior.item_id!=mine.item_id
            JOIN items i ON i.id=prior.item_id
            WHERE mine.item_id=? AND (i.state IN ('running','needs_verification','investigating')
                 OR EXISTS(SELECT 1 FROM conductor_direct_runs d WHERE d.item_id=prior.item_id
                           AND d.invoked=1 AND d.terminal=0))
            LIMIT 1''', (item_id,)).fetchone() is None

    _resources_available = _original_step_available  # Legacy introspection API.

    @staticmethod
    def _recovery_ready(con, item_id):
        row = con.execute('SELECT next_retry_at FROM item_recovery WHERE item_id=?', (item_id,)).fetchone()
        return not row or row['next_retry_at'] is None or row['next_retry_at'] <= time.time()

    @staticmethod
    def _reserve_recovery_backoff(con, item_id):
        """Consume one bounded retry in the transaction that schedules it."""
        con.execute('INSERT OR IGNORE INTO item_recovery(item_id) VALUES(?)', (item_id,))
        policy = con.execute('SELECT * FROM item_recovery WHERE item_id=?', (item_id,)).fetchone()
        count = policy['recovery_count']
        if count >= policy['max_retries']:
            return None
        retry_at = time.time() + policy['backoff_seconds'] * (2 ** count)
        con.execute('UPDATE item_recovery SET recovery_count=?,next_retry_at=? WHERE item_id=?',
                    (count + 1, retry_at, item_id))
        return {'recovery_count': count + 1, 'next_retry_at': retry_at}

    def set_recovery_policy(self, item_id, max_retries=2, backoff_seconds=30):
        if type(max_retries) is not int or not 0 <= max_retries <= 20:
            bad('max_retries must be an integer from 0 to 20')
        if type(backoff_seconds) not in (int, float) or not math.isfinite(backoff_seconds) or backoff_seconds < 0:
            bad('backoff_seconds must be a finite number >= 0')
        with self.tx() as con:
            item = self.row(con, 'items', item_id)
            con.execute('''INSERT INTO item_recovery(item_id,max_retries,backoff_seconds) VALUES(?,?,?)
                ON CONFLICT(item_id) DO UPDATE SET max_retries=excluded.max_retries,
                backoff_seconds=excluded.backoff_seconds''', (item_id, max_retries, backoff_seconds))
            self.event(con, item['task_id'], item_id, 'recovery_configured',
                       {'max_retries': max_retries, 'backoff_seconds': backoff_seconds})
            return dict(con.execute('SELECT * FROM item_recovery WHERE item_id=?', (item_id,)).fetchone())

    @staticmethod
    def _read_artifact(path):
        try:
            value = json.loads(path.read_text(encoding='utf-8-sig'), parse_constant=reject_nonfinite, parse_float=finite_float)
            if not isinstance(value, dict):
                return None, 'Artifact must contain one JSON object'
            return value, None
        except (OSError, ValueError, UnicodeError) as error:
            return None, f'{type(error).__name__}: {error}'

    @staticmethod
    def _valid_result(result):
        if not isinstance(result, dict) or result.get('decision') not in ('continue', 'wait', 'blocked', 'investigating', 'done'):
            return False
        if result.get('receipt_issue'):
            # A partial return is retained for review, never replayed or
            # restored as a validated blocked/investigating/done result.
            return False
        if not isinstance(result.get('checkpoint'), dict):
            return False
        if result.get('evidence') is not None and not isinstance(result['evidence'], dict):
            return False
        if result.get('note') is not None and not isinstance(result['note'], str):
            return False
        for key in ('bridge_url', 'memory_run_id', 'provider_session_id'):
            value = result.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                return False
        wake = result.get('wake_at')
        if wake is not None and (type(wake) not in (int, float) or not math.isfinite(wake) or wake < 0):
            return False
        wait_for = result.get('wait_for')
        if wait_for is not None and (not isinstance(wait_for, str) or not wait_for.strip()):
            return False
        if result['decision'] == 'wait' and wake is None and not wait_for:
            return False
        if bool(result.get('bridge_url')) != bool(result.get('memory_run_id')):
            return False
        if result['decision'] == 'done' and result.get('evidence') is None and not result.get('memory_run_id'):
            return False
        if result.get('failure_receipt') is not None:
            from exploration import validate_failure_receipt
            try:
                validated = validate_failure_receipt(result['failure_receipt'])
            except ValueError:
                return False
            if result['decision'] == 'blocked' and (validated['continuable'] or validated['failure_level'] == 'path_failure'):
                return False
        elif result['decision'] in ('blocked', 'investigating'):
            return False
        if result.get('usage') is not None and not isinstance(result['usage'], dict):
            return False
        try:
            pack(result)
        except (TypeError, ValueError):
            return False
        return True

    @staticmethod
    def _returned_yoncode_index(attempt, candidate):
        """An exact review locator, never a decision or invocation witness."""
        keys = {'schema', 'request_id', 'item_id', 'generation', 'provider_session_id',
                'returned_at', 'validation', 'receipt_sha256', 'deliveries', 'observation_only'}
        if (not isinstance(candidate, dict) or set(candidate) != keys
                or candidate['schema'] != 'hewitt.yoncode-return-index.v1'
                or candidate['request_id'] != attempt['id'] or candidate['item_id'] != attempt['item_id']
                or type(candidate['generation']) is not int or candidate['generation'] != attempt['generation']
                or candidate['observation_only'] is not True
                or candidate['validation'] not in ('valid', 'rejected')):
            return None
        digest, entries = candidate['receipt_sha256'], candidate['deliveries']
        sid, returned = candidate['provider_session_id'], candidate['returned_at']
        if (not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest)
                or type(returned) not in (int, float) or not (0 < returned < 1e11)
                or not isinstance(entries, list) or len(entries) > 10000):
            return None
        try:
            if sid is not None and str(uuid.UUID(sid)) != sid:
                return None
        except (ValueError, TypeError, AttributeError):
            return None
        if attempt.get('provider_session_id') is not None and sid != attempt['provider_session_id']:
            return None
        if any(not isinstance(e, dict) or set(e) != {'delivery_index', 'outcome'}
               or type(e['delivery_index']) is not int or not (0 <= e['delivery_index'] <= 10000)
               or e['outcome'] not in ('observed', 'partial', 'blocked', 'failed') for e in entries):
            return None
        if (candidate['validation'] == 'rejected' and entries
                or len({e['delivery_index'] for e in entries}) != len(entries)):
            return None
        return candidate

    def _inspect_attempt_row(self, attempt):
        attempt = dict(attempt)
        detail = json.loads(attempt['detail'])
        directory = detail.get('artifact_dir')
        result = {'request_id': attempt['id'], 'item_id': attempt['item_id'],
            'generation': attempt['generation'], 'provider': attempt['provider'],
            'attempt_status': attempt['status'], 'provider_session_id': attempt.get('provider_session_id'),
            'certainty': 'unknown', 'outcome': 'unknown', 'known': False,
            'execution_terminal': False,
            'provider_called': False, 'remote_polling': False, 'locator': None,
            'run': None, 'result': None, 'errors': []}
        if not isinstance(directory, str) or not directory.strip():
            result['errors'].append('No persisted artifact directory is recorded for this attempt')
            return result
        directory = Path(directory).expanduser().resolve()
        result['locator'] = {name: str(directory / filename) for name, filename in
            (('run', 'run.json'), ('result', 'result.json'), ('stdout', 'stdout.log'), ('stderr', 'stderr.log'))}
        result['locator']['artifact_dir'] = str(directory)
        returned_index = directory / 'returned-receipt.json'
        if attempt['provider'] == 'yoncode' and returned_index.is_file():
            try:
                with returned_index.open('rb') as stream:
                    raw = stream.read(128 * 1024 + 1)
                candidate = json.loads(raw) if len(raw) <= 128 * 1024 else None
            except (OSError, ValueError, RecursionError):
                candidate = None
            index = self._returned_yoncode_index(attempt, candidate)
            if index is not None:
                result['locator']['return_observation'] = str(returned_index)
                result['return_observation'] = index
            else:
                result['errors'].append('Invalid or mismatched YonCode return observation; not used')
        run, run_error = self._read_artifact(directory / 'run.json')
        outcome, outcome_error = self._read_artifact(directory / 'result.json')
        result['run'], result['result'] = run, outcome
        for name, error in (('run.json', run_error), ('result.json', outcome_error)):
            if error:
                result['errors'].append(f'{name}: {error}')
        if not run or run.get('request_id') != attempt['id']:
            result['errors'].append('run.json does not bind these artifacts to this request_id')
            return result
        result['execution_terminal'] = (run.get('status') in ('failed', 'finished')
            and type(run.get('returncode')) is int)
        result['provider_session_id'] = run.get('provider_session_id') or result['provider_session_id']
        if outcome is not None and self._valid_result(outcome):
            result.update(certainty='result', outcome=outcome['decision'], known=True, execution_terminal=True)
            result['provider_session_id'] = outcome.get('provider_session_id') or result['provider_session_id']
        elif outcome is None and run.get('status') == 'not_started' and run.get('process_id') is None:
            result.update(certainty='not_started', outcome='not_started', known=True,
                          retryable=run.get('retryable') is True, execution_terminal=True)
        elif outcome is not None:
            result['errors'].append('result.json is not a valid persisted provider outcome')
        if not result['execution_terminal']:
            from process_identity import process_exited
            pid, pident = run.get('process_id'), run.get('process_identity')
            spid, spident = run.get('spawner_pid'), run.get('spawner_identity')
            if (isinstance(pident, str) and pident and type(pid) is int and process_exited(pident, pid)):
                result['execution_terminal'] = True
                result['local_exit_confirmed'] = True
            elif pid is None and isinstance(spident, str) and spident and type(spid) is int and process_exited(spident, spid):
                result['execution_terminal'] = True
                result['local_exit_confirmed'] = True
        return result


    def release_completed_inherited_capacity(self, *, parent_request_id, children, actor, reason,
                                             reconcile_closed_plan=False):
        """Explicit maintenance entry; uses recorded artifact, never a caller-supplied process receipt."""
        with self.tx() as con:
            attempt=con.execute('SELECT * FROM attempts WHERE id=?',(parent_request_id,)).fetchone()
            if attempt is None:
                return {'released': [], 'reason':'parent_attempt_missing'}
            attempt=dict(attempt)
        try:
            inspection=self._inspect_attempt_row(attempt)
        except (ValueError,TypeError,OSError):
            return {'released': [], 'reason':'parent_terminal_artifact_unreadable'}
        with self.tx() as con:
            return provider_capacity.release_completed_inherited(
                con,attempt,inspection.get('run'),children,actor,reason,self.event,
                reconcile_closed_plan=reconcile_closed_plan)

    def inspect_attempt(self, request_id):
        required(request_id, 'request_id')
        with self.read_snapshot() as con:
            attempt = self.row(con, 'attempts', request_id)
            witness = local_exit_witness(con, attempt)
        inspection = self._inspect_attempt_row(attempt)
        if witness:
            inspection['local_executor_exit'] = witness
        return inspection

    @staticmethod
    def _check_validator(spec):
        if 'validators' in spec:
            checks = []
            for child in spec['validators']:
                checks.extend(RecoveryMixin._check_validator(child))
            return checks
        if spec['type'] == 'xlsx_range':
            return [check_range(spec)]
        check = {'type': spec['type'], 'source': spec['path'], 'expected': spec['expected'], 'passed': False}
        if 'json_path' in spec:
            check['json_path'] = spec['json_path']
        try:
            path = Path(spec['path'])
            if spec['type'] == 'file_sha256':
                digest = hashlib.sha256()
                with path.open('rb') as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(chunk)
                observed = digest.hexdigest()
            else:
                observed = json.loads(path.read_text(encoding='utf-8-sig'), parse_constant=reject_nonfinite, parse_float=finite_float)
                for component in spec.get('json_path', '').split('.') if spec.get('json_path') else []:
                    if isinstance(observed, dict):
                        observed = observed[component]
                    elif isinstance(observed, list) and component.isdecimal():
                        observed = observed[int(component)]
                    else:
                        raise KeyError(f'Cannot select {component!r} from the observed value')
            check['observed'] = observed
            check['passed'] = pack(observed) == pack(spec['expected'])
        except (OSError, ValueError, UnicodeError, KeyError, IndexError, TypeError) as error:
            check['error'] = f'{type(error).__name__}: {error}'
        return [check]

    @staticmethod
    def _check_recorder(bridge_url, memory_run_id):
        check = {'type': 'recorder', 'passed': False, 'memory_run_id': memory_run_id}
        try:
            bridge = required(bridge_url, 'bridge_url').rstrip('/')
            run_id = str(uuid.UUID(memory_run_id))
            check['source'] = f'{bridge}/memory/runs/{quote(run_id)}'
            from runtime import recorder_opener
            with recorder_opener().open(check['source'], timeout=20) as response:
                envelope = json.load(response, parse_constant=reject_nonfinite, parse_float=finite_float)
            run = envelope.get('data') or {}
            feedback = run.get('feedback') or {}
            verification = feedback.get('verification') or {}
            check['observed'] = run
            check['passed'] = (envelope.get('ok') is True and run.get('memoryRunId') == run_id and
                run.get('status') == 'completed' and feedback.get('outcome') == 'succeeded' and
                not run.get('pendingCommands') and run.get('feedbackRequired') is False and
                feedback.get('decision') in ('confirmed', 'learned', 'corrected', 'no-change') and
                bool(verification.get('commandId')) and 'path' in verification and 'equals' in verification and
                verification['commandId'] in feedback.get('evidenceCommandIds', []))
            if not check['passed']:
                check['error'] = 'Recorder run is not a finished, business-verified success'
        except Exception as error:
            check['error'] = f'{type(error).__name__}: {error}'
        return check

    def _configured_validator(self, item_id):
        with self.read_snapshot() as con:
            row = con.execute('SELECT validator FROM item_validators WHERE item_id=?', (item_id,)).fetchone()
        return json.loads(row['validator']) if row else None

    @staticmethod
    def _workbook_retry_checks(spec):
        if not spec:
            return []
        if 'validators' in spec:
            return [check for child in spec['validators'] for check in RecoveryMixin._workbook_retry_checks(child)]
        return [check_range(spec)] if spec['type'] == 'xlsx_range' else []

    def _verify_business(self, item, inspection=None):
        spec = self._configured_validator(item['id'])
        checks = self._check_validator(spec) if spec else []
        recorder = None
        if item['kind'] == 'browser':
            result = (inspection or {}).get('result') if (inspection or {}).get('certainty') == 'result' else {}
            result = result or {}
            checkpoint, payload = item.get('checkpoint') or {}, item.get('payload') or {}
            bridge = result.get('bridge_url') or checkpoint.get('bridge_url') or payload.get('bridge_url')
            run_id = result.get('memory_run_id') or checkpoint.get('memory_run_id')
            if bridge and run_id:
                recorder = self._check_recorder(bridge, run_id)
            else:
                recorder = {'type': 'recorder', 'passed': False, 'error': 'A recorded bridge_url and memory_run_id are required'}
            checks.append(recorder)
        configured = spec is not None or item['kind'] == 'browser'
        verified = configured and bool(checks) and all(check['passed'] for check in checks)
        evidence = {'source': 'independent item validators', 'summary': 'Independent business verification passed',
                    'expected': [check.get('expected') for check in checks],
                    'observed': [check.get('observed') for check in checks], 'checks': checks}
        if recorder and recorder.get('passed'):
            evidence = {'source': recorder['source'], 'summary': 'Recorder business verification passed',
                        'memory_run': recorder['observed'], 'checks': checks}
        return {'configured': configured, 'verified': bool(verified), 'evidence': evidence,
                'note': 'Independent business verification passed' if verified else
                        'Independent business verification has not passed' if configured else 'No independent validator is configured',
                'validator': spec, 'recorder': recorder}

    def verify_item(self, item_id):
        with self.read_snapshot() as con:
            item = self.decode(self.row(con, 'items', item_id))
        return self._verify_business(item)

    def _recovery_receipt(self, con, item, request_id, outcome, facts):
        encoded = pack(facts)
        if outcome == 'pending_verification':
            # Poll time lives in item_recovery. Only a changed observation is
            # new evidence; preserve the original receipt ID and timestamp.
            last = con.execute("""SELECT * FROM recovery_receipts WHERE item_id=?
                ORDER BY rowid DESC LIMIT 1""", (item['id'],)).fetchone()
            if (last and last['request_id'] == request_id and last['outcome'] == outcome
                    and last['facts'] == encoded):
                return {**dict(last), 'facts': facts}
        ident, now = str(uuid.uuid4()), time.time()
        con.execute('INSERT INTO recovery_receipts VALUES(?,?,?,?,?,?,?)',
                    (ident, item['task_id'], item['id'], request_id, outcome, encoded, now))
        self.event(con, item['task_id'], item['id'], 'recovery_observed',
                   {'receipt_id': ident, 'request_id': request_id, 'outcome': outcome})
        return {'id': ident, 'task_id': item['task_id'], 'item_id': item['id'], 'request_id': request_id,
                'outcome': outcome, 'facts': facts, 'at': now}

    def _settle_recovered_attempt(self, con, attempt, outcome, inspection, receipt_id):
        if not attempt:
            return
        detail = {**json.loads(attempt['detail']), 'recovery_receipt_id': receipt_id,
                  'recovered_outcome': outcome, 'provider_session_id': inspection.get('provider_session_id')}
        usage = (inspection.get('result') or {}).get('usage') or json.loads(attempt['usage'])
        if attempt['status'] == 'running':
            self._finish_attempt_locked(con, attempt, outcome, detail, usage, time.time())
        else:
            con.execute('UPDATE attempts SET status=?,detail=?,usage=?,provider_session_id=COALESCE(?,provider_session_id) WHERE id=?',
                        (outcome, pack(detail), pack(usage), inspection.get('provider_session_id'), attempt['id']))

    def _restore_result_locked(self, con, item, attempt, inspection):
        result = inspection['result']
        decision, now = result['decision'], time.time()
        state = {'continue': 'pending', 'wait': 'waiting', 'blocked': 'blocked', 'investigating': 'investigating'}[decision]
        wake_at, wait_for = result.get('wake_at'), result.get('wait_for')
        note = result.get('note') or f'Restored provider {decision}'
        recorded = None
        if result.get('failure_receipt') is not None:
            recorded = self._record_failure_receipt_locked(con, item, result['failure_receipt'])
            if state == 'pending' and recorded['frontier']['stalled']:
                state = 'investigating'
                note = (
                    f'Exploration stalled after {recorded["frontier"]["stall_count"]} consecutive attempts '
                    'without novel hypotheses; entered investigating (待调查) for Harness-triggered reflection.'
                )
            elif state == 'blocked' and recorded['receipt']['failure_level'] == 'path_failure':
                state = 'investigating'
        if decision in ('continue', 'investigating'):
            wake_at, wait_for = None, None
        if self._is_obsolete(con, item['id']):
            state, wake_at, wait_for = 'superseded', None, None
        elif state in ('waiting', 'blocked') and wake_at is not None and wake_at <= now:
            state, wake_at, wait_for = 'pending', None, None
        elif state in ('waiting', 'blocked') and wait_for:
            captured = con.execute('SELECT inbox_cursor FROM claim_inputs WHERE item_id=? AND claim_token=?',
                                   (item['id'], attempt['claim_token'])).fetchone()
            if captured and con.execute('SELECT 1 FROM inbox WHERE task_id=? AND event_type=? AND rowid>?',
                                         (item['task_id'], wait_for, captured['inbox_cursor'])).fetchone():
                state, wake_at, wait_for = 'pending', None, None
        saved_cp = dict(result['checkpoint'])
        if state == 'investigating':
            opened = self._open_investigation_locked(
                con, item, note, latest_receipt=recorded['receipt'] if recorded else None,
                lifecycle_state='investigating',
            )
            saved_cp['reflection_packet'] = opened['reflection_packet']
        con.execute('UPDATE items SET state=?,checkpoint=?,worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?',
                    (state, pack(saved_cp), item['id']))
        con.execute('DELETE FROM item_waits WHERE item_id=?', (item['id'],))
        if state in ('waiting', 'blocked', 'investigating'):
            con.execute('INSERT INTO item_waits VALUES(?,?,?,?)',
                        (item['id'], wake_at, wait_for, note))
        return state

    @staticmethod
    def _held_recovery_request(con, attempt):
        if not attempt or not con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='dsh_recovery_dispatch'").fetchone():
            return None
        row = con.execute("""SELECT * FROM dsh_recovery_dispatch
            WHERE item_id=? AND generation=? AND state='claimed'""",
            (attempt['item_id'], attempt['generation'])).fetchone()
        return dict(row) if row else None

    def _protected_unstarted_recovery(self, attempt, inspection):
        if not attempt:
            return False
        detail = json.loads(attempt['detail'])
        run = inspection.get('run') or {}
        if run.get('status') != 'not_started' and detail.get('status') != 'not_started':
            return False
        with self.read_snapshot() as con:
            recorded = self._held_recovery_request(con, attempt)
        # Missing or corrupt ancestry is still not proof that the older effect
        # never happened. Ordinary never-started attempts have neither marker.
        return bool(recorded or run.get('recovery_request_id') or detail.get('recovery_request_id'))

    def recover_item(self, item_id):
        with self.tx() as con:
            self.recover_locked(con)
            item = self.decode(self.row(con, 'items', item_id))
            if item['state'] != 'needs_verification':
                return {'item': item, 'outcome': 'unchanged', 'provider_called': False, 'receipt': None}
            from business_acceptance import readback_only
            if readback_only(con, item):
                return {'item': item, 'outcome': 'pending_verification', 'provider_called': False, 'receipt': None}
            attempt_row = con.execute('SELECT * FROM attempts WHERE item_id=? AND generation=? ORDER BY started DESC LIMIT 1',
                                      (item_id, item['attempt'])).fetchone()
            attempt = dict(attempt_row) if attempt_row else None
        inspection = self._inspect_attempt_row(attempt) if attempt else {
            'certainty': 'unknown', 'outcome': 'unknown', 'result': None, 'errors': ['No provider attempt recorded for this generation']}
        protected_unstarted = self._protected_unstarted_recovery(attempt, inspection)
        known_nonfinal = inspection['certainty'] == 'result' and inspection['result']['decision'] != 'done'
        verification = None if known_nonfinal or protected_unstarted else self._verify_business(item, inspection)
        facts = {'generation': item['attempt'], 'inspection': inspection, 'verification': verification,
                 'previous_checkpoint': item['checkpoint'], 'previous_evidence': item.get('evidence')}
        with self.tx() as con:
            current = self.row(con, 'items', item_id)
            if current['state'] != 'needs_verification' or current['attempt'] != item['attempt']:
                return {'item': self.decode(current), 'outcome': 'stale_observation', 'provider_called': False, 'receipt': None}
            if attempt and inspection.get('execution_terminal'):
                latest_attempt = con.execute('SELECT * FROM attempts WHERE id=?',(attempt['id'],)).fetchone()
                if latest_attempt and dict(latest_attempt) == attempt:
                    provider_capacity.reconcile_attempt(con,attempt['id'],inspection.get('run') or {})
            if verification:
                validator_row = con.execute('SELECT validator FROM item_validators WHERE item_id=?', (item_id,)).fetchone()
                current_validator = json.loads(validator_row['validator']) if validator_row else None
                if current_validator != verification.get('validator'):
                    return {'item': self.decode(current), 'outcome': 'stale_observation', 'provider_called': False, 'receipt': None}
            # A retired local reservation is not a result. Census and
            # sessionless receipts belong only to _review_execution('verify').
            # Recognize pre-attempt provider prelaunch aborts (zero attempts row, proven never invoked).
            prelaunch_never_invoked = False
            if attempt is None:
                has_bound_slot = con.execute(
                    "SELECT 1 FROM provider_slots WHERE item_id=? AND generation=? AND request_id IS NOT NULL AND state<>'released' LIMIT 1",
                    (item_id, item['attempt']),
                ).fetchone()
                if not has_bound_slot:
                    has_prelaunch_proof = bool(
                        con.execute(
                            "SELECT 1 FROM provider_managed_prelaunch WHERE item_id=? AND generation=? LIMIT 1",
                            (item_id, item['attempt']),
                        ).fetchone()
                        or con.execute(
                            "SELECT 1 FROM provider_slots WHERE item_id=? AND generation=? AND request_id IS NULL "
                            "AND state='released' AND json_extract(terminal_detail,'$.status')='not_started' LIMIT 1",
                            (item_id, item['attempt']),
                        ).fetchone()
                    )
                    if has_prelaunch_proof:
                        prelaunch_never_invoked = True
            # Unknown observations retain the exact operation for verification.
            con.execute('INSERT OR IGNORE INTO item_recovery(item_id) VALUES(?)', (item_id,))
            con.execute('UPDATE item_recovery SET next_check_at=? WHERE item_id=?', (time.time() + 15, item_id))
            outcome = 'pending_verification'
            if prelaunch_never_invoked:
                if self._is_obsolete(con, item_id):
                    con.execute("UPDATE items SET state='superseded',worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?", (item_id,))
                    outcome = 'superseded'
                else:
                    provider_capacity.cancel_unstarted(con, item_id, item['attempt'], item.get('claim_token') or '', 'prelaunch_never_invoked')
                    con.execute("UPDATE items SET state='pending',worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?", (item_id,))
                    outcome = 'requeued_prelaunch_never_invoked'
                con.execute('DELETE FROM item_waits WHERE item_id=?', (item_id,))
            elif protected_unstarted:
                outcome = 'held_recovery_not_started'
                facts['retry_note'] = ('This recovery provider never started; an older business effect remains '
                                       'unknown. Review this exact operation before authorizing another attempt.')
                facts['next_action'] = 'Correct the launch prerequisite, then review resume at this current generation.'
            elif known_nonfinal:
                state = self._restore_result_locked(con, current, attempt, inspection)
                outcome = 'superseded' if state == 'superseded' else 'restored_' + inspection['result']['decision']
            elif verification['verified'] and inspection.get('execution_terminal'):
                recorder = verification.get('recorder')
                can_credit = True
                if recorder:
                    run_id = recorder['observed']['memoryRunId']
                    previous = con.execute('SELECT * FROM runs WHERE run_id=?', (run_id,)).fetchone()
                    if previous and previous['item_id'] != item_id:
                        can_credit = False
                        facts['credit_error'] = 'MemoryRun already credited to another item'
                    elif not previous:
                        bridge = recorder['source'].rsplit('/memory/runs/', 1)[0]
                        con.execute('INSERT INTO runs VALUES(?,?,?,?)', (bridge, run_id, item_id, pack(recorder['observed'])))
                if can_credit:
                    result = inspection.get('result') if inspection['certainty'] == 'result' else None
                    if result:
                        checkpoint = dict(result['checkpoint'])
                        if recorder:
                            checkpoint.update(memory_run_id=recorder['observed']['memoryRunId'],
                                              bridge_url=recorder['source'].rsplit('/memory/runs/', 1)[0])
                        con.execute('UPDATE items SET checkpoint=? WHERE id=?', (pack(checkpoint), item_id))
                    self.completed(con, current, verification['evidence'], effect_verified=True)
                    con.execute('DELETE FROM item_waits WHERE item_id=?', (item_id,))
                    outcome = 'verified_done'
            elif verification['verified']:
                facts['recovery_note'] = 'Business evidence matches, but executor termination is unproven; retain resources until inspection'
            elif inspection['certainty'] == 'not_started':
                if self._is_obsolete(con, item_id):
                    con.execute("UPDATE items SET state='superseded',worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?", (item_id,))
                    outcome = 'superseded'
                elif hold := retry_hold(verification['evidence']['checks']):
                    facts['retry_note'] = hold
                elif not inspection.get('retryable'):
                    facts['retry_note'] = 'The recorded not_started failure is not explicitly retryable'
                    outcome = 'blocked_not_started'
                elif not (retry := self._reserve_recovery_backoff(con, item_id)):
                    facts['retry_note'] = 'Bounded recovery retry limit reached'
                    outcome = 'blocked_not_started'
                else:
                    con.execute("UPDATE items SET state='pending',worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?", (item_id,))
                    facts['retry'] = retry
                    outcome = 'requeued_not_started'
                if outcome != 'pending_verification':
                    con.execute('DELETE FROM item_waits WHERE item_id=?', (item_id,))
                if outcome == 'blocked_not_started':
                    note = facts['retry_note']
                    error = (inspection.get('run') or {}).get('error')
                    if error:
                        note += ': ' + str(error)
                    con.execute("UPDATE items SET state='blocked',worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?", (item_id,))
                    con.execute('INSERT INTO item_waits VALUES(?,?,?,?)', (item_id, None, None, note))
            receipt = self._recovery_receipt(con, current, attempt['id'] if attempt else None, outcome, facts)
            if not protected_unstarted and (known_nonfinal or outcome == 'verified_done'):
                self._settle_recovered_attempt(con, attempt,
                    'done' if outcome == 'verified_done' else inspection['result']['decision'], inspection, receipt['id'])
            elif (not protected_unstarted and inspection['certainty'] == 'not_started'
                  and outcome != 'pending_verification'):
                self._settle_recovered_attempt(con, attempt, 'not_started', inspection, receipt['id'])
            return {'item': self.decode(self.row(con, 'items', item_id)), 'outcome': outcome,
                    'receipt': receipt, 'provider_called': False}

    @staticmethod
    def _resume_previous_attempt(con, item, expected_attempt):
        from sample_original import ensure_original
        ensure_original(con,item)
        if item['state'] != 'needs_verification' or item['attempt'] != expected_attempt:
            bad('Recovery claim requires needs_verification at expected_attempt; read the current item')
        if item['kind'] != 'manual':
            bad('Recovery claims support manual items only; browser items require independent '
                'Recorder run verification with recover_item or import_run')
        row = con.execute('SELECT * FROM attempts WHERE item_id=? AND generation=? '
                          'ORDER BY started DESC LIMIT 1', (item['id'], expected_attempt)).fetchone()
        if not row:
            bad('No provider attempt records this generation; establish executor termination before recovery')
        return dict(row)

    def _review_execution(self, attempt, purpose):
        if purpose == 'verify' and attempt['provider'] == 'yoncode':
            detail = json.loads(attempt['detail'])
            if attempt['status'] == 'unknown' and attempt['provider_session_id'] is None:
                inspection = self._inspect_attempt_row(attempt)
                run = inspection.get('run') or {}
                if run.get('status') == 'finished':
                    with self.read_snapshot() as con:
                        proof = provider_capacity.sessionless_terminal_evidence(
                            self, con, attempt, run, released=True)
                    if proof:
                        inspection['_held_recovery_chain'] = [
                            {'attempt': dict(attempt), 'sessionless': proof, 'run': run}]
                        return inspection, run
            if detail.get('status') == 'not_started':
                inspection = self._inspect_attempt_row(attempt)
                if inspection['certainty'] == 'not_started':
                    return self._resume_unstarted_recovery(attempt, inspection, review_purpose=purpose)
            if detail.get('status') != 'unknown' or attempt['provider_session_id'] is not None:
                return self._resume_terminal_provider(attempt)
            with self.read_snapshot() as con:
                witness = local_exit_witness(con, attempt)
            if witness:
                inspection = self._inspect_attempt_row(attempt)
                run = inspection.get('run') or {}
                expected = {'provider':'yoncode', 'item_id':attempt['item_id'], 'request_id':attempt['id'],
                            'generation':attempt['generation'], 'launch_stage':'invoke_committed',
                            'provider_invoked':True, 'status':'unknown', 'returncode':None, 'finished_at':None,
                            'process_id':None, 'provider_session_id':None}
                if any(k not in run or k not in detail or pack(run[k]) != pack(v) or pack(detail[k]) != pack(v)
                       for k,v in expected.items()):
                    bad('Census does not match the exact unresolved SDK attempt')
                try:
                    Path(inspection['locator']['result']).stat()
                except FileNotFoundError:
                    pass
                except OSError:
                    bad('Cannot reconcile the saved result before census-bound verification')
                else:
                    bad('Inspect the persisted provider result before census-bound verification')
                inspection['_held_recovery_chain'] = [{'attempt':dict(attempt),'local_executor_exit':witness}]
                return inspection, run
        return self._resume_terminal_provider(attempt)

    def _slot_released_by_local_exit(self, attempt, run):
        with self.read_snapshot() as con:
            row = con.execute(
                """SELECT terminal_detail FROM provider_slots WHERE request_id=? AND state='released'
                   AND item_id=? AND generation=? AND claim_token=?""",
                (attempt['id'], attempt['item_id'], attempt['generation'], attempt['claim_token']),
            ).fetchone()
            sticky = provider_capacity._sticky_identity(con, attempt)
        if not row or not row['terminal_detail']:
            return None
        try:
            td = json.loads(row['terminal_detail'])
        except (TypeError, ValueError):
            return None
        if (td.get('status') == 'local_process_exited' and attempt['provider_session_id']
                and td.get('provider_session_id') == attempt['provider_session_id']
                and provider_capacity._identity_matches(sticky, run)
                and all(td.get(k) == run.get(k) for k in ('request_id', 'generation', 'item_id',
                        'process_id', 'process_identity', 'provider_session_id'))):
            return td
        return None

    def _resume_terminal_provider(self, attempt):
        # Provider exit and business outcome remain independent; a terminal
        # result from some other request is never sufficient.
        inspection = self._inspect_attempt_row(attempt)
        run = inspection.get('run') or {}
        if inspection.get('certainty') == 'not_started':
            return self._resume_unstarted_recovery(attempt, inspection)
        local_exit_proof = None
        if (run.get('request_id') != attempt['id'] or run.get('status') not in ('finished', 'failed')
                or type(run.get('returncode')) is not int):
            slot_exit = self._slot_released_by_local_exit(attempt, run)
            if slot_exit is not None:
                local_exit_proof = slot_exit
                inspection['execution_terminal'] = True
                inspection['local_exit_confirmed'] = True
            else:
                bad('Previous executor termination is unproven; inspect_attempt requires a terminal run.json for this request')
        if local_exit_proof is None and attempt['provider'] == 'yoncode' and (
                run.get('provider') != 'yoncode' or run.get('item_id') != attempt['item_id']
                or type(run.get('generation')) is not int or run['generation'] != attempt['generation']
                or not isinstance(run.get('provider_session_id'), str) or not run['provider_session_id']
                or run['provider_session_id'] != attempt['provider_session_id']
                or type(run.get('process_id')) is not int or run['process_id'] < 1
                or (run['status'] == 'finished') != (run['returncode'] == 0)):
            bad('YonCode terminal receipt does not match the previous provider request, generation and process')
        if (inspection.get('certainty') == 'result'
                and inspection['result']['decision'] != 'done'):
            bad('A persisted continue/wait/blocked outcome must be restored with recover_item')
        if inspection.get('certainty') != 'result':
            # A malformed or unreadable saved result is not the same as no
            # result. Do not start a new provider while a persisted outcome
            # may still need reconciliation (including older receipt shapes).
            try:
                Path(inspection['locator']['result']).stat()
            except FileNotFoundError:
                pass
            except OSError:
                bad('Cannot verify the saved provider result is absent; inspect it before resuming')
            else:
                bad('A saved provider result cannot be validated; inspect it before resuming')
        return inspection, (run if local_exit_proof is None else {**run, **local_exit_proof})

    def _assert_recovery_chain_current(self, con, inspection):
        for link in inspection.get('_held_recovery_chain', []):
            observed = link['attempt']
            current = con.execute('SELECT * FROM attempts WHERE id=?', (observed['id'],)).fetchone()
            if not current or dict(current) != observed:
                bad('Held recovery ancestry changed; inspect the current provider evidence again')
            if link.get('sessionless') and provider_capacity.sessionless_terminal_evidence(
                    self, con, observed, link['run'], released=True) != link['sessionless']:
                bad('Sessionless terminal evidence changed before verification')
            if link.get('local_executor_exit') and local_exit_witness(con, observed) != link['local_executor_exit']:
                bad('Host exit evidence changed before verification of the original')
            if link.get('request'):
                observed = link['request']
                current = con.execute('SELECT * FROM dsh_recovery_dispatch WHERE id=?', (observed['id'],)).fetchone()
                if not current or dict(current) != observed:
                    bad('Held recovery request ancestry changed; inspect the current request again')

    def _resume_unstarted_recovery(self, attempt, inspection, review_purpose=None):
        """Skip a proven unstarted review while retaining its older uncertain effect."""
        run, detail = inspection.get('run') or {}, json.loads(attempt['detail'])
        with self.read_snapshot() as con:
            request = self._held_recovery_request(con, attempt)
            if request is None:
                bad('Never-started attempts use recover_item and its retry policy; no held recovery request is recorded')
            previous = con.execute('SELECT * FROM attempts WHERE id=?',
                                   (request['previous_request_id'],)).fetchone()
            previous = dict(previous) if previous else None
            slot = con.execute('SELECT * FROM provider_slots WHERE request_id=?', (attempt['id'],)).fetchone()
        if (attempt['provider'] != 'yoncode' or request['task_id'] != attempt['task_id']
                or type(request['expected_attempt']) is not int
                or not 1 <= request['expected_attempt'] < attempt['generation']
                or request['generation'] != attempt['generation']
                or not previous or previous['id'] == attempt['id']
                or previous['item_id'] != attempt['item_id'] or previous['task_id'] != attempt['task_id']
                or previous['generation'] != request['expected_attempt'] or previous['provider'] != 'yoncode'
                or not slot or slot['item_id'] != attempt['item_id'] or slot['generation'] != attempt['generation']
                or slot['claim_token'] != attempt['claim_token'] or attempt.get('provider_session_id') is not None):
            bad('Unstarted recovery ancestry does not match the exact original generations and host claim')
        expected = {'request_id': attempt['id'], 'provider': 'yoncode', 'item_id': attempt['item_id'],
                    'generation': attempt['generation'], 'status': 'not_started', 'process_id': None,
                    'provider_session_id': None, 'returncode': None, 'recovery_request_id': request['id'],
                    'previous_request_id': previous['id'], 'previous_generation': previous['generation']}
        if any(key not in run or key not in detail or pack(run[key]) != pack(value)
               or pack(detail[key]) != pack(value) for key, value in expected.items()):
            bad('Unstarted recovery receipt does not match its host-recorded request and prior generation')
        try:
            Path(inspection['locator']['result']).stat()
        except FileNotFoundError:
            pass
        except OSError:
            bad('Cannot prove that the unstarted recovery has no saved provider result')
        else:
            bad('An unstarted recovery cannot override a persisted provider result')
        previous_inspection, _ = self._review_execution(previous, review_purpose)
        chain = previous_inspection.get('_held_recovery_chain') or [{'attempt': previous}]
        inspection['_held_recovery_chain'] = [{'attempt': dict(attempt), 'request': request}, *chain]
        with self.read_snapshot() as con:
            self._assert_recovery_chain_current(con, inspection)
        return inspection, run

    def resume_item(self, item_id, worker, note, expected_attempt, lease_seconds=300, session_id=None):
        """Hand uncertain manual work to one new owner while retaining resources."""
        return self._resume_item(item_id, worker, note, expected_attempt, lease_seconds, session_id)

    def _resume_item(self, item_id, worker, note, expected_attempt, lease_seconds=300,
                     session_id=None, *, accept_claim=None, review_purpose=None):
        """Allow an in-process dispatcher to consume its intent in the claim transaction."""
        from session import session_identity

        item_id = required(item_id, 'item_id')
        worker, note = required(worker, 'worker'), required(note, 'note')
        if type(expected_attempt) is not int or expected_attempt < 1:
            bad('expected_attempt must be a positive integer from the inspected item')
        if (type(lease_seconds) not in (int, float) or not math.isfinite(lease_seconds)
                or not 1 <= lease_seconds <= 86400):
            bad('lease_seconds must be a finite number between 1 and 86400')
        session_id = session_identity(session_id) if session_id is not None else None

        # An already returned item needs no writer while its provider artifacts
        # are inspected. Preserve the original direct-call expiry behavior for
        # a claim whose recorded owner may still need lease reconciliation.
        with self.read_snapshot() as con:
            item = self.row(con, 'items', item_id)
            attempt = (self._resume_previous_attempt(con, item, expected_attempt)
                       if item['state'] == 'needs_verification' else None)
        if attempt is None or attempt["status"] == "running":
            with self.tx() as con:
                self.recover_locked(con)
                attempt = self._resume_previous_attempt(con, self.row(con, 'items', item_id), expected_attempt)
        observation = self._prepare_resume_observation(attempt, review_purpose)
        with self.tx() as con:
            return self._commit_resume_locked(con, item_id, worker, note, expected_attempt, lease_seconds,
                                              session_id, attempt, observation, accept_claim=accept_claim)

    def _prepare_resume_observation(self, attempt, review_purpose=None):
        inspection, run = self._review_execution(attempt, review_purpose)
        spec = self._configured_validator(attempt['item_id'])
        return inspection, run, spec, self._workbook_retry_checks(spec)

    def _commit_resume_locked(self, con, item_id, worker, note, expected_attempt, lease_seconds,
                              session_id, attempt, observation, *, accept_claim=None, prepared_output=None):
        """Recheck the exact observed generation and consume its intent in the owning transaction."""
        inspection, run, retry_spec, retry_checks = observation
        if prepared_output is None:  # The resident handles expiry in bounded maintenance commands.
            self.recover_locked(con)
        current = self.row(con, 'items', item_id)
        latest = con.execute('SELECT * FROM attempts WHERE item_id=? AND generation=? '
                             'ORDER BY started DESC LIMIT 1', (item_id, expected_attempt)).fetchone()
        from business_acceptance import manual_recovery_held
        if accept_claim is None and manual_recovery_held(con, current):
            bad('Original under review: use toolkit.review resume, not a manual resume inside a reviewer')
        if (current['state'] != 'needs_verification' or current['attempt'] != expected_attempt
                or not latest or dict(latest) != attempt):
            bad('Recovery observation is stale; inspect the current item and attempt again')
        self._assert_recovery_chain_current(con, inspection)
        provider_capacity.reconcile_attempt(con,attempt['id'],run)
        if 'yoncode' in worker.lower() and not provider_capacity.can_reserve(con):
            bad('YonCode capacity is full')
        self._assert_validator_current(con, item_id, retry_spec)
        task = self.row(con, 'tasks', current['task_id'])
        if task['paused']:
            bad('Task is paused; recovery cannot resume it')
        if self._is_obsolete(con, item_id):
            bad('Input or plan replaced this item; follow the current plan instead of resuming it')
        if not self._budget_available(con, current['task_id']):
            bad('Task execution budget is exhausted')
        done = {r['id'] for r in con.execute("SELECT id FROM items WHERE task_id=? AND state='completed'",
                                            (current['task_id'],))}
        if not set(json.loads(current['deps'])) <= done:
            bad('Item dependencies are not completed')
        if not self._original_step_available(con, item_id):
            bad('Another item still holds a required resource')
        if not self._recovery_ready(con, item_id):
            bad('Item recovery backoff has not elapsed')
        if session_id and session_id == current['session_id']:
            bad('Use a new session_id for the recovery owner; do not reuse the previous executor identity')
        if session_id and con.execute("SELECT 1 FROM items WHERE session_id=? AND state='running'",
                                      (session_id,)).fetchone():
            bad('Session already has a live claim; call task_reattach instead')
        hold = retry_hold(retry_checks) if current['kind'] == 'manual' else None
        if hold:
            bad(hold)

        # Both writes commit together under BEGIN IMMEDIATE. No competing
        # connection can observe pending or claim the resource in between.
        # Reuse normal claim admission, accounting, inputs and contact receipts.
        con.execute("UPDATE items SET state='pending' WHERE id=?", (item_id,))
        claimed = self._claim_locked(con, current['task_id'], worker, lease_seconds,
                                     session_id=session_id, item_key=current['key'], prepared_output=prepared_output)
        if not claimed or claimed['id'] != item_id:
            bad('Recovery admission changed; original verification state and resources are retained')
        facts = {'previous_generation': expected_attempt, 'generation': claimed['attempt'],
                 'previous_worker': current['worker'], 'worker': worker,
                 'previous_session_id': current['session_id'], 'session_id': session_id,
                 'note': note, 'execution_terminal': True,
                 'run': {'request_id': run['request_id'], 'status': run['status'],
                         'returncode': run['returncode']},
                 'locator': inspection.get('locator'),
                 'resources': [r['resource'] for r in con.execute(
                     'SELECT resource FROM item_resources WHERE item_id=? ORDER BY resource', (item_id,))],
                 'next_action': 'Reconcile the saved checkpoint with current state before any further writes'}
        if retry_checks:
            facts['checks'] = retry_checks
        for link in inspection.get('_held_recovery_chain', []):
            if 'local_executor_exit' in link:
                facts['local_executor_exit'] = link['local_executor_exit']
                if link['attempt']['id'] == attempt['id']:
                    facts['execution_terminal'] = False
                break
        if inspection.get('_held_recovery_chain'):
            facts['held_recovery_chain'] = [
                {'request_id': link['attempt']['id'], 'generation': link['attempt']['generation'],
                 'recovery_request_id': (link.get('request') or {}).get('id')}
                for link in inspection['_held_recovery_chain']]
        claimed['recovery_receipt'] = self._recovery_receipt(con, current, attempt['id'], 'resumed', facts)
        if accept_claim is not None:
            accept_claim(con, claimed, attempt, run)
        return claimed

    def recover_pending(self, task_id=None, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            bad('limit must be an integer from 1 to 100')
        with self.tx() as con:
            self.recover_locked(con)
            if task_id is not None:
                self.row(con, 'tasks', task_id)
            rows = con.execute('''SELECT i.id FROM items i LEFT JOIN automation a ON a.task_id=i.task_id
                LEFT JOIN item_recovery r ON r.item_id=i.id WHERE i.state='needs_verification'
                AND ((? IS NULL AND a.enabled=1) OR i.task_id=?)
                AND (r.next_check_at IS NULL OR r.next_check_at<=?)
                ORDER BY COALESCE(r.next_check_at,0),i.rowid LIMIT ?''',
                (task_id, task_id, time.time(), limit)).fetchall()
        results = [self.recover_item(row['id']) for row in rows]
        return {'inspected': len(results), 'results': results, 'provider_called': False}

    def _recovery_view(self, con, task_id):
        return {'policies': [dict(row) for row in con.execute('''SELECT r.* FROM item_recovery r
                    JOIN items i ON i.id=r.item_id WHERE i.task_id=?''', (task_id,))],
                'resources': [dict(row) for row in con.execute('''SELECT r.*,i.state FROM item_resources r
                    JOIN items i ON i.id=r.item_id WHERE i.task_id=? ORDER BY r.resource,i.rowid''', (task_id,))],
                'validators': [{'item_id': row['item_id'], 'validator': json.loads(row['validator']), 'updated': row['updated']}
                    for row in con.execute('''SELECT v.* FROM item_validators v JOIN items i ON i.id=v.item_id
                        WHERE i.task_id=?''', (task_id,))],
                'receipts': [{**dict(row), 'facts': json.loads(row['facts'])} for row in con.execute(
                    'SELECT * FROM recovery_receipts WHERE task_id=? ORDER BY at DESC LIMIT 100', (task_id,))]}

    def recovery_status(self, task_id):
        with self.read_snapshot() as con:
            self.row(con, 'tasks', task_id)
            return self._recovery_view(con, task_id)


ACTIONS = {
 'set_validator': ('Configure independent file hash, typed JSON or Excel worksheet range checks.', {'item_id':'string','validator':'object'}, ['item_id','validator']),
 'verify_item': ('Read actual business evidence using configured validators without crediting or replaying work.', {'item_id':'string'}, ['item_id']),
 'set_resources': ('Record business scope labels for audit only.', {'item_id':'string','resources':'array'}, ['item_id','resources']),
 'set_recovery_policy': ('Configure bounded retries of explicitly retryable never-started attempts; counters persist.', {'item_id':'string','max_retries':'integer','backoff_seconds':'number'}, ['item_id']),
 'inspect_attempt': ('Read persisted local provider artifacts and identities without invoking a model or polling a native session.', {'request_id':'string'}, ['request_id']),
 'recover_item': ('Inspect and independently verify uncertain effects, restore a saved outcome, or boundedly requeue an explicitly never-started attempt.', {'item_id':'string'}, ['item_id']),
 'resume_item': ('Atomically reclaim the same uncertain manual item without copying the item, after proving the previous local provider terminated. Browser items require independent Recorder verification. Reconcile current state before writes; this does not verify business success.', {'item_id':'string','worker':'string','note':'string','expected_attempt':'integer','lease_seconds':'number','session_id':'string'}, ['item_id','worker','note','expected_attempt']),
 'recover_pending': ('Inspect a bounded batch of uncertain automated work without model calls; manual tasks require an explicit task ID.', {'task_id':'string','limit':'integer'}, []),
 'recovery_status': ('Read business scope labels, validators, retry policy and durable recovery receipts.', {'task_id':'string'}, ['task_id']),
}
