# Task intake, dispatch, and forward progress

This note records the December 2026 liveness review. Code availability, an open
session, a valid task claim, and independently verified delivery are separate
observations. A merged patch does not establish that a deployed business task
has run or passed its acceptance checks.

## Confirmed failure modes and this patch

| Failure mode | Code boundary | Change |
|---|---|---|
| A task with no work items is reported as pending | `Store.get_task` | Report `idle`; preserve historical items and the associated delivery |
| Superseded items prevent an otherwise complete task from being terminal | `Store.get_task` | Aggregate the current non-superseded scope; retain uncertain historical work for review |
| New empty plans displace older actionable work in a fresh-session digest | `Store.state` | Count and rank candidates before applying the output limit |
| A managed task with automation disabled is displayed as queued | `Workbench._execution` | State explicitly that automatic execution is disabled; do not change the policy |
| YonCode advertises direct HUD wake although no delivery adapter implements it | `HARNESS_ABILITIES`, `deliver_to_harness` | Advertise only implemented direct-wake capabilities; identify DSH ledger dispatch as the existing route |
| DSH-only deployments never process durable timer wakeups | `claim_work`, `dispatch_workspaces` | Tick persisted waits before claiming and before discovering secondary queues |
| A rejected recovery request cannot be resubmitted after a temporary gate clears | `recovery_dispatch.enqueue` | Allow an explicit, revalidated resubmission; never reset a claimed request or automatically retry uncertain writes |

The timer change only processes existing timers and matching scheduled events.
An indefinite wait without its matching event remains a wait. Pause, dependency,
budget, current-version, recovery, and resource checks still control admission.

The recovery change preserves one request identity per item and generation.
Each explicit retry must recheck the current item and the previous provider's
terminal evidence. A revision fence prevents an old dispatcher observation from
claiming or rejecting a newly resubmitted request.

The regression suite also restores three checkpoint tests that were defined
below `unittest.main()` rather than inside the test case and were not collected.

## What a zero-item task means

`dsh/planning.py:linked` creates an auxiliary task for a delivery's working plan.
`plan.note` and `plan.input` can create that task before any `plan.set` supplies
steps. Thus an empty plan is not evidence that the original delivery was never
accepted. The original work item can already have claim, session, and result
history in its owning queue.

Intake diagnosis must follow `dsh_item_plans.item_id -> plan_id` and inspect both
records. Do not fill an empty container with placeholder steps, repeat a finished
delivery, or count an auxiliary task as another unfinished business goal. For a
real undecomposed goal, record the missing planning action and its owner against
the existing goal; the next step should have a concrete acceptance check.

`idle` means that this record has no current executable items. It does not claim
that no human or agent has worked on the associated business request.

## Next architecture increment: one explicit execution contract

The following is a proposal, not functionality delivered by this patch.

### 1. Shared admission and provider routing

The Workbench runner consumes managed tasks with automation enabled. DSH consumes
its primary and registered workspace queues. A pending plan step or Issue Log
entry is not automatically routable through either path. Workbench's current
provider configuration is also independent of DSH's native YonCode launcher.

Define one admission result for each work item, shared by UI, diagnostics, and
dispatch. It should report the current state and generation, supported execution
route, the applicable authorization, all unmet conditions, and the next owner.
Use that result to distinguish the following cases:

| Situation | Required result |
|---|---|
| A goal has no executable steps | Planning required, with an accountable owner |
| A specific provider was requested but has no route | Unsupported route, with the actual adapter requirement |
| Manual execution was authorized but recurring automation is off | A durable one-shot execution intent; do not silently enable recurring automation |
| Dependencies or human information are missing | Exact prerequisite and who can satisfy it |
| The previous write's result is unknown | Review required with the original resource retained |
| Admission succeeded | Claim receipt followed by the actual provider request and session |

A one-shot request should carry an idempotency key, item ID, expected generation,
provider, workspace, and allowed scope. The existing owning dispatcher consumes
it atomically with the claim. A caller must not count intent creation as launch,
or associate an unclaimed external session with a fabricated lease.

### 2. Typed handoff review before further business execution

The current inbox's `consumed` timestamp records ingestion, not a recipient's
business decision. Generic event delivery matches `task_id + event_type` and can
move a waiting item directly to pending. Completion of another item alone does
not establish a current-generation handoff or authorize repeating a write.

Introduce a durable, versioned handoff relation and review decision. Include the
producer item and generation, recipient item and generation, applicable plan
revision, immutable evidence reference, and notification identity. Completion
and the notification outbox should commit atomically. A reconciler must also
handle notifications created after the producer already finished.

The decision states should distinguish notification received, review required,
obsolete notification, missing prerequisites, and explicitly admitted next work.
Only a current, evidenced admission can create an execution intent. A reviewed
notification can be acknowledged without changing the original item's business
state, checkpoint, resource lock, or acceptance status.

Required regressions: restart between completion and receipt handling; duplicate
receipts; stale generations and plan revisions; a completed child with missing
parent acceptance evidence; and an uncertain write that must never be replayed.

### 3. Tool approval must have a working return channel

An execution route that can emit an approval request must expose the request ID,
tool and arguments, review location, decision, and resumption mechanism. If the
launcher cannot present the supported approval interface, report
`approval_channel_unavailable` and retain the request. Repeatedly starting new
sessions, or granting broader permissions to bypass the missing interface, does
not repair the integration.

User authorization and tool approval are related but distinct: preserve the
authorized task scope while respecting the connected tool's actual control.

### 4. Detect stalled dispatch without equating waiting with failure

Track time from a valid execution intent to claim, from claim to provider start,
from a returned receipt to review, and from review to an admissible next action.
If eligible work has no current owner beyond a configured dispatch interval,
produce one stable diagnostic with an owner and a concrete next action. Deduplicate
unchanged alerts. Paused tasks, missing inputs, unsupported routes, and unknown
effects need their own reasons, not a generic Pending count.

Queue-local configuration or packet errors should produce an explicit failure
record while other independent queues continue. Do not swallow errors as idle,
and do not terminate all dispatch merely because one queue cannot be interpreted.

## Acceptance and rollout

1. Verify the exact candidate on Linux and Windows, including the real local ACP
   process fixture already used by the recovery tests.
2. Preserve existing local changes during deployment. Record the installed file
   manifest and actual dispatcher identity; a repository HEAD alone is not proof
   of the code being executed.
3. Read back empty-plan states, disabled automation, current claims, and the
   fresh-session digest from the existing ledger without enabling every task.
4. For authorized business work, report the original item, owning claim, actual
   provider request/session, observed tool result, and remaining acceptance
   evidence. A fixture or a conversation-only analysis is not business completion.
5. Keep deployment verification separate from unfinished business follow-up.
