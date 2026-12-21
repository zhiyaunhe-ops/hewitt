"""Read-only work-item outcomes and measured lifetime resource use.

Daily completion cohorts and daily session usage are intentionally separate.
Nothing in this projection claims work, verifies files again, or invokes a model.
"""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import hashlib
import math
from pathlib import Path
import sqlite3
import statistics
import time
from typing import NamedTuple

HKT = timezone(timedelta(hours=8))
FIELDS = ('input_tokens', 'output_tokens', 'cached_input_tokens')
ACTIONS = ('item_added', 'plan_revised', 'claimed', 'session_bound', 'deferred',
           'completed', 'outcome_unknown', 'lease_expired', 'resolved',
           'event_woke_item', 'timer_woke_item', 'manually_woken',
           'work_superseded', 'validator_configured')


def _json(value):
    try:
        result = json.loads(value) if isinstance(value, str) else value
        return result if isinstance(result, dict) else {}
    except (TypeError, ValueError):
        return {}


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _stats(values):
    values = [v for v in values if v is not None]
    return {'total': sum(values) if values else None,
            'p50': statistics.median(values) if values else None, 'samples': len(values)}


class EfficiencySnapshot(NamedTuple):
    items: list
    tasks: dict
    events: list
    contacts: dict
    attempts: list
    labels: dict
    validators: dict
    runs: dict
    sequence: int


def _snapshot(db, cutoff):
    """One SQLite read transaction, without Store.tx's writer reservation."""
    with closing(sqlite3.connect(Path(db).resolve().as_uri() + '?mode=ro', uri=True)) as con:
        con.row_factory = sqlite3.Row
        con.execute('BEGIN')
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        items = [dict(r) for r in con.execute('SELECT id,task_id,title,kind FROM items')]
        tasks = {r['id']: dict(r) for r in con.execute('SELECT id,title,created FROM tasks')}
        slots = ','.join('?' for _ in ACTIONS)
        events = [dict(r) for r in con.execute(
            f'SELECT seq,task_id,item_id,action,data,at FROM events WHERE at<? AND action IN ({slots}) ORDER BY seq',
            (cutoff, *ACTIONS))]
        contacts = {(r['item_id'], r['generation']): dict(r) for r in con.execute('SELECT * FROM claim_activity')} if 'claim_activity' in tables else {}
        attempts = [dict(r) for r in con.execute('SELECT * FROM attempts WHERE started<?', (cutoff,))] if 'attempts' in tables else []
        labels = {r['task_id']: dict(r) for r in con.execute('SELECT * FROM task_classification')} if 'task_classification' in tables else {}
        validators = {r['item_id']: dict(r) for r in con.execute('SELECT * FROM item_validators')} if 'item_validators' in tables else {}
        runs = {r['item_id']: _json(r['snapshot']) for r in con.execute('SELECT * FROM runs')} if 'runs' in tables else {}
        sequence = con.execute('SELECT COALESCE(MAX(seq),0) FROM events WHERE at<?', (cutoff,)).fetchone()[0]
    return EfficiencySnapshot(items, tasks, events, contacts, attempts, labels, validators, runs, sequence)


def _acceptance(event, validator, run):
    evidence = event['data']
    checks = evidence.get('checks')
    spec = validator and validator.get('updated', float('inf')) <= event['at']
    if (spec and evidence.get('source') == 'independent item validators' and
            isinstance(checks, list) and checks and all(c.get('passed') is True for c in checks if isinstance(c, dict)) and
            all(isinstance(c, dict) for c in checks)):
        return True, 'independent_validator'
    saved = evidence.get('memory_run')
    if isinstance(saved, dict) and run and saved == run:
        feedback = run.get('feedback') or {}
        verification = feedback.get('verification') or {}
        if (run.get('status') == 'completed' and feedback.get('outcome') == 'succeeded' and
                not run.get('pendingCommands') and run.get('feedbackRequired') is False and
                feedback.get('decision') in ('confirmed', 'learned', 'corrected', 'no-change') and
                verification.get('commandId') in feedback.get('evidenceCommandIds', []) and
                verification.get('commandId') and 'path' in verification and 'equals' in verification):
            return True, 'recorder_run'
    return False, 'caller_assertion'


