"""Normal managed YonCode lifecycle for the existing single writer.

Trusted in-process only. An input artifact is evidence, not authorization.
These handlers neither start a provider nor accept a business result. Recovery
uses its own invocation authority; the resident can share the remaining lifecycle
only after authorizing the exact recovery claim. One-shot remains separate.
"""
import json
from pathlib import Path

from attempt_evidence import redact_text,redact_value
from ledger_commands import CommandHandler
from ledger_pause_route import operation_uuid


MEMORY_ADMISSION_DEFERRED = 'memory_admission_deferred'


def _bound_attempt(con, cmd, fields, *, active=True, shared_recovery=False):
    params=cmd.params
    if (set(params) != fields | {'claim_token'} or not operation_uuid(cmd.operation_id)
            or cmd.expected_generation is None
            or not all(operation_uuid(value) for value in (cmd.task_id,cmd.item_id,cmd.request_id))
            or not isinstance(params['claim_token'],str) or not params['claim_token']):
        raise ValueError('Exact managed attempt, operation and claim are required')
    row=con.execute('''SELECT a.*, s.state AS slot_state, s.terminal_detail, p.route AS launch_route,
                e.invocation_possible AS can_have_invoked, e.conflict AS identity_conflict,
                e.process_id AS identity_pid, e.session_id AS identity_session
            FROM attempts a
            JOIN provider_slots s ON s.request_id=a.id AND s.item_id=a.item_id
              AND s.generation=a.generation AND s.claim_token=a.claim_token AND s.provider=a.provider
            JOIN provider_managed_prelaunch p ON p.item_id=a.item_id AND p.generation=a.generation
              AND p.claim_token=a.claim_token AND p.route IN ('normal',?)
            JOIN provider_execution_identity e ON e.request_id=a.id
            WHERE a.id=? AND a.task_id=? AND a.item_id=? AND a.generation=?
              AND a.claim_token=? AND a.provider='yoncode' ''',
        ('recovery' if shared_recovery else 'normal',cmd.request_id,cmd.task_id,cmd.item_id,cmd.expected_generation,params['claim_token'])).fetchone()
    if not row or (active and (row['status'] != 'running' or row['slot_state'] == 'released')):
        raise ValueError('Expected a current ordinary managed attempt')
    return row


def _event_identity(cmd, event):
    if (not isinstance(event,dict) or event.get('request_id') != cmd.request_id
            or event.get('item_id') != cmd.item_id or type(event.get('generation')) is not int
            or event['generation'] != cmd.expected_generation or event.get('provider') != 'yoncode'):
        raise ValueError('Provider artifact identity does not match the exact request')


def _receipt(cmd, stage, **extra):
    return {'task_id':cmd.task_id,'item_id':cmd.item_id,'generation':cmd.expected_generation,
            'request_id':cmd.request_id,'stage':stage,**extra}


def _post_invoke_observation(event):
    return (event.get('provider_invoked') is True or event.get('launch_stage') == 'invoke_committed'
            or event.get('status') in ('starting','running','finished','failed')
            or any(event.get(name) is not None
                   for name in ('provider_session_id','process_id','process_identity')))


