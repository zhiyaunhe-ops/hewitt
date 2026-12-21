"""Exact bound-request capacity settlement under the original ledger writer.

Trusted local host code reads native artifact/process evidence before enqueue.
No command input may invent provider evidence or grant business authority.
Reservations without requests, external registrations and inherited child
settlement are intentionally separate contracts.
"""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from ledger_commands import CommandHandler
from ledger_pause_route import operation_uuid
from process_identity import identity_exited,observe_process
import provider_capacity


_RUN_FIELDS=('request_id','item_id','generation','provider','status','provider_invoked',
             'launch_stage','process_id','process_identity','provider_session_id','returncode')


def _digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,
                                     separators=(',',':')).encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class BoundCapacityObservation:
    task_id: str
    item_id: str
    generation: int
    request_id: str
    attempt_digest: str
    compact_run: dict
    mode: str
    process_observation: dict | None
    sessionless_proof: dict | None = None

    @property
    def witness_id(self):
        return _digest(vars(self))

    def command_params(self):
        return {'item_id':self.item_id,'generation':self.generation,'request_id':self.request_id,
                'witness_id':self.witness_id}


def prepare_bound_capacity_observation(store, request_id, allowed_task_ids):
    """Read original local evidence; unknown/same-live PID is not proof."""
    if not operation_uuid(request_id):
        raise ValueError('Exact native request identity required')
    allowed=frozenset(allowed_task_ids)
    with store.read_snapshot() as con:
        attempt=con.execute("""SELECT a.* FROM attempts a JOIN provider_slots s ON s.request_id=a.id
                    AND s.item_id=a.item_id AND s.generation=a.generation AND s.claim_token=a.claim_token
                    WHERE a.id=? AND a.provider='yoncode' AND s.provider='yoncode' AND s.state<>'released' """,
                    (request_id,)).fetchone()
        if not attempt or attempt['task_id'] not in allowed:
            return None
        attempt=dict(attempt)
    try:
        directory=json.loads(attempt['detail']).get('artifact_dir')
        if not isinstance(directory,str) or not directory.strip():
            return None
        run,error=store._read_artifact(Path(directory).expanduser().resolve()/'run.json')
    except (OSError,ValueError,TypeError,AttributeError):
        return None
    if (error or not isinstance(run,dict) or run.get('request_id')!=request_id
            or run.get('item_id')!=attempt['item_id'] or type(run.get('generation')) is not int
            or run['generation']!=attempt['generation'] or run.get('provider')!='yoncode'
            or (attempt['provider_session_id'] is not None
                and run.get('provider_session_id')!=attempt['provider_session_id'])):
        return None
    witness={key:run.get(key) for key in _RUN_FIELDS}
    if any(value is not None and (type(value) not in (str,int,bool)
           or isinstance(value,str) and len(value)>512) for value in witness.values()):
        return None
    terminal=provider_capacity.terminal_detail(witness,request_id=request_id,
                       item_id=attempt['item_id'],generation=attempt['generation'])
    seen=None
    if (terminal and witness['status']!='not_started'
            and attempt['provider_session_id'] is None and run.get('provider_session_id') is None):
        with store.read_snapshot() as con:
            proof=provider_capacity.sessionless_terminal_evidence(store,con,attempt,run)
        if proof is None:
            return None
        seen=proof['process_observation']
        return BoundCapacityObservation(attempt['task_id'],attempt['item_id'],attempt['generation'],
                                        request_id,_digest(attempt),witness,
                                        'sessionless_terminal_artifact',seen,proof)
    if terminal and witness['status']=='not_started':
        mode='terminal_artifact'
    else:
        pid,identity=witness['process_id'],witness['process_identity']
        if type(pid) is not int or pid<=0 or not isinstance(identity,str) or not identity:
            return None
        seen=observe_process(pid)
        # Where we have a recorded native process, do not credit an artifact
        # that conflicts with still seeing this same PID creation live.
        if not identity_exited(identity,pid,seen):
            return None
        mode='terminal_artifact' if terminal else 'local_process_exit'
    return BoundCapacityObservation(attempt['task_id'],attempt['item_id'],attempt['generation'],
                                    request_id,_digest(attempt),witness,mode,seen)


def build_bound_capacity_release_handler(store, *, authorize, prepared_for):
    """Settle physical capacity, including an exact older generation.

    This is the exceptional task-scope command with no outer item/request
    fence: those identities are verified here against the immutable attempt
    binding, without requiring that generation to be the current work item.
    It cannot change any task, item, claim, business evidence or resource lock.
    """
    if not callable(prepared_for):
        raise ValueError('Trusted local witness provider required')

    def apply(con, _authority, cmd):
        if (not operation_uuid(cmd.operation_id) or cmd.item_id is not None or cmd.request_id is not None
                or cmd.expected_generation is not None):
            raise ValueError('Task-scoped exact capacity observation required')
        prepared=prepared_for(cmd)
        if (type(prepared) is not BoundCapacityObservation or prepared.task_id != cmd.task_id
                or prepared.command_params() != cmd.params):
            raise ValueError('Missing trusted exact native capacity observation')
        attempt=con.execute('SELECT * FROM attempts WHERE id=?',(prepared.request_id,)).fetchone()
        if (not attempt or (attempt['task_id'],attempt['item_id'],attempt['generation'],attempt['provider'])
                != (cmd.task_id,prepared.item_id,prepared.generation,'yoncode')
                or _digest(dict(attempt))!=prepared.attempt_digest):
            raise ValueError('Attempt changed after native capacity observation')
        item=store.row(con,'items',prepared.item_id)
        if item['task_id']!=cmd.task_id or item['attempt']<prepared.generation:
            raise ValueError('Recorded item lineage changed after native observation')
        if prepared.mode=='terminal_artifact':
            released=provider_capacity.reconcile_attempt(con,prepared.request_id,prepared.compact_run)
        elif prepared.mode=='local_process_exit':
            released=provider_capacity.reconcile_local_exit(con,dict(attempt),prepared.compact_run,
                                                            prepared.process_observation)
        elif prepared.mode=='sessionless_terminal_artifact':
            if not isinstance(prepared.sessionless_proof,dict):
                raise ValueError('Missing sessionless terminal evidence')
            try:
                directory=json.loads(attempt['detail']).get('artifact_dir')
                if not isinstance(directory,str) or not directory.strip():
                    raise ValueError('Missing attempt artifact directory')
                run,error=store._read_artifact(Path(directory).expanduser().resolve()/'run.json')
            except (OSError,ValueError,TypeError,AttributeError) as exc:
                raise ValueError('Sessionless terminal artifact is unreadable') from exc
            if error or not isinstance(run,dict):
                raise ValueError('Sessionless terminal artifact is incomplete')
            released=provider_capacity.reconcile_sessionless_attempt(
                con,store,prepared.request_id,run,prepared.sessionless_proof)
        else:
            raise ValueError('Unrecognized local capacity observation')
        return {'task_id':cmd.task_id,'item_id':prepared.item_id,'generation':prepared.generation,
                'request_id':prepared.request_id,'released':released,'proof_type':prepared.mode}

    return CommandHandler(apply=apply,authorize=authorize)
