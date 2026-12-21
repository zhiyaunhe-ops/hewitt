"""Browser bindings and telemetry over the shared YonCode execution budget.

Browser and non-browser are descriptive categories, not separate admission
pools. The ledger reports either a fixed count or opt-in dynamic memory admission.
Browser allocation and provider hard limits remain independent.
"""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import time
import provider_capacity


# Retain exported names for local callers; both refer to the same shared limit.
DEFAULT_MAX_BROWSER_SPACES = provider_capacity.DEFAULT_LIMIT
DEFAULT_MAX_NON_BROWSER_WORKERS = provider_capacity.DEFAULT_LIMIT
DEFAULT_MIN_AVAILABLE_MB = provider_capacity.MEMORY_FLOOR_MIB
DEFAULT_MAX_MEMORY_PERCENT = 92.0

SCHEMA = '''
CREATE TABLE IF NOT EXISTS scheduler_metrics (
 key TEXT PRIMARY KEY,
 value TEXT NOT NULL,
 updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS scheduler_runs (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 item_id TEXT NOT NULL,
 pool TEXT NOT NULL,
 space_id TEXT,
 profile TEXT,
 role TEXT,
 environment TEXT,
 duration_seconds REAL,
 outcome TEXT,
 failure_reason TEXT,
 recorded_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS scheduler_runs_by_time
 ON scheduler_runs(recorded_at DESC);
'''


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ('dwLength', ctypes.c_ulong),
        ('dwMemoryLoad', ctypes.c_ulong),
        ('ullTotalPhys', ctypes.c_ulonglong),
        ('ullAvailPhys', ctypes.c_ulonglong),
        ('ullTotalPageFile', ctypes.c_ulonglong),
        ('ullAvailPageFile', ctypes.c_ulonglong),
        ('ullTotalVirtual', ctypes.c_ulonglong),
        ('ullAvailVirtual', ctypes.c_ulonglong),
        ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
    ]


def probe_memory():
    """Read host physical memory stats without third-party dependencies."""
    if os.name == 'nt':
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            total_mb = stat.ullTotalPhys / (1024 * 1024)
            avail_mb = stat.ullAvailPhys / (1024 * 1024)
            return {
                'total_mb': round(total_mb, 1),
                'available_mb': avail_mb,
                'commit_free_mb': stat.ullAvailPageFile / (1024 * 1024),
                'used_percent': float(stat.dwMemoryLoad),
                'source': 'win32_GlobalMemoryStatusEx',
            }
    meminfo = Path('/proc/meminfo')
    if meminfo.is_file():
        values = {}
        for line in meminfo.read_text(encoding='utf-8').splitlines():
            parts = line.split()
            if len(parts) >= 2:
                values[parts[0].rstrip(':')] = int(parts[1])
        total_kb = values.get('MemTotal')
        avail_kb = values.get('MemAvailable')
        if total_kb and avail_kb is not None:
            used_pct = round((1.0 - (avail_kb / total_kb)) * 100.0, 1)
            return {
                'total_mb': round(total_kb / 1024.0, 1),
                'available_mb': avail_kb / 1024.0,
                'used_percent': used_pct,
                'source': 'proc_meminfo',
            }
    return {'total_mb': None, 'available_mb': None, 'used_percent': None, 'source': 'unavailable'}


def pool_config(cfg=None):
    raw = (cfg or {}).get('scheduler') or {}
    raw = raw if isinstance(raw,dict) else {}
    return {
        'max_yoncode_executions': provider_capacity.DEFAULT_LIMIT,
        'max_browser_spaces': provider_capacity.DEFAULT_LIMIT,
        'max_non_browser_workers': provider_capacity.DEFAULT_LIMIT,
        'shared_provider': 'yoncode',
        'shared_limit': True,
        'memory_gate': False,
        'min_available_mb': DEFAULT_MIN_AVAILABLE_MB,
        'max_memory_percent': DEFAULT_MAX_MEMORY_PERCENT,
        'legacy_pool_settings_ignored': {key:raw[key] for key in (
            'max_browser_spaces','max_non_browser_workers','min_available_mb','max_memory_percent'
        ) if key in raw},
    }


