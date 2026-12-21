"""Observe YonBuddy turns independently from YonClaw task claims.

The application's own rollout lifecycle is the execution signal. A task lease,
an open chat, a writer lock, and a recently modified file are not running turns.
"""
import datetime as dt
import functools
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import time


def _home(value=None):
    if value is not None:
        return Path(value).expanduser().resolve()
    configured = os.environ.get('YONCLAW_YONBUDDY_HOME')
    if configured:
        return Path(configured).expanduser().resolve()
    appdata = os.environ.get('APPDATA')
    if not appdata:
        raise RuntimeError('APPDATA is unavailable; set YONCLAW_YONBUDDY_HOME')
    return Path(appdata) / 'yonyou-bridge' / 'codex-home'


def _backend_processes(home):
    """Return exact backend identities; failures must not resemble no processes."""
    if os.name != 'nt':
        raise RuntimeError('YonBuddy backend process observation requires Windows')
    executable = str(home.parent / 'bin' / 'codex-app-server.exe').replace("'", "''")
    command = (
        "$ErrorActionPreference='Stop'; "
        f"$expected='{executable}'; "
        "$candidates=@(Get-CimInstance Win32_Process -Filter \"Name='codex-app-server.exe'\"); "
        "if (@($candidates | Where-Object { -not $_.ExecutablePath -or -not $_.CreationDate }).Count) "
        "{ throw 'Backend executable path or creation time is unavailable' }; "
        "$rows=@($candidates "
        "| Where-Object { $_.ExecutablePath -eq $expected } "
        "| ForEach-Object { @{pid=[int]$_.ProcessId; "
        "started_at=([DateTimeOffset]$_.CreationDate.ToUniversalTime()).ToUnixTimeMilliseconds()/1000.0} }); "
        "ConvertTo-Json -InputObject $rows -Compress"
    )
    powershell = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    result = subprocess.run(
        [str(powershell), '-NoProfile', '-NonInteractive', '-Command', command],
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if result.returncode:
        raise RuntimeError('Backend process query failed: ' + result.stderr.strip()[:200])
    rows = json.loads(result.stdout.strip())
    return _validate_backend_processes(rows)


def _validate_backend_processes(rows):
    if not isinstance(rows, list):
        raise RuntimeError('Backend process query did not return an array')
    for row in rows:
        if (not isinstance(row, dict) or type(row.get('pid')) is not int or row['pid'] <= 0
                or type(row.get('started_at')) not in (int, float)
                or not math.isfinite(row['started_at']) or row['started_at'] <= 0):
            raise RuntimeError('Backend process identity is incomplete')
    return rows


def _read_threads(home):
    """Read the live application index without changing its SQLite state."""
    database = home / 'state_5.sqlite'
    connection = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(
            'SELECT t.id,t.title,t.rollout_path,t.updated_at,e.parent_thread_id AS parent_session_id '
            'FROM threads t LEFT JOIN thread_spawn_edges e ON e.child_thread_id=t.id '
            'ORDER BY t.updated_at DESC,t.id'
        )]
    finally:
        connection.close()


def _timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            raise ValueError('Lifecycle timestamp is not finite')
        return value / 1000 if value > 100000000000 else float(value)
    if isinstance(value, str):
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('Lifecycle timestamp lacks timezone')
        return parsed.timestamp()
    raise ValueError('Lifecycle timestamp is missing')


@functools.lru_cache(maxsize=256)
def _parse_snapshot(path, size, mtime_ns):
    """Stream a fixed-size snapshot; cache only compact lifecycle information."""
    active = {}
    latest = None
    remaining = size
    with open(path, 'rb') as stream:
        while remaining:
            raw = stream.readline(remaining)
            if not raw:
                raise ValueError('Rollout shrank while being observed')
            remaining -= len(raw)
            if not raw.strip():
                continue
            row = json.loads(raw.decode('utf-8-sig'))
            if not isinstance(row, dict) or row.get('type') != 'event_msg':
                continue
            payload = row.get('payload')
            if not isinstance(payload, dict):
                continue
            kind = payload.get('type')
            if kind not in ('task_started', 'task_complete', 'task_completed', 'turn_aborted'):
                continue
            turn_id = payload.get('turn_id')
            if not isinstance(turn_id, str) or not turn_id:
                raise ValueError('Lifecycle event has no turn_id')
            at = _timestamp(row.get('timestamp'))
            latest = {'turn_id': turn_id, 'updated_at': at}
            if kind == 'task_started':
                active[turn_id] = {'turn_id': turn_id,
                                   # The payload's Unix seconds can be rounded;
                                   # the event timestamp preserves milliseconds.
                                   'started_at': max(at, _timestamp(payload.get('started_at', row.get('timestamp'))))}
            else:
                active.pop(turn_id, None)
    if active:
        return {'state': 'running' if len(active) == 1 else 'unknown',
                **next(reversed(active.values())), 'active_turns': list(active.values()),
                'updated_at': latest['updated_at'] if latest else None}
    return {'state': 'idle', 'turn_id': latest['turn_id'] if latest else None,
            'started_at': None, 'updated_at': latest['updated_at'] if latest else None,
            'active_turns': []}


