# Explicit YonCode execution on an existing item

An explicit `one_shot.submit` request records one current original item for its
registered YonCode route. It supports existing Workbench goals and ordinary
manual assignments in the exact registered native DSH workspace queue.
Recurring automation need not be disabled: the existing reservation and SQLite
claim fence ensure a single owner for the same item generation.
The existing DSH dispatcher claims the original item; it does not make a copy,
start another scheduler, or substitute Codex. Returning from the provider puts
the work into review and does not by itself complete the business objective.

## Existing authorization and execution policy

Submitting through the already-bound local Toolkit entry point is an execution
request, as with `assign`. Carry the user's existing task authorization and
scope into the objective and acceptance criteria. No task authorization
parameter is exposed in the Toolkit tool schema. The retired field is accepted
only as legacy audit-reference metadata by the direct bridge for compatibility
with old request keys; it does not confer permission.
There is no additional per-item operator file registry or artificial expiry for
new submissions. A leftover `operator_one_shot_permits` entry from an older
installation is not consulted for new requests and is removed on normal rebind.

The existing DSH binding controls the SDK mode:

```json
{
  "yoncode_permission_mode": "BYPASS_PERMISSIONS"
}
```

The supported values are `BYPASS_PERMISSIONS`, `ASK`, and `PLAN`. Omitting the
setting retains the existing ordinary DSH default, `BYPASS_PERMISSIONS`. Normal
and explicit one-shot sessions use this same policy. A standalone ACP diagnostic is not a test of Toolkit dispatch unless its actual launch route and configured provider policy match the managed deployment. Record the actual mode, session ID, and whether a tool call reached the MCP server; distinguish a client confirmation from a server response. The current policy is
read from the binding at dispatch and again before launch. A different recorded
mode yields `execution_policy_changed`; it cannot silently change the authority
of an already queued request. Cancel that unclaimed request and submit its
current scope again with a new request key. Old persisted PLAN intents remain
PLAN until explicitly replaced.

This SDK setting does not expand the business task's scope, override a host's
mandatory approval enforcement, or prove that a target is UAT. Execution follows
the actual workspace, environment, target and actions in the assignment. A
matching legacy dispatch packet retains its specific browser scope; a secondary
route cannot borrow the primary route's browser grant merely by copying its
label. An ordinary explicitly authorized task is not given a blanket ban on
browser use or on required UAT configuration writes and publication.

Unknown-outcome recovery remains a separate read-only PLAN operation. It reads
the existing target and checkpoint before a reviewer decides how to continue;
it does not replay an uncertain write. The same original stays protected,
but an unrelated item with the same scope labels can still run.

When a host/tool still requires confirmation, preserve its real request and
report an unavailable response channel accurately. Do not retry with a different
mode to evade an enforced confirmation. Provider modes and task prompts both
retain the task's production and real-payment exclusions.

For a new isolated MCP candidate validation use the ordinary [assign route](../dsh/README.md#use-the-normal-dispatch-path-for-candidate-tests), not this existing-original operation. Both routes share the same managed executor and provider policy reader.

## Native operation

Use the existing Toolkit tool and the original item ID:

```json
{
  "workspace": "D:\\fixture",
  "project_tag": null,
  "one_shot": {
    "operation": "submit",
    "item_id": "current-original-item-uuid",
    "request_key": "unique-explicit-request-key",
    "provider": "yoncode",
    "expected_generation": 0,
    "objective": "Complete the already-authorized action on the identified test target",
    "criteria": "Read the same target back and return the observed result"
  }
}
```

The workspace must be an existing registered route and the project must match
the original item. A queued request binds the item, generation, goal/plan
revision, route, objective, criteria and execution policy. Reusing its key is
idempotent; changing those values under the same key is rejected. Pause,
prerequisite, resource-conflict and unknown-result checks still apply at claim.
Known waiting or blocked originals may retain a durable queued intent without
clearing their wait or changing their original state. A current-generation
intent is distinct from readiness: inspect its `route.state` and `ready`
separately. A completed, active or outcome-unknown original is not replayed.
Imported issues, auxiliary plans, historical packets and diagnostic follow-ups
do not acquire independent execution authority from this request.

`status` takes the original item ID and returns the route, actual admission
reasons, claim, provider request and provider session separately. `cancel` also
takes the request key and only cancels an unclaimed request. It does not release
business resources, switch providers or turn on continuous automation.

The existing owning DSH loop consumes queued requests atomically with their
original claims. Fresh explicit sessions do not silently resume an old provider
session. The provider request ID is recorded before calling the SDK, and actual
session identity is recorded only once returned by the SDK. A process start,
material review or synthetic test is not business acceptance.

## Shared execution capacity

YonCode work using the bound Toolkit ledger shares a maximum of ten active
executions across normal DSH, one-shot and recovery routes. Reservation happens
in the same database transaction as claiming, so concurrent clients cannot all
observe an empty tenth slot. A real recorded terminal exit or proved failure
before launch releases execution capacity. Waiting for business review does
not consume capacity after the executor is confirmed finished; its resource
locks remain governed by the separate business recovery rules.

Unmanaged SDK sessions outside the bound ledger cannot be inferred reliably
from OS process counts. Route such launches through the existing original claim
and provider-attempt interface so they participate in the same capacity count.
The legacy `serve_workspaces` entry delegates to the full `serve` owner under
the same dispatcher lock, including primary, secondary and one-shot work. At
startup the owner reconciles exact recorded terminal artifacts once, recovering
proved-finished execution slots without changing business evidence or resource
locks. Unknown or mismatched process outcomes keep their slots. A malformed
independent queue is reported without stopping other queues.

## Verification

The focused policy tests exercise native dispatch against synthetic local ACP
children and test mode inheritance, required UAT actions, policy changes before
launch, preserved recovery PLAN mode and unchanged host confirmation errors:

```sh
python -m unittest discover -s dsh/tests -p test_execution_permissions.py
```

Provider-intent and capacity suites additionally cover original-item identity,
consume-once behavior, concurrent claims, legacy client fences and actual exit
handling. These are implementation tests; they are separate from SAMPLE business
validation and do not claim an actual UAT change.

## Automatic supply from an exact existing host grant

The resident DSH loop now discovers exact original routes from the live binding,
not just the startup snapshot. An explicitly allowlisted, concrete pending
manual original with a brief and acceptance criteria is registered on its own
existing route automatically, without requiring a second model route decision.
The durable `dispatch_intake_supplied` event records the actual original ID and
generation; it is not a provider start or a completed review. A dependency can
remain pending after registration. The regular claim and provider start paths
still enforce pause, current revision, existing owners, exact live authority,
resource protection and capacity. No new queue, item, claim type or database is
introduced. Ambiguous intake, unbound projects and unknown prior effects retain
the existing supervision and recovery contract. Registration precedes the
supervisor scan so mechanical routing does not consume an advanced-model seat.
