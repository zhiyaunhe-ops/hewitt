"""Provider-reported session usage, with explicit accounting intervals and gaps.

This module does not estimate tokens from calls/text or divide an interval among
days, tasks or skills. Token-cache counters are subsets of normalized input.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path


FIELDS = ('input_tokens', 'output_tokens', 'cached_input_tokens',
          'cache_creation_input_tokens', 'uncached_input_tokens',
          'reasoning_output_tokens', 'total_tokens')


def timestamp(value):
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return (value / 1000 if value > 1e11 else float(value)) if math.isfinite(value) else None
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _counter(value):
    return value if type(value) is int and value >= 0 else None


def _first(values, *keys):
    return next((_counter(values[key]) for key in keys if key in values), None)


def metrics(value, flavor='codex'):
    """Normalize known source semantics; never infer missing cache counts as zero."""
    if not isinstance(value, dict):
        return {key: None for key in FIELDS}
    raw = _counter(value.get('input_tokens'))
    cached = _first(value, 'cached_input_tokens', 'cache_read_input_tokens')
    created = _first(value, 'cache_creation_input_tokens', 'cache_write_input_tokens')
    output = _counter(value.get('output_tokens'))
    reasoning = _counter(value.get('reasoning_output_tokens'))
    details = value.get('output_tokens_details') or value.get('output_token_details') or {}
    if reasoning is None and isinstance(details, dict):
        reasoning = _first(details, 'thinking_tokens', 'reasoning_tokens')
    semantics = value.get('input_tokens_semantics')
    if semantics == 'excludes_cache' or semantics is None and flavor == 'claude':
        uncached = raw
        total_input = raw + cached + created if None not in (raw, cached, created) else None
    elif semantics in (None, 'includes_cache'):
        total_input = raw
        uncached = raw - cached - created if None not in (raw, cached, created) and raw >= cached + created else None
    else:
        # Explicit unspecified/unknown semantics override a source default.
        # Retain known cache/output fields, but do not mix raw input with totals.
        total_input, uncached = None, None
    total = _counter(value.get('total_tokens'))
    if total is None and total_input is not None and output is not None:
        total = total_input + output
    return dict(zip(FIELDS, (total_input, output, cached, created, uncached, reasoning, total)))


def _costs(value):
    if not isinstance(value, dict):
        return []
    for key in ('cost_usd', 'total_cost_usd', 'costUSD'):
        amount = value.get(key)
        if type(amount) in (int, float) and math.isfinite(amount) and amount >= 0:
            return [{'amount': amount, 'currency': 'USD', 'field': key}]
    amount = value.get('cost')
    if type(amount) in (int, float) and math.isfinite(amount) and amount >= 0:
        currency = value.get('cost_currency') or value.get('currency')
        return [{'amount': amount, 'currency': currency if isinstance(currency, str) and currency.strip() else None,
                 'field': 'cost'}]
    return []


def _key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _merge_metrics(a, b):
    return {key: max(v for v in (a.get(key), b.get(key)) if v is not None)
            if a.get(key) is not None or b.get(key) is not None else None for key in FIELDS}


def _decode_json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _claim_result(value):
    value = _decode_json(value)
    if isinstance(value, dict):
        if value.get('isError') or value.get('is_error') or value.get('error'):
            return None
        value = value.get('content', value)
    if isinstance(value, list) and len(value) == 1:
        block = value[0]
        if isinstance(block, dict) and block.get('type') == 'text':
            value = _decode_json(block.get('text'))
    return value if isinstance(value, dict) and value.get('state') == 'running' else None


class UsageLedger:
    def __init__(self, file, start, end):
        self.file = str(file)
        self.start = timestamp(start.isoformat()) if isinstance(start, datetime) else timestamp(start)
        self.end = timestamp(end.isoformat()) if isinstance(end, datetime) else timestamp(end)
        self.responses = {}
        self.messages = {}
        self.snapshots = []
        self.turn_starts = {}
        self.last_user = None
        self.session_id = None
        self.identity_conflict = False
        self.inherited_through = 0
        self.duplicates = 0
        self.unknown_events = 0
        self.usage_events = 0
        self.cost_observations = []
        self.claim_calls = {}
        self.claim_receipts = []

    def _observe_claim(self, block, when, line):
        kind = block.get('type')
        if kind in ('function_call', 'tool_use'):
            name, ns = block.get('name'), block.get('namespace')
            if not ((not ns and name == 'mcp__yonclaw_tasks__task_claim') or
                    (ns == 'mcp__yonclaw_tasks' and name == 'task_claim')):
                return
            args = _decode_json(block.get('arguments', block.get('input')))
            ident = block.get('call_id') or block.get('id')
            if self.session_id and isinstance(ident, str) and ident and isinstance(args, dict):
                self.claim_calls[ident] = (args, when, line, self.session_id)
        elif kind in ('function_call_output', 'tool_result'):
            ident = block.get('call_id') or block.get('tool_use_id')
            call = self.claim_calls.pop(ident, None) if isinstance(ident, str) else None
            if not call or block.get('is_error') or when is None or when >= self.end:
                return
            args, called_at, call_line, session = call
            result = _claim_result(block.get('output', block.get('content')))
            if (session != self.session_id or not result or called_at is None or called_at > when or
                    any(not isinstance(result.get(k), str) or not result[k] for k in ('id', 'task_id', 'worker')) or
                    any(args.get(k) != result[k] for k in ('task_id', 'worker')) or
                    type(result.get('attempt')) is not int or result['attempt'] < 1 or
                    type(result.get('lease_until')) not in (int, float) or not math.isfinite(result['lease_until'])):
                return
            self.claim_receipts.append({'session_id': session, 'item_id': result['id'], 'task_id': result['task_id'],
                'generation': result['attempt'], 'worker': result['worker'], 'lease_until': result['lease_until'],
                'bound_session_id': result.get('session_id'), 'call_id': ident, 'called_at': called_at,
                'received_at': when, 'evidence': {'file': self.file, 'line': line, 'call_line': call_line}})

    def _event(self, family, ident, value, when, line, started=None, extra=None):
        self.usage_events += 1
        entry = {'key': family + ':' + ident, 'basis': family, 'started_at': started,
                 'ended_at': when, 'metrics': metrics(value, 'claude' if family == 'claude_message' else 'codex'),
                 'reported_input_tokens_semantics': value.get('input_tokens_semantics') or
                    ('excludes_cache' if family == 'claude_message' else 'includes_cache'),
                 'reported_costs': _costs(value), 'evidence': [{'file': self.file, 'line': line, 'event_type': family}],
                 **(extra or {})}
        target = self.messages if family == 'claude_message' else self.responses
        old = target.get(ident)
        if old:
            self.duplicates += int(when is not None and self.start <= when < self.end)
            old['metrics'] = _merge_metrics(old['metrics'], entry['metrics'])
            if when is not None:
                old['ended_at'] = max(old['ended_at'], when) if old['ended_at'] is not None else when
            old['evidence'].extend(entry['evidence'])
            if entry['reported_costs']:
                old['reported_costs'] = entry['reported_costs']
        else:
            target[ident] = entry

    def observe(self, row, line):
        """Return False for inherited rows so callers also skip their tool activity."""
        kind = row.get('type')
        payload = row.get('payload') or {}
        if line <= self.inherited_through:
            return False
        if line == 1 and kind == 'session_meta' and isinstance(payload, dict) and payload.get('forked_from_id'):
            ordinal = payload.get('subagent_history_start_ordinal')
            if type(ordinal) is int and ordinal > 0:
                # Ordinals are zero-based; line numbers are one-based and include the child header.
                self.inherited_through = ordinal
        when = timestamp(row.get('timestamp'))
        identities = [row.get('sessionId')]
        if isinstance(payload, dict):
            if kind == 'session_meta':
                identities.append(payload.get('id'))
            elif kind == 'token_usage_record':
                identities.append(payload.get('thread_id'))
        for identity in identities:
            if isinstance(identity, str) and identity:
                if self.session_id and identity != self.session_id:
                    self.identity_conflict = True
                else:
                    self.session_id = identity
        if kind == 'response_item' and isinstance(payload, dict):
            self._observe_claim(payload, when, line)
        elif kind in ('assistant', 'user') and isinstance(row.get('message'), dict):
            content = row['message'].get('content')
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        self._observe_claim(block, when, line)
        if kind == 'user' and when is not None:
            self.last_user = when
        if kind == 'event_msg' and isinstance(payload, dict):
            if payload.get('type') == 'task_started' and payload.get('turn_id') and when is not None:
                started = timestamp(payload.get('started_at'))
                self.turn_starts[payload['turn_id']] = min(when, started) if started is not None else when
            elif payload.get('type') == 'token_count':
                info = payload.get('info')
                if isinstance(info, dict) and isinstance(info.get('total_token_usage'), dict):
                    self.usage_events += 1
                    self.snapshots.append({'when': when, 'line': line,
                        'total': metrics(info['total_token_usage']),
                        'last': metrics(info.get('last_token_usage')),
                        'has_last': isinstance(info.get('last_token_usage'), dict)})
                elif when is not None and self.start <= when < self.end:
                    self.unknown_events += 1
        elif kind == 'token_usage_record' and isinstance(payload, dict):
            value = payload.get('usage')
            if isinstance(value, dict):
                ident = payload.get('response_id') or 'anonymous:' + _key([when, value, payload.get('turn_id')])
                self._event('response', str(ident), value, when, line,
                    started=self.turn_starts.get(payload.get('turn_id')),
                    extra={'reported_session_id': payload.get('session_id'), 'thread_id': payload.get('thread_id'),
                           'turn_id': payload.get('turn_id'), 'root_turn_id': payload.get('root_turn_id'),
                           'thread_cumulative': metrics(payload.get('thread_token_usage')),
                           'identity_known': bool(payload.get('response_id'))})
            elif when is not None and self.start <= when < self.end:
                self.unknown_events += 1
        elif kind == 'assistant':
            message = row.get('message') or {}
            if isinstance(message, dict) and isinstance(message.get('usage'), dict):
                ident = message.get('id') or 'anonymous:' + _key([when, message['usage']])
                self._event('claude_message', str(ident), message['usage'], when, line, self.last_user,
                            {'identity_known': bool(message.get('id'))})
        # A CLI result's cost total is not an additional per-message charge.
        if kind == 'result':
            for value in _costs(row):
                self.cost_observations.append({**value, 'at': when, 'basis': 'reported_result_total',
                                               'file': self.file, 'line': line})

    def _legacy(self):
        result, previous, seen, resets = [], None, set(), 0
        for point in self.snapshots:
            signature = _key(point['total'])
            if previous is not None and point['total'] == previous['total']:
                self.duplicates += int(point['when'] is not None and self.start <= point['when'] < self.end)
                continue
            current = point['total']
            known = [field for field in FIELDS if current[field] is not None and previous and previous['total'][field] is not None]
            reset = previous is not None and any(current[field] < previous['total'][field] for field in known)
            if reset:
                resets += int(point['when'] is not None and self.start <= point['when'] < self.end)
            if previous is None:
                value = point['last'] if point['has_last'] else {field: None for field in FIELDS}
                basis = 'reported_last_without_baseline' if point['has_last'] else 'first_cumulative_baseline_unknown'
            elif reset:
                value = {field: None for field in FIELDS}
                basis = 'cumulative_reset_unknown'
            else:
                value = {field: current[field] - previous['total'][field] if field in known else None for field in FIELDS}
                basis = 'cumulative_delta'
            ident = 'cumulative:' + _key([signature, point['when']])
            if ident not in seen:
                result.append({'key': ident, 'basis': basis,
                    'started_at': previous['when'] if previous else None, 'ended_at': point['when'],
                    'metrics': value, 'reported_costs': [], 'identity_known': True,
                    'raw_cumulative': current,
                    'evidence': [{'file': self.file, 'line': point['line'], 'event_type': 'token_count'}]})
                seen.add(ident)
            previous = point
        return result, resets

    def finish(self, session_id=None):
        resets = 0
        physical_id = None if self.identity_conflict else self.session_id
        if self.responses:
            family, records = 'response', list(self.responses.values())
        elif self.messages:
            family, records = 'claude_message', list(self.messages.values())
        else:
            family = 'cumulative'
            records, resets = self._legacy()
        selected = []
        for record in records:
            begin, finish = record['started_at'], record['ended_at']
            if finish is not None and finish < self.start:
                continue
            if finish is not None and finish >= self.end and (begin is None or begin >= self.end):
                continue
            contained = begin is not None and finish is not None and self.start <= begin <= finish < self.end
            record['window_status'] = ('contained' if contained else 'unknown_time' if finish is None else
                                       'unknown_start' if begin is None else 'overlap')
            core_known = record['metrics']['input_tokens'] is not None and record['metrics']['output_tokens'] is not None
            record['identity_known'] = bool(record.get('identity_known') and physical_id)
            record['coverage_status'] = 'available' if contained and core_known and record['identity_known'] else 'partial'
            record['counted'] = contained and core_known and record['identity_known']
            record['observed_in_window'] = finish is not None and self.start <= finish < self.end
            selected.append(record)
        return {'session_id': physical_id or self.file, 'file': self.file,
                'claim_receipts': [r for r in self.claim_receipts if r['session_id'] == physical_id],
                'session_identity_known': bool(physical_id),
                'family': family, 'records': selected, 'usage_events': len(selected) + self.unknown_events,
                'raw_usage_events': self.usage_events,
                'duplicates': self.duplicates, 'resets': resets, 'unknown_events': self.unknown_events,
                'snapshot_count': len(self.snapshots), 'cost_observations': [v for v in self.cost_observations
                    if v['at'] is not None and self.start <= v['at'] < self.end],
                'window_start': self.start, 'window_end': self.end}


def _sum(records):
    return {field: sum(r['metrics'][field] for r in records) if records and
            all(r['metrics'].get(field) is not None for r in records) else None for field in FIELDS}


def _row(records, ledgers):
    counted = [r for r in records if r['counted']]
    observed = [r for r in records if r['observed_in_window']]
    totals = _sum(counted)
    unknown = sum(l['unknown_events'] for l in ledgers)
    copies = sum(len(l['records']) for l in ledgers)
    return {**totals, 'totals': totals, 'observed_totals': _sum(observed),
            'usage_events': len(records) + unknown, 'counted_events': len(counted),
            'duplicates': sum(l['duplicates'] for l in ledgers) + max(0, copies - len(records)),
            'resets': sum(l['resets'] for l in ledgers),
            'unknown_events': unknown + sum(not r['counted'] for r in records),
            'coverage_status': 'available' if records and len(counted) == len(records) and not unknown else
                               'partial' if records or unknown else 'unavailable'}


def build_token_usage(file_results, sources=None, window=None):
    """Deduplicate all copies independently from tool-call snapshot selection."""
    groups = defaultdict(list)
    for row in file_results:
        ledger = row.get('token_usage')
        if not ledger or not (row.get('active') or ledger['records']):
            continue
        harness = str(row.get('source_id') or 'unknown').removesuffix('-archived')
        groups[(harness, ledger['session_id'])].append((row, ledger))
    records, sessions, receipts = [], [], {}
    rank = {'response': 3, 'claude_message': 2, 'cumulative': 1}
    for (harness, session_id), copies in groups.items():
        for _, ledger in copies:
            for receipt in ledger.get('claim_receipts', []):
                # Identical live/archive copies share one receipt. Preserve any
                # contradictory observations for the runtime's conflict check.
                identity = _key([harness, session_id, {k: v for k, v in receipt.items() if k != 'evidence'}])
                receipts.setdefault(identity, {**receipt, 'harness': harness, 'session_id': session_id})
        chosen_family = max((l['family'] for _, l in copies), key=lambda f: rank[f])
        eligible = [(r, l) for r, l in copies if l['family'] == chosen_family]
        if chosen_family == 'cumulative':
            # Different partial snapshots can generate overlapping deltas; do not add them.
            eligible = [max(eligible, key=lambda pair: (pair[1]['snapshot_count'], len(pair[1]['records'])))]
        unique = {}
        for source, ledger in eligible:
            for record in ledger['records']:
                ident = _key([harness, session_id, record['key']])
                old = unique.get(ident)
                if old is None:
                    unique[ident] = {**record, 'id': ident, 'harness': harness, 'session_id': session_id,
                                    'role': source.get('role'), 'source_id': source.get('source_id')}
                else:
                    old['metrics'] = _merge_metrics(old['metrics'], record['metrics'])
                    old['evidence'].extend(e for e in record['evidence'] if e not in old['evidence'])
                    # Use conservative bounds if archive copies disagree, never
                    # shorten an accounting interval to fit a task or day.
                    starts = [v for v in (old['started_at'], record['started_at']) if v is not None]
                    ends = [v for v in (old['ended_at'], record['ended_at']) if v is not None]
                    old['started_at'] = min(starts) if starts else None
                    old['ended_at'] = max(ends) if ends else None
                    start, end = ledger['window_start'], ledger['window_end']
                    contained = old['started_at'] is not None and old['ended_at'] is not None and start <= old['started_at'] <= old['ended_at'] < end
                    old['window_status'] = 'contained' if contained else 'unknown_start' if old['started_at'] is None else 'overlap'
                    old['counted'] = bool(contained and old['metrics']['input_tokens'] is not None and old['metrics']['output_tokens'] is not None and old.get('identity_known'))
                    old['coverage_status'] = 'available' if old['counted'] else 'partial'
                    old['observed_in_window'] = old['ended_at'] is not None and start <= old['ended_at'] < end
        selected = list(unique.values())
        row = _row(selected, [l for _, l in eligible])
        row.update({'harness': harness, 'session_id': session_id, 'role': copies[0][0].get('role'),
                    'source_id': copies[0][0].get('source_id'), 'file': copies[0][1]['file'],
                    'file_copies': len(copies), 'family': chosen_family,
                    'cost_observations': [v for _, l in eligible for v in l['cost_observations']]})
        sessions.append(row)
        records.extend(selected)
    by_harness = []
    harnesses = {s['harness'] for s in sessions}
    harnesses.update(str(s['id']).removesuffix('-archived') for s in sources or [])
    for harness in sorted(harnesses):
        own = [s for s in sessions if s['harness'] == harness]
        events = [r for r in records if r['harness'] == harness]
        counted = [r for r in events if r['counted']]
        observed = [r for r in events if r['observed_in_window']]
        totals = _sum(counted)
        specs = [s for s in sources or [] if str(s['id']).removesuffix('-archived') == harness]
        complete = bool(own) and all(s['coverage_status'] == 'available' for s in own)
        missing_roots = [s['id'] for s in specs if s.get('exists') is False]
        if missing_roots:
            complete = False
        by_harness.append({**totals, 'totals': totals, 'observed_totals': _sum(observed),
            'harness': harness, 'role': own[0]['role'] if own else specs[0].get('role') if specs else None,
            'session_count': len(own), 'observed_sessions': sum(s['usage_events'] > 0 for s in own),
            'missing_sessions': sum(s['usage_events'] == 0 for s in own),
            **{key: sum(s[key] for s in own) for key in ('usage_events', 'counted_events', 'duplicates', 'resets', 'unknown_events')},
            'coverage_status': 'available' if complete else 'partial' if events else 'unavailable',
            'missing_roots': missing_roots,
            'reported_costs': [v for r in observed for v in r.get('reported_costs', [])]})
    if window is None:
        windows = {(row['token_usage']['window_start'], row['token_usage']['window_end'])
                   for row in file_results if row.get('token_usage')}
        if len(windows) == 1:
            first, last = next(iter(windows))
            window = {'start': first, 'end': last}
    return {'schema_version': 1, 'source': 'reported_session_usage', 'window': window,
        'implementation_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'semantics': {'input_tokens': 'total input including cache subsets; Claude uncached input is retained separately',
            'cached_input_tokens': 'subset of input, never added again',
            'reasoning_output_tokens': 'subset of output, never added again',
            'totals': 'only entire known accounting intervals inside the HKT window',
            'observed_totals': 'whole reported events ending in the HKT window, including unknown-start or overlapping intervals',
            'attribution': 'session accounting intervals, not per-skill or per-tool costs; no proportional allocation'},
        'coverage': {'session_count': len(sessions), 'observed_sessions': sum(s['usage_events'] > 0 for s in sessions),
            'missing_sessions': sum(s['usage_events'] == 0 for s in sessions),
            'unknown_events': sum(s['unknown_events'] for s in sessions)},
        'physical_thread_version': 1, 'claim_receipt_version': 1, 'claim_receipts': list(receipts.values()),
        'by_harness': by_harness, 'sessions': sessions, 'records': records}


def markdown_usage(usage):
    if not usage:
        return ['', '## Reported token usage', '', 'No token ledger is available in this report.']
    def number(value):
        return 'N/A' if value is None else str(value)
    lines = ['', '## Reported token usage', '',
        'Contained totals include only entire known accounting intervals inside this HKT window. '
        'Observed-endpoint subtotals retain whole usage events ending in the window, including unknown starts or overlaps. '
        'Neither view estimates tokens or divides an interval across midnight or task boundaries.', '',
        '| Harness | Usage sessions / observed sessions | Contained input / output | Contained cache-read input | Observed-endpoint input / output | Counted / observed events | Coverage |',
        '|---|---:|---|---:|---|---:|---|']
    details = []
    for row in usage.get('by_harness', []):
        observed = row['observed_totals']
        name = str(row['harness']).replace('|', '\\|')
        lines.append(f"| {name} | {row['observed_sessions']} / {row['session_count']} | "
            f"{number(row['input_tokens'])} / {number(row['output_tokens'])} | {number(row['cached_input_tokens'])} | "
            f"{number(observed['input_tokens'])} / {number(observed['output_tokens'])} | "
            f"{row['counted_events']} / {row['usage_events']} | {row['coverage_status']} |")
        details.append(f"- {name}: missing usage in {row['missing_sessions']} sessions; "
            f"duplicate observations={row['duplicates']}; counter resets={row['resets']}; "
            f"unknown or unattributable events={row['unknown_events']}.")
    lines += [''] + details
    lines += ['', 'Cache-read and cache-creation counts are subsets of total input. Reasoning tokens are a subset of output. '
        'Do not add those subsets again. Missing counts remain unknown; charges and currency are retained only when reported. '
        'Usage is not assigned to an individual skill or plugin by call count.']
    return lines
