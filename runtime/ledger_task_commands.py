"""First two existing business operations available to the owner command adapter.

This module does not grant any new ability. The DSH transport wiring must
provide the same authorized binding and must not fall back to these operations
on a local writer when the owner cannot be reached.
"""
from threading import Lock
import uuid

from ledger_commands import CommandAuthority, CommandHandler, CommandResult, LedgerCommand
from ledger_pause_route import operation_uuid


def build_task_handlers(store, *, allow_pause, allow_heartbeat):
    """Register only with trusted same-operation authorization from the adapter."""

    def pause(con, _authority, command):
        params = command.params
        if (command.item_id is not None or not {"paused", "expected_pause_seq"} <= set(params) <= {"paused", "expected_pause_seq", "actor", "reason"}
                or type(params["paused"]) is not bool or type(params["expected_pause_seq"]) is not int):
            raise ValueError("Exact task pause guard parameters are required")
        # Stable operation owns the business flag audit; no implicit second
        # readback writer, no legacy full task projection in this command.
        return store._set_pause_locked(con, command.task_id, params["paused"],
                                       expected_pause_seq=params["expected_pause_seq"],
                                       transition_id=command.operation_id, receipt_only=True,
                                       actor=params.get("actor"), reason=params.get("reason"))

    def heartbeat(con, _authority, command):
        params = command.params
        if (command.request_id is None or command.expected_generation is None
                or set(params) != {"claim_token", "lease_seconds"}
                or not isinstance(params["claim_token"], str) or not params["claim_token"]):
            raise ValueError("Exact existing request and heartbeat token are required")
        current = con.execute("SELECT claim_token,status FROM attempts WHERE id=?",
                              (command.request_id,)).fetchone()
        if current is None or (current["claim_token"], current["status"]) != (params["claim_token"], "running"):
            raise ValueError("The request is not the current active claimant")
        renewed = store._heartbeat_locked(con, command.item_id, params["claim_token"], params["lease_seconds"])
        # Keep tokens, checkpoints and evidence out of the operation receipt.
        return {"item_id": renewed["id"], "generation": renewed["attempt"],
                "request_id": command.request_id, "lease_until": renewed["lease_until"]}

    return {
        "task_pause": CommandHandler(apply=pause, authorize=allow_pause),
        "task_heartbeat": CommandHandler(apply=heartbeat, authorize=allow_heartbeat),
    }


_INTAKE_FIELDS = {'key', 'title', 'depends_on', 'payload', 'kind', 'validator', 'resources'}


def build_intake_handler(store, *, authorize):
    """Append within an existing allowed task/version; never make a root task."""
    def apply(con, _auth, cmd):
        if (cmd.item_id is not None or not operation_uuid(cmd.operation_id)
                or cmd.expected_goal_revision is None or cmd.expected_plan_revision is None
                or set(cmd.params) != _INTAKE_FIELDS):
            raise ValueError('Exact intake operation, revision and typed fields required')
        item = store._add_item_locked(con, cmd.task_id, **cmd.params)
        return {'id': item['id'], 'task_id': cmd.task_id, 'key': item['key'],
                'state': item['state'], 'attempt': item['attempt'], 'operation_id': cmd.operation_id}

    return CommandHandler(apply=apply, authorize=authorize, max_params_bytes=16 * 1024)


def bind_running_heartbeat(writer, authority, *, task_id, item_id, generation, claim_token,
                           request_id, lease_seconds=300):
    """Trusted DSH callback for one known attempt; no transport or fallback.

    Bind only after the existing owner has committed attempt_start so it can
    carry exact identity. The callback keeps a stable operation during a lost
    or timed-out heartbeat reply; it never extends a different generation.
    Legacy pre-attempt heartbeats need a separate audited protocol.
    """
    if not operation_uuid(request_id):
        raise ValueError('exact persisted heartbeat request is required')
    return _bind_heartbeat(writer,authority,'task_heartbeat',task_id,item_id,generation,
                           claim_token,request_id,lease_seconds)


def bind_reserved_heartbeat(writer, authority, *, task_id, item_id, generation, claim_token,
                            lease_seconds=300):
    """Bind to pre-attempt phase only; caller switches after durable attempt registration."""
    return _bind_heartbeat(writer,authority,'reserved_heartbeat',task_id,item_id,generation,
                           claim_token,None,lease_seconds)


def _bind_heartbeat(writer, authority, kind, task_id, item_id, generation, claim_token, request_id,
                    lease_seconds):
    if (not isinstance(authority, CommandAuthority) or task_id not in authority.task_ids
            or not all(operation_uuid(value) for value in (task_id,item_id))
            or type(generation) is not int or generation < 1
            or not isinstance(claim_token,str) or not claim_token
            or type(lease_seconds) not in (int,float) or not 1 <= lease_seconds <= 86400):
        raise ValueError('exact authorized running-attempt heartbeat identity required')
    lock = Lock()
    operation = None

    def heartbeat(*, wait=0.25):
        nonlocal operation
        with lock:
            if operation is None:
                operation = str(uuid.uuid4())
            cmd = LedgerCommand(kind, operation, task_id, item_id, generation, request_id,
                                {'claim_token': claim_token, 'lease_seconds': lease_seconds})
            result = writer.submit(cmd, authority, wait=wait)
            if result.status == 'committed':
                operation = None
            # Keep exact op on ambiguous acknowledgement, backpressure and
            # contention. Do not mint an operation on a stale/denied attempt.
            return result

    return heartbeat


