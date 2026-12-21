---
name: skill-evaluation
description: "Skill, plugin and task efficiency: observed usage, failures, latency, session Token records and accepted work-item costs from local logs and the task runtime. yonclaw is the primary harness and owns the usage denominator; other harnesses are reported separately. Trigger on \"evaluation\", \"skill eval\", \"每日评估\", \"调用率\", \"失败率\", \"哪些 skill 在用\", \"为什么 skill 没被调用\", on time/Token efficiency questions, or on questions about where the session logs live, whether a log root moved, and which report section answers what. Deterministic counting only; no AI judging, no scheduler."
---

# Skill Evaluation

Answers four evidence-backed questions:

1. **Is this skill being used?** Invoked sessions divided by the primary harness's observed active sessions, per day. Secondary harnesses (Codex CLI, Claude Code) are reported but never enter the denominator.
2. **When it runs, does it fail?** Skill-attributable calls split into success, explicit failure and unknown outcome, with error types and `file:line` + call ID evidence.
3. **Is it slow or retried?** Call-to-output p50/p95 with sample counts, and exact-argument repeats with later-success recovery as a proxy.
4. **What does an accepted work item cost?** Read the separate runtime efficiency export for lifetime elapsed/claimed/waiting time, independently accepted completion cohorts and complete native-attempt Token samples. Daily session usage is a separate ledger; incomplete attribution is not a whole-task total.

It does not score answer quality, does not judge whether a skill *should* have been used, and never replays a business action to reproduce a historical failure.

## Where the evidence lives

The deterministic session-log report reads logs; the separate runtime efficiency projection reads task events, attempts and persisted acceptance evidence. Session logs live outside this repository, in per-harness rollout files, and their location is **resolved at run time** — never memorised here, because a moved or renamed harness would otherwise zero a day without any error.

`evaluation/config.json` → `log_roots` registers each root with a `role`:

- **primary** — `primary_log_source` is `yonbuddy` (yonclaw). It does the work, so its sessions alone form the usage denominator.
- **secondary** — Codex CLI, Claude Code. Counted in `coverage.sources` and reported, but never in a usage share.

Every report prints a **Log roots** table: path, role, files on disk, files inside the window, latest write, and `(missing)` for a root that no longer resolves. Read that table before believing a zero — a root that moved is a coverage gap, not non-adoption.

For roots that are not registered yet:

```powershell
python -X utf8 eval_runner.py --check-logs   # resolved roots + unregistered candidates
python -X utf8 eval_runner.py --adopt-logs   # register reviewed candidates as secondary
```

Discovery walks every `log_search_paths` entry for log-shaped directories (`sessions`, `projects`, `archived_sessions`, `conversations`, `threads`, `logs`) and reports the first record's `type` from the newest file, so a candidate can be judged before adoption: `session_meta` / `session-meta` is a rollout, `non-json` or `None` is an application log or a backup and must not be adopted. A report does not run discovery, to keep a daily run cheap.

Each rollout file is newline-delimited JSON. `response_item` carries messages and tool calls, `event_msg` carries status and usage rows. The parser streams only files whose modification time overlaps the requested day, and reports unreadable roots, malformed lines and unknown timestamps as coverage gaps rather than dropping them. A session keeps one identity across its live and archived copies, so an archive move does not double-count.

**One day per report.** Reports are HKT days: `00:00` inclusive to next `00:00` exclusive. Use `--date` or a range; do not hand-edit the generated JSON.

## Local Browser improvement evidence

For a Browser change, inspect `task_eval_improvements` and `task_eval_history` on the source host. Use the recorded artifact version, fresh verification run and outcome as evidence for an AI review. The local improvement workflow is documented in the Toolkit runtime README.

## Workbench entry

For the scheduled Eval × AI Radar review, follow [the daily review guide](../daily_review.md). Read the prior attempts and post-release observations for the affected problem before recommending another change.

Hewitt provides `/evaluation` for cached dated reports and explicit manual refresh. Schema 3 retains primary-only legacy metrics and adds independent per-harness skill, repository, native MCP-service and tool views with exact evidence, plus provider-reported session usage with explicit coverage. Direct MCP transport identities are not installed plugin identities, and wrapper references do not establish nested execution. A manual triage action freezes its report and deduplicates unchanged failure identities without requesting execution. See the metric contract in `README.md` before changing these rules.

## Run it

Run from `evaluation/` in the toolkit:

```powershell
python -X utf8 eval_runner.py                      # previous complete HKT day
python -X utf8 eval_runner.py --date 2026-10-26
python -X utf8 eval_runner.py --from-date 2026-10-20 --to-date 2026-10-25   # backfill
python -X utf8 eval_runner.py --check-logs         # where the logs are now; no report written
python -X utf8 eval_runner.py --inventory          # skills, repositories, permission gaps, roots
```

Output lands in `evaluation/data/<date>/`: `report.json` (full ledger, includes every tool call with its locator) and `report.md` (the readable summary). `data/latest.md` and `data/latest.json` mirror the most recent run. Reruns recompute the same date; source logs are never modified.

## Which part of the report answers which question

Read `report.md` first; open `report.json` only for the field named here.

| Question | Where |
|---|---|
| Is it used at all? | `skills[].invoked_sessions`, `usage_share`, `observation_status` (`no-sample` means zero evidence, not zero quality) |
| How is usage trending? | the "Change vs previous day" column; `N/A` means the previous day is missing, not unchanged |
| Does it fail? | `calls`, `failures`, `unknown`, `tool_failure_rate`, `unknown_rate`; unknown stays in the failure denominator |
| Did a workbook export succeed? | Open **Workbook export observations** in the dated report and follow the call ID and output line into `operational.observed_tool_calls[].command_results[]`. Check `outer_status`, each exporter exit in `processes`, and `artifact_checks` separately. A reported check is exporter evidence. An independent `xlsx_range` check reopens the saved sheet and compares the requested range. A missing check leaves the file outcome unknown. |
| Did an agent coordination call reach its destination? | `operational.harnesses[].coordination_receipts` reports confirmed tool receipts, wait deadlines, pre-dispatch cancellations, transport errors and unknown outcomes. Look up the call ID and receipt line in `operational.observed_tool_calls`. Read task acceptance from the runtime. |
| What kind of failure? | `error_types` — observed symptom codes only (`tool.is_error`, `process.nonzero_or_error`, JSON-RPC, timeout), never an inferred root cause |
| Where exactly? | `report.json` → `tool_calls[]` with `file`, `line`, `call_id`, `status`, `error_type`, `skills` |
| Slow? | `duration_samples`, `p50_call_to_output_ms`, `p95_call_to_output_ms`; a handful of samples makes percentiles meaningless |
| Stuck retrying? | `exact_repeat_calls`, `failed_exact_call_groups`, `recovered_exact_call_groups`, `exact_call_recovery_rate` |
| Time/Token per accepted work item? | `/api/evaluation/efficiency?date=<HKT-date>` on the existing runtime; completion-day cohort, lifetime costs, complete sample denominator and partial/unattributed usage |
| Why do some Token records have no task? | `unattributed_usage.reason_counts` groups missing identities, missing times, unbound sessions, conflicting claims and intervals outside a claim. `token_usage.claim_receipts` preserves dated evidence for exact native claim matches. |
| Daily model usage? | `token_usage.by_harness`, `sessions`, `records`; contained intervals versus observed ending-in-day subtotals, identity/baseline/reset coverage |
| Can I trust the window? | top of `report.md`: `completeness` (`partial` for today), `mode` (`single-day` / `backfill`), requested range, plus scanned files / malformed lines / timestamp gaps |
| Which repository is it? | "Repository / plugin usage" section: owned upstream Git URL, or `explicit-priority-local-skill` for local ones with no independent repo |

Two rules when quoting numbers: a successful tool call is not business success, and skill totals may overlap when one batched call loads several skills.

## Failures become work items

A report on its own repairs nothing. Turn a day's failures into claimable work in the task runtime:

```powershell
python -X utf8 tasks_bridge.py --date 2026-10-26           # plan only, writes nothing
python -X utf8 tasks_bridge.py --date 2026-10-26 --apply   # append one item per failing skill
```

Each item is keyed `triage-<skill>-<date>` and carries the report locator, error types and up to ten `file:line` + call ID pairs. Reruns are no-ops; a recomputed report surfaces as content drift instead of overwriting evidence. Attribution belongs in `data/<date>/triage.md` (kept in version control): every unique failing call ID ends as either a reproducible regression case (`RC-nn`) or a stated exclusion — "reviewed" is not an outcome.

## Contracts

- Keep tool exit status separate from task success; catalogue or name mentions never establish invocation.
- Exact repeats may be polling; a later identical success does not prove business recovery.
- Preserve source logs. Never replay a business write to recount a historical failure.
- Changing parsing, metrics, profiles or inclusion rules means editing the metric contract in `README.md` first, then the tests under `tests/`.
- The deterministic evaluator has no scheduler, watcher or model judge. The explicitly requested daily AI review is a separate scheduled session described in daily_review.md, and may invoke the same deterministic command.