def _timeline(item, events, contacts, cutoff):
    born, state, phase_at, waiting = None, 'pending', None, 0
    claims, completion, evidence = [], None, []
    for event in events:
        action, at, data = event['action'], event['at'], event['data']
        if action == 'item_added':
            born = at if born is None else born
            phase_at = at if phase_at is None else phase_at
            continue
        next_state = None
        if action == 'claimed':
            if claims and claims[-1]['ended_at'] is None:
                claims[-1]['ended_at'] = at
                claims[-1]['end_reason'] = 'next_claim'
            generation = data.get('attempt', len(claims) + 1)
            claims.append({'generation': generation, 'worker': data.get('worker'), 'started_at': at, 'ended_at': None,
                           'lease_until': _number(data.get('lease_until')), 'end_reason': None,
                           'bindings': [(at, data['session_id'])] if data.get('session_id') else []})
            next_state = 'running'
        elif action == 'session_bound' and claims:
            if data.get('session_id'):
                claims[-1]['bindings'].append((at, data['session_id']))
        elif action == 'deferred':
            next_state = data.get('state', 'pending')
        elif action == 'completed':
            completion, next_state = event, 'completed'
        elif action in ('outcome_unknown', 'lease_expired'):
            next_state = 'needs_verification'
        elif action == 'resolved' and data.get('decision') == 'retry':
            next_state = 'pending'
        elif action in ('event_woke_item', 'timer_woke_item', 'manually_woken'):
            next_state = 'pending'
        elif action == 'work_superseded' and state not in ('running', 'needs_verification', 'completed'):
            next_state = 'superseded'
        if next_state is not None:
            if phase_at is not None and state in ('waiting', 'blocked'):
                waiting += max(0, at - phase_at)
            if state == 'running' and next_state != 'running' and claims and claims[-1]['ended_at'] is None:
                claims[-1].update(ended_at=at, end_reason=action)
            state, phase_at = next_state, at
        if action in ('claimed', 'completed', 'deferred', 'session_bound', 'lease_expired', 'outcome_unknown'):
            evidence.append({'source': 'events', 'seq': event['seq'], 'at': at, 'action': action})
    # Versioned plans record creation in plan_revised rather than item_added.
    if born is None:
        plan = next((e for e in events if e['action'] == '_plan_created'), None)
        if plan:
            born = plan['at']
    end = completion['at'] if completion else cutoff
    if state in ('waiting', 'blocked') and phase_at is not None:
        waiting += max(0, end - phase_at)
    known, observed = True, 0
    for claim in claims:
        contact = contacts.get((item['id'], claim['generation']), {})
        cap = (contact.get('lease_until') if contact.get('last_contact', float('inf')) < cutoff
               else None) or claim['lease_until']
        terminal = claim['ended_at']
        if terminal is None and contact.get('last_contact', 0) >= cutoff:
            known = False  # the latest heartbeat cannot reconstruct a past lease
        uncertain_end = claim['end_reason'] in ('lease_expired', 'next_claim') or terminal is None
        if cap is None and uncertain_end:
            known = False
            stop = claim['started_at']
        else:
            stop = min(terminal or end, cap) if cap is not None else terminal
        claim['effective_end'] = max(claim['started_at'], min(stop, end))
        observed += claim['effective_end'] - claim['started_at']
        # Old claim(session_id=...) calls did not emit binding events. A current
        # item column cannot establish which older generation owned a session.
    lifetime = max(0, end - born) if born is not None else None
    return {'state': state, 'born': born, 'completion': completion, 'claims': claims,
            'time': {'lifetime_seconds': lifetime, 'claimed_seconds': observed if claims and known else None,
                     'observed_claimed_seconds': observed if claims else None,
                     'waiting_seconds': waiting,
                     'unclassified_seconds': max(0, lifetime - observed - waiting) if lifetime is not None and known else None,
                     'coverage': 'complete' if lifetime is not None and claims and known else 'partial'},
            'evidence': evidence}