def build_normal_attempt_handlers(store, *, authorize, authorize_invoke, authorize_cleanup,
                                  shared_recovery=False, schedule_memory_retry=None):
    """Every authorization callback is required, trusted and DB-read-only."""
    if not all(callable(allow) for allow in (authorize,authorize_invoke,authorize_cleanup)):
        raise ValueError('Explicit ordinary, final-invoke and terminal authority callbacks are required')

    def allow_invoke(con, authority, cmd):
        return authorize(con,authority,cmd) is True and authorize_invoke(con,authority,cmd) is True

    def allow_cleanup(con, authority, cmd):
        return authorize(con,authority,cmd) is True and authorize_cleanup(con,authority,cmd) is True

    def record_event(con, _authority, cmd):
        row=_bound_attempt(con,cmd,{'event'},shared_recovery=shared_recovery)
        event=cmd.params['event']
        _event_identity(cmd,event)
        # A generic event may carry forward existing conservative observations,
        # but can never set the first potential invocation boundary or carry
        # terminal proof across the separate cleanup authorization gate.
        if (event.get('status') not in ('preparing','running')
                or event.get('returncode') is not None or event.get('finished_at') is not None
                or (row['can_have_invoked'] and (event.get('provider_invoked') is False
                                               or event.get('launch_stage') == 'prelaunch_no_invoke'))
                or (_post_invoke_observation(event) and not row['can_have_invoked'])):
            raise ValueError('Only the final authorized invoke command can commit the invocation boundary')
        store._attempt_event_locked(con,cmd.request_id,event)
        return _receipt(cmd,'attempt_metadata_recorded')

    def invoke_boundary(con, _authority, cmd):
        row=_bound_attempt(con,cmd,{'event'})
        event=cmd.params['event']
        _event_identity(cmd,event)
        if (row['can_have_invoked'] or row['identity_conflict'] or event.get('status') != 'starting'
                or event.get('provider_invoked') is not True or event.get('launch_stage') != 'invoke_committed'
                or event.get('provider_session_id') is not None or event.get('process_id') is not None
                or event.get('process_identity') is not None or cmd.expected_goal_revision is None
                or cmd.expected_plan_revision is None or store._is_obsolete(con,cmd.item_id)
                or store.row(con,'tasks',cmd.task_id)['paused']):
            raise ValueError('Ordinary invocation boundary is not eligible')
        # Same positive lease and generation checks as the original native
        # helper. Returning an old receipt after retry never proves SDK start.
        store._attempt_event_locked(con,cmd.request_id,event)
        return _receipt(cmd,'invoke_boundary_committed')

    def checkpoint(con, _authority, cmd):
        # A returned turn can release execution capacity before its original
        # still-owned lease records the final checkpoint. Preserve that native
        # ordering; _checkpoint_locked still fences positive lease/token, and
        # the executor rejects a different current item generation.
        _bound_attempt(con,cmd,{'checkpoint','lease_seconds'},active=False,shared_recovery=shared_recovery)
        row=store._checkpoint_locked(con,cmd.item_id,cmd.params['claim_token'],
                                     cmd.params['checkpoint'],cmd.params['lease_seconds'])
        return _receipt(cmd,'checkpoint_recorded',lease_until=row['lease_until'])

    def abandon(con, _authority, cmd):
        _bound_attempt(con,cmd,{'note'},active=False,shared_recovery=shared_recovery)
        row=store._abandon_locked(con,cmd.item_id,cmd.params['claim_token'],cmd.params['note'])
        return _receipt(cmd,'business_needs_verification',state=row['state'])

    def finish(con, _authority, cmd):
        row=_bound_attempt(con,cmd,{'detail'},active=False,shared_recovery=shared_recovery)
        detail=cmd.params['detail']
        _event_identity(cmd,detail)
        status=detail.get('status')
        if status not in ('finished','failed','not_started','unknown'):
            raise ValueError('Only exact ordinary provider cleanup observations are supported')
        if ((status == 'not_started' and row['can_have_invoked'])
                or (_post_invoke_observation(detail) and not row['can_have_invoked'])):
            raise ValueError('Cleanup observation conflicts with the durable invocation boundary')
        cleaned=store._attempt_finish_request_locked(con,cmd.request_id,'unknown',detail)
        return _receipt(cmd,'attempt_cleanup_recorded',attempt_status=cleaned['status'])

    def settle_memory_defer(con, _authority, cmd):
        row = _bound_attempt(con, cmd, set(), active=False, shared_recovery=shared_recovery)
        expected = {'status': 'not_started', 'provider_invoked': False,
                    'launch_stage': 'prelaunch_no_invoke', 'prelaunch_reason': MEMORY_ADMISSION_DEFERRED}
        null_fields = ('process_id', 'process_identity', 'provider_session_id', 'returncode')
        if (row['slot_state'] != 'released' or row['status'] == 'running'
                or row['can_have_invoked'] or row['identity_conflict']
                or row['identity_pid'] is not None or row['identity_session'] is not None
                or row['provider_session_id'] is not None):
            raise ValueError('Memory deferral requires a released, never-invoked provider attempt')
        for proof in (json.loads(row['detail']), json.loads(row['terminal_detail'])):
            _event_identity(cmd, proof)
            if (any(type(proof.get(key)) is not type(value) or proof[key] != value
                    for key, value in expected.items())
                    or any(proof.get(key) is not None for key in null_fields)):
                raise ValueError('Memory deferral lacks matching prelaunch proof')
        item = store._abandon_locked(con, cmd.item_id, cmd.params['claim_token'],
                                     'YonCode deferred this launch before starting ACP; retain any earlier verification.')
        retry = schedule_memory_retry(con, item, row)
        return _receipt(cmd, 'memory_prelaunch_settled', retry=retry)

    handlers = {
        'normal_attempt_event':CommandHandler(apply=record_event,authorize=authorize),
        'normal_invoke_boundary':CommandHandler(apply=invoke_boundary,authorize=allow_invoke),
        'normal_checkpoint':CommandHandler(apply=checkpoint,authorize=authorize,max_params_bytes=1024*1024),
        'normal_attempt_abandon':CommandHandler(apply=abandon,authorize=allow_cleanup),
        'normal_attempt_finish':CommandHandler(apply=finish,authorize=allow_cleanup),
    }
    if schedule_memory_retry is not None:
        handlers['normal_memory_defer'] = CommandHandler(apply=settle_memory_defer, authorize=allow_cleanup)
    return handlers


