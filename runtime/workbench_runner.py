"""One process-owned executor for explicitly opted-in workbench goals."""
import os
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

from providers import load_provider


class _DatabaseLock:
    """OS locks disappear on process exit; timestamps never confer ownership."""

    def __init__(self, database):
        self.path = Path(str(Path(database).resolve()) + '.executor.lock')
        self.stream = None

    def acquire(self):
        stream = self.path.open('a+b')
        try:
            stream.seek(0, 2)
            if stream.tell() == 0:
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            stream.close()
            return False
        self.stream = stream
        return True

    def close(self):
        if self.stream is None:
            return
        try:
            if os.name == 'nt':
                import msvcrt
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self.stream.close()
            self.stream = None


class _ManagedStore:
    """Keep the established daemon protocol, scoped to explicit workbench opt-ins."""

    def __init__(self, store):
        self.store = store
        self._recovery_scans = {}

    def __getattr__(self, name):
        return getattr(self.store, name)

    def recover_pending(self):
        with self.store.read_snapshot() as con:
            ids = [row[0] for row in con.execute('SELECT task_id FROM workbench_managed')]
            signatures = {ident: tuple((row['id'], row['attempt']) for row in con.execute('''
                SELECT id,attempt FROM items WHERE task_id=? AND state='needs_verification'
                ORDER BY id''', (ident,))) for ident in ids}
        results = []
        now = time.monotonic()
        for ident in ids:
            previous = self._recovery_scans.get(ident)
            signature = signatures[ident]
            if not signature:
                self._recovery_scans.pop(ident, None)
                continue
            if previous and previous[1] == signature and now - previous[0] < 30:
                continue
            results.append(self.store.recover_pending(task_id=ident))
            self._recovery_scans[ident] = (now, signature)
        return results

    def complete(self, item_id, claim_token, evidence):
        from runtime import TaskError
        verification = self.store.verify_item(item_id)
        if not verification['configured']:
            raise TaskError('Managed work requires an independent validator before completion')
        return self.store.complete(item_id, claim_token, evidence)

    def resume_packet(self, item_id, claim_token, max_chars=None):
        import json
        packet = self.store.resume_packet(item_id, claim_token, max_chars=max_chars)
        task_id = packet['task']['id']
        with self.store.read_snapshot() as con:
            classification = self.store._classification(con, task_id)
            messages = [dict(row) for row in con.execute('''SELECT text,created FROM workbench_submissions
                WHERE task_id=? ORDER BY created DESC LIMIT 8''', (task_id,))]
            questions = [dict(row) for row in con.execute('''SELECT question,context,status FROM workbench_attention
                WHERE task_id=? AND status IN ('open','answered') ORDER BY created DESC LIMIT 8''', (task_id,))]
            project_reader = getattr(self.store, '_project_view', None)
            project = project_reader(con, task_id) if project_reader else None
        packet['task'].update(classification)
        packet['workbench'] = {
            'output_folder': packet['output_folder'],
            'instructions': 'Use saved human answers and material references. For human input use workbench.human_event '
                            'as wait_for with checkpoint.user_question/questions. Save actual outputs in checkpoint.deliveries. '
                            'Configure an independent item validator before returning done for manual work; '
                            'never resolve uncertain effects by retrying without inspection. For supported runtime CLI '
                            'mutations use runtime_cli with --db database explicitly; do not assume the connected MCP default database.',
            'runtime_cli': str(Path(__file__).resolve().parent / 'app.py'),
            'database': self.store.db,
            'runtime_command': [sys.executable, str(Path(__file__).resolve().parent / 'app.py'), '--db', self.store.db],
            'human_input': list(reversed(messages)), 'questions': questions,
            'human_event': 'workbench:human:' + item_id,
            'sources': {'human_input': {'action': 'get_input', 'arguments': {'task_id': task_id, 'source_key': 'workbench-human'}}},
            'project': {'current': project.get('current'), 'next_gate': project.get('next_gate')} if project else None}
        if project:
            packet['workbench']['sources']['project'] = {'action': 'project_get', 'arguments': {'task_id': task_id}}
        limit = max_chars or (packet.get('budget') or {}).get('context_chars', 16000)
        # Full answers remain durable and fetchable; do not silently truncate a file path.
        while len(json.dumps(packet, ensure_ascii=False)) > limit and packet['workbench']['human_input']:
            packet['workbench']['human_input'].pop(0)
            packet['workbench']['more_input_available'] = True
        if len(json.dumps(packet, ensure_ascii=False)) > limit:
            packet['workbench']['project'] = None
            packet['workbench']['questions'] = []
        if len(json.dumps(packet, ensure_ascii=False)) > limit:
            packet['recent_events'] = []
            packet['relevant_input'] = []
        if len(json.dumps(packet, ensure_ascii=False)) > limit:
            from runtime import TaskError
            raise TaskError('Required goal and saved progress exceed the continuation context allowance')
        return packet

    def claim_any(self, worker, lease_seconds=300):
        self.store.scheduler_tick()
        with self.store.read_snapshot() as con:
            if not con.execute("""SELECT 1 FROM workbench_managed m
                    JOIN tasks t ON t.id=m.task_id JOIN automation a ON a.task_id=m.task_id
                    JOIN items i ON i.task_id=m.task_id
                    WHERE t.paused=0 AND a.enabled=1 AND i.state='pending' LIMIT 1""").fetchone():
                return None
        with self.store.tx() as con:
            rows = con.execute('''SELECT t.id FROM tasks t
                JOIN workbench_managed m ON m.task_id=t.id
                JOIN automation a ON a.task_id=t.id
                WHERE a.enabled=1 AND t.paused=0
                AND (a.max_turns=0 OR a.used_turns<a.max_turns)
                AND (a.max_seconds=0 OR a.used_seconds<a.max_seconds)
                ORDER BY (SELECT MAX(at) FROM events e WHERE e.task_id=t.id AND e.action='claimed'),t.created''').fetchall()
            for row in rows:
                item = self.store._claim_locked(con, row['id'], worker, lease_seconds)
                if item:
                    return item
        return None