def _usage_for_claim(attempts, cutoff):
    known = {key: [] for key in FIELDS}
    complete = True
    sources = []
    for attempt in attempts:
        usage = {}
        finished = attempt.get('finished') is not None and attempt['finished'] < cutoff
        observed_at = _number(_json(attempt.get('usage')).get('_observed_at'))
        if finished or observed_at is not None and observed_at < cutoff:
            usage = _json(attempt.get('usage')) or _json(_json(attempt.get('detail')).get('usage'))
        scope = usage.get('scope') or usage.get('usage_scope') or usage.get('aggregation')
        if scope in ('session', 'session_cumulative', 'thread_cumulative', 'cumulative'):
            usage = {}
        semantics = usage.get('input_tokens_semantics')
        dsh = usage.get('source') == 'dsh-headless' or attempt.get('provider') == 'dsh-headless'
        # The legacy DSH adapter keeps only the last step with usage and
        # substitutes zero for missing output. Its positive counts are lower bounds.
        legacy_dsh_step = dsh and scope != 'per_attempt'
        if legacy_dsh_step and usage.get('output_tokens') == 0:
            usage = {**usage, 'output_tokens': None}
        normalized_input = True
        if semantics == 'excludes_cache':
            counts = [_number(usage.get(key)) for key in ('input_tokens', 'cached_input_tokens', 'cache_creation_input_tokens')]
            normalized_input = all(value is not None for value in counts)
            if normalized_input:
                usage = {**usage, 'input_tokens': sum(counts)}
        elif semantics == 'provider_reported_unspecified':
            normalized_input = False
        for key in FIELDS:
            value = _number(usage.get(key))
            if key == 'input_tokens' and not normalized_input:
                value = None
            if value is not None:
                known[key].append(value)
        attempt_total = not dsh or (scope == 'per_attempt' and semantics in ('includes_cache', 'excludes_cache'))
        complete = complete and finished and attempt_total and normalized_input and all(_number(usage.get(key)) is not None for key in FIELDS[:2])
        sources.append({'source': 'attempts', 'request_id': attempt['id'],
                        'status': attempt['status'], 'generation': attempt['generation']})
    return known, bool(attempts) and complete, sources


def _tokens(claims, attempts, allocated, cutoff):
    values = {key: [] for key in FIELDS}
    complete, missing, sources, has_usage = bool(claims), 0, [], False
    for claim in claims:
        rows = [a for a in attempts if a['generation'] == claim['generation']]
        known, covered, refs = _usage_for_claim(rows, cutoff)
        if rows:
            for key in FIELDS:
                values[key].extend(known[key])
            sources.extend(refs)
            has_usage = has_usage or any(known.values())
        else:
            records = allocated.get((claim['item_id'], claim['generation']), [])
            covered = False  # observed log intervals cannot prove missing calls do not exist
            for record in records:
                for key in FIELDS:
                    value = _number((record.get('metrics') or {}).get(key))
                    if value is not None:
                        values[key].append(value)
                        has_usage = True
                sources.append({'source': 'session_log', 'record_id': record.get('id'),
                                'harness': record.get('harness'), 'session_id': record.get('session_id'),
                                'evidence': record.get('evidence'),
                                **({'claim_receipt': record['claim_receipt']} if 'claim_receipt' in record else {})})
        complete = complete and covered
        missing += not covered
    result = {'coverage': 'complete' if complete else 'partial' if has_usage else 'unknown',
              'source': 'native_attempts' if complete else 'observed_records' if has_usage else None,
              'missing_claims': missing, 'evidence': sources}
    for key in FIELDS:
        result['observed_' + key] = sum(values[key]) if values[key] else None
        result[key] = sum(values[key]) if complete and values[key] and (key != 'cached_input_tokens' or len(values[key]) == len(attempts)) else None
    return result


