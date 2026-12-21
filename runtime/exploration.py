"""Two-tier failure receipts (toolkit.failure.v1), 5-gate goal-failure enforcement,
durable exploration frontiers, and Harness-triggered investigation/reflection cycles.

Core architectural split:
- Task persistence keeps an item alive across turns and restarts.
- Exploration continuity ensures failures generate structured evidence and carry
  exploration forward rather than terminating prematurely or looping blindly.
- Two-tier failure model:
  * path_failure: a specific configuration/action failed (e.g. rule save failed).
    Proves ONLY that the attempted path did not work — never that the business goal
    is unachievable. Subagent failures land in state='investigating' ("待调查") by default.
  * execution_stop: permission limits, budget exhaustion, external access gates, or
    pending human decisions may stop execution honestly, while explicitly keeping
    goal_achievability != 'impossible'.
  * goal_failure: claiming the business objective itself cannot be achieved. Strictly
    gated at the Harness layer by five mandatory acceptance conditions:
      1. locatable_failure (verbatim raw_error + traceable evidence)
      2. explainable_failure (evidence-backed root_cause_hypotheses; unknown != impossible)
      3. knowledge_investigated (targeted handbook/KB/history/product-AI query with concrete error)
      4. alternatives_evaluated (distinct alternatives tried or evidence-ruled-out producing new info)
      5. human_intervention_justified (why_human_only + required_inputs)
- Harness-triggered reflection: exiting 'investigating' requires an explicit structured
  reflection recorded via resolve_investigation() rather than relying on spontaneous model behavior.
"""
from __future__ import annotations

import json
import re
import time
import uuid

FAILURE_RECEIPT_FORMAT = 'toolkit.failure.v1'
REFLECTION_PACKET_PROTOCOL = 'toolkit.reflection.v1'

FAILURE_LEVELS = frozenset({
    'path_failure',
    'execution_stop',
    'goal_failure',
})

GOAL_ACHIEVABILITY_VALUES = frozenset({
    'unproven',
    'possible',
    'impossible',
})

CONTINUABLE_CATEGORIES = frozenset({
    'unexplored_path',
    'tool_or_env',
    'budget_exhausted',
})

STOP_ONLY_CATEGORIES = frozenset({
    'permission_limit',
    'budget_exhausted',
})

GATED_CATEGORIES = frozenset({
    'external_blocker',
    'decision_needed',
    'permission_limit',
    'platform_limit',
    'goal_impossible',
})

FAILURE_CATEGORIES = CONTINUABLE_CATEGORIES | GATED_CATEGORIES

HYPOTHESIS_REQUIREMENTS = frozenset({
    'none',
    'human_decision',
    'external_access',
    'vendor_action',
})

ROOT_CAUSE_STATUSES = frozenset({
    'supported',
    'confirmed',
    'unverified',
    'unknown',
})

ALTERNATIVE_STATUSES = frozenset({
    'tried',
    'ruled_out',
})

INVESTIGATION_DECISIONS = frozenset({
    'redispatch',
    'execution_stop',
    'goal_failure',
})

DEFAULT_MAX_STALLS = 2

_VAGUE_RAW_ERRORS = frozenset({
    'failed', 'fail', 'error', 'blocked', 'unknown', 'cannot save', 'save failed',
    '失败', '保存失败', '报错', '出错', '错误', '无法实现', '不行', '未知', '未知错误',
})

_VAGUE_EVIDENCE = frozenset({
    'none', 'n/a', 'na', 'null', 'failed', 'error', '失败', '无', '见上', '同上',
})

_VAGUE_NEW_INFO = frozenset({
    'retried', 'retry', 'same error', 'failed again', 'no change', 'none', 'n/a',
    '重试', '再次失败', '同上', '一样报错', '无变化', '无',
})

_UNKNOWN_CAUSE_RE = re.compile(
    r'^(?:unknown|unclear|not sure|tbd|n/?a|原因未知|原因不明|未知|不清楚|待查)(?:[\s.!。，,]*)$',
    re.IGNORECASE,
)

_GENERIC_QUERY_RE = re.compile(
    r'^(?:can\s+this(?:\s+feature)?\s+(?:work|be\s+done|be\s+achieved)|'
    r'is\s+this(?:\s+feature)?\s+supported|'
    r'(?:这个)?功能(?:能不能|能否|是否可以|支不支持)(?:实现|支持)|'
    r'(?:能不能|能否)实现|'
    r'支不支持(?:这个)?功能)[?？\s.!。]*$',
    re.IGNORECASE,
)

