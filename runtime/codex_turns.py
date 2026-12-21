"""Count local, human-initiated Codex turns without persisting message content."""
from collections import Counter, defaultdict
from datetime import datetime
import json
import os
import re
from threading import Lock

from token_imports import HKT, event as usage_event

PROJECT = re.compile(r'用友|(?<![a-z0-9])(?:sample|hewitt|yoncode|yonyou|yonbip)(?![a-z0-9])', re.I)


def human_session(meta):
    return (meta.get('source') in ('vscode', 'cli') and
            meta.get('thread_source') in (None, 'user') and
            meta.get('originator') != 'codex-app-server-sdk')


def human_start(event):
    trigger = (event.get('turn_attribution') or {}).get('turn_trigger')
    return trigger in (None, 'composer', 'queue', 'remote_android')


def first_original(meta):
    marker = meta.get('subagent_history_start_ordinal') if meta.get('forked_from_id') else None
    return marker if type(marker) is int and marker > 0 else 1


def _usage(stamp, model, counters):
    return usage_event(stamp, model, counters['input_tokens'], counters.get('cached_input_tokens', 0),
                       counters.get('cache_write_input_tokens', 0), counters['output_tokens'],
                       total=counters.get('total_tokens'))


def read_turns(path):
    turns = {}
    responses = {}
    legacy = {}
    has_receipts = False
    project = False
    allowed = set()
    skipped = 0
    with path.open('rb') as stream:
        meta = json.loads(stream.readline())['payload']
        interactive = human_session(meta)
        by_turn = defaultdict(set)
        model_by_turn = {}
        active_turn = None
        first = first_original(meta)
        for ordinal, line in enumerate(stream, start=1):
            if ordinal < first:
                continue
            if not line.endswith(b'\n'):
                continue
            prefix = line[:240]
            try:
                if b'"turn_context"' in prefix or b'"token_usage_record"' in prefix:
                    record = json.loads(line)
                    context = record['payload']
                    if context.get('turn_id') and context.get('model'):
                        model_by_turn[context['turn_id']] = context['model']
                    if record['type'] == 'token_usage_record' and context.get('usage'):
                        has_receipts = True
                        legacy.clear()
                        u = context['usage']
                        stamp = record['timestamp']
                        turn = context.get('turn_id') or active_turn
                        ident = context.get('response_id') or (meta['id'], turn, stamp)
                        responses[ident] = _usage(stamp, context.get('model') or model_by_turn.get(turn), u)
                    continue
                if b'"event_msg"' not in prefix:
                    continue
                if not any(kind in prefix for kind in (b'"item_completed"', b'"task_started"', b'"token_count"')):
                    continue
                record = json.loads(line)
                if record['type'] != 'event_msg':
                    continue
                event = record['payload']
                if event['type'] == 'task_started':
                    active_turn = event['turn_id']
                if not has_receipts and event['type'] == 'token_count':
                    # Older rollouts only have token_count. Quota updates may
                    # repeat the same cumulative watermark. Never add the
                    # cumulative total or count it alongside response receipts.
                    info = event.get('info') or {}
                    total = (info.get('total_token_usage') or {}).get('total_tokens')
                    last = info.get('last_token_usage')
                    if type(total) is int and total > 0 and last:
                        turn = event.get('turn_id') or active_turn
                        key = (meta['id'], total)
                        if key not in legacy:
                            legacy[key] = _usage(record['timestamp'], model_by_turn.get(turn), last)
                minute = int(datetime.fromisoformat(record['timestamp']).timestamp()) // 60
                by_turn[event.get('turn_id') or active_turn].add(minute)
                if not interactive:
                    continue
                if event['type'] == 'task_started':
                    if human_start(event):
                        allowed.add(event['turn_id'])
                    continue
                if event['type'] != 'item_completed' or event['item']['type'] != 'UserMessage':
                    continue
                turn = event['turn_id']
                if turn not in allowed or event.get('thread_id') != meta['id']:
                    continue
                hour = datetime.fromisoformat(record['timestamp']).astimezone(HKT).isoformat()[:13]
                turns.setdefault(turn, hour)
                if not project:
                    project = any(PROJECT.search(part['text']) for part in event['item']['content']
                                  if part.get('type') == 'text')
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                skipped += 1
    minutes = defaultdict(set)
    for turn, stamps in by_turn.items():
        minutes[model_by_turn.get(turn)].update(stamps)
    return meta["id"], turns, project, skipped, minutes, model_by_turn, responses if has_receipts else legacy


class CodexTurns:
    def __init__(self, roots):
        self.roots = roots
        self.cache = {}
        self.lock = Lock()

    def daily(self, activity=None, models=None, turn_models=None, usage=None, extra_files=None):
        with self.lock:
            cache = {}
            sessions = defaultdict(dict)
            projects = set()
            skipped = 0
            seen_paths = set()
            files = []
            for root in self.roots:
                if root.is_dir():
                    files.extend(root.rglob('*.jsonl'))
            if extra_files:
                files.extend(extra_files)
            for path in files:
                norm = os.path.normcase(os.path.abspath(str(path)))
                if norm in seen_paths:
                    continue
                seen_paths.add(norm)
                try:
                    stat = path.stat()
                    key = (path, stat.st_size, stat.st_mtime_ns)
                    if key not in self.cache:
                        self.cache[key] = read_turns(path)
                    cache[key] = self.cache[key]
                    session, items, project, errors, minutes, identities, responses = cache[key]
                    if usage is not None:
                        usage.update(responses)
                    if turn_models is not None:
                        for turn, hour in items.items():
                            turn_models[session, turn] = (hour, identities.get(turn))
                    for model, stamps in minutes.items():
                        if activity is not None:
                            activity.update(stamps)
                        if models is not None:
                            models[model].update(stamps)
                    skipped += errors
                    sessions[session].update(items)
                    if project:
                        projects.add(session)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    skipped += 1
            self.cache = cache
        days, hours = defaultdict(Counter), defaultdict(Counter)
        for session, turns in sessions.items():
            for hour in turns.values():
                for bucket in (hours[hour], days[hour[:10]]):
                    bucket['total'] += 1
                    if session in projects:
                        bucket['project'] += 1
        return {'days': days, 'hours': hours, 'first': min(days, default=None), 'skipped': skipped,
                'today': datetime.now(HKT).date().isoformat()}