def _summary(rows):
    completed = [r for r in rows if r['in_completion_cohort']]
    accepted = [r for r in completed if r['accepted']]
    full = [r for r in accepted if r['tokens']['coverage'] == 'complete']
    first = sum(r['claim_count'] == 1 for r in accepted)
    tokens = {'covered_items': len(full),
              'partial_items': sum(r['tokens']['coverage'] == 'partial' for r in accepted),
              'unknown_items': sum(r['tokens']['coverage'] == 'unknown' for r in accepted),
              'tokens_per_accepted_item': (sum(r['tokens']['input_tokens'] + r['tokens']['output_tokens'] for r in full) / len(full)) if full else None}
    for key in FIELDS:
        observed = [r['tokens']['observed_' + key] for r in accepted if r['tokens']['observed_' + key] is not None]
        tokens['observed_' + key] = sum(observed) if observed else None
        tokens[key] = sum(r['tokens'][key] for r in full) if accepted and len(full) == len(accepted) and all(r['tokens'][key] is not None for r in full) else None
    return {'accepted_items': len(accepted), 'completed_items': len(completed),
            'asserted_completions': len(completed) - len(accepted),
            'first_claim_accepted_items': first,
            'multi_claim_accepted_items': sum(r['claim_count'] > 1 for r in accepted),
            'first_claim_acceptance_rate': first / len(accepted) if accepted and all(r['claim_count'] for r in accepted) else None,
            'needs_verification_items': sum(r['state'] == 'needs_verification' for r in rows),
            'time': {key: _stats([r['time'][key] for r in accepted])
                     for key in ('lifetime_seconds', 'claimed_seconds', 'waiting_seconds')}, 'tokens': tokens}


class ClaimWindow(NamedTuple):
    key: tuple
    start: float
    stop: float
    harness: str | None = None
    conflicting: bool = False
    receipt: dict | None = None


def _index_windows(item, claim, attempts, receipts, windows):
    start, stop = claim['started_at'], claim['effective_end']
    key = (item['id'], claim['generation'])
    explicit = {session for _, session in claim['bindings']}
    matched = []
    for row in receipts:
        if (row.get('task_id') == item['task_id'] and row.get('worker') == claim['worker'] and
                claim['lease_until'] is not None and row.get('lease_until') == claim['lease_until'] and
                _number(row.get('called_at')) is not None and _number(row.get('received_at')) is not None and
                row['called_at'] <= start <= row['received_at'] and row.get('harness') and row.get('session_id')):
            matched.append(row)
    owners = {(r['harness'], r['session_id']) for r in matched}
    conflict = len(owners) > 1 or any(
        (explicit and r['session_id'] not in explicit) or r.get('bound_session_id') not in (None, r['session_id'])
        for r in matched)
    for bound, session in claim['bindings']:
        windows[session].append(ClaimWindow(key, bound, stop, conflicting=conflict))
    for r in matched:
        locator = {'call_id': r.get('call_id'), **(r.get('evidence') or {})}
        windows[r['session_id']].append(ClaimWindow(key, start, stop, r['harness'], conflict, locator))
    for attempt in attempts:
        if attempt['generation'] == claim['generation'] and attempt.get('provider_session_id'):
            windows[attempt['provider_session_id']].append(ClaimWindow(key, max(start, attempt['started']), stop))


def _match_record(record, windows, harnesses):
    session, harness = record.get('session_id'), record.get('harness')
    if not record.get('identity_known', True) or not all((session, harness, record.get('id'))):
        return None, None, 'unknown_identity'
    if len(harnesses[session]) != 1:
        return None, None, 'ambiguous_session'
    begin, end = _number(record.get('started_at')), _number(record.get('ended_at'))
    if begin is None or end is None or begin > end:
        return None, None, 'unknown_interval'
    owners = [w for w in windows.get(session, []) if w.harness in (None, harness)]
    if not owners:
        return None, None, 'unbound_session'
    overlapping = [w for w in owners if w.start <= end and begin <= w.stop]
    if any(w.conflicting for w in overlapping):
        return None, None, 'conflicting_receipt'
    if len({w.key for w in overlapping}) > 1:
        return None, None, 'ambiguous_claim'
    for window in reversed(overlapping):
        if window.start <= begin and end <= window.stop:
            return window.key, window.receipt, None
    return None, None, 'outside_claim_interval'


