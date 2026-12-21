---
name: yonclaw-tasks
description: Persist business goals, versioned inputs and dependent work across YonClaw, Claude, and Codex sessions. Use for resumable batches, incremental plans after input changes, uncertain-outcome recovery, or crediting Recorder MemoryRuns to durable tasks.
---

# Persistent tasks

For a project with a bound issue log or a YonCode assignment, use `toolkit` on the registered MCP server. Supply the authorized absolute workspace and the same project tag as the originating client. Use `status: {key}` to read the actual checkpoint and receipt; a return is not member sign-off. DSH can infer the workspace from its session.

For ordinary durable tasks, the runtime's default SQLite database is `data/tasks.sqlite3` beside the registered `app.py`, independent of the current shell directory. `YONCLAW_TASK_DB` or `--db` selects another database for those tools.

The MCP handshake already carries a live digest: open tasks, ready count, items needing verification, and the next action with a short task ID. Treat that digest as the resume point and call `task_state` to refresh it mid-session; it is read-only and never claims work. When the digest says no open tasks, create one with `create_task` only if the user's goal must survive this session.

## Actual running sessions and claim enforcement

For delegated work, register one durable item per stable work key before dispatch. On a lost acknowledgement or wait timeout use `task_handoff_status(task_id,key)`. Follow the returned item, worker, elapsed time, progress and deliveries. A missing registration can be retried with the same key and identical content. A registered item with uncertain dispatch requires reconciliation with the original agent. Re-dispatch only after confirmed non-delivery. An expired claim requires inspecting the original attempt.

A claim returns one `claim_receipt` with its task, item, generation (`attempt`), worker, physical session when supplied, original lease and agreed output folder. Record artifacts in that folder and checkpoint the actual paths. Historical claims may lack some fields.

For "how many sessions are running", call `task_sessions_status`. Its scope is the local YonBuddy/YonClaw client. `running_count` counts top-level conversations, `child_running_count` counts subagents, and `total_running_count` includes both. Report `observed_at`, the source and availability with the count. Null means unknown; never convert it to zero. Task `running` lists, writer locks, open chats and cumulative `provider_calls` do not measure actual running sessions.

The adapter reads YonBuddy's local lifecycle events and confirms the exact backend process and its start time. It excludes turns from an earlier process generation. `YONCLAW_YONBUDDY_HOME` overrides `%APPDATA%/yonyou-bridge/codex-home`. Unsupported platforms or unreadable current evidence report unknown. These observations describe execution, not business completion.

When claiming work over MCP in YonBuddy or Codex, pass the current physical conversation ID as `session_id` to `task_claim`. In a Codex shell, read `CODEX_THREAD_ID`. A subagent can inherit its parent's `CODEX_SESSION_ID`. The one-shot `app.py call claim` command uses `CODEX_THREAD_ID` automatically when the argument is omitted and leaves the binding empty when the thread ID is unavailable. An explicit argument takes precedence, including JSON null.

To attach an existing owned claim, call `task_bind_session(item_id, claim_token, session_id)`. Use the actual session ID for `task_reattach(worker, session_id=...)` after compaction. Renew the lease with a checkpoint or heartbeat while working. `unclaimed_running_count` identifies running top-level YonBuddy sessions without a valid bound claim.

Execution adapters must call `task_require_claim(session_id, item_id)` before each work unit and refuse execution when it fails. Existing `worker.py` and `daemon.py` already claim before starting a provider and renew the lease while it runs. The tasks MCP cannot intercept unrelated shell/browser tools in YonBuddy. Enforcing all of those calls requires a supported pre-execution hook in the owning client; the current OpenClaw lifecycle hook does not supply such a YonBuddy gate. Do not claim global enforcement merely because this skill or MCP instructions require claiming.

## After compaction or an abrupt stop

Compaction and quota exhaustion both end a turn without a tool call, so the claim token leaves context with everything else. Call `reattach(worker)` before claiming again: it returns the live item, its `claim_token`, the saved checkpoint and the last few events. If the item expired while the session was gone it comes back `stale` with no token — call `resolve(item_id, decision="retry")` and claim again; the checkpoint is preserved. Never re-claim a running item just to obtain a fresh token.

`session_event(reason="compact"|"quota"|"exit"|"stop", task_id, tokens={before,limit}, note)` records how the session ended. It writes one event and never changes claim state, so the next session's digest reads `(last quota 14:02)` instead of leaving a bare `lease_expired` to interpret. Quota failures usually never reach a tool call; only a harness hook can record them.

Prefer the `task_*` MCP tools when connected. Otherwise run an action through the shell:

