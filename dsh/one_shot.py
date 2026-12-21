"""One explicit execution on the original item, using its existing DSH route."""
from runtime import TaskError, text

# Keep the old import names for existing internal consumers.
from execution_policy import PERMISSION_MODES, execution_permission, route_policy_gate


REQUEST_FIELDS = (
    'request_key', 'item_id', 'provider', 'expected_generation', 'objective',
    'criteria', 'workspace', 'project_tag',
)



def action(store, scope, args, binding_file):
    queue_id = scope.get('queue')
    if not queue_id:
        raise TaskError('A one-shot requires an existing YonCode workspace/project binding')
    item_id = text(args.get('item_id'), 'item_id')
    operation = args.get('operation')
    with store.tx() as con:
        item = store.row(con, 'items', item_id)
        if store._classification(con, item['task_id'])['project_tag'] != scope.get('project_tag'):
            raise TaskError('The exact original is outside this authorized project')
        bound = con.execute('SELECT queue_id FROM provider_intents WHERE item_id=? ORDER BY created DESC LIMIT 1',
                            (item_id,)).fetchone()
        if bound and bound['queue_id'] != queue_id:
            raise TaskError('The existing one-shot is bound to a different workspace route')
    if operation == 'status':
        return store.get_provider_admission(item_id)
    if operation == 'cancel':
        return store._cancel_provider_intent(item_id, text(args.get('request_key'), 'request_key'), queue_id)
    if operation != 'submit':
        raise TaskError('One-shot operation must be submit, status, or cancel')
    candidate = {k: args.get(k) for k in REQUEST_FIELDS if k not in ('workspace', 'project_tag', 'item_id')}
    # Preserve the retired audit reference for older callers replaying a
    # request key. New callers submit only the execution objective and criteria.
    candidate.update(workspace=scope['workspace'], project_tag=scope.get('project_tag'), item_id=item_id,
                     authorization=args.get('authorization') or 'explicit_toolkit_request')
    return store._queue_provider_intent(
        **candidate, queue_id=queue_id, authorization_expires=None,
        permission_mode=execution_permission(scope, binding_file),
    )