_TRACE_FIELDS={'attempt','session_id','adapter','trace_status','trace_path','tool_call_count',
               'error_count','artifact_refs','summary'}
_TRACE_SUMMARY={'trace_status','stop_reason','event_count','dropped_events','gap_note'}


def _clean_trace_metadata(store, item_id, generation, trace_meta, *, inspect_file):
    if (not operation_uuid(item_id) or type(generation) is not int or generation<1
            or not isinstance(trace_meta,dict) or set(trace_meta) != _TRACE_FIELDS
            or type(trace_meta['attempt']) is not int or trace_meta['attempt'] != generation
            or trace_meta['adapter'] != 'yoncode'
            or trace_meta['trace_status'] not in ('captured','partial','unavailable_from_adapter')):
        raise ValueError('Exact current normal collector metadata required')
    sid=trace_meta['session_id']
    if sid is not None and (not isinstance(sid,str) or not sid or len(sid)>256):
        raise ValueError('Invalid collector session identity')
    for key in ('tool_call_count','error_count'):
        if type(trace_meta[key]) is not int or not 0<=trace_meta[key]<=10000:
            raise ValueError('Invalid collector counts')
    refs=trace_meta['artifact_refs']
    summary=trace_meta['summary']
    if not isinstance(refs,list) or not isinstance(summary,dict):
        raise ValueError('Invalid bounded trace metadata')
    trace_path=trace_meta['trace_path']
    if trace_path is None and trace_meta['trace_status']=='captured':
        raise ValueError('Captured trace requires its local collector file')
    if trace_path is not None:
        if (not isinstance(trace_path,str) or not 1<=len(trace_path)<=1024
                or trace_meta['trace_status']=='unavailable_from_adapter'):
            raise ValueError('Invalid collector trace locator')
        candidate=Path(trace_path)
        owned_base=Path(store.db).parent/'attempt-evidence'/item_id
        if inspect_file:
            # Normal collector finalizes and resolves the actual native path
            # outside the ledger transaction. No raw file is read here.
            try:
                candidate=candidate.resolve(strict=True)
            except OSError as exc:
                raise ValueError('Collector trace does not exist') from exc
            if not candidate.is_file():
                raise ValueError('Collector trace does not refer to a file')
        if (not candidate.is_absolute() or candidate.parent!=owned_base
                or not candidate.name.startswith(f'attempt-{generation:03d}-') or candidate.suffix.lower()!='.jsonl'):
            raise ValueError('Trace locator is not in the exact local collector scope')
        trace_path=str(candidate)
    compact_summary={key:value for key,value in summary.items() if key in _TRACE_SUMMARY
                     and (value is None or type(value) is int or isinstance(value,str))}
    return {**trace_meta,'trace_path':trace_path,
            'artifact_refs':[redact_text(ref) for ref in refs[:20] if isinstance(ref,str)],
            'summary':redact_value(compact_summary)}


