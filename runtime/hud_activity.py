"""Local activity footprints. Only day/hour aggregates leave this process."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from threading import Lock

from codex_turns import read_turns
from hud_costs import YonUsage, summarize
from token_sources import SourceCache
from token_imports import HKT, HARNESS_NAMES, IMPORTS, claude_event, event, read_import


def buckets(sources, now):
    hours, days = defaultdict(Counter), defaultdict(Counter)
    union = set()
    for minutes in sources.values():
        union.update(minutes)
    first = {}
    cutoff = int(now.timestamp()) // 60
    for key, minutes in {'all': union, **sources}.items():
        for minute in minutes:
            if not 0 < minute <= cutoff:
                continue
            hour = datetime.fromtimestamp(minute * 60, HKT).isoformat()[:13]
            first[key] = min(first.get(key, hour), hour)
            hours[hour][key] += 1
            days[hour[:10]][key] += 1
    return {'days': days, 'hours': hours, 'first': first, 'now': now.isoformat()[:13]}


def model_family(value):
    """Expose only recognized family names, never free-form worker or log text."""
    if not isinstance(value, str):
        return 'unknown'
    match = re.search(r'(?<![a-z0-9])(astra|sol|terra|luna|deepseek|opus|sonnet|haiku|gemini)(?![a-z0-9])',
                      value or '', re.I)
    return match[1].lower() if match else 'unknown'


def count_turns(rows, now):
    """Each entry is one identified turn, including parallel starts in a minute."""
    hours, days, first = defaultdict(Counter), defaultdict(Counter), {}
    cutoff = now.astimezone(HKT).isoformat()[:13]
    for hour, key in rows:
        if hour > cutoff:
            continue
        for name in ('all', key):
            first[name] = min(first.get(name, hour), hour)
            hours[hour][name] += 1
            days[hour[:10]][name] += 1
    return {'hours': hours, 'days': days, 'first': first}


def hour_at(seconds):
    return datetime.fromtimestamp(seconds, HKT).isoformat()[:13]


def yoncode_turns(db):
    """Require progress, a returned SDK turn or a matching session reply, not a reservation."""
    with closing(sqlite3.connect(Path(db).resolve().as_uri() + '?mode=ro', uri=True)) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='attempts'").fetchone():
            return {}
        rows = con.execute("""
            WITH observed AS (
                SELECT json_extract(data,'$.request_id') AS request_id,
                       max(action='progress_observed') AS progressed,
                       max(CASE WHEN action='checkpoint' AND json_type(data,'$.returned') IN ('real','integer')
                           THEN json_extract(data,'$.yoncode_session') END) AS replied
                FROM events WHERE action IN ('progress_observed','checkpoint')
                GROUP BY 1
            )
            SELECT a.id,a.started,json_extract(a.detail,'$.model')
            FROM attempts a LEFT JOIN observed o ON o.request_id=a.id
            WHERE a.provider='yoncode' AND a.started IS NOT NULL
              AND json_type(a.detail,'$.provider_invoked') IS NOT 'false'
              AND (o.progressed=1 OR (o.replied<>'' AND o.replied=a.provider_session_id)
                   OR json_type(a.detail,'$.turn_returned_at') IN ('integer','real'))
        """)
        return {ident: (hour_at(start), model_family(model or 'deepseek')) for ident, start, model in rows}


def hewitt_minutes(db, models=None):
    result = defaultdict(set)
    with closing(sqlite3.connect(Path(db).resolve().as_uri() + '?mode=ro', uri=True)) as con:
        rows = con.execute("""
            SELECT item_id, action, CASE WHEN action='progress_observed'
                THEN json_extract(data,'$.last_progress_at') ELSE at END,
                CASE WHEN action='claimed' THEN json_extract(data,'$.worker') END,
                json_extract(data,'$.request_id'),
                CASE WHEN action='provider_started' THEN json_extract(data,'$.provider') END,
                CASE WHEN action IN ('claimed','provider_started') THEN json_extract(data,'$.model') END
            FROM events WHERE item_id IS NOT NULL AND action IN
                ('claimed','checkpoint','completed','provider_started','provider_finished',
                 'progress_observed','delivery_review','acceptance_evidence_reviewed')
            ORDER BY seq
        """)
        owners, requests = {}, {}
        for item, action, stamp, worker, request, provider, model in rows:
            if action in ('claimed', 'provider_started'):
                label = (worker or provider or '').lower()
                family = model_family(model or label)
                match = re.search(r'\b(dots|codex|antigravity|claude|dsh)\b', label)
                if 'yoncode' in label:
                    owner = 'yoncode'
                    if family == 'unknown' and not model:
                        family = 'deepseek'
                elif not match and family in ('astra', 'sol'):
                    owner = 'codex'
                else:
                    owner = match[1] if match else 'hewitt'
                if action == 'claimed':
                    owners[item] = (owner, family)
                elif request:
                    requests[request] = (owner, family)
            if not stamp:
                continue
            source = requests.get(request)
            if not source and action in ('claimed','checkpoint','completed','progress_observed','provider_finished'):
                source = owners.get(item)
            owner, family = source or ('hewitt', 'unknown')
            if owner == 'hewitt' or action in ('delivery_review', 'acceptance_evidence_reviewed'):
                continue
            minute = int(stamp) // 60
            result[owner].add(minute)
            if models is not None:
                models[owner][family].add(minute)
    return result


def dsh_minutes(path, errors=None):
    minutes = defaultdict(set)
    family = 'unknown'
    turns = {}
    model = None
    usage = {}
    # Same v4 stream as evaluation/dsh_sync.py. Use the installed zstd decoder.
    binary = shutil.which('zstd') or str(Path(sys.prefix) / 'Library/bin/zstd.exe')
    with subprocess.Popen([binary, '-qdc', str(path)], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,
                          creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0) as proc:
        header = json.loads(next(proc.stdout, b''))
        if header.get('type') != 'session' or header.get('version') != 4:
            raise ValueError('Unsupported DSH session')
        for line in proc.stdout:
            if not line.endswith(b'\n'):
                continue
            row = json.loads(line)
            if row['type'] in ('model/selection', 'subagent/descriptor'):
                model = row['data'].get('model') or row['data'].get('agentModel')
                family = model_family(model)
            if row['type'] == 'assistant/message' and row['data'].get('usage'):
                data = row['data']
                u = data['usage']
                # Subagents need not repeat the session's model-selection event.
                # A message's own provider receipt is authoritative for that call.
                source = data['message'].get('source')
                actual = source.get('model') if isinstance(source, dict) else None
                if actual:
                    family = model_family(actual)
                cached = u.get('cacheReadTokens') or 0
                written = u.get('cacheWriteTokens') or 0
                key = data['message'].get('id') or (header['id'], data['turn'], data['step'])
                try:
                    usage[key] = event(row['time'], actual or model, u['inputTokens'], cached, written,
                                       u['outputTokens'], total=u.get('totalTokens'), excludes_cache=True)
                except (TypeError, KeyError, ValueError, OverflowError):
                    if errors is None:
                        raise
                    errors['dsh'] += 1
            if row['type'] == 'turn/start':
                turns[header['id'], row['data']['turn']] = (hour_at(row['time'] / 1000), family)
            if row['type'] in ('turn/start', 'assistant/message', 'tool/call', 'tool/result'):
                minutes[family].add(int(row['time']) // 60000)
        if proc.wait():
            raise ValueError('Incomplete DSH stream')
    return minutes, turns, usage


def _pb_varint(buf, pos):
    value = shift = 0
    length = len(buf)
    while pos < length:
        byte = buf[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
        shift += 7
    raise ValueError('Truncated protobuf varint')


def _pb_fields(buf):
    pos, length = 0, len(buf)
    while pos < length:
        tag, pos = _pb_varint(buf, pos)
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            val, pos = _pb_varint(buf, pos)
            yield field, wire, val
        elif wire == 1:
            if pos + 8 > length:
                raise ValueError('Truncated fixed64')
            yield field, wire, buf[pos:pos + 8]
            pos += 8
        elif wire == 2:
            size, pos = _pb_varint(buf, pos)
            if pos + size > length:
                raise ValueError('Truncated length-delimited field')
            yield field, wire, buf[pos:pos + size]
            pos += size
        elif wire == 5:
            if pos + 4 > length:
                raise ValueError('Truncated fixed32')
            yield field, wire, buf[pos:pos + 4]
            pos += 4
        else:
            raise ValueError(f'Unsupported protobuf wire type {wire}')


def _antigravity_models(con):
    models = {}
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gen_metadata'").fetchone():
        return models
    for (blob,) in con.execute("SELECT data FROM gen_metadata WHERE data IS NOT NULL"):
        try:
            for field, wire, val in _pb_fields(blob):
                if field != 1 or wire != 2:
                    continue
                code = name = display = None
                for sub_field, sub_wire, sub_val in _pb_fields(val):
                    if sub_field == 3 and sub_wire == 0:
                        code = sub_val
                    elif sub_field == 19 and sub_wire == 2:
                        name = sub_val.decode('utf-8', 'replace')
                    elif sub_field == 21 and sub_wire == 2:
                        display = sub_val.decode('utf-8', 'replace')
                if code is not None and (name or display):
                    models.setdefault(code, name or display)
        except ValueError:
            continue
    return models


def antigravity_minutes(path):
    minutes, turns, usage = defaultdict(set), {}, {}
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as con:
        enum_models = _antigravity_models(con)
        default_family = next((model_family(m) for m in enum_models.values() if model_family(m) != 'unknown'), 'unknown')
        active_family = default_family
        for idx, kind, meta in con.execute("SELECT idx,step_type,metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx"):
            stamp = None
            usage_blob = None
            step_code = None
            for field, wire, val in _pb_fields(meta):
                if field == 1 and wire == 2:
                    for sub_field, sub_wire, sub_val in _pb_fields(val):
                        if sub_field == 1 and sub_wire == 0:
                            stamp = sub_val
                elif field == 9 and wire == 2:
                    usage_blob = val
                elif field == 11 and wire == 0:
                    step_code = val
            if stamp is None:
                raise ValueError('Unrecognized step timestamp')
            code = step_code
            inp = out = cached = written = 0
            req_id = None
            if usage_blob is not None:
                for sub_field, sub_wire, sub_val in _pb_fields(usage_blob):
                    if sub_field == 1 and sub_wire == 0:
                        code = sub_val
                    elif sub_field == 2 and sub_wire == 0:
                        inp = sub_val
                    elif sub_field == 3 and sub_wire == 0:
                        out = sub_val
                    elif sub_field == 4 and sub_wire == 0:
                        written = sub_val
                    elif sub_field == 5 and sub_wire == 0:
                        cached = sub_val
                    elif sub_field == 7 and sub_wire == 2:
                        req_id = sub_val.decode('utf-8', 'replace')
            model = enum_models.get(code)
            family = model_family(model) if model else active_family
            if family != 'unknown':
                active_family = family
            minutes[family].add(stamp // 60)
            if kind == 14:  # User input step in the local trajectory.
                turns[path.stem, idx] = (hour_at(stamp), family)
            if usage_blob is not None and (inp or out or cached or written):
                # Antigravity input_tokens excludes cached reads; summarize expects total input.
                sent = inp + cached + written
                key = req_id or (path.stem, idx)
                usage[key] = (hour_at(stamp), model, sent, cached, written, out)
    return minutes, turns, usage


TIMESTAMP_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')


def transcript_minutes(path):
    minutes, turns, usage = defaultdict(set), {}, {}
    skipped = 0
    with path.open('rb') as stream:
        for line in stream:
            if not line.endswith(b'\n'):
                continue
            prefix = line[:240]
            if not any(kind in prefix for kind in (b'"assistant"', b'"user"', b'"token_usage_record"', b'"response_item"')) and b'"usage"' not in line:
                continue
            if b'"response_item"' in prefix and len(line) > 2048:
                match = TIMESTAMP_RE.search(prefix)
                if match:
                    try:
                        at = datetime.fromisoformat(match.group(1).decode('ascii'))
                        minutes['unknown'].add(int(at.timestamp()) // 60)
                        continue
                    except ValueError:
                        pass
            try:
                row = json.loads(line)
            except ValueError:
                skipped += 1
                continue
            if row.get('type') in ('assistant','user','token_usage_record','response_item') and row.get('timestamp'):
                family = model_family((row.get('message') or {}).get('model') or (row.get('payload') or {}).get('model'))
                try:
                    at = datetime.fromisoformat(row['timestamp'])
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                hour = at.astimezone(HKT).isoformat()[:13]
                minutes[family].add(int(at.timestamp()) // 60)
                message = row.get('message') or {}
                if row['type'] == 'assistant' and message.get('usage'):
                    ident = message.get('id') or row.get('requestId')
                    try:
                        if not ident:
                            raise ValueError("No message identity")
                        # Streaming updates repeat the message ID, and the final
                        # CLI result is a session total, not another API call.
                        usage[ident] = claude_event(row)
                    except (KeyError, ValueError, TypeError):
                        skipped += 1
                if row['type'] == 'user' and not row.get('isMeta'):
                    content = message.get('content', [])
                    if isinstance(content, list) and any(p.get('type') == 'tool_result' for p in content):
                        continue
                    if row.get('uuid'):
                        turns[row['uuid']] = (hour, family)
                if row['type'] == 'token_usage_record':
                    payload = row['payload']
                    if payload.get('turn_id'):
                        turns.setdefault(payload['turn_id'], (hour, family))
    return minutes, turns, usage, skipped


def _read_file(name, path):
    if name in IMPORTS:
        records, skipped = read_import(name, path)
        return {}, {}, records, skipped
    errors = Counter()
    if name in ('dsh', 'antigravity'):
        samples, turns, records = dsh_minutes(path, errors) if name == 'dsh' else antigravity_minutes(path)
    else:
        samples, turns, records, skipped = transcript_minutes(path)
        if skipped:
            errors[name] = skipped
        if name == 'yonbuddy':
            # Bridge logs share Codex response IDs, cache semantics and the
            # inherited prefix marker; keep the bridge's own activity measure.
            _, _, _, skipped, _, _, records = read_turns(path)
            if skipped:
                errors[name] += skipped
    return samples, turns, {name: records}, errors


class AgentActivity:
    def __init__(self, db, codex, extra, *, search_roots=None, include_defaults=True):
        self.db, self.codex = db, codex
        self.extra = list(extra)
        roots = list(search_roots or ())
        if include_defaults:
            roots.extend(getattr(codex, 'roots', ()) or ())
            roots.extend(path for _, path in self.extra)
        self.discovery = SourceCache(roots=roots, ttl=120.0, include_defaults=include_defaults)
        self.yon_usage = YonUsage()
        self.lock = Lock()
        self.cache = {}
        self.latest = None

    def _source_files(self, discovered):
        extra_by_name = defaultdict(list)
        for name, folder in self.extra:
            if folder.is_dir():
                extra_by_name[name].extend(folder.glob('**/*.jsonl'))
        seen = set()
        for name in ('dsh', 'antigravity', 'yonbuddy', 'claude', *IMPORTS):
            for path in (*discovered.get(name, ()), *extra_by_name.get(name, ())):
                norm = os.path.normcase(os.path.abspath(str(path)))
                if norm not in seen:
                    seen.add(norm)
                    yield name, path

    def read(self, *, discovered=None, force=False, reuse=False):
        # The first request can span several independent log stores. Keep a
        # single owner of the caches, and overlap file reads with ledger I/O.
        requested = time.time()
        recent = self.latest
        # Opening the token heatmap from Costs should not scan the same files
        # again. Explicit refreshes always request new observations.
        if (reuse and not force and discovered is None and recent
                and requested - recent['sampled_at'] < 120 and hour_at(requested) == recent['now']):
            return recent
        with self.lock, ThreadPoolExecutor(max_workers=2, thread_name_prefix='hud-history') as pool:
            if not force and discovered is None and self.latest and self.latest['sampled_at'] >= requested:
                return self.latest
            minutes = defaultdict(set)
            errors = Counter()
            models = defaultdict(lambda: defaultdict(set))
            codex_models = defaultdict(set)
            turns = defaultdict(dict)
            native = {}
            responses = {}
            usage_by_source = defaultdict(dict)
            sources = pool.submit(self.discovery.get, force=force) if discovered is None else None
            if self.db is not None:
                try:
                    turns['yoncode'] = yoncode_turns(self.db)
                    for name, stamps in hewitt_minutes(self.db, models).items():
                        minutes[name].update(stamps)
                except sqlite3.Error:
                    errors['yoncode'] += 1
            if sources:
                discovered = sources.result()
            codex_read = pool.submit(self.codex.daily, minutes['codex'], codex_models, native, responses,
                                     extra_files=discovered.get('codex'))
            yon_usage = pool.submit(self.yon_usage.read, discovered.get('yoncode', ()))
            current = {}
            for name, path in self._source_files(discovered):
                try:
                    stat = path.stat()
                    key = (name, path, stat.st_mtime_ns, stat.st_size)
                    if path.suffix in ('.db', '.sqlite', '.sqlite3'):
                        wal = Path(str(path) + '-wal')
                        key += (wal.stat().st_mtime_ns if wal.exists() else None,)
                    current[key] = self.cache[key] if key in self.cache else _read_file(name, path)
                    samples, recorded, usage, skipped = current[key]
                    errors.update(skipped)
                    for source, records in usage.items():
                        usage_by_source[source].update(records)
                    turns[name].update(recorded)
                    for family, stamps in samples.items():
                        minutes[name].update(stamps)
                        models[name][family].update(stamps)
                except (OSError, sqlite3.Error, csv.Error, ValueError, KeyError, TypeError, AttributeError, OverflowError):
                    errors[name] += 1
            self.cache = current
            codex = codex_read.result()
            turns['codex'] = {key: (hour, model_family(model)) for key, (hour, model) in native.items()}
            for model, stamps in codex_models.items():
                models['codex'][model_family(model)].update(stamps)
            if codex['skipped']:
                errors['codex'] = codex['skipped']
            for ident in usage_by_source.get('yonbuddy', {}):
                responses.pop(ident, None)
            usage_by_source['codex'] = responses
            costs = [row for source, samples in usage_by_source.items()
                     for row in summarize(source, samples.values())]
            costs.extend(yon_usage.result())
            if self.yon_usage.skipped:
                errors['yoncode'] += self.yon_usage.skipped
            now = datetime.now(HKT)
            totals = count_turns(((hour, name) for name, records in turns.items()
                                  for hour, _ in records.values()), now)
            totals['models'] = {name: count_turns(rows.values(), now) for name, rows in turns.items()}
            self.latest = {**buckets(minutes, now), 'sampled_at': now.timestamp(), 'turns': totals,
                           'codex': codex, 'errors': errors, 'usage': costs, 'harness_names': HARNESS_NAMES,
                           'models': {name: buckets(families, now) for name, families in models.items()}}
            return self.latest
