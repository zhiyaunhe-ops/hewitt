# Component cutover and interrupted-work recovery

## Current gap (2026-12-17)

The resident owner implements a persistent admission barrier. The standalone
`bridge.py … serve` launcher does not wire the in-process owner control;
the HUD service stop only stops its HTTP host. Treat the active build as
not drainable from outside. Do not edit the barrier file by hand, pause business
rows in bulk, start a second owner, or force-stop live work to activate this design.

## Shared cutover contract

1. Preflight the exact Git revision, original binding and durable store, schema
   compatibility in both directions (or an explicit migration/restore plan),
   and actual entry point. Stage without changing the running component.
2. Via a supported local control, send an owner-bound drain request (request ID,
   current instance/PID/creation identity, target commit). Acknowledgment
   confirms admissions are fenced, not that active work is finished.
3. Let existing work and returns settle. Flush/preserve receipts and checkpoints;
   reconcile exact original request, generation and any in-flight external call.
   If a callback cannot survive this component switch, wait for its result or
   preserve it as unknown; a timer or process exit does not prove no write.
4. Transfer only after the previous owner has exited and exclusion is free.
   The replacement starts fenced, verifies the same binding and reconciles,
   then acknowledges readiness before reopening admissions. A pre-cutover
   abort can reopen only the same owner's fence. After ownership has changed,
   rollback uses another controlled handoff, never an implicit unlock.

| Component | What stops first | What survives / must be checked |
| --- | --- | --- |
| Hewitt dispatcher | New claims and prelaunch | Active executors, late receipts and leases; original ledger and single writer |
| YonCode worker harness | New executor starts | Active session/attempt and terminal return; never infer final state from exit code |
| Browser AI / Ego Lite | New browser runs | Run/execution IDs and open requests; read persisted evidence or target state, never repeat an uncertain Save |
| HUD/read-only view | New view connections if needed | No claim admission side effect; replacement must read the existing ledger and expose the real owner |
| Other stateful components | New work at the component boundary | Implement explicit checkpoints and replay/reconciliation policy before enabling automatic switching |

## Unknown is pending verification, not pending execution

Apply these choices on the original item and generation; record the evidence and
the disposition. Preserve late receipts, reject stale generations, and use the
existing authorized requeue action rather than direct database writes.

| Evidence after the old execution boundary is closed | Next action |
| --- | --- |
| Proven never invoked, or proven interrupted read-only work with no unresolved external operation | Return to executable pending if still authorized |
| Write confirmed absent by exact original request and authoritative target readback, or proven safe retry with the same actually enforced idempotency key | Return to executable pending when authorization and prerequisites still hold |
| Write already applied | Record the existing result; send to normal acceptance, not a fresh execution |
| Owner or business effect uncertain | Automatically queue a bounded read-only reconciliation; keep executable replay blocked |

A batch supervisor may pick up the last category when ordinary work is
genuinely ineligible. It must not turn a missing receipt into evidence of
absence. Preserve manual holds; escalate only when an authorized human decision
or unique evidence is necessary.

## State diagram: execution, transport, and recovery

The ledger's business status is not the executor's liveness or the
receipt's delivery state. An example is the **stale
running** node below: the recorded executor is absent, the ledger
still shows running, and no terminal receipt is available. This is
not evidence that the external business action failed or never ran.

```mermaid
stateDiagram-v2
    [*] --> PendingExecution
    PendingExecution --> Running: authorized claim with current owner and generation
    Running --> ResultRecorded: matching durable terminal receipt
    Running --> StaleRunning: owner or execution absent or lease expired, no terminal receipt
    state "Stale running (orphaned claim)" as StaleRunning
    state "Pending verification (not runnable)" as PendingVerification
    StaleRunning --> PendingVerification: supported reconciliation preserves request and generation
    StaleRunning --> ResultRecorded: matching late terminal receipt
    PendingVerification --> ResultRecorded: effect confirmed or valid late receipt
    PendingVerification --> PendingExecution: proven not invoked or safe retry is authorized
    PendingVerification --> ManualDecision: evidence unavailable after bounded checks
    ManualDecision --> PendingVerification: new authoritative evidence, same original
    ResultRecorded --> Acceptance: business verification, not automatic completion
```

On startup and on a lease timeout, the component owner must compare
claim/generation, execution identity, and receipt state. A missing PID
alone must not clear a claim or admit a retry. If the current tool
cannot record the reconciliation safely, surface the orphaned claim
and missing evidence in the HUD; do not keep counting it as live or
treat it as runnable. For a switch, report each unresolved effect and
whether custody was transferred; never silently reopen admission on
the strength of a startup or a timeout alone.

Test the orphaned node from both directions: lose the owner **before
the request is sent**, and lose it **after the remote write but before
the receipt is durable**. Verify that both reach read-only
reconciliation, only the proven safe case can retry, and a matching
late receipt can land exactly once without reopening the old claim.
Repeat for the scheduler, worker harness, and browser runner; verify
that the HUD presents the same distinction without owning the state.

## Release gate

Before activating an operator control, prove the real launcher can acknowledge
the owner-bound request, fence a concurrent claim, preserve an active receipt,
reject an old owner or wrong binding, resume after an abort, hand off exactly
once, and recover from reboot while fenced. Exercise a lost response after a
write, a late return from the prior generation, a never-started attempt, and a
read-only job. The current in-process barrier is not proof of operator
entry-point coverage.