class WorkbenchRunner:
    def __init__(self, store, provider_config=None, prepare=None, poll=2):
        self.store = store
        self.provider_config = provider_config
        self.prepare = prepare
        self.poll = poll
        self.owner = str(uuid.uuid4())
        self.worker = 'workbench:' + self.owner
        self._guard = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._lock = _DatabaseLock(store.db)
        self._state = 'starting'
        self._message = '正在准备自动执行服务。'

    def start(self):
        with self._guard:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            # Keep the process alive until provider cleanup releases the lock,
            # even if a shutdown call reaches its bounded join deadline.
            self._thread = threading.Thread(target=self._run, daemon=False, name='workbench-executor')
            self._thread.start()

    def close(self):
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10)
        # Shutdown cancellation is cooperative; only actual thread exit releases
        # ownership. Pausing a task never signals this service-wide stop event.
        return thread is None or not thread.is_alive()

    def _configuration(self):
        config = self.provider_config
        if callable(config):
            config = config()
        if config is None:
            config = os.environ.get('YONCLAW_WORKBENCH_PROVIDER') or os.environ.get('YONCLAW_PROVIDER_CONFIG')
        if config is None:
            persisted = Path(__file__).resolve().parent / 'data' / 'workbench-provider.json'
            if persisted.is_file():
                return persisted
            runtime_cli = os.environ.get('CODEX_APP_RUNTIME_CLI_PATH')
            executable = runtime_cli if runtime_cli and Path(runtime_cli).is_file() else shutil.which('codex')
            # The Windows login tray does not inherit the desktop app's PATH.
            if not executable and os.name == 'nt':
                installed = Path.home() / '.codex/packages/app-server-daemon/current/bin/codex.exe'
                if installed.is_file():
                    executable = str(installed)
            if not executable:
                raise RuntimeError('No Codex executor is configured')
            config = {'type': 'codex', 'executable': executable, 'sandbox': 'workspace-write',
                      'cwd': str(Path(__file__).resolve().parent.parent),
                      'artifact_dir': str(Path(__file__).resolve().parent / 'data' / 'provider-runs')}
        return config

    def _publish(self, state=None, message=None):
        if state is not None:
            self._state = state
        if message is not None:
            self._message = message
        with self.store.tx() as con:
            current = con.execute('''SELECT a.task_id,a.item_id,a.id,a.status FROM attempts a
                JOIN items i ON i.id=a.item_id WHERE i.worker=? AND i.state='running'
                AND a.status='running' ORDER BY a.started DESC LIMIT 1''', (self.worker,)).fetchone()
            con.execute('''INSERT INTO workbench_executor
                (slot,owner,pid,state,message,heartbeat,task_id,item_id,request_id,attempt_status)
                VALUES(1,?,?,?,?,?,?,?,?,?) ON CONFLICT(slot) DO UPDATE SET
                owner=excluded.owner,pid=excluded.pid,state=excluded.state,message=excluded.message,
                heartbeat=excluded.heartbeat,task_id=excluded.task_id,item_id=excluded.item_id,
                request_id=excluded.request_id,attempt_status=excluded.attempt_status''',
                (self.owner, os.getpid(), 'running' if current else self._state,
                 '正在执行已交办的工作。' if current else self._message, time.time(),
                 current['task_id'] if current else None, current['item_id'] if current else None,
                 current['id'] if current else None, current['status'] if current else None))

    def _heartbeat(self, ended):
        while not ended.wait(2):
            try:
                self._publish()
            except Exception:
                # Never lose the OS ownership lock because a readout write failed.
                pass

    def _run(self):
        ended = threading.Event()
        beat = None
        acquired = False
        failed = False
        try:
            while not self._stop.is_set():
                if not acquired:
                    acquired = self._lock.acquire()
                    if not acquired:
                        self._stop.wait(self.poll)
                        continue
                    self._publish('starting', '正在准备自动执行服务。')
                    beat = threading.Thread(target=self._heartbeat, args=(ended,), daemon=True,
                                            name='workbench-heartbeat')
                    beat.start()
                try:
                    provider = load_provider(self._configuration())
                    provider.cancel_event = self._stop
                    # Resolve executable availability before presenting a ready service.
                    executable = getattr(provider, 'executable', None)
                    command = getattr(provider, 'command', None)
                    executable = executable or (command[0] if command else None)
                    if executable and not (Path(executable).is_file() or shutil.which(executable)):
                        raise RuntimeError('Configured executor is unavailable')
                    needs_desktop_launch = (getattr(provider, 'config', {}).get('launch_from_desktop_required')
                                            and os.environ.get('CODEX_WINDOWS_REGISTERED_CORE') == '1')
                except Exception:
                    self._publish('unavailable', '自动执行服务暂不可用；目标和补充资料已保存，服务恢复后可继续。')
                    self._stop.wait(max(5, self.poll))
                    continue
                if needs_desktop_launch:
                    self._publish('unavailable', '执行服务需要从 Windows 桌面重新启动一次；目标和补充信息已保存。')
                    self._stop.wait(max(5, self.poll))
                    continue
                self._publish('ready', '自动执行服务已就绪，等待已交办的工作。')
                from daemon import run_once
                scoped = _ManagedStore(self.store)
                while not self._stop.is_set():
                    try:
                        if self.prepare:
                            self.prepare()
                        if self._stop.is_set():
                            break
                        result = run_once(scoped, provider, worker=self.worker)
                        if result is not None:
                            self._publish('ready', '自动执行服务已就绪，等待下一步工作。')
                    except Exception:
                        self._publish('unavailable', '自动执行遇到问题；已保存的进展会保留，正在等待服务恢复。')
                        break
                    if result is None:
                        self._stop.wait(self.poll)
                if not self._stop.is_set():
                    self._stop.wait(max(5, self.poll))
        except Exception:
            failed = True
            if acquired:
                try:
                    self._publish('unavailable', '自动执行服务暂不可用，请检查执行服务后重试。')
                except Exception:
                    pass
        finally:
            ended.set()
            if beat:
                beat.join(timeout=3)
            if acquired:
                try:
                    if not failed:
                        self._publish('stopped', '自动执行服务已停止，已保存的工作会保留。')
                finally:
                    self._lock.close()

    def status(self):
        with self.store.read_snapshot() as con:
            row = con.execute('SELECT * FROM workbench_executor WHERE slot=1').fetchone()
        result = dict(row) if row else {'state': 'unavailable', 'message': '自动执行服务尚未启动。',
                                       'pid': None, 'heartbeat': None, 'task_id': None,
                                       'item_id': None, 'request_id': None, 'attempt_status': None}
        if result.get('heartbeat') and time.time() - result['heartbeat'] > 12:
            result.update(state='unavailable', message='自动执行服务暂时没有响应，已保存的工作会保留。')
        result['available'] = result['state'] in ('ready', 'running')
        result['active'] = result['state'] == 'running'
        result['label'] = {'starting': '正在准备', 'ready': '执行服务就绪', 'running': '正在工作',
                           'stopped': '执行服务已停止', 'unavailable': '等待执行服务'}.get(result['state'], '等待执行服务')
        return result
