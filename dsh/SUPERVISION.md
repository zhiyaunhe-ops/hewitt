# Automatic advanced-model handoffs

The existing DSH owner loop can supervise unfinished original work as well as
dispatch YonCode executions. A durable handoff starts a real configured provider,
records its process and session, and applies its decision to the original task.
Repeated chat reminders are not part of the scheduling path.

## Dispositions and ownership

| Dispatch disposition | Next owner | Behavior |
| --- | --- | --- |
| `executable` | Existing dispatcher | Take an available execution slot. Capacity alone does not create supervisor work. |
| `need_help` | Configured advanced supervisor | Inspect actionable anomalies, verify results, repair a route, or arrange a justified next execution. A known resource/dependency/event wait is owned by the scheduler and does not launch a model review. |
| `need_human_action` | Person named by the supervisor's explanation | Present the exact missing decision or action, evidence of attempted checks, alternatives, recommendation, impact and resumption plan. An answer returns to the supervisor for continuation. |

These are projections. Original `pending`, `running`, `needs_verification`,
`investigating`, and `completed` records, generations, evidence and task identities
are retained. Reading or scanning supervision does not bulk rewrite them.
Internal plan steps continue to share their parent execution and do not consume
independent YonCode slots.

## Handoff on the original task

Worker receipts carry a top-level `handoff` object with `goal`, `acceptance`,
`actions_taken`, `evidence`, `current_state`, `blockers`, `why_escalate`,
`questions`, and `next_action`. Preserve exact tool, run and file references.
Unknown facts must remain unknown. The host also retains the partial receipt,
errors and execution observations if a worker exits before producing a complete
explanation. Missing explanation is investigation work for the supervisor.

The task's events reference its durable `supervisor_handoffs` row.
`get_supervision(item_id)` exposes current ownership and disposition;
`get_supervisor_handoff(handoff_id)` returns the full sanitized packet.
Claim capabilities and credentials are omitted from public packets and events.

## Configure the installed execution path

Add a `supervisor` section to the existing host binding. This is an operator
configuration for already-authorized tasks; it is not a new per-item approval.

```json
{
  "supervisor": {
    "enabled": true,
    "task_ids": ["<original-task-id>"],
    "provider_config": "<absolute-existing-provider-config.json>",
    "routes": {
      "<original-task-id>": {
        "workspace": "<absolute-authorized-workspace>",
        "project_tag": "<existing-project-label>"
      }
    }
  }
}
```

The provider configuration must select an installed `codex` or `command`
transport that returns structured results. Codex uses `exec --json` and the
existing model and tool policy. An acknowledgement from `queue --thread --resume`
does not establish a completed supervisor execution. Do not call an unavailable
Antigravity adapter, or an arbitrary provider, an advanced model without verifying
the actual configured executor.

Task IDs bound to an existing route can reuse it. A missing route requires an
exact host entry above. An Issue Log intake also requires `item_ids` in that
entry; only the original actually reviewed is added to the executable route.
Routing preserves the original instead of copying it into a different queue.
Secondary routes do not inherit a primary queue's browser grant or delivery plan.

The existing DSH owner dispatches independent advanced-supervisor reviews in
parallel. In fixed mode, `supervisor.max_parallel` accepts 1 through 5 (default 1).
In memory mode, each new admission requires at least 1024 MiB of available
physical memory; an unknown reading defers admission. Each original has at most one reviewer, including unknown prior
generations. A task-level decomposition excludes only another decomposition of
that task. Shared field, document and template labels do not exclude a different
original. An unknown execution retains its own slot until proven terminal,
not every other slot. Reviews do not add YonCode capacity. The default lease is
300 seconds with host heartbeats every 15 seconds, independent of model memory.
Technical retries retain their explanation and use bounded backoff. A real
dependency or changed host binding can wake the same handoff earlier. An unchanged
binding coming out of cooldown is not a change event. When all transports are
cooling down, do not claim a review just to report the same outage. Preserve
the last technical decision and its retry time. An explicitly configured direct
executor remains independent subject to its own eligibility and capacity checks.