```powershell
@{ task_id = '<task-id>' } | ConvertTo-Json -Depth 20 | python -X utf8 D:/work/hewitt/runtime/app.py call get_task
```

Call `list_tasks` and `get_task` to find the existing goal before creating another. Create a task only for a requested goal. `get_task.items` and `done/total` describe current work; `historical_items` retain superseded versions, and `unresolved_history` identifies old running or uncertain effects. Do not credit historical completion toward replacement work.

Classify each new task: pass `project_tag` with the actual project name to `create_task`, or pass `for_fun=true` for non-project work explicitly done for fun. Use `task_classify(task_id, project_tag=...)` or `task_classify(task_id, for_fun=true)` to classify existing tasks; these choices are mutually exclusive and persist across sessions.

Project labels are separate from staged project plans and execution state. Use the task's evidence to classify a small existing backlog rather than leaving it unassigned; do not label business or training work as fun merely because its project was not recorded.

For a one-off append, use `add_item` with a stable business `key` and existing item IDs in `depends_on`. Appending work reopens a completed task. For work that must react to input changes, use the versioned plan workflow below.

Call `claim` with the task ID and current worker name. A null result means no ready work; inspect dependencies, pause state, backoff, resource holdings and uncertain results. Execute only the returned item using its `claim_token` and checkpoint. Call `checkpoint` periodically and before leaving; it renews a 300-second lease by default. Save processed keys, paths, next steps, and both `memory_run_id` and `bridge_url` for browser work. Keep procedural knowledge in Recorder Domain Memory.

## Independent Browser evaluation

1. Call `task_eval_pending` and `task_eval_packet`. Follow pagination with the initial review key and inspect the cited records with `task_evidence_query`. Read the handoff note for blockers or missing run_finish. Check the source session and last independent readback before assessing the outcome.
2. Locate the local JSONL using the packet’s session source or search hints. Read the user request, corrections and outcome with `task_eval_session_context`, then cite the path and physical lines in `sessionRefs`.
3. Submit one verdict per criterion with `task_eval_submit`. Use `insufficient_evidence` for an unsupported result and reuse the request ID on retry.
4. For a change to Browser code, a script, memory or a request builder, submit `improvements` with the assessment or use `task_eval_improve`. Implement the change and record the delivered artifact with `task_eval_apply`.
5. Start a fresh Browser run with the improvement ID, delivered version and original criterion. Exercise that version, capture independent readback, submit the new assessment and check `task_eval_improvements` for the verification result.
6. Use `task_eval_observe` to record later samples and `task_eval_history` to read local history. For a cross-tool implementation task, use `task_review_improve`; `task_review_history` links those tasks and Browser-local improvements to the source attempt.

## Turn and context discipline

One `claim` is one provider turn, and every turn re-sends the whole conversation plus the resume packet. A measured ARAP batch on this machine ran 787–879 claims per task at 131–145K tokens per turn; 99.5% of billed input was re-sent context and only 0.5% was new output. Turn granularity, not model choice, sets that bill.

- **Batch a coherent unit per turn.** Open, fill, save and read the result back in one claim. A turn that only probes state, clicks once, or re-reads a page is waste. Aim for ≤20 turns per item; when a probe is unavoidable, put the probe and the action it informs in the same turn.
- **Never poll.** A status check is a full turn. Use `defer(wake_at|wait_for)` plus `ingest_event`, or read the result once after an operation.
- **Checkpoint on a cadence.** `configure_task(task_id, max_turns=..., checkpoint_every=N)` makes progress persistence mandatory: once N claims have run without a saved checkpoint, the runtime refuses the next claim with `Checkpoint due`. `checkpoint` or `defer` clears it by recording `checkpoint_turns`. Keep `N ≤ max_turns`.
- **Land before the wall.** `resume_packet.budget` reports `turns_since_checkpoint`, `checkpoint_due` and `final_turn`. When `final_turn` is true, save a checkpoint and `defer` with the next step; do not start new work you cannot finish.
- **Call fixed scripts, not fresh heredocs.** Repeated inline scaffolds show up as duplicated commands in the log; keep the working script on disk and pass parameters.
- **Trim tool output.** Print only the fields the decision needs. One oversized dump is re-sent by every later turn.

These budgets only apply to work claimed through this runtime. A free-running session bypasses both `max_turns` and `checkpoint_every`, which is how a single thread reaches 800+ turns. Create the task before starting the batch.

For `manual` work, `complete` requires evidence `{summary, source, expected, observed}` with matching typed values. A configured independent validator must also pass against the actual file; Runtime saves its own observations. Without a validator, legacy manual completion remains the caller's assertion. Exit code zero alone is insufficient.

