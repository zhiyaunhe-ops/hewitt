"""Per-attempt execution evidence capture, redaction, and on-demand drill-down (TODO 6).

Keeps the main supervisor agent's context lean by storing only a compact per-attempt
locator index in item.checkpoint while persisting redacted tool calls, tool errors,
and artifact/browser references per attempt in SQLite + bounded JSONL trace files.
Never overwrites prior attempt evidence on retry, and explicitly marks adapter trace
gaps as unavailable instead of fabricating details.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import time
import uuid


SCHEMA = '''
CREATE TABLE IF NOT EXISTS attempt_evidence (
 id TEXT PRIMARY KEY,
 task_id TEXT NOT NULL REFERENCES tasks(id),
 item_id TEXT NOT NULL REFERENCES items(id),
 attempt INTEGER NOT NULL,
 session_id TEXT,
 adapter TEXT NOT NULL,
 trace_status TEXT NOT NULL,
 trace_path TEXT,
 tool_call_count INTEGER NOT NULL DEFAULT 0,
 error_count INTEGER NOT NULL DEFAULT 0,
 artifact_refs TEXT NOT NULL DEFAULT '[]',
 summary TEXT NOT NULL DEFAULT '{}',
 created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS attempt_evidence_by_item
 ON attempt_evidence(item_id, attempt, created);
'''

_SECRET_KEY_RE = re.compile(
    r'(?:cookie|authorization|bearer|password|passwd|secret|api[_-]?key|access[_-]?token|claim[_-]?token|'
    r'refresh[_-]?token|session[_-]?token|jsessionid|yht_access_token|private[_-]?key|credential)',
    re.IGNORECASE,
)

_SECRET_INLINE_PATTERNS = (
    (re.compile(r'(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s"\';,]+'), r'\1[REDACTED]'),
    (re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}'), r'\1[REDACTED]'),
    (re.compile(r'(?i)((?:cookie|set-cookie)\s*[:=]\s*)[^\r\n]+'), r'\1[REDACTED]'),
    (re.compile(r'(?i)((?:password|passwd|secret|api[_-]?key|access[_-]?token|claim[_-]?token|yht_access_token|jsessionid)["\']?\s*[:=]\s*["\']?)[^\s"\';,&]+'), r'\1[REDACTED]'),
)

_ARTIFACT_REF_RE = re.compile(
    r'(?:[A-Za-z]:[\\/][^\s"\'<>|]+?\.(?:png|jpe?g|webp|pdf|json|jsonl|log|txt|csv|xlsx|xlsm|md|html)|'
    r'(?:evidence|work|artifacts|screenshots)[\\/][^\s"\'<>|]+?\.(?:png|jpe?g|webp|pdf|json|jsonl|log|txt|csv|xlsx|xlsm|md|html)|'
    r'https?://[^\s"\'<>]+/memory/runs/[A-Za-z0-9-]+)',
    re.IGNORECASE,
)

MAX_EVENT_TEXT = 1200
MAX_EVENTS_PER_ATTEMPT = 300


def _pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def redact_text(value, *, depth=0):
    if not isinstance(value, str):
        return value
    if depth > 6:
        return '[truncated-depth]'
    # Tool content is often JSON serialized inside another JSON string. Redact
    # its decoded keys recursively before persisting any trace text.
    stripped = value.strip()
    if stripped[:1] in ('{', '[', '"'):
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            pass
        else:
            value = json.dumps(redact_value(parsed, depth=depth + 1), ensure_ascii=False)
    out = value
    for pattern, repl in _SECRET_INLINE_PATTERNS:
        out = pattern.sub(repl, out)
    if len(out) > MAX_EVENT_TEXT:
        out = out[:MAX_EVENT_TEXT] + '…[truncated]'
    return out


def redact_value(value, *, depth=0):
    if depth > 6:
        return '[truncated-depth]'
    if isinstance(value, str):
        return redact_text(value, depth=depth)
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            key_str = str(k)
            if _SECRET_KEY_RE.search(key_str):
                cleaned[key_str] = '[REDACTED]'
            else:
                cleaned[key_str] = redact_value(v, depth=depth + 1)
        return cleaned
    if isinstance(value, list):
        return [redact_value(v, depth=depth + 1) for v in value[:40]]
    return value


def extract_artifact_refs(value, *, out=None):
    if out is None:
        out = []
    if isinstance(value, str):
        for match in _ARTIFACT_REF_RE.findall(value):
            if match not in out:
                out.append(match)
    elif isinstance(value, dict):
        for v in value.values():
            extract_artifact_refs(v, out=out)
    elif isinstance(value, list):
        for v in value:
            extract_artifact_refs(v, out=out)
    return out


class AttemptTraceCollector:
    """Collect redacted YonCode / adapter events during one attempt."""

    INTERESTING_UPDATES = frozenset({
        'tool_call',
        'tool_call_update',
        'tool_summary',
        'plan',
        'subagent_started',
        'subagent_finished',
        'error',
    })

    def __init__(self, *, item_id, attempt, adapter='yoncode'):
        self.item_id = item_id
        self.attempt = int(attempt)
        self.adapter = adapter
        self.events = []
        self.tool_ids = set()
        self.error_count = 0
        self.artifact_refs = []
        self.dropped_events = 0

    def record_update(self, event):
        if not isinstance(event, dict):
            return
        kind = event.get('sessionUpdate') or event.get('type')
        if kind not in self.INTERESTING_UPDATES:
            return
        if len(self.events) >= MAX_EVENTS_PER_ATTEMPT:
            self.dropped_events += 1
            return
        sanitized = redact_value(event)
        entry = {'at': time.time(), 'kind': kind}
        for field in ('toolCallId', 'title', 'status', 'kind', 'name', 'error', 'message', 'result', 'output', 'content', 'input', 'arguments', 'summary'):
            if field in sanitized and field != 'kind':
                entry[field] = sanitized[field]
        if 'kind' in sanitized and sanitized['kind'] != kind:
            entry['tool_kind'] = sanitized['kind']
        if entry.get('toolCallId'):
            self.tool_ids.add(str(entry['toolCallId']))
        is_error = (
            kind == 'error'
            or str(entry.get('status', '')).lower() in ('failed', 'error', 'cancelled')
            or bool(entry.get('error'))
        )
        if is_error:
            self.error_count += 1
        extract_artifact_refs(sanitized, out=self.artifact_refs)
        self.events.append(entry)

    def note_reply(self, reply_text, *, receipt=None):
        if isinstance(reply_text, str):
            extract_artifact_refs(redact_text(reply_text), out=self.artifact_refs)
        if receipt is not None:
            extract_artifact_refs(redact_value(receipt), out=self.artifact_refs)

    def finalize(self, *, db_path, session_id=None, stop_reason=None, error=None):
        if error:
            self.error_count += 1
            self.events.append({'at': time.time(), 'kind': 'adapter_error', 'error': redact_text(str(error))})
        has_adapter_events = bool(self.events)
        trace_status = 'captured' if has_adapter_events else 'unavailable_from_adapter'
        trace_path = None
        if has_adapter_events and db_path:
            base = Path(db_path).resolve().parent / 'attempt-evidence' / self.item_id
            base.mkdir(parents=True, exist_ok=True)
            stamp = int(time.time() * 1000)
            file_path = base / f'attempt-{self.attempt:03d}-{stamp}-{uuid.uuid4().hex[:12]}.jsonl'
            with file_path.open('x', encoding='utf-8', newline='\n') as handle:
                for row in self.events:
                    handle.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')
            trace_path = str(file_path)
        tool_call_count = len(self.tool_ids) if self.tool_ids else sum(
            1 for e in self.events if e.get('kind') in ('tool_call', 'tool_summary')
        )
        summary = {
            'trace_status': trace_status,
            'stop_reason': stop_reason,
            'event_count': len(self.events),
            'dropped_events': self.dropped_events,
            'gap_note': (
                None if has_adapter_events
                else 'Adapter did not emit tool_call/error events during this turn; do not fabricate missing tool details.'
            ),
        }
        return {
            'attempt': self.attempt,
            'session_id': session_id,
            'adapter': self.adapter,
            'trace_status': trace_status,
            'trace_path': trace_path,
            'tool_call_count': tool_call_count,
            'error_count': self.error_count,
            'artifact_refs': self.artifact_refs[:20],
            'summary': summary,
        }


class AttemptEvidenceMixin:
    def record_attempt_evidence(
        self,
        item_id,
        *,
        attempt=None,
        session_id=None,
        adapter='yoncode',
        trace_status='unavailable_from_adapter',
        trace_path=None,
        tool_call_count=0,
        error_count=0,
        artifact_refs=None,
        summary=None,
    ):
        from runtime import TaskError
        if trace_status not in ('captured', 'unavailable_from_adapter', 'partial'):
            raise TaskError('trace_status must be captured, partial, or unavailable_from_adapter')
        refs = list(artifact_refs or [])
        meta = redact_value(summary or {})
        with self.tx() as con:
            return self._record_attempt_evidence_locked(con,item_id,attempt=attempt,session_id=session_id,
                         adapter=adapter,trace_status=trace_status,trace_path=trace_path,
                         tool_call_count=tool_call_count,error_count=error_count,artifact_refs=refs,summary=meta)

    def _record_attempt_evidence_locked(self, con, item_id, *, attempt, session_id, adapter,
                                        trace_status, trace_path, tool_call_count, error_count,
                                        artifact_refs, summary):
        ident = str(uuid.uuid4())
        now = time.time()
        item = self.row(con, 'items', item_id)
        att = int(item['attempt']) if attempt is None else int(attempt)
        con.execute(
            '''INSERT INTO attempt_evidence
               (id, task_id, item_id, attempt, session_id, adapter, trace_status, trace_path,
                tool_call_count, error_count, artifact_refs, summary, created)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (ident,item['task_id'],item_id,att,session_id,adapter,trace_status,trace_path,
             int(tool_call_count),int(error_count),_pack(artifact_refs),_pack(summary),now),
        )
        self.event(con, item['task_id'], item_id, 'attempt_evidence_recorded', {
            'evidence_id':ident,'attempt':att,'trace_status':trace_status,
            'tool_call_count':int(tool_call_count),'error_count':int(error_count),'artifact_count':len(artifact_refs),
        })
        return {'id':ident,'item_id':item_id,'attempt':att,'session_id':session_id,'adapter':adapter,
                'trace_status':trace_status,'trace_path':trace_path,'tool_call_count':int(tool_call_count),
                'error_count':int(error_count),'artifact_refs':artifact_refs,'summary':summary,'created':now}

    def get_attempt_evidence(self, item_id, attempt=None, include_events=True, limit=50):
        from runtime import TaskError
        if type(limit) is not int or not 1 <= limit <= 200:
            raise TaskError('limit must be an integer between 1 and 200')
        with self.read_snapshot() as con:
            self.row(con, 'items', item_id)
            if attempt is not None:
                rows = con.execute(
                    'SELECT * FROM attempt_evidence WHERE item_id=? AND attempt=? ORDER BY created DESC, rowid DESC',
                    (item_id, int(attempt)),
                ).fetchall()
            else:
                rows = con.execute(
                    'SELECT * FROM attempt_evidence WHERE item_id=? ORDER BY attempt DESC, created DESC LIMIT 20',
                    (item_id,),
                ).fetchall()
        records = []
        for row in rows:
            rec = {
                **dict(row),
                'artifact_refs': json.loads(row['artifact_refs']),
                'summary': json.loads(row['summary']),
            }
            if include_events:
                path_str = rec.get('trace_path')
                if path_str and Path(path_str).is_file():
                    events = []
                    for line in Path(path_str).read_text(encoding='utf-8').splitlines()[:limit]:
                        if line.strip():
                            events.append(json.loads(line))
                    rec['events'] = events
                else:
                    rec['events'] = []
                    if rec['trace_status'] == 'captured':
                        rec['trace_status'] = 'trace_file_missing'
            records.append(rec)
        return {
            'item_id': item_id,
            'attempt_filter': attempt,
            'attempts': records,
            'available': any(r['trace_status'] == 'captured' for r in records),
        }


ACTIONS = {
    'get_attempt_evidence': (
        'Read per-attempt redacted tool calls, errors, and browser/file artifact locators on demand without inflating main context.',
        {'item_id': 'string', 'attempt': 'integer', 'include_events': 'boolean', 'limit': 'integer'},
        ['item_id'],
    ),
}