def item_pool_kind(item):
    payload = item.get('payload') or {}
    explicit = payload.get('pool')
    if explicit in ('browser', 'non_browser'):
        return explicit
    if payload.get('browser_required') is False:
        return 'non_browser'
    if payload.get('non_delivery_followup') and payload.get('followup_mode') == 'diagnose' and not payload.get('browser_required', False):
        # Lightweight KB/API/metadata diagnosis uses non_browser pool unless browser_required=True
        if payload.get('pool') == 'non_browser' or payload.get('browser_required') is False:
            return 'non_browser'
    return 'browser'


def item_space_binding(item):
    """Return task context for telemetry, not a browser allocation or observed login state."""
    payload = item.get('payload') or {}
    pool = item_pool_kind(item)
    roles = payload.get('roles') if isinstance(payload.get('roles'), dict) else {}
    profile = payload.get('profile') or roles.get('verify_profile') or roles.get('config_profile')
    role = payload.get('role') or roles.get('verify_role')
    environment = payload.get('environment') or 'default'
    # Only retain an explicit browser reference. Native browser tools own Space creation.
    space_id = payload.get('space_id') or None
    business_objects = [str(x).strip() for x in (payload.get('business_objects') or []) if str(x).strip()]
    return {
        'pool': pool,
        'space_id': space_id,
        'profile': profile,
        'role': role,
        'environment': environment,
        'task_id': item['task_id'],
        'item_id': item['id'],
        'business_objects': business_objects,
    }


def _bump_metric(con, key, value, *, mode='max'):
    now = time.time()
    row = con.execute('SELECT value FROM scheduler_metrics WHERE key=?', (key,)).fetchone()
    prev = json.loads(row['value']) if row else None
    if mode == 'max':
        new_val = value if prev is None else max(prev, value)
    elif mode == 'inc':
        new_val = (prev or 0) + value
    else:
        new_val = value
    con.execute(
        'INSERT INTO scheduler_metrics(key,value,updated) VALUES(?,?,?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated',
        (key, json.dumps(new_val), now),
    )


def _memory_observation(memory_probe):
    try:
        value = memory_probe() if callable(memory_probe) else probe_memory()
        if isinstance(value, dict):
            return value
    except Exception as exc:
        return {'total_mb':None, 'available_mb':None, 'used_percent':None,
                'source':'unavailable', 'error':type(exc).__name__}
    return {'total_mb':None, 'available_mb':None, 'used_percent':None, 'source':'unavailable'}


def _pool_snapshot(store, con, cfg, mem):
    capacity = provider_capacity.status(con, memory=mem)
    limits = pool_config(cfg)
    for key in ('max_yoncode_executions','max_browser_spaces','max_non_browser_workers'):
        limits[key] = capacity['limit']
    if capacity['mode'] == 'memory':
        limits.update(memory_gate=True, min_available_mb=capacity['min_available_mib'],
                      max_memory_percent=None)
    active = []
    for row in con.execute("""SELECT i.*,s.generation AS slot_generation,
            s.request_id AS slot_request_id,s.state AS executor_state
        FROM provider_slots s JOIN items i ON i.id=s.item_id
        WHERE s.provider='yoncode' AND s.state<>'released'
        ORDER BY s.reserved_at,s.item_id,s.generation"""):
        binding = item_space_binding(store.decode(row))
        active.append({**binding,'generation':row['slot_generation'],
                       'request_id':row['slot_request_id'],'executor_state':row['executor_state']})
    pending = [store.decode(row) for row in con.execute("SELECT * FROM items WHERE state='pending'")]
    browser = [binding for binding in active if binding['pool']=='browser']
    non_browser = [binding for binding in active if binding['pool']=='non_browser']
    queued_browser = sum(item_pool_kind(item)=='browser' for item in pending)
    available, used = mem.get('available_mb'), mem.get('used_percent')
    pressure = (not capacity['can_start'] if limits['memory_gate'] else
                ((type(available) in (int,float) and available < limits['min_available_mb']) or
                 (type(used) in (int,float) and used > limits['max_memory_percent'])))
    observed_peaks = {'peak_browser_spaces':len(browser), 'peak_total_active':capacity['occupied']}
    if type(used) in (int,float):
        observed_peaks['peak_memory_percent'] = used
    return {'limits':limits, 'provider_capacity':capacity,
            'admission_authority':'provider_capacity', 'memory':mem,
            'memory_pressure':pressure, 'memory_policy':('physical_and_commit' if 'commit_free_mb' in mem else 'available_physical')
                if limits['memory_gate'] else 'telemetry_only',
            # Compatibility names: counts are active task classifications, not live browser Spaces.
            'active_browser_spaces':len(browser), 'active_non_browser_workers':len(non_browser),
            'queued_browser':queued_browser, 'queued_non_browser':len(pending)-queued_browser,
            'queue_count_semantics':'pending_items_not_provider_readiness',
            'active_bindings':{'browser':browser,'non_browser':non_browser},
            'observed_peaks':observed_peaks}


