# Daily Eval and AI Radar Review

The existing `eval-ai-radar` heartbeat runs at 09:00 and 21:00 in Asia/Hong_Kong. Its recurrence rule is `FREQ=DAILY;BYHOUR=9,21;BYMINUTE=0`. Keep its target conversation and read this guide on each run. The first new slot is 2026-11-25 at 21:00. Earlier reviews retain their original schedule and files.

## Durable owner and outputs

Example only: replace placeholder IDs and locations with your own before scheduling. Reuse task `20000000-0000-4000-8000-000000000002` (每日 Eval × AI Radar 提炼). The resident workbench checks for due slots every minute while awake, registers missing items oldest first and prepares the previous complete HKT day's statistics. Each new item has the key `daily-eval-review:YYYY-MM-DD-HH`. Earlier items have date-only keys. The checkpoint contains the statistics state, report digest and review guide.

1. Read `get_task` and reattach your current claim. Claim each pending item separately, using its exact key and your physical session ID. Resume interrupted work from its checkpoint. If the queue stops, record the remaining slots and the observed blocker.
2. Use the returned item's key suffix for its output directory and its payload for `report_day_hkt` and `cutoff_hkt`. Record the cutoff and source. Each run reads the preceding 24 hours of Radar briefs. Both slots on the same date use the same completed log day. At 21:00, read the morning review, any new briefs, CI receipts and measured outcomes. Reuse evidence across slots without counting the same calls twice.
3. Write `review.json`, `review.md`, `sources.json`, `efficiency.json` and `validation.json` in the task's `reviews/<key suffix>/` directory. Include `review_slot_hkt` (YYYY-MM-DD-HH) in new review JSON. Each item's file validator checks `passed=true` in its own validation file. Keep the candidate registry and evidence from previous slots.

## HUD tool notes

When the local strategy report includes Supervisor returns, prioritize one recurrent original with no technical closure. Compare the executor's own next step, the dispatched objective and the next turn's evidence. Report the concrete difference and what it settled, separating an unchanged prerequisite, a missing handoff and a change of user direction. Treat direction labels as self-reports. Use only existing evidence; do not launch an evaluation turn or hold up a continuation. Keep private references off the shared HUD.

For reviewed Hewitt, Billion Context or Browser AI MCP findings, save the concise, shareable result beside the dated report in `<output_dir>/<report_day_hkt>/tool-reviews.json`. The HUD reads this optional file alongside its measured daily figures. Use the actual HKT measurement day, not the time you wrote the review. Retain the other tools’ notes when updating one entry. If an evening finding replaces a morning conclusion, keep the detailed history in the review slots.

Use the tool keys `hewitt`, `billion` and `browser`. Each entry needs nonempty `finding`, `next` and `source` strings of up to 500 characters. Optional `prs` are positive PR numbers **in that tool's repository**. Include only a verified relationship; the HUD lists other same-day changes separately. For example:

```json
{
  "date_hkt": "2025-01-02",
  "tools": {
    "browser": {
      "finding": "Two results were still unknown at the cutoff.",
      "next": "Check the original run receipts before retrying.",
      "source": "Recorder · HKT day ending 2025-01-02",
      "prs": [7]
    }
  }
}
```

Omit tools without a reviewed finding. Keep raw evidence, customer data, credentials, local paths and session IDs out of these notes. They are readable by the same people who can access the private HUD.

## Sources

- Review business outcomes on the machine that holds the original session. Use the dated report to find relevant calls, then open the local session log and compare the user's request and corrections, tool results, independent readback and the assistant's final claim. Record unknown when the session or decisive evidence is missing.
- In `review.json`, include `source_host` and a `business_findings` array. For each finding record the conclusion, session ID and line or turn locators, available browser run ID, and the deployed Git commit or PR when known. Use an empty array for a reviewed slot without findings. Keep full reports, session logs and task-efficiency exports on their source machine.
- Oracle archives each validated scheduled review under `~/.local/share/yonclaw-eval-sync-v1/reviews/<host>/<slot>.json`, including slots with zero recommendations. Read all received hosts and slots with `yonclaw-telegram local-reviews --date YYYY-MM-DD`. Each finding points back to its local session. A missing host or slot means no review was received.

