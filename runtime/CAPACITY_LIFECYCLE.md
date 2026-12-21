# Execution capacity lifecycle

A capacity seat is not a task lock. Business review, dependencies, historical
task rows, and finished logical children are not new executors. Keep unknown
business effects separate from execution capacity.

## Managed executor

Normal DSH, one-shot, and recovery claims record the register-before-launch
contract in the same transaction as the reservation. The dispatcher reconciles
every ten seconds and at startup. A marked, unbound reservation may be released
only when its exact claim is no longer current and no attempt for that generation
or token exists. The existing attempt admission guard prevents a late launch
from reviving the released generation. An exact historical pre-attempt failure
artifact can establish the same fact, with the same transactional fences.
Unmarked legacy reservations without evidence are not released based on age.

Existing PR39 terminal-parent evidence is discovered automatically, one child
at a time. The strict recorded parent, plan membership, terminal and child
evidence checks are unchanged. Modern internal steps still inherit the parent
seat and do not get independent capacity. Generic YonCode claims naming a
live parent request or provider session on its linked plan inherit that same
executor. A stale match is refused; use the current parent's plan step.

For a completed delivery only, explicit maintenance via
`release_completed_inherited_capacity(..., reconcile_closed_plan=True)`
also verifies historical request aliases or retired sessions of the same
delivery. Supply the actual enclosing parent request, not the stale session.
All parent seats must be released, the execution interval unambiguous, and
the child must have no independent attempt. Ordinary reconciliation retains
its exact-session requirement.

Before SDK invocation, DSH persists the conservative invocation boundary.
A no-start receipt requires the exact provider/request/item/generation,
`provider_invoked=false`, `launch_stage=prelaunch_no_invoke`, and no PID,
creation identity, SID or return code. The SQL trigger and file reconciler
both require that no earlier invocation or executor identity was observed.
A separate sticky identity table preserves the first PID, creation identity
and SID (including legacy detail SID); conflicting observations block release
and later blank callbacks cannot erase them. Migration seeds known identities
from existing attempts without changing business state or existing slots.
Legacy bare no-start receipts remain unresolved.

A running DSH process records the actual local process creation identity in
both attempt metadata and run.json. On Windows creation identity is obtained
from Popen's owned handle without polling or taking ownership of that handle;
the exit observation still occurs after provider cleanup. On the same host, a confirmed exited or
reused PID with those exact matching records can settle the capacity row once
the old claim has stopped. This does not fabricate returncode, business result,
or remote-session termination, and does not unlock or replay the original.
PID-only historical records, access-denied observations, and missing evidence
stay unresolved. Older exact terminal artifacts remain supported.

### Verify a protected original after a host cutover

If the SDK never recorded a PID or exit code, a closed host epoch may still
prove that no old local executor survives. The original's released slot and its
committed host census must identify the same attempt, claim and generation.
DSH checks the adapter return, the zero-survivor census and the unknown SDK
artifacts before admitting an explicit verification. It rechecks the host
receipt when claiming the original and just before invocation. A failed launch
of that verification leaves the earlier evidence and the unresolved original intact.

This route does not establish a native return code or a business result.
It cannot authorize a continuation. Business-object labels are audit metadata;
verification does not require such a label or exclude another original.

### Retry a launch deferred for host memory

When the managed SDK raises `MemoryAdmissionDeferred` before the native
spawn boundary, DSH records `prelaunch_reason=memory_admission_deferred` and
releases that attempt's execution seat. Once both the native attempt and
the released seat attest that no process or session started, the resident
owner schedules the retry on the same original using its existing recovery
policy (by default two retries, after 30 and 60 seconds).

A new ordinary original goes back to ordinary dispatch only if every earlier
generation also has an exact no-invocation receipt for memory deferral. A
deferred verification preserves its previous checkpoint and queues only the
already-authorized verification, with the same scope, permission and plan
revisions. A paused original stays paused. A continuation with an earlier
effect, ambiguous launch evidence, other SDK exceptions, and exhausted retries
require the existing review path.

## External executor

The configured YonCode limit is the total of managed reservations and *registered*
external YonCode executions. For a direct SDK/CLI launch, register its actual
local executor PID immediately (not a shell or browser):

    python runtime/capacity_external.py LEDGER register 12345 "original task / session"
    python runtime/capacity_external.py LEDGER status
    python runtime/capacity_external.py LEDGER reconcile

The local operator must coordinate admission before launching outside the
managed pool; registration does not itself start a process or reserve capacity
before one exists. There is no automatic discovery of arbitrary processes or
remote sessions. The exact PID and creation identity deduplicate registration
and matching managed requests. A vanished or reused PID on the recorded host
automatically releases the registration; permission/identity uncertainty
does not. Released registrations retain their audit detail. External launchers
that do not register remain outside Hewitt's accounting.

During rollout, reconcile and inventory current real processes. Register only
confirmed dedicated external execution PIDs, not idle resident ACP hosts or
both a parent and its child. A resident process lifetime is not an active turn
lifetime. Keep the conservative effective admission limit in this rollout;
post-launch registration is not an atomic global prelaunch permit. Adjusting
the limit requires separate verified global admission/active-turn accounting
and explicit approval; do not double-credit recovered capacity or count
native Astra/Sol business seats as YonCode. Business outcomes and same-original protection are not changed by the migration. Run the existing provider capacity,
inherited release and DSH lifecycle suites, including real Windows process
exit, before a singleton dispatcher cutover. Preserve the existing runtime
configuration and the ledger; do not restart or terminate unrelated processes.

For an expired manual resume with no managed attempt, an operator may bind
`manual_resume_exit_receipts` entries to the ordinary owner (task_id, item_id,
generation, session_id, and absolute live/ended host receipt paths). The owner
checks the original successful native resume call, its returned claim, session
startup and process creation identity, confirmed exit, and exact expired
reservation. Only its capacity slot is released. An absent or inconsistent
witness leaves capacity unchanged; business verification remains independent.