## Continue toward delivery after a technical failure

The normal worker and supervisor prompts require ownership of the original goal
until its actual acceptance evidence is present. Filing an issue, returning a
message, starting another agent or exiting a process does not fulfill the goal.
Scoped repairs and delegation use the existing authorization and tool policy.
A delegated repair needs a real owner and execution receipt. A handoff without
an acknowledgement is checked again within five minutes; unrelated work keeps
running. Repeated identical failures require a new diagnosis or strategy.

Technical `wait_for` now wakes on either its actual dependency event or a due
reassessment. An overdue check does not assert that the dependency is ready and
does not release the original execution or resources. Old waits with no timer
use their saved update time plus `handoff_check_seconds` (default 300 seconds).
Returned reviews join the back of ready work instead of monopolizing pickup.
An explicit numeric `payload.deadline_at` shortens technical rechecks near a
deadline; task intake must record that value with the user's timezone. The
scheduler does not guess timestamps from natural-language goals.

The worker distinguishes communication from execution progress. Repeated text,
heartbeats and identical tool updates cannot keep a stuck run looking healthy.
Each running tool has a separate, longer progress threshold. A due diagnostic
retains the original request, session, PID, claim and locks; the supervisor
inspects the live execution instead of launching a competing writer. Transient
diagnostic-storage failures remain visible and retry on the next poll.

Optional `fallback_provider_configs` lists additional **already registered**
provider configurations, in order. A fallback is eligible after an exact
terminal or not-started observation of a technical executor failure. The host
also detects supported native tool provisioning errors when the model itself
returns a normal answer. Assistant prose and ordinary business errors do not
classify a provider as broken. Genuine host approval failures stay on the same
host path. Unknown executions retain their exact request until the host checks
the matching terminal receipt. Canonical provider health is saved separately
from historical handoff notes, so restarts cannot revive cleared old blockers.

Every configured command provider must use its supported launch and capacity
path. A provider that launches YonCode counts toward the existing total limit,
including direct sessions; this supervisor lane is not additional capacity.
Native interactive Astra availability alone does not establish a command
provider binding. Keep automatic supervision disabled until its actual binding
has passed the real tool smoke; existing native Dots supervision may continue.

## Applying decisions

The provider returns `checkpoint.supervision` with version, exact handoff ID,
action, note, evidence and details. The host supports verification, retry,
routing, decomposition of an empty task, technical follow-up and justified human
escalation. It validates the original generation, goal and plan revisions in the
same transaction that writes the result. External observations are followed by
a second comparison of original and attempt records before committing.

Existing independent validators, Recorder requirements, resource ownership and
terminal-execution evidence still apply. A process exit is not business
acceptance. A lease expiry is not proof that a process exited. Restart recovery
uses the exact saved provider artifact; it never launches a duplicate while the
old provider outcome remains unknown.

## Validation and laptop update

The deterministic suites use temporary ledgers and local subprocess fixtures:
`test_supervisor_state`, `test_supervisor_actions`, `test_supervisor_dispatch`,
and `test_supervision_integration`. They cover original-state preservation,
explanation retention, stale-result rejection, continuous handoff pickup, and
two consecutive refills of a ten-slot execution fixture during active review.
The opt-in real Codex smoke is separate from these fixtures.

The ordinary Git source now includes the useful investigation, evidence and
binding extensions plus the guarded investigation adapter. Build a clean release
from the exact reviewed commit using [the release procedure](../docs/releases.md).
Historical compatibility overlays are retired; do not copy an installed directory
or apply an old overlay to a new main checkout. Run the source contracts and the
actual installed-provider smoke before switching the live host.

