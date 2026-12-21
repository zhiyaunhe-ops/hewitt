"""Route Toolkit evaluation calls to the Browser's review provider."""

import json
import os
import subprocess
import sys
from pathlib import Path

MEMORY_FIELDS = ('problem_id', 'context', 'rationale', 'prediction', 'metric', 'evidence')
PROVIDER_NAMES = {'eval_improve': 'review_improve', 'eval_apply': 'review_apply',
                  'eval_improvements': 'review_improvements', 'eval_history': 'review_history',
                  'eval_observe': 'review_observe'}


class BrowserReviewError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _discover_provider():
    configured = os.environ.get('YONCLAW_BROWSER_REVIEW_PROVIDER')
    if configured:
        return Path(configured).expanduser()
    sibling = Path(__file__).resolve().parents[2] / 'browser-ai-mcp' / 'scripts' / 'review-provider.js'
    if sibling.is_file():
        return sibling
    try:
        mcp_cfg = json.loads((Path.home() / '.yoncode' / 'mcp.json').read_text(encoding='utf-8'))
        args = ((mcp_cfg.get('mcpServers') or {}).get('browser-ai') or {}).get('args') or []
        if args:
            candidate = Path(args[0]).expanduser().resolve().parents[1] / 'scripts' / 'review-provider.js'
            if candidate.is_file():
                return candidate
    except Exception:
        pass
    return sibling


def call_browser_review(action, arguments):
    provider = _discover_provider()
    if not provider.is_file():
        raise BrowserReviewError('BROWSER_REVIEW_UNAVAILABLE',
                                 'Install browser-ai-mcp v1.2.1+ (npm ci) alongside Toolkit or set '
                                 'YONCLAW_BROWSER_REVIEW_PROVIDER to its scripts/review-provider.js.')
    unknown = arguments.keys() - ACTIONS[action][1].keys()
    if unknown:
        raise BrowserReviewError('BROWSER_REVIEW_INVALID_REQUEST',
                                 f'Unknown {action} arguments: {", ".join(sorted(unknown))}')
    command = [os.environ.get('YONCLAW_BROWSER_NODE') or 'node', str(Path(provider).expanduser())]
    env = os.environ.copy()
    toolkit_engine = Path(__file__).with_name('review.py')
    if action not in ('eval_history', 'eval_observe') and toolkit_engine.is_file():
        env.setdefault('BROWSER_AI_REVIEW_TOOLKIT', str(toolkit_engine.resolve()))
    env.setdefault('BROWSER_AI_REVIEW_PYTHON', sys.executable)
    request = json.dumps({'action': PROVIDER_NAMES.get(action, action), 'arguments': arguments}, ensure_ascii=False, allow_nan=False)
    try:
        result = subprocess.run(command, input=request, capture_output=True, encoding='utf-8', timeout=60, env=env)
    except subprocess.TimeoutExpired as error:
        message = 'The Browser review provider did not respond in time.'
        if action in ('eval_submit', 'eval_improve', 'eval_apply'):
            message += ' Check run_summary or eval_improvements and reuse the same requestId for a retry.'
        raise BrowserReviewError('BROWSER_REVIEW_TIMEOUT', message) from error
    except OSError as error:
        raise BrowserReviewError('BROWSER_REVIEW_UNAVAILABLE', str(error)) from error
    if result.returncode:
        if 'Unknown review provider action:' in result.stderr:
            raise BrowserReviewError('BROWSER_REVIEW_UNAVAILABLE', 'Upgrade the Browser provider to v1.2.1+.')
        raise BrowserReviewError('BROWSER_REVIEW_UNAVAILABLE',
                                 result.stderr.strip() or 'The Browser review provider exited unsuccessfully.')
    try:
        response = json.loads(result.stdout)
        if response['ok']:
            return response['data']
        error = response['error']
        raise BrowserReviewError(error['code'], error['message'])
    except (json.JSONDecodeError, TypeError, KeyError) as error:
        raise BrowserReviewError('BROWSER_REVIEW_UNAVAILABLE', 'Invalid response from the Browser review provider.') from error


TEXT = {'type': 'string', 'minLength': 1}
IDS = {'type': 'array', 'items': TEXT, 'maxItems': 100}
NOTES = {'type': 'array', 'items': TEXT, 'maxItems': 30}
RUN = {'runId': TEXT}
PAGE = {'cursor': {'type': 'integer', 'minimum': 0}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50}}


def object_schema(properties, required):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


CRITERION_RESULT = object_schema({
    'criterionId': TEXT,
    'verdict': {'type': 'string', 'enum': ['met', 'unmet', 'insufficient_evidence']},
    'reason': TEXT,
    'evidenceIds': IDS,
}, ('criterionId', 'verdict', 'reason', 'evidenceIds'))


