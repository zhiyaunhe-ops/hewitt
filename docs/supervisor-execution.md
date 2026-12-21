# Choose the automated supervisor harness separately from business execution

Set the top-level `supervisor_execution` in the **existing local Toolkit binding**. Example (keep all other settings):

```json
"supervisor_execution": {
  "harness": "yoncode",
  "model": "yongpt/deepseek/deepseek-flash"
}
```

With no field, a managed installation uses native YonCode and the exact model
pinned by its registered SDK. The installed SDK has one supported native
model and no separate reasoning-effort option. An unavailable SDK, a different
model name or an unsupported effort holds review; it never selects a
different model or harness. The configured model is not a filter on the
original business execution lane.

An operator can elect the supported Codex backend instead:

```json
"supervisor_execution": {
  "harness": "codex",
  "model": "gpt-6.3-astra",
  "reasoning_effort": "low"
}
```

That option requires `supervisor.provider_config` to be a registered genuine
Codex provider for typed supervision. The workspace return watcher also
needs an originally authorized ephemeral Codex route and must find that
model in the native catalog. Its model/effort are derived from the new
field, not inherited from the old wake registration. No implicit
fallback list becomes active in either mode. Do not place tokens,
credentials or business data in this field or commit a live binding.

| Role | Native YonCode selection | Explicit Codex selection |
| --- | --- | --- |
| Screening and readback | Existing paced YonCode screen and independent evidence flow. | Existing bound ephemeral app-server reviewer; no separate native screen. |
| Typed project/item supervisor | Same durable claim, real registered YonCode PLAN turn, typed host-controlled decision. | Same durable claim, registered Codex transport with configured model and effort. |
| Return retry/continuation | Existing exact original, state and evidence gates. No dependent desktop wake. | Existing exact gates; selects only allowed returns. |
| Historical dependency catch-up | Ordinary native dependency gates stay active. Historical advisory is held if it needs the stronger Codex-only read-only capability proof. | Existing exact allowlist, read-only sandbox, tool catalog and witness checks. |
| Direct business jobs | Unchanged original executor profile, capacity, admission and queue owner. | Same. |

Native typed review does not pretend to have business-tool access. It gets one
saved evidence packet, in PLAN, and cannot grant approval. A model session,
process exit or a draft recommendation is not business acceptance. The native
watcher keeps an uncovered return at its existing cursor for evidence or
operator authorization. Legacy provider receipts, unresolved approvals, unknown
effects, paused tasks and leases still retain their original meaning.

## Safely load a different selection

Use the supported idle cutover in [releases.md](releases.md): stop new
admission through the existing host control, drain or reconcile owned work,
prepare and verify the exact Git source, then switch the sole DSH owner and
existing return watcher. Preserve their binding path, ledger, queues, OS locks,
receipts, saved pauses and cursor; never clear or reset the ledger. The
watcher detects a changed policy and parks new reviews until reloaded so the
old backend cannot win a race. A delivered journal receipt covers the same
original evidence regardless of the previous harness or target. An unresolved
delivery is held on that exact original/request, while siblings and proven
no-turns remain eligible. A late screening escalation or capacity wake
rechecks the selection before it may start a Codex turn. Verify the first native session/PID and
terminal receipt before counting it as a review; independently verify the
original item before counting completion. If the chosen backend cannot
startup, keep originals and the cursor intact, and restore a healthy
approved setting without replaying work.