The old dispatcher has no in-flight hot handoff. A controlled switch must keep
the old heartbeat owner alive while existing runs finish, account for queued
recovery and one-shot claim/start transitions, preserve each queue's original
pause value, and start exactly one new `serve` owner under the same OS lock.
Restoring the original pause values and observing continuing refill are part of
deployment acceptance. Do not delete the lock or add an eleventh YonCode run.


### YonCode first review for new SAMPLE work

For new SAMPLE originals the host can set `yoncode_first_after_seq` to the last
ledger event sequence before rollout. Only a subsequent item_added event and
the first ordinary single-delivery attempt qualify. One-shot, recovery, old
items and diagnostic children keep their existing paths. Remove the setting
and reload an idle dispatcher to stop the pilot.

Within the same claim, an explicitly read-only partial return can lead to a
second YonCode turn. Three consecutive returns without a novel quoted tool
fact or ten returns total end self-review. This is a progress signal, not a
truth check. The existing reviewer sees one terminal receipt. Each attempt's
yoncode-first.json records timing and decisions without raw tool text.
Run `python evaluation/supervisor_review.py --since <ISO-time-with-offset>`
from the repository root for the paired times and the next assessed result.

### Read every outstanding SAMPLE evidence packet

Set `yoncode_screen: true` on the resident memory-mode wake binding. YonCode
reviews text from active SAMPLE and SAMPLE-Private items in batches within one queue.
An exhausted retry budget, missing exit or high generation does not prevent
reading evidence. This pass cannot claim the item, approve it or replay work.
Look for `yoncode_screened` on the original for the source generation, request,
evidence reference, quoted text, finding and dispatch decision.

The same watcher consumes `supervisor_flow` events on current originals. It
scans behind the cursor and binds each order to the source generation,
request, trace, goal/plan revisions, diagnostic references and user answer.
`supervision_adopted` identifies an idle handoff retired in the order's
transaction. Explicitly separate owners, pauses and unavailable host routes
are not migrated. A diagnostic supplies a lead on a matching parent, never a
business grant. A missing or stale dependency requires investigation.

A readback uses a fresh capacity-tracked YonCode session. ASK denies approval
requests; an explicitly configured PLAN host only reviews supplied trace
excerpts because PLAN excludes MCP. No file search is permitted. This cannot
claim the original, consume a recovery attempt, or establish executor exit.
A successful tool quote accompanies the result. Only the established DSH
continuation path can act on a screened write decision; it requires matching
typed evidence, a successful tool witness, reconciled effects, the original
execution scope and termination checks. Missing proof routes to investigation.

Three invalid answers, three rounds without progress or ten rounds route
to higher review. Technical exhaustion asks for a different path instead
of resetting counters. Follow the order's wake to the native review turn.

SAMPLE and SAMPLE-Private use one original for diagnosis, execution and acceptance.
Use plan.note for intermediate work and review or investigate to continue
the original. A separately deliverable goal may be a dependency. Creating
diagnostic or execution children is disabled, including through task_call.
Other projects retain explicit follow-ups.

The resident watcher attaches idle legacy links to the business root. The
original's diagnostic_history and HUD detail reference the old item, attempt,
request and evidence. A merged relationship means history was attached, not
that the work was accepted. Live children and unresolved effects retain their
protections. Read a historical key with status or evidence; it is excluded
from new claims and workload totals.

Readbacks use the final native assistant message and successful MCP results
from that session. Quote a contiguous non-sensitive observation or return
typed `fields` from one `inspect_attempt` result for the exact original,
generation and request. Field projections are not quotations. A different
item's handoff, stale handoff, failed call or composed quote cannot attest
to the original. The watcher records reconciled older observations as
`supervisor_readback_reconciled` without replaying business work.

A recommendation alone does not close an order. Current dependencies wake
on reconciliation; a changed generation requires a fresh read. A human
decision uses a validated original handoff and the existing HUD reply.
Three failed dispositions on unchanged evidence surface as an incident.
The HUD shows today's verified originals (HKT), decisions and unowned work
separately from raw item lifecycle and auxiliary checks.