SCHEMA = '''
CREATE TABLE IF NOT EXISTS exploration_receipts (
 id TEXT PRIMARY KEY,
 task_id TEXT NOT NULL REFERENCES tasks(id),
 item_id TEXT NOT NULL REFERENCES items(id),
 attempt INTEGER NOT NULL,
 delivery_key TEXT NOT NULL DEFAULT '',
 failure_level TEXT NOT NULL DEFAULT 'path_failure',
 category TEXT NOT NULL,
 continuable INTEGER NOT NULL,
 novel_hypotheses INTEGER NOT NULL DEFAULT 0,
 repeated_dead_ends INTEGER NOT NULL DEFAULT 0,
 receipt TEXT NOT NULL,
 created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS exploration_receipts_by_item
 ON exploration_receipts(item_id, created);
CREATE TABLE IF NOT EXISTS investigations (
 id TEXT PRIMARY KEY,
 task_id TEXT NOT NULL REFERENCES tasks(id),
 item_id TEXT NOT NULL REFERENCES items(id),
 trigger_reason TEXT NOT NULL,
 status TEXT NOT NULL,
 reflection_packet TEXT NOT NULL,
 reflection TEXT,
 decision TEXT,
 failure_level TEXT,
 opened_at REAL NOT NULL,
 resolved_at REAL);
CREATE INDEX IF NOT EXISTS investigations_by_item
 ON investigations(item_id, opened_at);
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


def _default_failure_level(category, continuable):
    if category == 'goal_impossible':
        return 'goal_failure'
    if not continuable and category in ('permission_limit', 'budget_exhausted', 'external_blocker', 'decision_needed', 'platform_limit'):
        return 'execution_stop'
    return 'path_failure'


def evaluate_goal_failure_gates(receipt, frontier=None):
    """Evaluate all 5 mandatory Harness acceptance conditions for declaring goal_failure.

    Returns {'passed': bool, 'failed_gates': [...], 'gates': {...}}.
    """
    gates = {}

    # Gate 1: locatable_failure — verbatim raw_error + traceable evidence
    raw_errors = []
    if receipt.get('raw_error'):
        raw_errors.append(receipt['raw_error'])
    for entry in receipt.get('tried', ()):
        if entry.get('raw_error'):
            raw_errors.append(entry['raw_error'])
    valid_raw_errors = [
        err for err in raw_errors
        if len(err.strip()) >= 8 and _norm_key(err) not in _VAGUE_RAW_ERRORS
    ]
    valid_evidence = [
        entry.get('evidence', '') for entry in receipt.get('tried', ())
        if isinstance(entry.get('evidence'), str)
        and len(entry['evidence'].strip()) >= 4
        and _norm_key(entry['evidence']) not in _VAGUE_EVIDENCE
    ]
    if valid_raw_errors and valid_evidence:
        gates['locatable_failure'] = {
            'passed': True,
            'reason': f'{len(valid_raw_errors)} raw error(s) and {len(valid_evidence)} traceable evidence ref(s) recorded.',
        }
    else:
        missing = []
        if not valid_raw_errors:
            missing.append('verbatim raw_error (top-level or in tried[].raw_error, not a bare "failed" summary)')
        if not valid_evidence:
            missing.append('traceable tried[].evidence reference (log/screenshot/URL/response artifact)')
        gates['locatable_failure'] = {
            'passed': False,
            'reason': 'Gate 1 (locatable_failure) unmet: missing ' + ' and '.join(missing),
        }

    # Gate 2: explainable_failure — at least one evidence-backed supported/confirmed root cause
    causes = receipt.get('root_cause_hypotheses') or []
    supported_causes = [
        c for c in causes
        if isinstance(c, dict)
        and c.get('status') in ('supported', 'confirmed')
        and isinstance(c.get('hypothesis'), str) and len(c['hypothesis'].strip()) >= 6
        and not _UNKNOWN_CAUSE_RE.match(c['hypothesis'].strip())
        and isinstance(c.get('supporting_evidence'), str) and len(c['supporting_evidence'].strip()) >= 4
        and _norm_key(c['supporting_evidence']) not in _VAGUE_EVIDENCE
    ]
    if supported_causes:
        gates['explainable_failure'] = {
            'passed': True,
            'reason': f'{len(supported_causes)} evidence-backed root cause hypothesis(es) recorded.',
        }
    else:
        gates['explainable_failure'] = {
            'passed': False,
            'reason': (
                'Gate 2 (explainable_failure) unmet: requires at least one root_cause_hypotheses entry '
                'with status=supported|confirmed and supporting_evidence; unknown cause requires further diagnosis, not goal_failure.'
            ),
        }

    # Gate 3: knowledge_investigated — targeted consultation (Handbook/KB/history/product-AI) with specific_query
    all_sources = list(receipt.get('consulted_sources') or ())
    if isinstance(frontier, dict):
        all_sources.extend(frontier.get('consulted_sources') or ())
    targeted_sources = [
        s for s in all_sources
        if isinstance(s, dict)
        and isinstance(s.get('source'), str) and s['source'].strip()
        and isinstance(s.get('reference'), str) and s['reference'].strip()
        and isinstance(s.get('finding'), str) and len(s['finding'].strip()) >= 6
        and isinstance(s.get('specific_query'), str) and len(s['specific_query'].strip()) >= 10
        and not _GENERIC_QUERY_RE.match(s['specific_query'].strip())
    ]
    if targeted_sources:
        gates['knowledge_investigated'] = {
            'passed': True,
            'reason': f'{len(targeted_sources)} targeted knowledge consultation(s) with error-specific query recorded.',
        }
    else:
        gates['knowledge_investigated'] = {
            'passed': False,
            'reason': (
                'Gate 3 (knowledge_investigated) unmet: consulted_sources must include at least one entry '
                'with specific_query (>=10 chars referencing the concrete error/context, not a generic capability question) and finding.'
            ),
        }

    # Gate 4: alternatives_evaluated — distinct alternative paths tried or evidence-ruled-out with new_information
    alternatives = receipt.get('alternatives_evaluated') or []
    initial_keys = set()
    tried_entries = receipt.get('tried') or []
    if tried_entries:
        first_tried = tried_entries[0]
        if isinstance(first_tried.get('hypothesis'), str):
            initial_keys.add(_norm_key(first_tried['hypothesis']))
        if isinstance(first_tried.get('action'), str):
            initial_keys.add(_norm_key(first_tried['action']))
    valid_alternatives = []
    distinct_alternative = False
    for alt in alternatives:
        if not isinstance(alt, dict):
            continue
        approach = alt.get('approach', '')
        status = alt.get('status')
        reason = alt.get('reason', '')
        evidence = alt.get('evidence', '')
        new_info = alt.get('new_information', '')
        if (
            status in ALTERNATIVE_STATUSES
            and isinstance(approach, str) and len(approach.strip()) >= 4
            and isinstance(reason, str) and len(reason.strip()) >= 6
            and isinstance(evidence, str) and len(evidence.strip()) >= 4 and _norm_key(evidence) not in _VAGUE_EVIDENCE
            and isinstance(new_info, str) and len(new_info.strip()) >= 6 and _norm_key(new_info) not in _VAGUE_NEW_INFO
        ):
            valid_alternatives.append(alt)
            if _norm_key(approach) not in initial_keys:
                distinct_alternative = True
    if valid_alternatives and distinct_alternative:
        gates['alternatives_evaluated'] = {
            'passed': True,
            'reason': f'{len(valid_alternatives)} distinct alternative path(s) evaluated with new information.',
        }
    else:
        gates['alternatives_evaluated'] = {
            'passed': False,
            'reason': (
                'Gate 4 (alternatives_evaluated) unmet: requires at least one distinct alternative approach '
                '(different from the initial failed path) with status=tried|ruled_out, reason, evidence, and new_information.'
            ),
        }

    # Gate 5: human_intervention_justified — why_human_only + concrete required_inputs
    hi = receipt.get('human_intervention')
    hi_ok = (
        isinstance(hi, dict)
        and isinstance(hi.get('why_human_only'), str) and len(hi['why_human_only'].strip()) >= 8
        and isinstance(hi.get('required_inputs'), list) and len(hi['required_inputs']) >= 1
        and all(isinstance(x, str) and len(x.strip()) >= 4 for x in hi['required_inputs'])
    )
    if hi_ok:
        gates['human_intervention_justified'] = {
            'passed': True,
            'reason': f'Human necessity justified with {len(hi["required_inputs"])} required input(s).',
        }
    else:
        gates['human_intervention_justified'] = {
            'passed': False,
            'reason': (
                'Gate 5 (human_intervention_justified) unmet: requires human_intervention='
                '{why_human_only (>=8 chars), required_inputs ([concrete info/authorization/decision])}.'
            ),
        }

    failed_gates = [name for name, result in gates.items() if not result['passed']]
    return {
        'passed': not failed_gates,
        'failed_gates': failed_gates,
        'gates': gates,
    }


def validate_failure_receipt(receipt, *, expected_assignment_id=None, expected_delivery_key=None, frontier=None):
    """Strictly validate a toolkit.failure.v1 receipt at the harness boundary.

    Enforces two-tier failure semantics (path_failure vs execution_stop vs goal_failure),
    isolates permission_limit/budget_exhausted from goal impossibility, and enforces all
    five acceptance gates whenever goal_failure is declared.
    """
    if not isinstance(receipt, dict):
        _bad('failure_receipt must be a JSON object')
    if receipt.get('format') != FAILURE_RECEIPT_FORMAT:
        _bad(f'failure_receipt.format must be {FAILURE_RECEIPT_FORMAT}')

    assignment_id = receipt.get('assignment_id')
    if expected_assignment_id is not None:
        if assignment_id != expected_assignment_id:
            _bad('failure_receipt.assignment_id does not match this assignment')
    elif assignment_id is not None:
        assignment_id = _nonempty(assignment_id, 'failure_receipt.assignment_id')

    delivery_key = receipt.get('delivery_key')
    if delivery_key is not None:
        delivery_key = _nonempty(delivery_key, 'failure_receipt.delivery_key')
    if expected_delivery_key is not None and delivery_key is not None and delivery_key != expected_delivery_key:
        _bad(f'failure_receipt.delivery_key must match {expected_delivery_key}')

    category = receipt.get('category')
    if category not in FAILURE_CATEGORIES:
        allowed = ', '.join(sorted(FAILURE_CATEGORIES))
        _bad(f'failure_receipt.category must be one of: {allowed}')

    summary = _nonempty(receipt.get('summary'), 'failure_receipt.summary')

    continuable = receipt.get('continuable')
    if type(continuable) is not bool:
        _bad('failure_receipt.continuable must be a boolean')

    raw_level = receipt.get('failure_level')
    if raw_level is None:
        failure_level = _default_failure_level(category, continuable)
    else:
        if raw_level not in FAILURE_LEVELS:
            allowed = ', '.join(sorted(FAILURE_LEVELS))
            _bad(f'failure_receipt.failure_level must be one of: {allowed}')
        failure_level = raw_level

    raw_achievability = receipt.get('goal_achievability')
    if raw_achievability is None:
        goal_achievability = 'impossible' if failure_level == 'goal_failure' else 'unproven'
    else:
        if raw_achievability not in GOAL_ACHIEVABILITY_VALUES:
            allowed = ', '.join(sorted(GOAL_ACHIEVABILITY_VALUES))
            _bad(f'failure_receipt.goal_achievability must be one of: {allowed}')
        goal_achievability = raw_achievability

    raw_error = receipt.get('raw_error')
    if isinstance(raw_error, str) and not raw_error.strip():
        raw_error = None
    elif raw_error is not None:
        raw_error = _nonempty(raw_error, 'failure_receipt.raw_error')

    raw_tried = receipt.get('tried')
    if not isinstance(raw_tried, list) or not raw_tried:
        _bad('failure_receipt.tried must be a nonempty array of concrete attempts')
    tried = []
    for index, entry in enumerate(raw_tried):
        if not isinstance(entry, dict):
            _bad(f'failure_receipt.tried[{index}] must be an object')
        ruled_out = entry.get('ruled_out')
        if type(ruled_out) is not bool:
            _bad(f'failure_receipt.tried[{index}].ruled_out must be a boolean')
        tried_entry = {
            'hypothesis': _nonempty(entry.get('hypothesis'), f'failure_receipt.tried[{index}].hypothesis'),
            'action': _nonempty(entry.get('action'), f'failure_receipt.tried[{index}].action'),
            'observed': _nonempty(entry.get('observed'), f'failure_receipt.tried[{index}].observed'),
            'evidence': _nonempty(entry.get('evidence'), f'failure_receipt.tried[{index}].evidence'),
            'ruled_out': ruled_out,
        }
        entry_raw_error = entry.get('raw_error')
        if isinstance(entry_raw_error, str) and not entry_raw_error.strip():
            entry_raw_error = None
        if entry_raw_error is not None:
            tried_entry['raw_error'] = _nonempty(entry_raw_error, f'failure_receipt.tried[{index}].raw_error')
        tried.append(tried_entry)

    raw_sources = receipt.get('consulted_sources')
    if raw_sources is None:
        raw_sources = []
    if not isinstance(raw_sources, list):
        _bad('failure_receipt.consulted_sources must be an array')
    consulted_sources = []
    for index, entry in enumerate(raw_sources):
        if not isinstance(entry, dict):
            _bad(f'failure_receipt.consulted_sources[{index}] must be an object')
        src_entry = {
            'source': _nonempty(entry.get('source'), f'failure_receipt.consulted_sources[{index}].source'),
            'reference': _nonempty(entry.get('reference'), f'failure_receipt.consulted_sources[{index}].reference'),
            'finding': _nonempty(entry.get('finding'), f'failure_receipt.consulted_sources[{index}].finding'),
        }
        entry_query = entry.get('specific_query')
        if isinstance(entry_query, str) and not entry_query.strip():
            entry_query = None
        if entry_query is not None:
            src_entry['specific_query'] = _nonempty(
                entry_query, f'failure_receipt.consulted_sources[{index}].specific_query'
            )
        consulted_sources.append(src_entry)

    raw_remaining = receipt.get('remaining_hypotheses')
    if raw_remaining is None:
        raw_remaining = []
    if not isinstance(raw_remaining, list):
        _bad('failure_receipt.remaining_hypotheses must be an array')
    remaining_hypotheses = []
    for index, entry in enumerate(raw_remaining):
        if not isinstance(entry, dict):
            _bad(f'failure_receipt.remaining_hypotheses[{index}] must be an object')
        requires = entry.get('requires', 'none')
        if requires not in HYPOTHESIS_REQUIREMENTS:
            allowed = ', '.join(sorted(HYPOTHESIS_REQUIREMENTS))
            _bad(f'failure_receipt.remaining_hypotheses[{index}].requires must be one of: {allowed}')
        remaining_hypotheses.append({
            'hypothesis': _nonempty(entry.get('hypothesis'), f'failure_receipt.remaining_hypotheses[{index}].hypothesis'),
            'next_action': _nonempty(entry.get('next_action'), f'failure_receipt.remaining_hypotheses[{index}].next_action'),
            'requires': requires,
        })

    raw_causes = receipt.get('root_cause_hypotheses')
    root_cause_hypotheses = None
    if raw_causes is not None:
        if not isinstance(raw_causes, list):
            _bad('failure_receipt.root_cause_hypotheses must be an array')
        root_cause_hypotheses = []
        for index, entry in enumerate(raw_causes):
            if not isinstance(entry, dict):
                _bad(f'failure_receipt.root_cause_hypotheses[{index}] must be an object')
            status = entry.get('status', 'unverified')
            if status not in ROOT_CAUSE_STATUSES:
                allowed = ', '.join(sorted(ROOT_CAUSE_STATUSES))
                _bad(f'failure_receipt.root_cause_hypotheses[{index}].status must be one of: {allowed}')
            root_cause_hypotheses.append({
                'hypothesis': _nonempty(entry.get('hypothesis'), f'failure_receipt.root_cause_hypotheses[{index}].hypothesis'),
                'supporting_evidence': _nonempty(
                    entry.get('supporting_evidence'), f'failure_receipt.root_cause_hypotheses[{index}].supporting_evidence'
                ),
                'status': status,
            })

    raw_alts = receipt.get('alternatives_evaluated')
    alternatives_evaluated = None
    if raw_alts is not None:
        if not isinstance(raw_alts, list):
            _bad('failure_receipt.alternatives_evaluated must be an array')
        alternatives_evaluated = []
        for index, entry in enumerate(raw_alts):
            if not isinstance(entry, dict):
                _bad(f'failure_receipt.alternatives_evaluated[{index}] must be an object')
            status = entry.get('status')
            if status not in ALTERNATIVE_STATUSES:
                allowed = ', '.join(sorted(ALTERNATIVE_STATUSES))
                _bad(f'failure_receipt.alternatives_evaluated[{index}].status must be one of: {allowed}')
            alternatives_evaluated.append({
                'approach': _nonempty(entry.get('approach'), f'failure_receipt.alternatives_evaluated[{index}].approach'),
                'status': status,
                'reason': _nonempty(entry.get('reason'), f'failure_receipt.alternatives_evaluated[{index}].reason'),
                'evidence': _nonempty(entry.get('evidence'), f'failure_receipt.alternatives_evaluated[{index}].evidence'),
                'new_information': _nonempty(
                    entry.get('new_information'), f'failure_receipt.alternatives_evaluated[{index}].new_information'
                ),
            })

    raw_hi = receipt.get('human_intervention')
    human_intervention = None
    if raw_hi is not None:
        if not isinstance(raw_hi, dict):
            _bad('failure_receipt.human_intervention must be an object or null')
        req_inputs = raw_hi.get('required_inputs')
        if not isinstance(req_inputs, list) or not req_inputs:
            _bad('failure_receipt.human_intervention.required_inputs must be a nonempty array of strings')
        human_intervention = {
            'why_human_only': _nonempty(raw_hi.get('why_human_only'), 'failure_receipt.human_intervention.why_human_only'),
            'required_inputs': [_nonempty(x, f'failure_receipt.human_intervention.required_inputs[{i}]')
                                for i, x in enumerate(req_inputs)],
        }

    unblock_condition = receipt.get('unblock_condition')
    if unblock_condition is not None:
        unblock_condition = _nonempty(unblock_condition, 'failure_receipt.unblock_condition')

    raw_snapshot = receipt.get('state_snapshot')
    state_snapshot = None
    if raw_snapshot is not None:
        if not isinstance(raw_snapshot, dict):
            _bad('failure_receipt.state_snapshot must be an object or null')
        raw_artifacts = raw_snapshot.get('artifacts', [])
        if not isinstance(raw_artifacts, list):
            _bad('failure_receipt.state_snapshot.artifacts must be an array')
        artifacts = [_nonempty(a, f'failure_receipt.state_snapshot.artifacts[{i}]') for i, a in enumerate(raw_artifacts)]
        rollback = raw_snapshot.get('rollback')
        if rollback is not None:
            rollback = _nonempty(rollback, 'failure_receipt.state_snapshot.rollback')
        state_snapshot = {'artifacts': artifacts, 'rollback': rollback}

    # --- Two-tier failure & permission/budget isolation invariants ---
    if category in STOP_ONLY_CATEGORIES:
        if failure_level == 'goal_failure' or goal_achievability == 'impossible':
            _bad(
                f'category={category} may stop execution (failure_level=execution_stop), '
                'but cannot be interpreted as business goal impossibility (goal_failure)'
            )

    if failure_level in ('path_failure', 'execution_stop') and goal_achievability == 'impossible':
        _bad(f'failure_level={failure_level} cannot claim goal_achievability=impossible; only a 5-gate verified goal_failure may do so')

    if category == 'goal_impossible' and failure_level != 'goal_failure':
        _bad('category=goal_impossible requires failure_level=goal_failure')

    # --- Harness exploration-continuity invariants ---
    if category in GATED_CATEGORIES and category not in STOP_ONLY_CATEGORIES:
        if not consulted_sources:
            _bad(f'failure_receipt with category={category} must cite at least one consulted_sources entry')
        if not unblock_condition:
            _bad(f'failure_receipt with category={category} requires unblock_condition')

    if category == 'permission_limit' and not unblock_condition:
        _bad('failure_receipt with category=permission_limit requires unblock_condition')

    if continuable:
        if failure_level == 'goal_failure':
            _bad('failure_receipt with failure_level=goal_failure cannot set continuable=true')
        if not remaining_hypotheses:
            _bad('failure_receipt with continuable=true must list at least one remaining_hypotheses entry')
    else:
        if category in ('unexplored_path', 'tool_or_env'):
            _bad(f'failure_receipt cannot set continuable=false for category={category}; continue exploring or classify the external gate')
        if category == 'budget_exhausted' and failure_level != 'execution_stop':
            _bad('failure_receipt with category=budget_exhausted and continuable=false must use failure_level=execution_stop')
        if not unblock_condition:
            _bad('failure_receipt with continuable=false requires unblock_condition')
        if category not in STOP_ONLY_CATEGORIES:
            autonomous = [h for h in remaining_hypotheses if h['requires'] == 'none']
            if autonomous:
                _bad('failure_receipt cannot set continuable=false while autonomous (requires=none) remaining_hypotheses exist')

    normalized = {
        'format': FAILURE_RECEIPT_FORMAT,
        'failure_level': failure_level,
        'goal_achievability': goal_achievability,
        'category': category,
        'summary': summary,
        'tried': tried,
        'consulted_sources': consulted_sources,
        'remaining_hypotheses': remaining_hypotheses,
        'unblock_condition': unblock_condition,
        'continuable': continuable,
    }
    if assignment_id is not None:
        normalized['assignment_id'] = assignment_id
    if delivery_key is not None:
        normalized['delivery_key'] = delivery_key
    if raw_error is not None:
        normalized['raw_error'] = raw_error
    if root_cause_hypotheses is not None:
        normalized['root_cause_hypotheses'] = root_cause_hypotheses
    if alternatives_evaluated is not None:
        normalized['alternatives_evaluated'] = alternatives_evaluated
    if human_intervention is not None:
        normalized['human_intervention'] = human_intervention
    if state_snapshot is not None:
        normalized['state_snapshot'] = state_snapshot

    # --- Strict 5-gate acceptance check for goal_failure ---
    if failure_level == 'goal_failure':
        if category not in ('platform_limit', 'goal_impossible'):
            _bad(
                f'failure_level=goal_failure is only permitted for category=platform_limit or goal_impossible, '
                f'not category={category}'
            )
        audit = evaluate_goal_failure_gates(normalized, frontier=frontier)
        if not audit['passed']:
            reasons = '; '.join(audit['gates'][g]['reason'] for g in audit['failed_gates'])
            _bad('goal_failure rejected by Harness 5-gate verification: ' + reasons)

    try:
        _pack(normalized)
    except (TypeError, ValueError) as exc:
        _bad(f'failure_receipt is not valid JSON data: {exc}')
    return normalized


def validate_reflection(reflection):
    """Validate structured primary-agent reflection required to exit 'investigating'."""
    if not isinstance(reflection, dict):
        _bad('reflection must be a JSON object')
    return {
        'evidence_analysis': _nonempty(reflection.get('evidence_analysis'), 'reflection.evidence_analysis'),
        'root_cause_assessment': _nonempty(reflection.get('root_cause_assessment'), 'reflection.root_cause_assessment'),
        'knowledge_plan_or_findings': _nonempty(
            reflection.get('knowledge_plan_or_findings'), 'reflection.knowledge_plan_or_findings'
        ),
        'plan_adjustment': _nonempty(reflection.get('plan_adjustment'), 'reflection.plan_adjustment'),
    }


def failure_receipt_next_summary(receipt):
    """Extract a concise human-readable next action or unblock condition from a validated receipt."""
    for entry in receipt.get('remaining_hypotheses', ()):
        return entry['next_action']
    if receipt.get('unblock_condition'):
        return receipt['unblock_condition']
    return receipt['summary']


def compile_frontier(rows, *, max_stalls=DEFAULT_MAX_STALLS):
    """Build a deduplicated exploration frontier from chronological exploration_receipts rows."""
    dead_ends = []
    dead_end_keys = set()
    consulted_sources = []
    source_keys = set()
    stall_count = 0
    latest = None
    latest_attempt = 0

    for row in rows:
        data = json.loads(row['receipt']) if isinstance(row['receipt'], str) else row['receipt']
        latest = data
        latest_attempt = row['attempt']
        if row['novel_hypotheses'] == 0:
            stall_count += 1
        else:
            stall_count = 0

        for entry in data.get('tried', ()):
            if entry.get('ruled_out'):
                hkey = _norm_key(entry['hypothesis'])
                if hkey not in dead_end_keys:
                    dead_end_keys.add(hkey)
                    dead_end = {
                        'hypothesis': entry['hypothesis'],
                        'action': entry['action'],
                        'observed': entry['observed'],
                        'evidence': entry['evidence'],
                        'attempt': row['attempt'],
                    }
                    if entry.get('raw_error'):
                        dead_end['raw_error'] = entry['raw_error']
                    dead_ends.append(dead_end)

        for src in data.get('consulted_sources', ()):
            skey = (_norm_key(src['source']), _norm_key(src['reference']), _norm_key(src.get('specific_query', '')))
            if skey not in source_keys:
                source_keys.add(skey)
                consulted_sources.append(dict(src))

    if latest is None:
        return {
            'attempts_recorded': 0,
            'dead_ends': [],
            'consulted_sources': [],
            'remaining_hypotheses': [],
            'autonomous_branches': [],
            'latest_failure_level': None,
            'latest_category': None,
            'latest_continuable': None,
            'latest_unblock_condition': None,
            'latest_summary': None,
            'stall_count': 0,
            'max_stalls': max_stalls,
            'stalled': False,
            'can_continue_autonomously': False,
        }

    remaining = [
        dict(h) for h in latest.get('remaining_hypotheses', ())
        if _norm_key(h['hypothesis']) not in dead_end_keys
    ]
    autonomous = [h for h in remaining if h['requires'] == 'none']
    stalled = stall_count >= max_stalls
    can_continue = bool(latest['continuable'] and autonomous and not stalled)

    return {
        'attempts_recorded': len(rows),
        'latest_attempt': latest_attempt,
        'dead_ends': dead_ends,
        'consulted_sources': consulted_sources,
        'remaining_hypotheses': remaining,
        'autonomous_branches': autonomous,
        'latest_failure_level': latest.get('failure_level', 'path_failure'),
        'latest_category': latest['category'],
        'latest_continuable': latest['continuable'],
        'latest_unblock_condition': latest.get('unblock_condition'),
        'latest_summary': latest['summary'],
        'stall_count': stall_count,
        'max_stalls': max_stalls,
        'stalled': stalled,
        'can_continue_autonomously': can_continue,
    }


def build_reflection_packet(item, trigger_reason, frontier, latest_receipt=None):
    """Describe attached failure evidence without inventing a lifecycle transition."""
    gate_audit = evaluate_goal_failure_gates(latest_receipt, frontier=frontier) if latest_receipt else None
    state = item['state']
    investigating = state == 'investigating'
    packet = {
        'protocol': REFLECTION_PACKET_PROTOCOL,
        'item_id': item['id'],
        'item_key': item['key'],
        'title': item['title'],
        'state': state,
        'trigger_reason': trigger_reason,
        'failure_level_reported': (latest_receipt or {}).get('failure_level', 'path_failure'),
        'latest_receipt': latest_receipt,
        'exploration_frontier': frontier,
        'goal_failure_gate_audit': gate_audit,
        'mandatory_reflection_steps': [
            '1. Inspect raw_error and traceable evidence from the failed path; a path failure never proves goal impossibility.',
            '2. Establish or test an evidence-backed root cause; if cause is unknown, plan a diagnostic step.',
            '3. Consult Handbook, product KB, historical cases, or product AI with the exact error (never a generic capability query).',
            '4. Evaluate distinct alternative approaches that generate new information instead of repeating ruled-out dead ends.',
        ],
        'allowed_decisions': sorted(INVESTIGATION_DECISIONS) if investigating else [],
        'available_actions': ['resolve_investigation'] if investigating else ['verify_item'],
    }
    if investigating:
        packet['mandatory_reflection_steps'].append(
            '5. Adjudicate via resolve_investigation: redispatch (with adjusted plan + novel hypothesis), '
            'execution_stop (permission/budget/external stop with goal_achievability=unproven), or goal_failure (all 5 gates required).')
    else:
        packet['mandatory_reflection_steps'].append(
            '5. Read the original item and independently verify its business effects with verify_item. '
            'This evidence packet does not put the item into investigating; resolve_investigation is unavailable. '
            'Reconcile the uncertain operation on this original before replay; it does not block a different original.')
        if state == 'needs_verification':
            packet['available_actions'].extend(['recover_item', 'resolve'])
            packet['recovery_instruction'] = (
                'Use recover_item to inspect the exact executor and adopt independently verified effects, '
                'or the existing resolve verified acceptance path. A successful provider exit or worker claim '
                'alone cannot close this investigation.')
    return packet


def format_frontier_prompt(frontier, *, label=None, guidance=None):
    """Render a concise, bounded text section for worker handoff prompts."""
    lines = []
    if frontier and frontier.get('attempts_recorded'):
        heading = f'Exploration frontier for {label}' if label else 'Exploration frontier from prior attempts'
        lines.append(
            f'{heading} (attempts={frontier["attempts_recorded"]}, level={frontier.get("latest_failure_level")}, '
            f'latest={frontier["latest_category"]}, stalls={frontier["stall_count"]}/{frontier["max_stalls"]}):'
        )
        if frontier.get('dead_ends'):
            lines.append('Ruled-out dead ends (DO NOT REPEAT):')
            for entry in frontier['dead_ends'][-8:]:
                raw_part = f' | raw_error: {entry["raw_error"]}' if entry.get('raw_error') else ''
                lines.append(
                    f'  - [attempt {entry["attempt"]}] {entry["hypothesis"]} | '
                    f'observed: {entry["observed"]}{raw_part} (evidence: {entry["evidence"]})'
                )
        if frontier.get('consulted_sources'):
            lines.append('Sources already consulted:')
            for src in frontier['consulted_sources'][-8:]:
                q_part = f' [query: {src["specific_query"]}]' if src.get('specific_query') else ''
                lines.append(f'  - {src["source"]} ({src["reference"]}){q_part}: {src["finding"]}')
        if frontier.get('remaining_hypotheses'):
            lines.append('Remaining untried hypotheses (start from the first autonomous branch):')
            for hyp in frontier['remaining_hypotheses'][:6]:
                lines.append(f'  - [{hyp["requires"]}] {hyp["hypothesis"]} -> {hyp["next_action"]}')
        if frontier.get('latest_unblock_condition'):
            lines.append('Recorded unblock condition: ' + frontier['latest_unblock_condition'])

    if isinstance(guidance, dict) and guidance:
        if lines:
            lines.append('')
        lines.append('Supervisor reflection & adjusted plan (Harness-triggered investigation output):')
        if guidance.get('next_hypothesis'):
            lines.append('  - Target hypothesis: ' + str(guidance['next_hypothesis']))
        if guidance.get('adjusted_plan'):
            lines.append('  - Adjusted plan: ' + str(guidance['adjusted_plan']))
        refl = guidance.get('reflection') or {}
        if refl.get('root_cause_assessment'):
            lines.append('  - Root cause assessment: ' + str(refl['root_cause_assessment']))
        if refl.get('knowledge_plan_or_findings'):
            lines.append('  - Knowledge findings/plan: ' + str(refl['knowledge_plan_or_findings']))

    return '\n'.join(lines)


class ExplorationMixin:
    def _record_failure_receipt_locked(self, con, item, failure_receipt, delivery_key=''):
        dkey_hint = (delivery_key or (failure_receipt.get('delivery_key') if isinstance(failure_receipt, dict) else '') or '').strip()
        prior_frontier = self._exploration_frontier_locked(con, item['id'], delivery_key=dkey_hint if dkey_hint else None)
        normalized = validate_failure_receipt(failure_receipt, frontier=prior_frontier)
        dkey = (delivery_key or normalized.get('delivery_key') or '').strip()
        prior_rows = con.execute(
            'SELECT * FROM exploration_receipts WHERE item_id=? AND delivery_key=? ORDER BY created, rowid',
            (item['id'], dkey),
        ).fetchall()
        prior_tried_keys = set()
        prior_dead_end_keys = set()
        for row in prior_rows:
            data = json.loads(row['receipt'])
            for entry in data.get('tried', ()):
                hkey = _norm_key(entry['hypothesis'])
                prior_tried_keys.add(hkey)
                if entry.get('ruled_out'):
                    prior_dead_end_keys.add(hkey)

        novel = 0
        repeated_dead = 0
        seen_in_this = set()
        for entry in normalized['tried']:
            hkey = _norm_key(entry['hypothesis'])
            if hkey in seen_in_this:
                continue
            seen_in_this.add(hkey)
            if hkey in prior_dead_end_keys:
                repeated_dead += 1
            elif hkey not in prior_tried_keys:
                novel += 1

        ident = str(uuid.uuid4())
        now = time.time()
        con.execute(
            '''INSERT INTO exploration_receipts
               (id, task_id, item_id, attempt, delivery_key, failure_level, category, continuable,
                novel_hypotheses, repeated_dead_ends, receipt, created)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
            (
                ident, item['task_id'], item['id'], int(item['attempt']), dkey,
                normalized['failure_level'], normalized['category'], int(normalized['continuable']),
                novel, repeated_dead, _pack(normalized), now,
            ),
        )
        all_rows = con.execute(
            'SELECT * FROM exploration_receipts WHERE item_id=? AND delivery_key=? ORDER BY created, rowid',
            (item['id'], dkey),
        ).fetchall()
        frontier = compile_frontier(all_rows)
        self.event(con, item['task_id'], item['id'], 'failure_receipt_recorded', {
            'receipt_id': ident,
            'delivery_key': dkey,
            'failure_level': normalized['failure_level'],
            'category': normalized['category'],
            'continuable': normalized['continuable'],
            'novel_hypotheses': novel,
            'repeated_dead_ends': repeated_dead,
            'stall_count': frontier['stall_count'],
            'can_continue_autonomously': frontier['can_continue_autonomously'],
        })
        return {
            'receipt_id': ident,
            'item_id': item['id'],
            'delivery_key': dkey,
            'attempt': int(item['attempt']),
            'novel_hypotheses': novel,
            'repeated_dead_ends': repeated_dead,
            'receipt': normalized,
            'frontier': frontier,
        }

    def _open_investigation_locked(self, con, item, trigger_reason, latest_receipt=None, *, lifecycle_state=None):
        """Attach investigation evidence without changing the original item's state or locks."""
        reason = _nonempty(trigger_reason, 'trigger_reason')
        frontier = self._exploration_frontier_locked(con, item['id'])
        if latest_receipt is None:
            row = con.execute(
                'SELECT receipt FROM exploration_receipts WHERE item_id=? ORDER BY created DESC, rowid DESC LIMIT 1',
                (item['id'],),
            ).fetchone()
            latest_receipt = json.loads(row['receipt']) if row else None
        packet_item = dict(item)
        if lifecycle_state is not None:
            if lifecycle_state not in ('investigating', 'needs_verification'):
                _bad('Investigation evidence requires a supported destination lifecycle state')
            packet_item['state'] = lifecycle_state
        packet = build_reflection_packet(packet_item, reason, frontier, latest_receipt=latest_receipt)
        if packet_item['state'] == 'investigating' and con.execute(
                'SELECT 1 FROM attempts WHERE item_id=? LIMIT 1', (item['id'],)).fetchone():
            packet['available_actions'] = ['get_supervision', 'verify_item']
            packet['recovery_instruction'] = (
                'Provider-backed investigations require the advanced supervisor to inspect the exact '
                'executor termination and independently read back its effects before any retry. '
                'Public resolve_investigation cannot release this original from investigating.')
            packet['mandatory_reflection_steps'][-1] = (
                '5. Provide the structured reflection, adjusted plan and novel hypothesis to the guarded '
                'supervisor recovery path. Keep the original resources held until exact termination and '
                'business-effect readback have been reconciled; reflection alone cannot resume execution.')
        now = time.time()
        open_row = con.execute(
            "SELECT id FROM investigations WHERE item_id=? AND status='open' ORDER BY opened_at DESC, rowid DESC LIMIT 1",
            (item['id'],),
        ).fetchone()
        if open_row:
            ident = open_row['id']
            con.execute(
                'UPDATE investigations SET trigger_reason=?, reflection_packet=?, opened_at=? WHERE id=?',
                (reason, _pack(packet), now, ident),
            )
        else:
            ident = str(uuid.uuid4())
            con.execute(
                '''INSERT INTO investigations
                   (id, task_id, item_id, trigger_reason, status, reflection_packet, opened_at)
                   VALUES (?,?,?,?,?,?,?)''',
                (ident, item['task_id'], item['id'], reason, 'open', _pack(packet), now),
            )
        self.event(con, item['task_id'], item['id'], 'reflection_required', {
            'investigation_id': ident,
            'trigger_reason': reason,
            'failure_level_reported': packet['failure_level_reported'],
            'failed_goal_gates': (packet.get('goal_failure_gate_audit') or {}).get('failed_gates', []),
        })
        return {
            'id': ident,
            'task_id': item['task_id'],
            'item_id': item['id'],
            'trigger_reason': reason,
            'status': 'open',
            'reflection_packet': packet,
            'opened_at': now,
        }

    def _close_effect_verified_investigations_locked(self, con, item_id):
        """Close attached investigations after host-verified completion only.

        This is an internal completion hook, deliberately absent from ACTIONS.
        The caller must have independently verified the effect or accepted it
        through the formal review/Recorder path. Provider exit codes and a
        worker's completion assertion are not authorization to call it.
        """
        item = self.row(con, 'items', item_id)
        if item['state'] != 'completed':
            _bad('Effect verification can close investigations only after original-item completion')
        rows = con.execute(
            "SELECT id FROM investigations WHERE item_id=? AND status='open' ORDER BY opened_at,rowid",
            (item_id,),
        ).fetchall()
        if not rows:
            return []
        now = time.time()
        con.execute(
            "UPDATE investigations SET status='resolved',decision='effect_verified',resolved_at=? "
            "WHERE item_id=? AND status='open'",
            (now, item_id),
        )
        # The immutable packet and failure receipts remain in their evidence
        # tables. Remove only the now-obsolete instruction from the live item.
        checkpoint = json.loads(item['checkpoint'])
        if checkpoint.pop('reflection_packet', None) is not None:
            con.execute('UPDATE items SET checkpoint=? WHERE id=?', (_pack(checkpoint), item_id))
        ids = [row['id'] for row in rows]
        for ident in ids:
            self.event(con, item['task_id'], item_id, 'investigation_resolved', {
                'investigation_id': ident,
                'decision': 'effect_verified',
                'note': 'Original business effect independently verified or formally accepted; failure evidence retained.',
            })
        return ids

    def record_failure_receipt(self, item_id, failure_receipt, delivery_key='', claim_token=None):
        with self.tx() as con:
            item = self.owned(con, item_id, claim_token) if claim_token is not None else self.row(con, 'items', item_id)
            return self._record_failure_receipt_locked(con, item, failure_receipt, delivery_key=delivery_key or '')

    def _exploration_frontier_locked(self, con, item_id, delivery_key=None, max_stalls=DEFAULT_MAX_STALLS):
        if delivery_key is None:
            rows = con.execute(
                'SELECT * FROM exploration_receipts WHERE item_id=? ORDER BY created, rowid',
                (item_id,),
            ).fetchall()
        else:
            rows = con.execute(
                'SELECT * FROM exploration_receipts WHERE item_id=? AND delivery_key=? ORDER BY created, rowid',
                (item_id, delivery_key),
            ).fetchall()
        return compile_frontier(rows, max_stalls=max_stalls)

    def exploration_frontier(self, item_id, delivery_key=None):
        with self.read_snapshot() as con:
            self.row(con, 'items', item_id)
            return self._exploration_frontier_locked(con, item_id, delivery_key=delivery_key)

    def list_failure_receipts(self, item_id, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            _bad('limit must be an integer from 1 to 100')
        with self.read_snapshot() as con:
            self.row(con, 'items', item_id)
            rows = con.execute(
                'SELECT * FROM exploration_receipts WHERE item_id=? ORDER BY created DESC, rowid DESC LIMIT ?',
                (item_id, limit),
            ).fetchall()
            return [
                {
                    **dict(r),
                    'continuable': bool(r['continuable']),
                    'receipt': json.loads(r['receipt']),
                }
                for r in rows
            ]

    @staticmethod
    def _decode_investigation(row):
        if not row:
            return None
        data = dict(row)
        data['reflection_packet'] = json.loads(data['reflection_packet'])
        if data.get('reflection') is not None:
            data['reflection'] = json.loads(data['reflection'])
        return data

    def get_investigation(self, item_id):
        with self.read_snapshot() as con:
            item = self.decode(self.row(con, 'items', item_id))
            rows = con.execute(
                'SELECT * FROM investigations WHERE item_id=? ORDER BY opened_at DESC, rowid DESC LIMIT 10',
                (item_id,),
            ).fetchall()
            decoded = [self._decode_investigation(r) for r in rows]
            open_inv = next((inv for inv in decoded if inv['status'] == 'open'), None)
            return {
                'item_id': item_id,
                'state': item['state'],
                'open': open_inv,
                'history': decoded,
                'exploration_frontier': self._exploration_frontier_locked(con, item_id),
            }

    def list_investigations(self, task_id=None, status='open', limit=20):
        if status not in ('open', 'resolved', 'all'):
            _bad('status must be open, resolved, or all')
        if type(limit) is not int or not 1 <= limit <= 100:
            _bad('limit must be an integer from 1 to 100')
        with self.read_snapshot() as con:
            if task_id is not None:
                self.row(con, 'tasks', task_id)
            clauses = []
            params = []
            if task_id is not None:
                clauses.append('task_id=?')
                params.append(task_id)
            if status != 'all':
                clauses.append('status=?')
                params.append(status)
            where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
            params.append(limit)
            rows = con.execute(
                f'SELECT * FROM investigations {where} ORDER BY opened_at DESC, rowid DESC LIMIT ?',
                tuple(params),
            ).fetchall()
            return [self._decode_investigation(r) for r in rows]

    def resolve_investigation(
        self,
        item_id,
        decision,
        reflection,
        *,
        adjusted_plan=None,
        next_hypothesis=None,
        failure_receipt=None,
        note=None,
        wait_for=None,
        wake_at=None,
    ):
        """Harness-enforced exit from state='investigating' ("待调查").

        Requires a structured reflection from the primary agent and enforces:
        - decision='redispatch': requires novel next_hypothesis (not a ruled-out dead end)
          and adjusted_plan; saves investigation_guidance into checkpoint and moves to 'pending'.
        - decision='execution_stop': stops honestly for permission/budget/external/decision gates
          with goal_achievability != 'impossible'; moves to 'blocked'.
        - decision='goal_failure': strictly enforces all 5 acceptance gates via
          validate_failure_receipt(..., failure_level='goal_failure') before moving to 'blocked'.
        """

        with self.tx() as con:
            return self._resolve_investigation_locked(
                con, item_id, decision, reflection, adjusted_plan=adjusted_plan,
                next_hypothesis=next_hypothesis, failure_receipt=failure_receipt,
                note=note, wait_for=wait_for, wake_at=wake_at)

    def _resolve_investigation_locked(
        self,
        con,
        item_id,
        decision,
        reflection,
        *,
        adjusted_plan=None,
        next_hypothesis=None,
        failure_receipt=None,
        note=None,
        wait_for=None,
        wake_at=None,
        guarded_provider_recovery=False,
    ):
        """Harness-enforced exit from state='investigating' ("待调查").

        Provider-backed originals additionally require the host supervisor's
        exact-attempt terminal and effect-readback gate. The public wrapper
        cannot set guarded_provider_recovery.

        Requires a structured reflection from the primary agent and enforces:
        - decision='redispatch': requires novel next_hypothesis (not a ruled-out dead end)
          and adjusted_plan; saves investigation_guidance into checkpoint and moves to 'pending'.
        - decision='execution_stop': stops honestly for permission/budget/external/decision gates
          with goal_achievability != 'impossible'; moves to 'blocked'.
        - decision='goal_failure': strictly enforces all 5 acceptance gates via
          validate_failure_receipt(..., failure_level='goal_failure') before moving to 'blocked'.
        """
        if decision not in INVESTIGATION_DECISIONS:
            allowed = ', '.join(sorted(INVESTIGATION_DECISIONS))
            _bad(f'decision must be one of: {allowed}')
        clean_reflection = validate_reflection(reflection)
        if decision == 'goal_failure' and (wake_at is not None or wait_for is not None):
            _bad('goal_failure cannot attach wake_at or wait_for auto-wake conditions')
        if wake_at is not None:
            if type(wake_at) not in (int, float) or wake_at < 0:
                _bad('wake_at must be a nonnegative Unix timestamp')
        if wait_for is not None:
            wait_for = _nonempty(wait_for, 'wait_for')
        if note is not None:
            note = _nonempty(note, 'note')

        self.recover_locked(con)
        item = self.decode(self.row(con, 'items', item_id))
        if item['state'] != 'investigating':
            _bad("Only items in 'investigating' state can be resolved via resolve_investigation")
        if self._is_obsolete(con, item_id):
            _bad('Historical work cannot be adjudicated; read the current plan')
        if guarded_provider_recovery is not True and con.execute(
                'SELECT 1 FROM attempts WHERE item_id=? AND generation=? LIMIT 1',
                (item_id, item['attempt'])).fetchone():
            _bad('Provider-backed investigations require guarded supervisor recovery with exact '
                 'executor termination and independent effect readback before leaving investigating')

        frontier = self._exploration_frontier_locked(con, item_id)
        open_row = con.execute(
            "SELECT * FROM investigations WHERE item_id=? AND status='open' ORDER BY opened_at DESC, rowid DESC LIMIT 1",
            (item_id,),
        ).fetchone()
        if open_row is None:
            opened = self._open_investigation_locked(con, item, 'manual_investigation_resolution')
            inv_id = opened['id']
        else:
            inv_id = open_row['id']

        latest_row = con.execute(
            'SELECT receipt FROM exploration_receipts WHERE item_id=? ORDER BY created DESC, rowid DESC LIMIT 1',
            (item_id,),
        ).fetchone()
        latest_receipt = json.loads(latest_row['receipt']) if latest_row else None

        checkpoint = dict(item['checkpoint'] or {})
        now = time.time()
        resolved_failure_level = None

        if decision == 'redispatch':
            hyp = _nonempty(next_hypothesis, 'next_hypothesis')
            plan_text = _nonempty(adjusted_plan or clean_reflection['plan_adjustment'], 'adjusted_plan')
            dead_keys = {_norm_key(d['hypothesis']) for d in frontier.get('dead_ends', ())}
            if _norm_key(hyp) in dead_keys:
                _bad(
                    f'next_hypothesis ({hyp!r}) repeats an already ruled-out dead end; '
                    'select a novel diagnostic or alternative path before redispatching'
                )
            guidance = {
                'investigation_id': inv_id,
                'resolved_at': now,
                'next_hypothesis': hyp,
                'adjusted_plan': plan_text,
                'reflection': clean_reflection,
            }
            checkpoint['investigation_guidance'] = guidance
            checkpoint.pop('reflection_packet', None)
            con.execute(
                "UPDATE items SET state='pending',checkpoint=?,worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?",
                (_pack(checkpoint), item_id),
            )
            con.execute('DELETE FROM item_waits WHERE item_id=?', (item_id,))
            resolved_failure_level = 'path_failure'
            wait_note = note or f'Redispatched after reflection: {hyp}'

        elif decision == 'execution_stop':
            candidate = failure_receipt if failure_receipt is not None else latest_receipt
            if candidate is None:
                _bad('execution_stop requires a toolkit.failure.v1 failure_receipt (supplied or previously recorded)')
            candidate = dict(candidate)
            if candidate.get('category') == 'goal_impossible':
                _bad('execution_stop cannot use category=goal_impossible; use goal_failure with 5-gate evidence instead')
            if candidate.get('failure_level') == 'goal_failure' or candidate.get('goal_achievability') == 'impossible':
                _bad('execution_stop cannot claim goal_failure or goal_achievability=impossible')
            candidate['failure_level'] = 'execution_stop'
            candidate['goal_achievability'] = 'unproven'
            candidate['continuable'] = False
            validated = validate_failure_receipt(candidate, frontier=frontier)
            if failure_receipt is not None:
                self._record_failure_receipt_locked(con, item, validated)
            resolved_failure_level = 'execution_stop'
            checkpoint['terminal_adjudication'] = {
                'investigation_id': inv_id,
                'decision': 'execution_stop',
                'failure_level': 'execution_stop',
                'goal_achievability': 'unproven',
                'category': validated['category'],
                'unblock_condition': validated['unblock_condition'],
                'reflection': clean_reflection,
                'resolved_at': now,
            }
            checkpoint.pop('reflection_packet', None)
            wait_note = note or f"[execution_stop | goal_achievability=unproven] {validated['unblock_condition']}"
            con.execute(
                "UPDATE items SET state='blocked',checkpoint=?,worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?",
                (_pack(checkpoint), item_id),
            )
            con.execute('DELETE FROM item_waits WHERE item_id=?', (item_id,))
            con.execute('INSERT INTO item_waits VALUES(?,?,?,?)', (item_id, wake_at, wait_for, wait_note))

        else:  # decision == 'goal_failure'
            candidate = failure_receipt if failure_receipt is not None else latest_receipt
            if candidate is None:
                _bad('goal_failure requires a 5-gate verified toolkit.failure.v1 failure_receipt')
            candidate = dict(candidate)
            if candidate.get('category') in STOP_ONLY_CATEGORIES:
                _bad(
                    f"category={candidate['category']} may only trigger decision='execution_stop', "
                    "never decision='goal_failure'"
                )
            candidate['failure_level'] = 'goal_failure'
            candidate['goal_achievability'] = 'impossible'
            candidate['continuable'] = False
            validated = validate_failure_receipt(candidate, frontier=frontier)
            if failure_receipt is not None:
                self._record_failure_receipt_locked(con, item, validated)
            resolved_failure_level = 'goal_failure'
            gate_audit = evaluate_goal_failure_gates(validated, frontier=frontier)
            checkpoint['terminal_adjudication'] = {
                'investigation_id': inv_id,
                'decision': 'goal_failure',
                'failure_level': 'goal_failure',
                'goal_achievability': 'impossible',
                'category': validated['category'],
                'unblock_condition': validated['unblock_condition'],
                'human_intervention': validated['human_intervention'],
                'goal_failure_gate_audit': gate_audit,
                'reflection': clean_reflection,
                'resolved_at': now,
            }
            checkpoint.pop('reflection_packet', None)
            wait_note = note or f"[goal_failure | 5/5 gates verified] {validated['summary']}"
            con.execute(
                "UPDATE items SET state='blocked',checkpoint=?,worker=NULL,claim_token=NULL,lease_until=NULL WHERE id=?",
                (_pack(checkpoint), item_id),
            )
            con.execute('DELETE FROM item_waits WHERE item_id=?', (item_id,))
            con.execute('INSERT INTO item_waits VALUES(?,?,?,?)', (item_id, wake_at, wait_for, wait_note))

        con.execute(
            '''UPDATE investigations
               SET status='resolved', reflection=?, decision=?, failure_level=?, resolved_at=?
               WHERE id=?''',
            (_pack(clean_reflection), decision, resolved_failure_level, now, inv_id),
        )
        self.event(con, item['task_id'], item_id, 'investigation_resolved', {
            'investigation_id': inv_id,
            'decision': decision,
            'failure_level': resolved_failure_level,
            'note': wait_note,
        })
        updated = self.decode(self.row(con, 'items', item_id))
        updated['investigation'] = self._decode_investigation(
            con.execute('SELECT * FROM investigations WHERE id=?', (inv_id,)).fetchone()
        )
        return updated


ACTIONS = {
    'record_failure_receipt': (
        'Validate and persist a toolkit.failure.v1 failure receipt and update the item exploration frontier.',
        {'item_id': 'string', 'failure_receipt': 'object', 'delivery_key': 'string', 'claim_token': 'string'},
        ['item_id', 'failure_receipt'],
    ),
    'exploration_frontier': (
        'Read deduplicated ruled-out dead ends, consulted sources, remaining untried hypotheses, and stall status for an item.',
        {'item_id': 'string', 'delivery_key': 'string'},
        ['item_id'],
    ),
    'list_failure_receipts': (
        'List persisted toolkit.failure.v1 failure receipts for an item in reverse chronological order.',
        {'item_id': 'string', 'limit': 'integer'},
        ['item_id'],
    ),
    'get_investigation': (
        'Read the Harness-triggered reflection packet, 5-gate goal-failure audit, and investigation history for an item.',
        {'item_id': 'string'},
        ['item_id'],
    ),
    'list_investigations': (
        'List items awaiting Harness-triggered reflection (status=open|resolved|all).',
        {'task_id': 'string', 'status': 'string', 'limit': 'integer'},
        [],
    ),
    'resolve_investigation': (
        'Complete a Harness-triggered reflection to exit state=investigating: redispatch with an adjusted plan + novel hypothesis, '
        'record an honest execution_stop (permission/budget/external), or declare goal_failure (all 5 acceptance gates enforced).',
        {
            'item_id': 'string',
            'decision': {'type': 'string', 'enum': ['redispatch', 'execution_stop', 'goal_failure']},
            'reflection': 'object',
            'adjusted_plan': 'string',
            'next_hypothesis': 'string',
            'failure_receipt': 'object',
            'note': 'string',
            'wait_for': 'string',
            'wake_at': 'number',
        },
        ['item_id', 'decision', 'reflection'],
    ),
}