- Windows DSH browser-ai evidence arrives on Oracle every five minutes over the saved DSH SSH connection. Read `%LOCALAPPDATA%\YonClaw\eval-sync-v1\state\reports\<previous-HKT-day>.json` and record the file hash, host, window, last intake and Recorder observation times in `sources.json`. Use `finish_attempts` and `finish_rejected` for tool behavior, and `runs` / `states` for the recorded browser-run result. A window before collection began, a stale last intake, missing receipts or a missing Recorder readback leaves the corresponding finding unknown. Keep DSH counts separate from the primary harness denominator.
- Oracle runs the independent Browser Eval for the previous Hong Kong day across Windows DSH, Oracle DSH and Oracle Codex. Its approval record is the daily report PR in `zhiyaunhe-ops/browser-ai-memory` on branch `browser-review/YYYY-MM-DD`. Cite that PR and its coverage gaps here. Browser Eval findings and proposed changes go through that PR for approval. Exclude those proposals from the scheduled Radar auto-publish batch. If the PR is missing, record the missing review. For evidence checks, use native tool calls, paired results, error codes and Recorder readbacks.
- In the DSH report, use `script_cache_eval.groups` for observed script-cache opportunities, matches, guidance, uses, execution attempts, independent verification and fallback reasons by node and script version. Count one opportunity per run and node visit on the HKT day of its first lookup. Later facts update that day's evidence. If coverage is `unknown`, report unavailable telemetry. Compare time and action rounds only when a comparable baseline and measured samples are available.
- The browser MCP emits `data.scriptCacheEval` in its structured result as a list of durable facts. Each fact carries `eventId`, `observedAt` (Unix milliseconds), `runId`, `visitId` and `kind`. A `lookup` adds `edition`, `node`, `matched` and, on a match, `scriptId` and `version`. A `guidance` fact binds that script and version to a `guidanceId` before the action. An `execution` fact carries the same identifiers plus `executionId` once the script starts. A `verification` fact links the execution to an independent `observationId` and `outcome`. An `exploration` fact records observed manual exploration. Guidance, execution and exploration can carry `fallbackReason`. Issue a new visit ID when the selected node or version changes. Reuse the same event IDs across result polling and receipt replay.
- Windows DSH browser-ai evidence arrives on Oracle every five minutes over the saved DSH SSH connection. Read `%LOCALAPPDATA%\YonClaw\eval-sync-v1\state\reports\<previous-HKT-day>.json` and record the file hash, host, window, last intake and Recorder observation times in `sources.json`. Use `finish_attempts` and `finish_rejected` for tool behavior, and `runs` / `states` for independently observed business outcomes. A window before collection began, a stale last intake, missing receipts or a missing Recorder readback leaves the corresponding finding unknown. Keep DSH counts separate from the primary harness denominator.

- Work-item efficiency: the existing runtime read-only export described below, using the same selected HKT date as the log report. Save the exact snapshot with its source metadata.
- Deterministic report: evaluation/data/<previous-HKT-day>/report.json and report.md. Reuse a schema-3 report when its window is complete and its coverage is explicit. An older report remains usable for tool activity only; its missing token ledger must stay explicit. If generation is required, delegate the one bounded eval_runner.py --date invocation to the existing evaluator. Delegate any necessary functional testing to gpt-6-luna or gpt-6.1-terra at low reasoning effort through CI. Preserve the evaluator's run lock and record missing/unreadable sources instead of inventing zero usage. Never adopt a discovered root automatically.
- Example Radar chat: AI Radar｜8 小时技术雷达, thread 20000000-0000-4000-8000-000000000003. Read recent native output without sending a new Radar request. Its long turns may contain multiple briefs; select by each brief's heading timestamp, not the enclosing turn start time.
- Example archive entry: Google Drive Briefs folder https://example.invalid/review-folder . Use the connected Drive tools and the current google-drive skill to list metadata, then fetch the relevant text/markdown briefs. Keep file ID, modified time, brief timestamp, canonical URL and retrieved content hash in sources.json. Read only the relevant recent briefs; source links are leads until checked.
- Read the task ledger, relevant local repositories and existing skill catalog to confirm concrete recurring work and overlaps. Do not load every log or skill into the model context.

## Measurement dictionary

Use the current schema-3 token ledger and the runtime's work-item efficiency export as separate sources. The evaluator measures adoption, tool failures/unknown outcomes, exact repeats and call-to-output latency with sample counts. It also retains provider-reported session usage with response/message identities, cumulative/per-request semantics, explicit cache fields and coverage. Daily contained-interval totals are distinct from observed subtotals ending on that day; no midnight-crossing interval is split by proportion.