For `browser` work, begin a Recorder MemoryRun, checkpoint its ID and Bridge URL, then finish business verification and knowledge feedback in Recorder. Call `import_run` with the claimed item, token, Bridge URL and run ID. Runtime reads the actual endpoint and credits only a completed verified run, once.

## Versioned inputs and plans

Use `update_input(task_id, source_key, change_id, content, expected_revision)` to save an immutable JSON source snapshot. A file source can store its path and SHA-256; Runtime hashes the JSON snapshot, not the referenced file. It does not watch or copy files. Preserve the source content needed by the work, and explicitly submit a new snapshot when it changes. Use `get_input` for the exact version referenced by the claimed item's `_input_sources` locators.

Register the declarative DAG with `set_plan(task_id, change_id, steps, expected_plan_revision)`. Each step has a stable logical `key`, `title`, and optional `kind`, `payload`, `depends_on`, `input_keys`, `resources`, and `validator`. Plan dependencies use logical keys, unlike `add_item` dependencies. `input_keys` defaults to `["*"]`, subscribing to every source; an explicit `[]` declares no direct input dependency. Step, upstream or goal changes can still replace such a step. Missing named inputs block work until submitted.

New input or goal revisions automatically regenerate the template's affected steps and downstream work while reusing unaffected physical items. Use `revise_goal` to change the goal, and `get_plan` / `list_revisions` to inspect membership and history. No template means an input update saves a snapshot but cannot invent business steps.

Keep `change_id` stable for an identical retry. Conflicting content under the same ID is rejected. Supply the current revision for compare-and-swap when concurrent updates matter; on conflict, reread state and submit the revised request with a new change ID. Old running or uncertain versions retain their logical-step resource, blocking replacement execution until their effects are resolved.

## Independent verification and recovery

Configure `validator` in a plan step or use `set_validator(item_id, validator)`:

```json
{"type":"file_sha256","path":"D:/work/output.json","expected":"<64-character SHA-256>"}
```

```json
{"type":"json_file","path":"D:/work/output.json","json_path":"result.count","expected":80}
```

For a workbook export, register an `xlsx_range` expectation from the approved input. Run `verify_item` after the exporter closes even when it reports a nonzero exit. A valid saved file can proceed to completion. Retry just the file whose check returned `next_action=retry_export`. An unavailable read requires inspection before a retry.

```json
{"type":"xlsx_range","path":"D:/work/output.xlsx","sheet":"Expense Mapping","range":"A1:B1","expected":[["Expense item","Budget"]]}
```

The validator reopens the OOXML package and compares stored cell contents. Supply a row-major matrix, including for a single cell. Formula cells use their stored expression with a leading equals sign. Shared formulas without stored expressions require inspection. Numeric dates use the workbook's stored serial, and ISO date cells use their stored text. Use one item per independently retryable output.

Omit `json_path` to compare the full JSON value. `{"validators":[...]}` requires all checks to pass. These validators read actual files; caller-supplied `observed` values cannot satisfy them. `verify_item` observes without crediting. An existing validator cannot change while its item is running, uncertain or completed; create a new version for a new expectation.

Call `abandon` after an interruption with unknown effects; expired leases also become `needs_verification`. Start with `inspect_attempt(request_id)` and `recover_item(item_id)`. Inspection reads local persisted `run.json` / `result.json` and session/log locators. It neither invokes a model nor polls or resumes a native provider session.

Recovery restores a known saved `continue/wait/blocked` outcome without executing it again. Automatic completion requires both independent business validation and local evidence that execution is terminal: a valid normalized result, `failed/finished` metadata with a concrete integer return code, or an explicit `not_started` without a PID. Manual work requires actual file validation; browser work requires the actual completed Recorder run. A matching file alone cannot release a possibly live process's resources, and missing artifacts cannot prove completion. This can credit the original historical item directly, without repeating actions or reclaiming it. Unknown or failed verification retains `needs_verification` and its resource holdings.

Only an explicit `not_started` record with no process ID and `retryable=true` permits automatic requeue: defaults are two recoveries with backoff starting at 30 seconds, configurable by `set_recovery_policy`. `preparing/starting` without a PID does not prove no process was started. Nonretryable or exhausted never-started failures become blocked; obsolete no-effect work becomes superseded. Recovery does not kill processes.

Use `set_resources` for shared business objects or interfaces. Running and uncertain work excludes other items sharing a key, across tasks. Reserved `logical-step:` keys serialize physical versions and cannot be cleared by replacing explicit resources. Read `recovery_status` for policies, resources and observation receipt IDs.

If automatic recovery cannot establish the outcome, inspect the actual business state before `resolve`. `retry` permits a new claim and retains the checkpoint; it does not authorize replaying effects. `verified` accepts manual evidence and enforces any configured validator. `wake_item` applies only to known waiting/blocked work and cannot bypass uncertainty.