### Idle evidence reviews without the original flow

Set `idle_review_after_seq` in the local binding to the ledger high-water
mark. In memory mode the watcher can queue an independent read-only YonCode
decision on a new SAMPLE original's partial or observed return with a captured,
error-free tool trace. It references the previous request on that item.
Escalations, unknown executor exits, followups and review jobs cannot seed
another review. A claimed business continuation can return for a new decision.

On idle ticks the same watcher also checks outstanding originals behind the
cursor, even if no new receipt arrived. It skips returns already routed to
another reviewer. To include earlier unassigned business attempts, list their
queue IDs in `idle_review_queues` in the local binding. This does not reset the
cursor or reopen completed items. The same evidence and generation limits apply.

For those queues the resident watcher also reconciles current attempts on
every tick. A missed receipt returns to its normal handler. A memory-deferred
recovery or an expired lease without a receipt can instead get one read-only
verification after the host proves non-invocation or executor exit. This path
never replays a continuation. A delivered lease notice alone is not a decision.
The watcher logs the original, generation and queue request, or the outstanding
groups (including unproven exits, owned handoffs and exhausted retry budgets).
It rechecks the ledger after restart; it does not derive eligibility from the log.

The watcher checks business work, queued requests and capacity again at
enqueue. Claiming the waiting review opens the next queue position without
waiting for completion. After 90 seconds without pickup, other returns take
the normal review path. Existing start spacing still applies.
Remove the setting to stop new offers. Look for `Idle YonCode review` in
the watcher log, then check the request's claim and first tool result.

### Original-item decisions

The reviewer must inspect the previous attempt via toolkit.evidence and cite
a successful tool event. The watcher matches the quote to both the recorded
trace and that review session's actual read, checks the original and current
requests, revisions and exits, and commits the action on the original item.

- `verified`: matching original and independent typed observations and any
  configured validator complete the original, not a separate report.
- `continue`: record the reason and remaining step in an exact-generation
  continuation. Queueing is not execution. Check the subsequent claim.
- `wait`: save the unresolved producer and next action. Only a matching
  completed producer can release the waiting item within its original scope.
- An unsafe, stale, unsupported or missing decision retains normal supervision.

Successful handling is recorded as `receipt_disposition_recorded` on the
original. A checkpoint, report, or plan note alone cannot satisfy this check.

### Private historical task supply

Keep an independent, already authorized action on its original task and item.
Use the existing supervisor `route` decision for a pending original. The owning
binding declares the exact `supervisor.task_ids` and a route for that task in
`supervisor.routes` with the actual `workspace`, `project_tag`, and explicit
`item_ids`. Never point the entry at a different queue or to the publishing
primary; use a project label outside the member board. A configured item ID is
not a dispatch decision: the supervisor must review that specific original. An auxiliary plan step,
diagnostic follow-up, and another sibling are not alternate routes. Leave
unknown writes, flags, nonterminal attempts, validation, dependencies, and
resource ownership to the current authoritative ledger; don't clear or copy them
to make a slot look full.

To recover an uncertain or returned historical execution on an **already
registered, reviewed** separate supervisor route, pipe the existing recovery
arguments to the operator command:

```text
python dsh/bridge.py <owning-binding> review_original
{"original_task_id":"<full task ID>","original_item_id":"<full item ID>","decision":"resume","expected_attempt":1,"note":"Read this original's current state without replaying the previous write"}
```

`resume` is read-only observation, not a retry. Use `continue` only with the existing
generation/request-bound observation envelope and narrow remaining objective and
criteria; see [DSH recovery](README.md). Repeat submissions with identical
evidence are idempotent. Work remains queued for the current singleton and is
discoverable even where no item is pending. Host configuration and reviewed IDs
are rechecked at claim and again immediately before a new provider invocation.
This applies to ordinary pending work as well as recovery. A legacy workspace
registration cannot replace, broaden or silently resurrect an exact route if its
owner removes or changes it. A pause stays a pause;
review still requires terminal proof and held-resource admission. This does not
create queues, register a new authority, or publish anything.