def _cohort(snapshot, start, boundary, cutoff, token_usage):
    """Project outcomes at a cutoff, even when the snapshot includes later days."""
    items, tasks, events, contacts, attempts, labels, validators, runs, _ = snapshot
    histories, by_item = defaultdict(list), defaultdict(list)
    for event in events:
        if event['at'] >= cutoff:
            continue
        event['data'] = _json(event['data'])
        if event['item_id']:
            histories[event['item_id']].append(event)
        elif event['action'] == 'plan_revised':
            for ident in event['data'].get('created', []):
                histories[ident].append({**event, 'item_id': ident, 'action': '_plan_created'})
    for attempt in attempts:
        if attempt['started'] < cutoff:
            by_item[attempt['item_id']].append(attempt)
    timelines, claim_windows, receipts = {}, defaultdict(list), defaultdict(list)
    for receipt in (token_usage or {}).get('claim_receipts', []):
        if _number(receipt.get('received_at')) is not None and receipt['received_at'] < cutoff:
            receipts[(receipt.get('item_id'), receipt.get('generation'))].append(receipt)
    for item in items:
        history = histories[item['id']]
        if not history:
            continue
        timeline = _timeline(item, history, contacts, cutoff)
        timelines[item['id']] = timeline
        for claim in timeline['claims']:
            claim['item_id'] = item['id']
            _index_windows(item, claim, by_item[item['id']], receipts[(item['id'], claim['generation'])], claim_windows)
    allocated, unassigned, suppressed, seen = defaultdict(list), [], 0, set()
    session_harnesses, reasons = defaultdict(set), Counter()
    for record in (token_usage or {}).get('records', []):
        session_harnesses[record.get('session_id')].add(record.get('harness'))
    for index, record in enumerate((token_usage or {}).get('records', [])):
        ident = (record.get('harness'), record.get('session_id'), record.get('id') or ('unidentified', index))
        if ident in seen:
            continue
        seen.add(ident)
        end = _number(record.get('ended_at'))
        if end is not None and end >= cutoff:
            continue
        key, receipt, reason = _match_record(record, claim_windows, session_harnesses)
        if reason:
            reasons[reason] += 1
            unassigned.append({**record, 'reason': reason})
        elif any(a['generation'] == key[1] for a in by_item[key[0]]):
            suppressed += 1
        else:
            allocated[key].append({**record, 'claim_receipt': receipt} if receipt else record)
    rows = []
    for item in items:
        if item['id'] not in timelines:
            continue
        timeline = timelines[item['id']]
        completion = timeline['completion']
        completed_at = completion['at'] if completion else None
        in_cohort = completed_at is not None and start <= completed_at < boundary
        # Include completions and work observed during this day, not the entire backlog.
        active = any(c['started_at'] < cutoff and c['effective_end'] > start for c in timeline['claims'])
        changed = any(start <= e['at'] < boundary for e in histories[item['id']])
        if not (in_cohort or active or changed or (timeline['state'] in ('waiting', 'blocked', 'needs_verification') and not completion)):
            continue
        accepted, source = _acceptance(completion, validators.get(item['id']), runs.get(item['id'])) if completion else (False, None)
        label = labels.get(item['task_id'], {})
        project = label.get('project_tag') or ('做着好玩' if label.get('for_fun') else '未分项目')
        tokens = _tokens(timeline['claims'], by_item[item['id']], allocated, cutoff)
        rows.append({'item_id': item['id'], 'task_id': item['task_id'], 'title': item['title'],
                     'task_title': tasks.get(item['task_id'], {}).get('title'),
                     'project_tag': project, 'kind': item['kind'], 'state': timeline['state'],
                     'accepted': accepted, 'acceptance_source': source,
                     'in_completion_cohort': in_cohort, 'completed_at': completed_at,
                     'claim_count': len(timeline['claims']), 'provider_attempt_count': len(by_item[item['id']]),
                     'time': timeline['time'], 'tokens': tokens, 'evidence': timeline['evidence'][-12:]})
    usage = {'records': len(unassigned), 'suppressed_native_records': suppressed, 'reason_counts': dict(reasons),
             'linked_log_records': sum(map(len, allocated.values())),
             'claim_receipts_available': (token_usage or {}).get('claim_receipt_version') == 1}
    for key in FIELDS:
        values = [_number((r.get('metrics') or {}).get(key)) for r in unassigned]
        usage[key] = sum(v for v in values if v is not None) if any(v is not None for v in values) else None
    usage['evidence'] = [{'id': r.get('id'), 'harness': r.get('harness'), 'session_id': r.get('session_id'),
                          'reason': r['reason'], 'evidence': r.get('evidence')} for r in unassigned[:20]]
    return rows, usage