def _read_lifecycle(path):
    path = Path(path).resolve()
    for _ in range(2):
        stat = path.stat()
        parsed = dict(_parse_snapshot(str(path), stat.st_size, stat.st_mtime_ns))
        after = path.stat()
        if (after.st_size, after.st_mtime_ns) == (stat.st_size, stat.st_mtime_ns):
            return parsed
    raise ValueError('Rollout changed during observation; retry for a consistent snapshot')


def session_status(home=None, limit=20):
    """Return actual YonBuddy execution counts, or null counts when unobservable.

    ``running_count`` counts top-level chats. Child agents have their own count;
    neither count is truncated by ``limit``. This function never claims work.
    """
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 200):
        raise ValueError('limit must be an integer between 1 and 200, or None internally')
    result = {
        'observed_at': time.time(),
        'source': {'harness': 'yonbuddy', 'home': None, 'kind': 'local_lifecycle'},
        'availability': 'unavailable',
        'backend': {'state': 'unknown', 'processes': []},
        'running_count': None, 'child_running_count': None, 'total_running_count': None,
        'sessions': [], 'returned': 0, 'total_sessions': 0, 'truncated': False, 'errors': [],
    }
    try:
        home = _home(home)
        result['source']['home'] = str(home)
        # The database has a primary key; also deduplicate adapter snapshots by
        # that same stable identity so duplicate records never inflate counts.
        inventory = {}
        for row in _read_threads(home):
            inventory.setdefault(row['id'], row)
        rows = list(inventory.values())
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
        result['errors'].append(str(error)[:300])
        return result
    result['total_sessions'] = len(rows)
    try:
        backends = _validate_backend_processes(_backend_processes(home))
        result['backend']['processes'] = backends
        if len(backends) > 1:
            raise RuntimeError('Multiple YonBuddy backends; turn ownership is ambiguous')
        result['backend']['state'] = 'running' if backends else 'stopped'
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as error:
        result['availability'] = 'partial'
        result['errors'].append(str(error)[:300])
        return result
    generation = backends[0]['started_at'] if backends else None
    sessions = []
    for row in rows:
        session = {
            'session_id': row['id'], 'title': str(row.get('title', ''))[:200],
            'parent_session_id': row.get('parent_session_id'), 'state': 'idle',
            'turn_id': None, 'started_at': None, 'updated_at': row.get('updated_at'),
        }
        try:
            path = Path(row['rollout_path'])
            if not backends:
                session['state'] = 'interrupted'
                session['reason'] = 'backend_stopped'
            elif row.get('updated_at', generation) < generation and not path.exists():
                session['reason'] = 'historical_before_backend_start'
            elif path.stat().st_mtime < generation:
                # A snapshot older than this exact process cannot contain its turn.
                session['reason'] = 'historical_before_backend_start'
            else:
                lifecycle = _read_lifecycle(path)
                active_turns = lifecycle.pop('active_turns', None)
                if active_turns is not None:
                    current = [turn for turn in active_turns if turn['started_at'] >= generation]
                    if len(current) > 1:
                        raise ValueError('Multiple unmatched turns in the current backend generation')
                    if current:
                        lifecycle.update(current[0], state='running')
                    elif active_turns:
                        lifecycle.update(state='interrupted', reason='turn_predates_backend_start')
                session.update(lifecycle)
                if session['state'] == 'running' and session['started_at'] < generation:
                    session['state'] = 'interrupted'
                    session['reason'] = 'turn_predates_backend_start'
        except (OSError, ValueError, TypeError, KeyError) as error:
            session['state'] = 'unknown'
            if len(result['errors']) < 10:
                result['errors'].append(f"{row.get('id', '?')}: {str(error)[:220]}")
        sessions.append(session)
    # Archiving a chat is not evidence that its turn ended. Include every
    # indexed thread and expose running/unknown entries before historical rows.
    priority = {'running': 0, 'unknown': 1, 'interrupted': 2, 'idle': 3}
    sessions.sort(key=lambda session: (
        priority.get(session['state'], 4), -(session.get('updated_at') or 0), session['session_id']))
    result['sessions'] = sessions[:limit]
    result['returned'] = len(result['sessions'])
    result['truncated'] = limit is not None and len(sessions) > limit
    if any(session['state'] == 'unknown' for session in sessions):
        result['availability'] = 'partial'
    else:
        result['availability'] = 'available'
        result['running_count'] = sum(session['state'] == 'running' and not session['parent_session_id'] for session in sessions)
        result['child_running_count'] = sum(session['state'] == 'running' and bool(session['parent_session_id']) for session in sessions)
        result['total_running_count'] = result['running_count'] + result['child_running_count']
    return result