### SAMPLE executor feedback wake (Issue #27)

To supervise by workspace, configure `sample_return_wake.target_harness` as
`codex`, set `target_id` to `workspace:<absolute project directory>`, and
remove `thread`. Use the existing Codex daemon, its CLI with `app-server proxy`,
and Python's `websocket-client` package. Each uncovered batch starts a new
thread and turn in the project. The journal deduplicates by workspace and
event; the returned thread and turn IDs are audit references, not routing keys.
The brief carries the original scope, acceptance, evidence references, gaps
and decisions. A confirmed not-started recovery also qualifies when the
request and generation match. Turn acceptance does not prove tool execution.
Existing explicit thread targets continue to use the queue transport.

If an otherwise approved continuation cannot run solely because the managed
pool is full, the workspace supervisor uses the command included in its brief:
`python dsh/sample_return_wake.py <binding> wait-capacity <item-id> <event-seq> "<remaining work>"`.
This records a waiting decision in the existing wake journal, not a claim.
The singleton watcher checks the pool even when the event cursor hasn't
moved. It skips paused originals or originals with unresolved prior revisions, drops stale or reassigned
generations and wakes a fresh supervisor to recheck eligibility. A transport
with uncertain delivery is not replayed. The dispatcher still owns admission;
the watcher does not change slot limits or release reservations.

For a delegated list of originals, set `sample_return_wake.cohort.item_ids` to
the full original item IDs and `cohort.inbox` to an existing absolute private
directory monitored by that supervisor. Keep this binding outside Git.
The immediate hook and catch-up watcher send those returns, including linked
plan steps and diagnostics, to `<seq>.json` in that inbox. Retain the files
for deduplication. Other eligible returns wake the configured desktop thread,
even when the inbox is unavailable. The shared cursor waits for both routes.
An inbox file proves delivery only; check generation and request against the
ledger before acting. Changing supervisors never transfers an execution lease.

A committed YonCode return wakes the configured supervisor using the existing
bridge hook and singleton catch-up helper. It is a notification with ledger
item ID, event sequence, current state, generation and request ID when present;
it is not a business receipt or a dispatch/approval decision. The supervisor
checks the original, the observed effect, live ownership and existing evidence
before choosing any supported operation. Only a genuine missing human decision
needs a question, options, consequences and a recommendation.

A legacy (including explicitly configured) SAMPLE automatic wake count is
telemetry, never a gate. Configured `pass_limit`/`--pass-limit` values are
accepted for compatibility but ignored by normal SAMPLE feedback wakes. The HUD
API keeps legacy configured metadata and shows the real policy in
`effective_pass_limit` / `effective_pass_limit_enabled`. Existing
supervision budgets and provider capacity, permissions, same-original exclusion and
terminal evidence requirements are independent and unchanged.

The wake journal fences exact ledger events per configured target, regardless
of message wording or grouping. Intent commits before transport. A timeout,
ambiguous failure or process stop after intent is not retried automatically.
The cursor advances on durable coverage, not before intent. Starting a new
cursor does not bulk replay the ledger. Only legacy SAMPLE count-held rows are
reconsidered: check the latest original return and existing journal receipts,
preserve explicit pauses and unmatched bindings, and send current uncovered
feedback at most once. Stale/covered records are retained as dismissed
journal history; an advisory journal disposition never rewrites task state.

An advisory transport acknowledgement proves only the notification. If
`supervisor.enabled` is absent or false, the DSH `Coordinator` intentionally
does not scan, claim or run supervisors. An item can therefore truthfully
project `need_help` while its handoff and owner are absent. There is no
`/api/supervisor/status` route. Inspect the item through `/api/hud/item`
or the Toolkit `get_supervision` action, then use `get_supervisor_handoff`
to read the generation, lease, owner and provider receipt for a real handoff.
A generic owner label on a queued row is not a claimed or started provider.

