"""One provider policy reader for all managed YonCode execution routes.

This module owns no task approval state and creates no launch entry point.
"""
import json
from pathlib import Path

from runtime import TaskError


PERMISSION_MODES = frozenset(('ASK', 'PLAN', 'BYPASS_PERMISSIONS'))


def execution_permission(scope, binding_file=None, *, recovery=False):
    """Use the deployment's existing SDK policy; do not create a second approval.

    The binding is already the authority for the launcher and workspace route.
    An explicit Toolkit submit is an execution request, just like assign. The
    optional mode changes the supported SDK setting, not host/tool enforcement.
    Recovery is separately limited to observing an uncertain prior outcome.
    """
    if recovery:
        return 'PLAN'
    policy = scope
    file = binding_file or scope.get('_binding_file')
    if file:
        path = Path(file)
        try:
            if not path.is_absolute() or path.resolve() != path or not path.is_file():
                raise ValueError('The current binding is not a canonical file')
            policy = json.loads(path.read_text(encoding='utf-8-sig'))
            if not isinstance(policy, dict):
                raise ValueError('The binding must contain an object')
        except (OSError, ValueError, TypeError) as exc:
            raise TaskError('execution_policy_unavailable: cannot read the existing DSH binding') from exc
    mode = policy.get('yoncode_permission_mode', 'BYPASS_PERMISSIONS')
    if not isinstance(mode, str) or mode not in PERMISSION_MODES:
        raise TaskError('execution_policy_unavailable: unsupported yoncode_permission_mode in the DSH binding')
    return mode


def route_policy_gate(scope, intent, binding_file=None):
    """Return a real route/policy mismatch without changing recorded authority."""
    try:
        current = execution_permission(scope, binding_file)
    except TaskError:
        return 'execution_policy_unavailable'
    # Old persisted PLAN requests remain PLAN until explicitly replaced. They
    # must never silently acquire the broader mode of a later deployment.
    if intent.get('permission_mode', 'PLAN') != current:
        return 'execution_policy_changed'
    return None
