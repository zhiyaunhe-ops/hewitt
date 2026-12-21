"""Adaptive execution templates (TODO 3), multi-role verification staging (TODO 8),
and bounded failure follow-up orchestration with evidence flowback (TODO 5).

Reuses the existing Toolkit SQLite Task/Item/Resource/Exploration schema without
creating a second task database or a separate research/test framework.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid


EXECUTION_MODES = frozenset({
    'standard_config',
    'diagnosis',
    'standard_capability_check',
    'multi_module',
})

FOLLOWUP_MODES = frozenset({
    'diagnose',
    'execute',
})

DEFAULT_MAX_FOLLOWUPS = None

SCHEMA = '''
CREATE TABLE IF NOT EXISTS failure_followups (
 id TEXT PRIMARY KEY,
 task_id TEXT NOT NULL REFERENCES tasks(id),
 parent_item_id TEXT NOT NULL REFERENCES items(id),
 followup_item_id TEXT NOT NULL REFERENCES items(id),
 failure_receipt_id TEXT,
 dedup_key TEXT UNIQUE NOT NULL,
 mode TEXT NOT NULL,
 hypothesis TEXT NOT NULL,
 evidence_needed TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'open',
 result_summary TEXT,
 created REAL NOT NULL,
 merged_at REAL);
CREATE INDEX IF NOT EXISTS failure_followups_by_parent
 ON failure_followups(parent_item_id, created);
'''


def _pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _bad(message):
    from runtime import TaskError
    raise TaskError(message)


def _nonempty(value, name):
    if not isinstance(value, str) or not value.strip():
        _bad(f'{name} must be nonempty text')
    return value.strip()


def _norm_key(text_value):
    return ' '.join(text_value.casefold().split())


def execution_template_guidance(mode='standard_config', *, roles=None, has_failure=False):
    """Return concise, adaptive execution & multi-role guidance (TODO 3 & TODO 8).

    Simple standard_config tasks stay lightweight (no research overhead or heavy DAG);
    diagnosis and capability checks activate only when needed.
    """
    effective_mode = mode or ('diagnosis' if has_failure else 'standard_config')
    if effective_mode not in EXECUTION_MODES:
        allowed = ', '.join(sorted(EXECUTION_MODES))
        _bad(f'execution_mode must be one of: {allowed}')

    blocks = []
    if effective_mode == 'standard_config':
        blocks.append(
            'Execution mode: standard_config (lightweight default). '
            'Use a known verified path directly when suitable; seek tools or sources whenever uncertainty makes it useful. '
            'Choose the execution order yourself and independently verify the result.'
        )
    elif effective_mode == 'diagnosis':
        blocks.append(
            'Execution mode: diagnosis (failure follow-up). '
            'Use the actual page state and exact error to choose useful hypotheses and relevant '
            'Handbook/KB/product-AI/history evidence. Explore independent paths as useful; do not repeat ruled-out dead ends without new evidence.'
        )
    elif effective_mode == 'standard_capability_check':
        blocks.append(
            'Execution mode: standard_capability_check. '
            'Prefer verified standard product capabilities and workarounds BEFORE considering low-code or custom development. '
            'Choose and combine the relevant sources and test-environment checks in the order that best resolves the question.'
        )
    else:  # multi_module
        blocks.append(
            'Execution mode: multi_module. '
            'Split only genuinely independent work, keep each original single-owned, and verify its own result after saving.'
        )

    if isinstance(roles, dict) and roles:
        cfg_prof = roles.get('config_profile') or 'the configured configuration-role Profile ID'
        ver_prof = roles.get('verify_profile') or 'the configured acceptance-role Profile ID'
        ver_role = roles.get('verify_role') or 'business user'
        extras = roles.get('additional_roles') or []
        role_line = (
            f'Role verification stage (reuse existing Ego Lite profiles): '
            f'use `{cfg_prof}` for authorized configuration changes and `{ver_prof}` ({ver_role}) for runtime business verification; '
            'resolve the actual Profile IDs from the current instance rather than assuming display names are IDs; '
            'never use admin shortcuts or swap accounts to bypass real authorization boundaries.'
        )
        if extras:
            extra_str = ', '.join(
                f"{r.get('profile', '?')} ({r.get('role', 'role')})" if isinstance(r, dict) else str(r)
                for r in extras
            )
            role_line += f' Additional acceptance roles required: {extra_str}.'
        blocks.append(role_line)

    return '\n'.join(blocks)


class SupervisionMixin:
    def spawn_followup(
        self,
        parent_item_id,
        *,
        title,
        hypothesis,
        evidence_needed,
        brief,
        mode='diagnose',
        key=None,
        criteria=None,
        failure_receipt_id=None,
        dedup_event_id=None,
        resources=None,
        role_profile=None,
        max_followups=DEFAULT_MAX_FOLLOWUPS,
    ):
        """Create a bounded, deduplicated follow-up diagnostic/execution item linked to parent_item_id (TODO 5).

        Re-delivering the same failure event never creates duplicate items.
        Rejects repeating an already ruled-out dead end on the parent item.
        Marks follow-ups with non_delivery_followup=True so original delivery acceptance stays clean.
        """
        if mode not in FOLLOWUP_MODES:
            _bad('mode must be diagnose or execute')
        title = _nonempty(title, 'title')
        hypothesis = _nonempty(hypothesis, 'hypothesis')
        evidence_needed = _nonempty(evidence_needed, 'evidence_needed')
        brief = _nonempty(brief, 'brief')
        if max_followups is not None and (type(max_followups) is not int or max_followups < 1):
            _bad('max_followups must be a positive explicit budget or null')

        with self.tx() as con:
            parent = self.decode(self.row(con, 'items', parent_item_id))
            from sample_original import reject_child
            reject_child(con,parent["task_id"],{"non_delivery_followup": True})
            frontier = self._exploration_frontier_locked(con, parent_item_id)
            dead_keys = {_norm_key(d['hypothesis']) for d in frontier.get('dead_ends', ())}
            if _norm_key(hypothesis) in dead_keys:
                _bad(
                    f'Follow-up hypothesis ({hypothesis!r}) repeats an already ruled-out dead end on parent item; '
                    'supply a distinct hypothesis or diagnostic check.'
                )

            anchor = (
                str(dedup_event_id).strip() if dedup_event_id
                else str(failure_receipt_id).strip() if failure_receipt_id
                else f'attempt-{parent["attempt"]}'
            )
            dedup_raw = f'{parent_item_id}|{anchor}|{mode}|{_norm_key(hypothesis)}'
            dedup_key = hashlib.sha256(dedup_raw.encode('utf-8')).hexdigest()[:32]

            existing = con.execute(
                'SELECT * FROM failure_followups WHERE dedup_key=?',
                (dedup_key,),
            ).fetchone()
            if existing:
                item = self.decode(self.row(con, 'items', existing['followup_item_id']))
                return {
                    'followup': dict(existing),
                    'item': item,
                    'deduplicated': True,
                }

            current_count = con.execute(
                'SELECT COUNT(*) FROM failure_followups WHERE parent_item_id=?',
                (parent_item_id,),
            ).fetchone()[0]
            if max_followups is not None and current_count >= max_followups:
                _bad(f'Parent item reached the explicit follow-up budget ({max_followups}); review evidence and the configured budget')

            item_key = (
                _nonempty(key, 'key') if key is not None
                else f'{parent["key"]}--{mode}-{dedup_key[:8]}'
            )
            # Retain the parent's actual role/environment boundaries and lock
            # set. A diagnosis is not a fresh, broadly authorized assignment.
            inherited = {key: value for key, value in (parent.get('payload') or {}).items()
                         if key in ('roles', 'profile', 'role', 'space_id', 'environment', 'module',
                                    'product_version', 'browser_scope', 'browser_required',
                                    'business_objects')}
            payload = {
                **inherited,
                'brief': brief,
                'criteria': criteria.strip() if isinstance(criteria, str) and criteria.strip() else evidence_needed,
                'parent_item_id': parent_item_id,
                'parent_key': parent['key'],
                'parent_attempt': int(parent['attempt']),
                'followup_mode': mode,
                'execution_mode': 'diagnosis' if mode == 'diagnose' else 'standard_config',
                'hypothesis': hypothesis,
                'evidence_needed': evidence_needed,
                'non_delivery_followup': True,
            }
            if mode == 'diagnose':
                payload.update(pool='non_browser', browser_required=False)
            if failure_receipt_id:
                payload['failure_receipt_id'] = failure_receipt_id
            if role_profile:
                overrides = role_profile if isinstance(role_profile, dict) else {'verify_profile': str(role_profile)}
                parent_roles = dict(inherited.get('roles') or {})
                for key, value in overrides.items():
                    if key in parent_roles and parent_roles[key] != value:
                        _bad('Follow-up roles must preserve the parent role/profile binding and required acceptance roles')
                payload['roles'] = {**parent_roles, **overrides}

            # Create child item in the same task without touching original delivery item state.
            followup_item_id = str(uuid.uuid4())
            con.execute(
                'INSERT INTO items(id,task_id,key,title,kind,payload,deps) VALUES(?,?,?,?,?,?,?)',
                (followup_item_id, parent['task_id'], item_key, title, parent['kind'], _pack(payload), _pack([])),
            )
            self.event(con, parent['task_id'], followup_item_id, 'item_added', {
                'key': item_key, 'parent_item_id': parent_item_id, 'followup_mode': mode,
            })
            parent_resources = {row['resource'] for row in con.execute(
                'SELECT resource FROM item_resources WHERE item_id=?', (parent_item_id,))}
            if resources is not None and (not isinstance(resources, list) or any(
                    not isinstance(resource, str) or not resource.strip() for resource in resources)):
                _bad('resources must be an array of nonempty resource keys')
            child_resources = sorted(parent_resources | {resource.strip() for resource in (resources or [])})
            if child_resources:
                self._set_resources_locked(con, followup_item_id, child_resources)

            fid = str(uuid.uuid4())
            now = time.time()
            con.execute(
                '''INSERT INTO failure_followups
                   (id, task_id, parent_item_id, followup_item_id, failure_receipt_id,
                    dedup_key, mode, hypothesis, evidence_needed, status, created)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                (
                    fid, parent['task_id'], parent_item_id, followup_item_id,
                    failure_receipt_id, dedup_key, mode, hypothesis, evidence_needed, 'open', now,
                ),
            )
            self.event(con, parent['task_id'], parent_item_id, 'followup_spawned', {
                'followup_id': fid,
                'followup_item_id': followup_item_id,
                'followup_key': item_key,
                'mode': mode,
                'hypothesis': hypothesis,
                'evidence_needed': evidence_needed,
            })
            return {
                'followup': dict(con.execute('SELECT * FROM failure_followups WHERE id=?', (fid,)).fetchone()),
                'item': self.decode(self.row(con, 'items', followup_item_id)),
                'deduplicated': False,
            }

    def flowback_followup(self, followup_item_id, *, outcome, summary, evidence_refs=None, failure_receipt=None):
        """Merge a completed/returned diagnostic follow-up back into its parent item and refresh reflection context."""
        outcome = _nonempty(outcome, 'outcome')
        summary = _nonempty(summary, 'summary')
        refs = list(evidence_refs or [])
        now = time.time()
        with self.tx() as con:
            link = con.execute(
                'SELECT * FROM failure_followups WHERE followup_item_id=?',
                (followup_item_id,),
            ).fetchone()
            if not link:
                _bad(f'Item {followup_item_id} is not a registered failure follow-up')
            if link["status"] == "merged" and link["result_summary"] and link["result_summary"].startswith("{"):
                previous = json.loads(link["result_summary"])
                if isinstance(previous,dict) and previous.get("outcome")=="history_attached":
                    _bad("Historical SAMPLE diagnosis is already attached. Continue the business original.")
            parent = self.decode(self.row(con, 'items', link['parent_item_id']))
            cp = dict(parent['checkpoint'] or {})
            results = list(cp.get('followup_results') or [])
            entry = {
                'followup_id': link['id'],
                'followup_item_id': followup_item_id,
                'mode': link['mode'],
                'hypothesis': link['hypothesis'],
                'outcome': outcome,
                'summary': summary,
                'evidence_refs': refs[:10],
                'merged_at': now,
            }
            if failure_receipt is not None:
                recorded = self._record_failure_receipt_locked(con, parent, failure_receipt)
                entry['failure_receipt_id'] = recorded['receipt_id']
            # Replace prior entry for same followup_id if re-merged idempotently
            results = [r for r in results if r.get('followup_id') != link['id']]
            results.append(entry)
            cp['followup_results'] = results[-10:]

            con.execute(
                "UPDATE failure_followups SET status='merged', result_summary=?, merged_at=? WHERE id=?",
                (_pack(entry), now, link['id']),
            )
            has_investigation = con.execute(
                "SELECT 1 FROM investigations WHERE item_id=? AND status='open'", (parent['id'],)
            ).fetchone()
            if parent['state'] == 'investigating' or has_investigation:
                opened = self._open_investigation_locked(
                    con, parent, f'followup_returned:{link["mode"]}:{outcome}',
                )
                opened['reflection_packet']['followup_results'] = cp['followup_results']
                con.execute(
                    'UPDATE investigations SET reflection_packet=? WHERE id=?',
                    (_pack(opened['reflection_packet']), opened['id']),
                )
                cp['reflection_packet'] = opened['reflection_packet']

            con.execute('UPDATE items SET checkpoint=? WHERE id=?', (_pack(cp), parent['id']))
            self.event(con, parent['task_id'], parent['id'], 'followup_returned', {
                'followup_id': link['id'],
                'followup_item_id': followup_item_id,
                'outcome': outcome,
                'summary': summary,
            })
            return {
                'parent_item_id': parent['id'],
                'parent_state': parent['state'],
                'followup_id': link['id'],
                'entry': entry,
            }

    def list_followups(self, parent_item_id):
        with self.tx() as con:
            self.row(con, 'items', parent_item_id)
            rows = con.execute(
                '''SELECT f.*, i.key AS followup_key, i.state AS followup_state, i.attempt AS followup_attempt
                   FROM failure_followups f JOIN items i ON i.id=f.followup_item_id
                   WHERE f.parent_item_id=? ORDER BY f.created DESC''',
                (parent_item_id,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                if d.get('result_summary'):
                    try:
                        d['result_summary'] = json.loads(d['result_summary'])
                    except ValueError:
                        pass
                out.append(d)
            return out


ACTIONS = {
    'spawn_followup': (
        'Create a bounded follow-up outside SAMPLE. For SAMPLE and SAMPLE-Private use plan.note and continue the original.',
        {
            'parent_item_id': 'string',
            'mode': {'type': 'string', 'enum': ['diagnose', 'execute']},
            'key': 'string',
            'title': 'string',
            'hypothesis': 'string',
            'evidence_needed': 'string',
            'brief': 'string',
            'criteria': 'string',
            'failure_receipt_id': 'string',
            'dedup_event_id': 'string',
            'resources': 'array',
            'role_profile': 'object',
            'max_followups': 'integer',
        },
        ['parent_item_id', 'title', 'hypothesis', 'evidence_needed', 'brief'],
    ),
    'flowback_followup': (
        'Merge a diagnostic/execution follow-up result back into its parent item and refresh any open Harness reflection packet.',
        {
            'followup_item_id': 'string',
            'outcome': 'string',
            'summary': 'string',
            'evidence_refs': 'array',
            'failure_receipt': 'object',
        },
        ['followup_item_id', 'outcome', 'summary'],
    ),
    'list_followups': (
        'List diagnostic/execution follow-up items linked to a parent item.',
        {'parent_item_id': 'string'},
        ['parent_item_id'],
    ),
}