Read GET http://127.0.0.1:9341/api/evaluation/efficiency?date=<previous-HKT-day> through the existing runtime. This endpoint reads task state without claiming, verifying files again, scanning logs or running a model. Save the returned JSON as reviews/<review-date>/efficiency.json in the task's fixed output folder and record its hash, as_of timestamp and event sequence in sources.json. If the service is unavailable, report that missing source; never start a second tray or new business executor to obtain it.

The efficiency cohort is bounded work items independently accepted on the selected day. Its time and token costs cover each item's lifetime to acceptance, even when it began on an earlier day. Independently accepted completions and caller assertions are separate. First-claim acceptance is a share among accepted work items, not an overall success rate; multiple claims can be normal continuations and are not proof of rework.

Lifetime elapsed time, claimed wall time, explicit waiting/blocked time and unclassified time have separate sample counts. Claim time includes thinking and tool waiting, not CPU time. Missing history or past lease coverage stays unknown. Compare like project, work type and scope; a broad project label alone does not establish comparable work.

Full token-efficiency samples require observed native usage for every claimed generation, including failed and uncertain attempts. Per-item Token is input plus output; cached input is a subset, not an extra charge. The mean uses only complete accepted samples and must state that denominator. Observed partial subtotals are lower bounds, never whole-task totals. Explicitly bound session-log intervals can supply partial item evidence only when the entire interval fits one claim; unbound or ambiguous usage remains unattributed. Native attempts take precedence so a session mirror is not counted twice.

Do not infer token use from calls, characters or latency. Do not rank skills by imagined savings, convert cached share into a discount, or combine currencies without a recorded price basis. A lower cost with lower acceptance is not automatically an improvement. Preserve original report dates, hashes, missing roots and old-schema limits instead of treating a short archive as complete history.

## Review method

### Follow up earlier changes before proposing another one

For a local Browser finding, use `task_eval_history` and `task_eval_improvements` to find earlier attempts. Cite the improvement ID, delivered commit or memory revision, and the fresh run's independent readback in the slot review. Carry forward open evidence gaps and reuse an existing item for the same change.

Start with the affected repository's Git history. Use `git log --all --fixed-strings --grep="Problem: <problem_id>"` to find earlier fixes. Read the commit message, diff and linked PR to recover the rationale and prediction. Record the exact commit in the review. For older changes without these fields, follow the original card and identify any missing rationale.

Read the improvement history named in the item's checkpoint. The five-minute sender saves it in the eval data folder as `improvement-history.json`. Record its `retrieved_at` in `sources.json`. On Oracle, get a fresh snapshot with `~/.local/bin/yonclaw-telegram history`, or select one problem with `history --problem-id ID`. If both sources are unavailable, mark history coverage unknown. For a reconstructed review, distinguish what was known at the historical cutoff from receipts obtained later.

1. Match each recurring failure to a stable `problem_id` by reading the earlier diagnosis and evidence. A different cause can share the same tool and error code. Reuse the candidate registry's key when it describes the same problem. Each card identifies one proposed change to that problem.
2. Inspect earlier changes, decisions, affected models/versions, publication receipts and actual usage. Compare already-published changes against the selected log day's evidence. Include follow-ups even on a day with zero new recommendations. If a prediction remains unmeasured, state the missing exposure, baseline or outcome. Reopen a deferred, rejected or unsuccessful approach only when the review can identify what changed.
3. In each new recommendation, add a `memory` object with six text fields: `problem_id`, `context` (tool, harness, version, task population), `rationale`, `prediction`, `metric` (eligible cases, affected cases, comparison period), and `evidence` (dated source and locator). Use `model` when known. The same evidence and prior attempts should inform which proposals make the shortlist.
4. In the top-level `observations` array, identify each earlier attempt by `approval_key` and the measured HKT `day`. Supply `version`, `eligible`, `affected`, `finding`, and `evidence`. Link actual calls or an independent result and give the cutoff. Use `observed` for a measured rate without a comparison, `unknown` with null counts for missing coverage, and `no_sample` with two zero counts for a verified empty cohort. For a directional finding, add a comparable `baseline` with its own `eligible`, `affected` and `evidence`. Fewer affected cases per eligible case is better. Include `observed_at` with offset when measuring on the HKT publication day. A version other than the published commit needs `exposure_evidence` linking the observed installation to that change. A merge time alone cannot establish adoption.