def evaluate_admission(store, cfg=None, *, pool='browser', memory_probe=probe_memory):
    """Legacy query API; only the shared provider budget determines admission.

    This query does not reserve a slot. The original claim/attempt transaction
    performs the final atomic check, including locks and other task conditions.
    """
    if pool not in ('browser','non_browser'):
        raise ValueError('pool must be browser or non_browser')
    mem = _memory_observation(memory_probe)
    with store.read_snapshot() as con:
        snapshot = _pool_snapshot(store, con, cfg, mem)
    admitted = snapshot['provider_capacity']['can_start']
    return {**snapshot, 'pool':pool, 'admitted':admitted,
            'reason':'ok' if admitted else 'provider_capacity'}



def record_run_telemetry(store, binding, *, duration_seconds=None, outcome=None, failure_reason=None):
    with store.tx() as con:
        con.execute(
            '''INSERT INTO scheduler_runs
               (item_id, pool, space_id, profile, role, environment, duration_seconds, outcome, failure_reason, recorded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)''',
            (
                binding['item_id'], binding['pool'], binding.get('space_id'),
                binding.get('profile'), binding.get('role'), binding.get('environment'),
                duration_seconds, outcome, failure_reason, time.time(),
            ),
        )


def pool_status(store, cfg=None, *, memory_probe=probe_memory):
    mem = _memory_observation(memory_probe)
    with store.read_snapshot() as con:
        snapshot = _pool_snapshot(store, con, cfg, mem)
        investigating_count = con.execute("SELECT COUNT(*) FROM items WHERE state='investigating'").fetchone()[0]
        verify_count = con.execute("SELECT COUNT(*) FROM items WHERE state='needs_verification'").fetchone()[0]
        metrics = {row['key']:json.loads(row['value']) for row in con.execute('SELECT key,value FROM scheduler_metrics')}
        recent = [dict(row) for row in con.execute('SELECT * FROM scheduler_runs ORDER BY recorded_at DESC LIMIT 20')]
    # A getter can show the current observed peak without persisting a new
    # high-water mark or performing recovery while reporting health.
    for key,value in snapshot['observed_peaks'].items():
        metrics[key] = max(metrics.get(key,value),value)
    return {**snapshot, 'investigating':investigating_count, 'needs_verification':verify_count,
            'metrics':metrics, 'recent_runs':recent}


def record_pool_metrics(store, cfg=None, *, memory_probe=probe_memory):
    """Explicit persistence for the existing owner, never a GET side effect."""
    observed=evaluate_admission(store,cfg,memory_probe=memory_probe)['observed_peaks']
    with store.tx() as con:
        for key,value in observed.items():
            _bump_metric(con,key,value)
    return observed
