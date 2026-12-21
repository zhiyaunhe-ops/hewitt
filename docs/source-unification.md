# Toolkit source unification

Use the normal source tree for deployment. Databases, bindings, SDK environments and knowledge locations remain local.

## Function decisions

| Capability | Canonical implementation | Decision |
| --- | --- | --- |
| One shared ten-execution budget, original ownership and internal-plan capacity | `runtime/provider_capacity.py`, normal claim paths | Keep main. No second browser pool or memory admission gate. |
| Same-original recovery, fresh verification sessions and verified continuation | `runtime/recovery.py`, `dsh/recovery_dispatch.py` | Keep PR #23 guards, exact request/generation checks and terminal receipts. Old persisted PLAN contracts remain historical PLAN contracts. |
| Durable advanced supervision, waits, provider fallback and progress diagnostics | `runtime/supervisor_state.py`, `runtime/supervisor_actions.py`, `dsh/supervisor_dispatch.py`, `dsh/progress_watch.py` | Keep PR #24 implementation. The original ledger remains the state authority. |
| Guarded continuation of existing investigations | `runtime/exploration.py` transaction adapter, called by `supervisor_actions.py` | Bring the PR #24 adapter into the ordinary source. Existing investigation tests must execute instead of being skipped as an installed-only feature. |
| Failure receipts, ruled-out paths and reflection history | `runtime/exploration.py`, provider/daemon/handoff integration | Retain useful structured evidence. A returned failure does not prove the absence of a write. |
| Unknown effects after a failure or malformed receipt | `dsh/bridge.py` plus original recovery and supervision paths | Retire the installed shortcut that replayed after process termination alone. Keep `needs_verification`, the original resource lock and the investigation evidence. |
| Attempt traces and on-demand evidence | `runtime/attempt_evidence.py`, `dsh/bridge.py` | Integrate bounded, immutable traces. Redact structured and serialized JSON secrets; report adapter gaps truthfully. |
| Knowledge entry points and verified paths | `runtime/knowledge_index.py`, `runtime/knowledge-sources.json` | Integrate pointers and applicability scope. Keep machine-specific handbook/coach locations in an external manifest. |
| Explicit diagnostic follow-ups and evidence flowback | `runtime/supervision.py` (`FollowupMixin`) | Keep deduplication, parent identity and evidence flowback. Preserve role/environment/space and resource bindings. This is distinct from PR #24's durable supervisor. |
| Fixed cumulative follow-up/wake counters | Follow-up and shared wake APIs | Remove implicit five-follow-up and three-SAMPLE-wake stops. Retain explicitly configured budgets, transport uncertainty and duplicate-send protection. |
| Role/environment bindings and run telemetry | `runtime/scheduler_pool.py` | Keep descriptive bindings/telemetry over `provider_capacity`; no independent admission authority. Use actual instance Profile IDs. |
| Atomic assignment/packet resources and template/field conflicts | `runtime/runtime.py`, `runtime/recovery.py`, `dsh/dispatch.py` | Publish required resources with work, including resources inherited from covered originals. Exact and hierarchical conflicts use the same claim mechanism. |
| Existing workspace aliases and legacy saved-plan packets | `dsh/routing.py`, `dsh/dispatch.py` | Keep explicit alias configuration and exact saved-plan matching. A project label alone does not grant the primary route's browser access. |
| Parent-delivery projection | `runtime/workbench.py` | Preserve parent classification while retaining main's current workbench behavior. |
| Customer Issue workbook layout and Windows relay | `dsh/issue_sync.py`, `cloud_issues.py`, `member_sync.py` | Integrate the specific three-column customer layout and UTF-8 relay. Retain main's three-way conflict detection and invalidation of obsolete workflow states. Customer-owned steps/progress are preserved. |
| Evaluation collection | `evaluation/dsh_sync.py` | Keep main; the installed copy predates browser-tool recognition and capture/backfill fixes. |
| SAMPLE return selection | `dsh/sample_return_wake.py`, existing `runtime/hud_wake.py` | Keep a thin event-selection adapter over the existing lock/journal. It does not create another dispatch or task authority. |
| Installed rollover script | Historical installed release only | Do not import the one-time idle kill/restart script. Use the reviewed Git release and existing service controls. |

The original source bundles were read for code comparison only. Machine paths,
source-export metadata, live databases, session logs, credentials and snapshots
are excluded from this change.

## Retired duplicate packages

The legacy overlays have been retired. New releases use [release_from_git.py](../scripts/release_from_git.py)
and [the preserved-binding deployment procedure](releases.md).

## Local knowledge configuration

The source default includes generic MCP and verified-history entry points.
Choose an external manifest with an explicit API `manifest_path`, the binding's
`knowledge_sources` field for Toolkit handoffs, or `YONCLAW_KNOWLEDGE_SOURCES`.
An explicit path takes precedence over the environment; the environment takes
precedence over the generic source default. Preserve the installed manifest's
handbook and product-coach locations outside the source and pass the environment
to the actual DSH and MCP processes. No source edit is needed when these paths move.

## Upgrade acceptance

Build from one full reviewed Git commit. Keep the existing ledger, binding,
queues, original pause states, provider policy and credentials. Normal
`review/resume` verification uses the installed normal policy; `review/continue`
requires its existing reviewed request/generation and readback contract. Do not
rewrite older saved PLAN requests to imply newer authorization.

A release is not active merely because a new DSH PID exists. Reconnect actual
Toolkit clients at their supported idle boundary and check their live tools/list
contains the current recovery and continuation arguments, then read the same
original task from the same ledger. Record the release manifest hash and actual
entry paths. Source tests and deterministic providers do not claim a successful
live model, browser, Windows service or business acceptance run.