def prepare_normal_trace_metadata(store, item_id, generation, trace_meta):
    """Call only after finishing the existing redacted collector file, off writer."""
    return _clean_trace_metadata(store,item_id,generation,trace_meta,inspect_file=True)


def build_normal_trace_evidence_handler(store, *, authorize, shared_recovery=False):
    """Register a compact durable receipt for the exact current managed trace."""
    def apply(con, _authority, cmd):
        attempt=_bound_attempt(con,cmd,{'trace_meta'},active=False,shared_recovery=shared_recovery)
        meta=_clean_trace_metadata(store,cmd.item_id,cmd.expected_generation,cmd.params['trace_meta'],
                                  inspect_file=False)
        if meta['session_id'] != attempt['provider_session_id']:
            raise ValueError('Trace session does not match the recorded request identity')
        row=store._record_attempt_evidence_locked(con,cmd.item_id,**meta)
        return _receipt(cmd,'attempt_trace_recorded',id=row['id'],trace_status=row['trace_status'],
                        tool_call_count=row['tool_call_count'],error_count=row['error_count'])

    return CommandHandler(apply=apply,authorize=authorize,max_params_bytes=64*1024)


def build_normal_prelaunch_cancel_handler(store, *, authorize, shared_recovery=False):
    """Only for the host's positively known executor-never-started boundary."""
    import provider_capacity

    def apply(con, _authority, cmd):
        params=cmd.params
        if (not operation_uuid(cmd.operation_id) or not operation_uuid(cmd.item_id)
                or cmd.expected_generation is None or cmd.request_id is not None
                or set(params) != {'claim_token','reason'} or not isinstance(params['claim_token'],str)
                or not params['claim_token'] or not isinstance(params['reason'],str) or not params['reason'].strip()):
            raise ValueError('Exact ordinary unopened reservation and trusted no-invoke witness required')
        owner=store.owned(con,cmd.item_id,params['claim_token'])
        slot=con.execute('''SELECT 1 FROM provider_slots s JOIN provider_managed_prelaunch p
              ON p.item_id=s.item_id AND p.generation=s.generation AND p.claim_token=s.claim_token
            WHERE s.provider='yoncode' AND s.item_id=? AND s.generation=? AND s.claim_token=?
              AND s.state='reserved' AND s.request_id IS NULL AND p.route IN ('normal',?) ''',
            (cmd.item_id,cmd.expected_generation,params['claim_token'],'recovery' if shared_recovery else 'normal')).fetchone()
        if (not slot or owner['task_id'] != cmd.task_id or owner['attempt'] != cmd.expected_generation
                or not provider_capacity.cancel_unstarted(con,cmd.item_id,cmd.expected_generation,
                                                          params['claim_token'],params['reason'])):
            raise ValueError('Ordinary prelaunch reservation or no-invoke fence changed')
        row=store._abandon_locked(con,cmd.item_id,params['claim_token'],params['reason'])
        return _receipt(cmd,'prelaunch_cancelled',released=True,state=row['state'])

    return CommandHandler(apply=apply,authorize=authorize)