The five-minute sender syncs observations from validated files and retains the digest receipt. For new slots with recommendations, it submits observations and recommendations together. Attach a historical recommendation to its existing card using `link-memory --key KEY --file memory.json`. Label retrospective predictions as reconstructed from the original proposal.

For a review of coordination, read the selected harness's `coordination_receipts` when `operational.coordination_receipt_version` is present. Report wait deadlines and undelivered requests separately. Only the runtime's acceptance evidence establishes the work outcome.

For task Token coverage, read `unattributed_usage.reason_counts` from the efficiency export. Cite the observed reason and the number of affected records. Older cached reports may lack native claim receipts or coordination counts. Refresh the deterministic report for that date when the review needs those fields, and keep the earlier frozen evidence with its original review.

1. State date/window and coverage first. Keep primary YonBuddy metrics separate from Codex/Claude secondary metrics. Preserve unknown outcomes, sample counts, stale roots and wrapper-visibility limitations. Tool failure, model failure, business failure and speculative improvement are different findings.
2. Join repeated local pain points with Radar mechanisms by canonical primary URL/repository identity; deduplicate repeated 8-hour batches. A hot external release without a local use case does not by itself justify a new skill or project. Follow the user's existing scope rules; do not add security/privacy/redaction proposals without an explicit request. Verify only the primary documentation needed to substantiate a shortlisted recommendation, and label unverified or prerelease capability.
3. Produce up to three prioritized actionable candidates in total, allowing zero: new reusable skill, bounded engineering project, or existing skill/plugin optimization. For each retain stable candidate key, local evidence locators and call IDs, relevant Radar sources, existing capability overlap, intended user outcome, minimal next action, acceptance checks, and evidence limits. Separate measured facts from AI inference. A recurring procedural workflow is a skill candidate; reusable executable stateful integration is an engineering candidate. Explain why an existing owner cannot simply be improved before proposing a new owner.
4. Carry forward the candidate registry with proposed/needs-validation/accepted/in-progress/done/discarded states supported by actual task evidence. Do not pretend that an idea has been installed, created or verified. For every actionable repository change, supply the execution scope described below. For an unresolved idea, record the missing evidence or dependency in the registry.
5. Save actual artifacts in the fixed output folder and checkpoint their paths. Use an independent JSON/file validator and an independent readback for completion under the runtime rules; missing sources stay explicit and may yield a partial review. Do not replay historical business writes to manufacture a regression. Record the actual outcome and Git evidence when source changes are authorized; daily observations require no empty Git commit.

This review does not modify the existing eight-hour Radar schedule, repost its news, or replace deterministic metrics with AI quality scores.

## Implement improvements and measure the outcome

For a change ready to implement, include `title`, `change`, `memory` and `execution` in the recommendation. Specify the owner's GitHub `repository`, target `branch`, exact repository-relative `paths`, existing Actions `workflow` filename and a concrete `acceptance` criterion. Keep the same problem ID across rounds. If the analysis finds no actionable change, finish the review with an empty recommendations array.

After validation, the Windows sender submits the review to Oracle with `yonclaw-telegram submit-eval --batch daily-eval-YYYY-MM-DD-HH@HOST --file review.json`. This scheduled route has standing owner authorization. The executor implements each scoped change, pushes its candidate branch for CI, then fast-forwards the publication branch to the exact commit that passed. Failed CI leaves the candidate and its failure receipt available for the next review. An exact repeat links back to the existing attempt.

At the next slot, read `yonclaw-telegram history` or its synced snapshot. Use the previous attempt's commit, CI result, and actual usage to decide whether to keep, refine or revisit the change. A published commit records delivery. Evidence from later eligible cases establishes its effect.
## YonCode strategy review

Read the YonCode section of report.md before diagnosing MCP. Compare eligible assignments, actual invocations and unknowns. Check missed examples against original scope, availability, identity, historical evidence and restrictions. Separate a justified exception from an avoidable detour. Inspect the cited session lines for the first divergent action. Report business acceptance separately from session outcome. Never treat catalog mentions, refresh alone, or a supplied knowledge hint as completed work.