def daily_summaries(db, usage_by_day, now=None):
    """Read the ledger once for a comparison. Each date keeps its own HKT
    cutoff, session evidence and claim history, including pre-window claims."""
    now = time.time() if now is None else now
    starts = {day: datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=HKT).timestamp()
              for day in usage_by_day}
    snapshot = _snapshot(db, min(now, max(starts.values()) + 86400))
    results = {}
    for day, start in starts.items():
        end = start + 86400
        rows, _ = _cohort(snapshot, start, end, min(end, now), usage_by_day[day])
        results[day] = _summary(rows)
    return results


def build_report(db, date, token_usage=None, now=None, *, window_days=1):
    """Build selected-day completions with lifetime costs, not a daily-cost ratio."""
    now = time.time() if now is None else now
    start = datetime.strptime(date, '%Y-%m-%d').replace(tzinfo=HKT).timestamp()
    if datetime.fromtimestamp(start, HKT).date().isoformat() != date or start > now:
        raise ValueError('请选择今天或更早的 HKT 日期。')
    boundary = start + 86400
    start -= (window_days - 1) * 86400
    cutoff = min(boundary, now)
    snapshot = _snapshot(db, cutoff)
    rows, usage = _cohort(snapshot, start, boundary, cutoff, token_usage)
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row['project_tag'], row['kind'])].append(row)
    return {'schema_version': 1, 'date': date, 'as_of': cutoff, 'unit': 'work_item',
            'implementation_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'window': {'start': start, 'end': cutoff, 'completeness': 'complete' if now >= boundary else 'partial'},
            'snapshot': {'database': str(Path(db).resolve()), 'event_sequence': snapshot.sequence,
                         'labels': 'current project labels; outcome/time events as of cutoff'},
            'summary': _summary(rows),
            'groups': [{'project_tag': project, 'kind': kind, **_summary(group)}
                       for (project, kind), group in sorted(grouped.items())],
            'items': sorted(rows, key=lambda r: (not r['in_completion_cohort'], -(r['completed_at'] or 0), r['title'])),
            'unattributed_usage': usage,
            'provider_attempt_statuses': dict(Counter(a['status'] if a.get('finished') is not None and a['finished'] < cutoff else 'running_as_of_cutoff'
                                                     for a in snapshot.attempts if start <= a['started'] < boundary)),
            'limitations': [
                '验收队列按所选日期的完成时间选取；耗时和用量统计其整个工作周期，单位为工作项。',
                '首次领取验收占比仅以已验收工作项为分母；多次领取可能是正常接续，不能直接算作失败或返工。',
                '领取耗时包含思考和工具等待，不是CPU时间；未记录的阶段、过期后的工作和历史绑定均不推测。',
                '完整Token效率仅使用所有领取轮次都有原生执行器用量的已验收样本；已关联日志只提供部分已观测用量。',
                '失败和不确定的原生尝试保留在消耗中；缓存输入是输入的子集，不再次相加。',
                '当天日志用量与验收工作项的完整消耗分开；缺失、跨界或无绑定记录不平均分给任务或插件。',
                '不同项目和工作范围不能直接排名；本页不计算综合质量分或推测节省比例。']}