For a first controlled pilot, use a single explicitly scoped independent
original with no parallel direct reviewer. Verify the actual advanced
provider binary/model and the required read-only tools in isolation before
binding that provider on the existing DSH. Do not expand by project or by an
entire HUD bucket. Observer acceptance is a matching
`supervision_claimed` event, then an exact provider start/read result, then
the provider terminal receipt and a reasoned disposition on the original.
Do not count the notification, a queued handoff, lease-only state or a
generic fallback label as a real model execution. Preserve platform approval
boundaries and fail closed while old execution or effects are unknown.

The resident SAMPLE wake watcher is the normal transport owner. Executor return
hooks only fall back to the same journaled delivery when no watcher holds the
existing lifetime lock. They do not start another transport while the watcher
is alive. The cursor and journal still deduplicate a startup race; committed
ledger feedback remains available to the watcher. This does not change the
configured supervisor's ownership of an original.

### SAMPLE memory-mode original orders

The resident original flow assigns both independent readback and second-line
review (including acceptance) to fresh YonCode sessions under the same start
gate. Old queued Astra orders retain their evidence and retry deadlines; live
Codex wakes finish through their original journal. A review needs a matching
order and a native MCP read for the current original and generation. An
"applied" reply alone never changes business state. Three unsuccessful
decisions leave an incident for new evidence, not an automatic Astra wake.


### Opt-in typed idle evidence batch (native YonCode)

The main resident's ordinary wave is authoritative. The evidence watcher may
start one bounded native YonCode plan only if both the original and one-shot
lanes explicitly reported no claimable work, the writer owns no pending
reservation, the timer lane is settled, and current host resource/login gates
permit a start. Do not treat pending counts, legacy false/unreported, writer
contention, low memory, or unknown policy as idle. Stale queued intents whose
exact original is paused, blocked, waiting, or a different generation remain
unchanged; they are not pending execution supply.

This optional path is disabled unless the exact local host binding has
"yoncode_idle_tool_batch": true; it requires the already-enabled resident
normal lane, native YonCode supervisor, and original Flow watcher. A synchronous
Workbench lane must independently confirm no potential queued original, claim
in progress or prelaunch reservation. This does not change its permission mode.
For synchronous secondary supervisor routes, revalidate the exact route and
check the native claim candidates and queued recovery requests in one snapshot.
An unmet prerequisite alone does not make a pending row claimable.
It is not a separate worker or launch policy. The existing owner issues a short
lived non-authorizing readiness ticket, bound to its process birth, binding
digest and ledger sequence. The existing return watcher rechecks these and
capacity immediately before its own exact batch launch; no new batch starts
on ordinary work, a changed ledger, or uncertain readiness. No existing turn
is killed for new work.

A batch contains up to six exact originals from one current task. The host
reads each original through the two read-only ledger tool implementations,
inspect_attempt and get_attempt_evidence. Request and generation are checked;
the trace must be uniquely tied to the exact persisted provider session, not
mistaken for the request ID. If an interrupted unknown request has a session
but its exact generation has no trace, only an evidence gap can be recorded.
The supervisor receives only the already-read
evidence in a native PLAN turn (no arbitrary tools or delegated child).
Identities and item scope are rechecked before appending each diagnostic.
Unchanged launch evidence is not invoked again after restart; successful
observations deduplicate by original, generation and request. Repeated failures
get priority, not fresh business retries. The batch cannot change item lifecycle,
wake a dependency, clear unknown effects, or grant authorization. It can provide
advice for existing guarded review, not automatically continue work.

Cycle evidence in the first candidate is expressly scoped to static,
same-task dependencies; it does not infer missing generation or scope on
historical wait relations. A quiet window can be withheld if unrelated ledger
changes invalidate a ticket. Richer bounded dependency diagnostics and
measured pilot rollout would require separate evidence before enabling this.