def build_provider_start_handler(store, *, authorize, allowed_providers):
    """Persist attempt identity before any provider invocation; trusted DSH only."""
    providers = frozenset(allowed_providers)
    if not providers or any(not isinstance(provider,str) or not provider.strip() for provider in providers):
        raise ValueError('explicit provider allowlist is required')

    def apply(con, _auth, cmd):
        params = cmd.params
        if (cmd.item_id is None or cmd.expected_generation is None or cmd.request_id is not None
                or not operation_uuid(cmd.operation_id) or set(params) != {'provider','claim_token'}
                or not isinstance(params['provider'],str) or params['provider'] not in providers
                or not isinstance(params['claim_token'],str) or not params['claim_token']):
            raise ValueError('exact active claim and authorized provider are required')
        row = store._attempt_start_locked(con,cmd.item_id,params['claim_token'],params['provider'])
        return {**{key:row[key] for key in ('id','task_id','item_id','generation','provider','started')},
                'stage': 'durable_attempt_recorded_only'}

    return CommandHandler(apply=apply,authorize=authorize)


def build_normal_claim_handler(store, *, authorize, prepared_output_for, still_eligible):
    """DB-only host claim of one exact ordinary candidate; not a dispatcher.

    The existing singleton must prefetch filesystem plan/binding inputs and
    provide the approved eligibility predicate. Never accept caller-provided
    paths, resources, model or authority from a remote command.
    """
    import provider_capacity
    if not callable(prepared_output_for) or not callable(still_eligible):
        raise ValueError('trusted output/eligibility adapters are required')

    def apply(con, _auth, cmd):
        if (cmd.item_id is None or cmd.expected_generation is None or cmd.request_id is not None
                or cmd.params or not operation_uuid(cmd.operation_id)
                or cmd.expected_goal_revision is None or cmd.expected_plan_revision is None):
            raise ValueError('exact preflight scope and stable claim operation are required')
        prepared = prepared_output_for(cmd)
        if prepared is None:
            raise ValueError('missing trusted claim preflight output')
        item = store.row(con,'items',cmd.item_id)
        result = {'item_id':cmd.item_id,'generation':cmd.expected_generation,'disposition':'not_claimable'}
        if store._is_obsolete(con,cmd.item_id):
            return result
        claim = store._claim_locked(con,cmd.task_id,'DSH / YonCode',300,item_key=item['key'],
                                    prepared_output=prepared,
                                    eligible=lambda db,candidate: (candidate['id'] == cmd.item_id
                                                                   and still_eligible(db,cmd,candidate) is True))
        if claim is None:
            return result
        provider_capacity.mark_managed_prelaunch(con,claim,'normal')
        # Keep the lease token out of durable command receipts. Only the
        # owning host can independently bind it to this still-current claim.
        return {**result,'generation':claim['attempt'],'disposition':'claimed'}

    return CommandHandler(apply=apply,authorize=authorize)


def build_reserved_heartbeat_handler(store, *, authorize, allowed_routes=('normal',)):
    """Renew only an exact managed, uninvoked reservation before a request is recorded."""
    routes = frozenset(allowed_routes)
    if not routes or not routes <= {'normal','one_shot','recovery'}:
        raise ValueError('explicit known reservation routes are required')

    def apply(con, _auth, cmd):
        params=cmd.params
        if (cmd.item_id is None or cmd.expected_generation is None or cmd.request_id is not None
                or not operation_uuid(cmd.operation_id) or set(params) != {'claim_token','lease_seconds'}
                or not isinstance(params['claim_token'],str) or not params['claim_token']):
            raise ValueError('exact reserved claim heartbeat is required')
        slot=con.execute('''SELECT s.state,s.request_id,p.route FROM provider_slots s
            JOIN provider_managed_prelaunch p ON p.item_id=s.item_id AND p.generation=s.generation
                 AND p.claim_token=s.claim_token
            WHERE s.provider='yoncode' AND s.item_id=? AND s.generation=? AND s.claim_token=?''',
            (cmd.item_id,cmd.expected_generation,params['claim_token'])).fetchone()
        if (not slot or slot['state'] != 'reserved' or slot['request_id'] is not None or slot['route'] not in routes
                or con.execute('SELECT 1 FROM attempts WHERE item_id=? AND generation=?',
                               (cmd.item_id,cmd.expected_generation)).fetchone()):
            raise ValueError('the route is not the same exact managed prelaunch reservation')
        item=store._heartbeat_locked(con,cmd.item_id,params['claim_token'],params['lease_seconds'])
        return {'item_id':item['id'],'generation':item['attempt'],'lease_until':item['lease_until'],
                'stage':'managed_prelaunch_only'}

    return CommandHandler(apply=apply,authorize=authorize)