## Improve a local Browser evaluation

Use `task_eval_pending` and `task_eval_packet` for a local Browser handoff. Read the original JSONL with `task_eval_session_context` and inspect Browser evidence with `task_evidence_query`. Submit the assessment and actionable `improvements` with `task_eval_submit`, or add a scoped item to an existing review using `task_eval_improve`. Read the handoff note for blockers or missing run_finish. Check the source session and last independent readback before assessing the outcome.

Implement the change and call `task_eval_apply` with its committed file, memory update, or request builder and captured request ID. Use Browser MCP to start a fresh run bound to that improvement and version, exercise the change, and read the result back independently. Submit the new evaluation and inspect `task_eval_improvements` for the verification result or remaining evidence gaps. Record subsequent measurements with `task_eval_observe` and deliver reusable changes by PR.

## Autonomous execution

### Business workbench

The default dashboard exposes only the goal, progress, actual deliveries and questions needing human input. Workbench goal submission starts a scoped executor; existing tasks and bookkeeping records stay outside automatic execution until explicitly started.

When executing a claimed workbench item, the scheduler owns its claim and final transition: return a structured decision rather than completing, reclaiming or releasing it yourself. Use the supplied `workbench.runtime_command` and selected database for internal mutations instead of assuming the MCP server's default database.

Ask concrete business questions through `checkpoint.user_question` or `checkpoint.questions` and wait on the supplied per-item `workbench.human_event`. Consume the durable answer/material input on the next segment and remove answered questions from the checkpoint.

Before the first claim, confirm the durable `output_folder` returned by `get_task`; use `set_output_folder(task_id, path)` beforehand when a project-specific directory is required. Keep all newly generated deliverable files in that folder and retain it for later inspection; existing project source edits can remain in place. The resume packet repeats this requirement, and completion rejects missing or out-of-folder local deliveries.

For historical output backfill, use `record_output_history` with task-owned evidence locators, actual existing directories and explicit unresolved reasons. Preserve the existing fixed folder; never treat input paths or an empty newly created directory as historical output.

Record actual output files or URLs in `checkpoint.deliveries`; never infer independent verification from the presence of a result summary. New managed manual completion must pass a configured independent validator, while browser work retains Recorder verification.

User pause stops future claims and does not cancel the active segment. An explicit business-level continue may extend an exhausted bounded allowance without resetting usage; it does not resolve uncertain effects or clear checkpoint requirements.

For autonomous work, call `configure_task` to enable the task with explicit cumulative `max_turns`, `max_seconds`, `context_chars` and optional `checkpoint_every` budgets. `claim_any` skips a task whose turns or seconds are spent, or whose checkpoint is due; counters are never reset by reconfiguration, so a raised `max_turns` continues from what was already consumed. A separately running `daemon.py` claims ready work across enabled tasks and dispatches its configured provider. The installed Codex provider starts fresh CLI turns using a bounded resume packet; the generic command provider supports other harnesses. Enabling a task does not itself start the daemon or supply an unavailable provider.

The daemon inspects uncertain work in enabled tasks before claiming, using bounded `recover_pending` scans without model calls. Explicit `recover_item` can inspect any item; `recover_pending(task_id=...)` can target another task. Recovery receipts record observations and decisions, not unobserved business success.

Use `defer` to save a known continuation (`pending`), a timed/event wait, or a blocked state. `ingest_event` durably deduplicates by source event ID and wakes matching `wait_for` kinds. `set_schedule` stores one-shot or interval events using Unix timestamps; missed interval ticks coalesce to the latest due tick. Keep `event_id` stable across retries. Inspect `automation_status` and `list_attempts` for provider request/session IDs and cumulative consumption; reconfiguration preserves consumed budgets.

When a provider returns a structured result, the daemon applies `continue`, `wait`, `blocked`, or `done`. In that mode, save intermediate checkpoints through tools and return the final decision/evidence to the daemon rather than separately calling `complete` or `defer`. Transport failures and expired claims retain the unknown-outcome rule above. `wake_item` is only for known waiting/blocked work, and cannot bypass `needs_verification`.

Pause stops new claims; current claims may finish. Lease `heartbeat` renews current ownership and is distinct from scheduled wakeups. Local autonomous execution requires the host and daemon to remain running.

Read [the runtime README](../README.md) for startup, API examples, UI forms and adapter configuration; read [the architecture](../ARCHITECTURE.md) for implemented boundaries and later P2/P3 work. P1 provides declarative incremental planning and local recovery, not an independent semantic planner or overall Dots/Grok Bot parity. Do not modify the installed company executable to use this runtime.