ACTIONS = {
    'eval_pending': ('List Browser handoffs, including blocked and idle runs recovered by Browser v1.2.3+. Read the packet for the blocker and original session evidence. Follow nextCursor and optionally filter by domain_tag.',
                     {**PAGE, 'domain_tag': TEXT}, []),
    'eval_packet': ('Read the Browser handoff, acceptance criteria, readbacks, evidence gaps and related reviews. Reuse the first page reviewKey for later pages and submission.',
                    {**RUN, **PAGE, 'reviewKey': TEXT}, ['runId']),
    'evidence_query': ('Read Browser evidence by run and optionally execution. Use view=api for observed methods, paths, input shapes and response status. Follow nextCursor while hasMore.',
                       {**RUN, **PAGE, 'limit': {**PAGE['limit'], 'maximum': 500}, 'executionId': TEXT,
                        'view': {'type': 'string', 'enum': ['records', 'trace', 'api']}}, ['runId']),
    'eval_submit': ('Commit an independent Browser assessment with a verdict per criterion and same-run evidence references. Reuse requestId when retrying this submission.',
                    {**RUN, 'requestId': TEXT, 'reviewKey': TEXT, 'domain_tag': TEXT, 'reviewerModel': TEXT,
                     'verdict': {'type': 'string', 'enum': ['pass', 'fail', 'insufficient_evidence']},
                     'criterionResults': {'type': 'array', 'items': CRITERION_RESULT, 'maxItems': 30},
                     'evidenceIds': IDS,
                     'summary': object_schema({'result': TEXT, 'lessons': NOTES, 'limitations': NOTES}, ('result',)),
                     'memory': object_schema(dict.fromkeys((*MEMORY_FIELDS, 'model', 'domain_tag'), TEXT), MEMORY_FIELDS)},
                    ['runId', 'requestId', 'reviewKey', 'reviewerModel', 'verdict', 'criterionResults', 'evidenceIds', 'summary']),
    'run_summary': ('Read the Browser execution outcome, evaluation progress and any committed independent assessment.',
                    RUN, ['runId']),
}

CRITERION = object_schema({'id': TEXT, 'path': {'type': 'string'}, 'equals': {}}, ('id', 'path', 'equals'))
PROPOSAL = {'kind': {'enum': ['code', 'script', 'memory', 'request']},
            'problemId': TEXT, 'change': TEXT, 'criterion': CRITERION}
SESSION_REF = object_schema({'sessionId': TEXT, 'path': TEXT, 'line': {'type': 'integer', 'minimum': 1},
                             'commit': TEXT}, ('sessionId', 'path', 'line'))
ACTIONS['eval_submit'][1].update({
    'sessionRefs': {'type': 'array', 'items': SESSION_REF, 'maxItems': 30},
    'improvements': {'type': 'array', 'items': object_schema(PROPOSAL, PROPOSAL), 'maxItems': 20},
})
COUNT = {'type': ['integer', 'null'], 'minimum': 0}
OBSERVATION = object_schema({
    'day': TEXT, 'finding': {'enum': ['unknown', 'no_sample', 'observed', 'improved', 'unchanged', 'regressed']},
    'version': {'type': ['string', 'null']}, 'eligible': COUNT, 'affected': COUNT, 'evidence': TEXT,
    'observed_at': TEXT, 'exposure_evidence': TEXT, 'supersedes': TEXT,
    'baseline': object_schema({'eligible': {'type': 'integer', 'minimum': 1}, 'affected': {'type': 'integer', 'minimum': 0},
                               'evidence': TEXT}, ('eligible', 'affected', 'evidence')),
}, ('day', 'finding', 'version', 'eligible', 'affected', 'evidence'))
ACTIONS.update({
    'eval_session_context': ('Read the original local JSONL log by absolute path and physical line. Use eval_packet.sessionSearch to locate it.',
                             {'path': TEXT, 'startLine': {'type': 'integer', 'minimum': 1}, 'limit': PAGE['limit']}, ['path']),
    'eval_improve': ('Plan a concrete fix on the source Browser evaluation with an observable criterion.',
                     {'reviewId': TEXT, 'requestId': TEXT, **PROPOSAL}, ['reviewId', 'requestId', *PROPOSAL]),
    'eval_apply': ('Apply a memory revision or verify a local committed artifact. Request builders also require a native request evidenceId.',
                   {'improvementId': TEXT, 'requestId': TEXT, 'expectedVersion': TEXT,
                    'artifact': {'oneOf': [object_schema({'memoryUpdate': {'type': 'object'}}, ('memoryUpdate',)),
                                           object_schema(dict.fromkeys(('repository', 'commit', 'file', 'prUrl', 'evidenceId'), TEXT),
                                                         ('repository', 'commit', 'file'))]}},
                   ['improvementId', 'requestId', 'artifact']),
    'eval_improvements': ('Resume local changes and inspect their deliveries, next action and verification attempts.',
                          {'reviewId': TEXT, 'problemId': TEXT, 'state': {'enum': ['planned', 'applied', 'verified']},
                           **PAGE, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}, []),
    'eval_history': ('Read local review history with improvements attached to the source Browser attempts.',
                     {'domain_tag': TEXT, 'problem_id': TEXT, 'attempt_id': TEXT, 'source': {'enum': ['browser', 'telegram']}}, []),
    'eval_observe': ('Record a later versioned measurement against a Browser review ID.',
                     {'attempt_id': TEXT, 'observation': OBSERVATION}, ['attempt_id', 'observation']),
})
