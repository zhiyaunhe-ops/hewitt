# Hewitt · Skill and Plugin Evaluation

Daily metrics for repository-backed skills using observed yonclaw (YonBuddy), Codex and Claude session logs. The evaluator computes deterministic tool activity and provider-reported session usage; the runtime separately projects accepted work-item outcomes, lifetime time and Token efficiency from task records. It uses no AI model, semantic judgment, scheduled task or background job.

**Scope.** yonclaw is the primary harness (`primary_log_source: yonbuddy`) because it is where the work happens, so its sessions alone form the usage denominator. Codex CLI and Claude Code are registered as secondary: still parsed, still reported in `coverage.sources`, never mixed into a usage share. Log roots are resolved at run time and every report prints a **Log roots** table (path, role, files, latest write, `(missing)`), so a moved harness reads as a coverage gap instead of a silent zero. `--check-logs` lists unregistered candidates with the first record's `type`; `--adopt-logs` registers the ones you accept.

## Reading map

| Task | Owner |
|---|---|
| Recheck bill arithmetic and save/reopen history offline | [Bill replay](bill-replay.md) |
| Inspect Windows DSH browser calls, finish attempts and Recorder outcomes on Oracle | [DSH evidence sync](#dsh-browser-evidence-on-oracle) |
| Run the daily AI review with the existing Radar | [Daily review](daily_review.md), [source configuration](daily_review_config.json) |
| Run an evaluation from an agent | [Skill evaluation](skill-evaluation/SKILL.md) |
| Change scope or log roots | [Configuration](config.json) |
| Find a log root that moved | `eval_runner.py --check-logs` |
| Change exact per-skill function markers | [Profiles](profiles.json) |
| Change log parsing or aggregation | [Evaluator](eval_runner.py) |
| Hand a day's failures to durable work | [Task bridge](tasks_bridge.py) |
| Validate evaluator parsing and metric calculations | [Checks](tests/) — Luna owns development testing |
| Read the most recent generated evaluation | `data/latest.md` and `data/latest.json` |
| Read the attribution of a day's failures | `data/<date>/triage.md` and `data/<date>/triage.json` |
| Review unused startup skills and tools | [Context injection review](#context-injection-review) |
| Apply the local YonBuddy skill profile | [Profile applier](apply_context_profile.py), [profile](context_profile.json) |
| Maintain the single optional-skill discovery entry | [Optional skills](optional-skills/SKILL.md) |

## Manual execution and offline backfill

### DSH browser evidence on Oracle

Every five minutes Windows projects native DSH browser-ai calls and results from session v4 into a pending packet. The DSH SSH plugin uploads it to the saved `example-host` host. Oracle commits the packet to SQLite before Windows advances its local cursor. The event identity is the source host, harness, session ID and native sequence. The receiver preserves each distinct Recorder readback with its observation time and verification references.

Count finish **attempts** from native calls. Join receipts by session and call ID to count rejections or outstanding receipts. Count each touched run once by its last observed Recorder state as of the requested time. A missing readback is `unobserved`. Scope DSH activity to its own source. The daily review can read the returned HKT report under `%LOCALAPPDATA%\YonClaw\eval-sync-v1\state\reports\YYYY-MM-DD.json`.

On Oracle, run `python3 ~/.local/share/yonclaw-eval-sync-v1/bin/dsh_sync.py report --db ~/.local/share/yonclaw-eval-sync-v1/ledger.sqlite --host HOST --from START --until END --observed-as-of READBACK_TIME`. Supply offset-aware times. The event window includes START and excludes END. The observation cutoff includes readbacks at READBACK_TIME. A packet replay reuses the native identities and receipt hash.

The Windows task `YonClaw-DSH-Eval-Sync-5min` starts `pythonw.exe` from the collector's Python installation. Its action uses the following arguments to run PowerShell 7 without allocating a console and to return the sync exit code to Task Scheduler. Use the absolute installed paths for `pwsh.exe` and the wrapper.

```text
-I -c "import subprocess,sys;sys.exit(subprocess.call(sys.argv[1:],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW))" "<path to pwsh.exe>" -NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "<path to sync-dsh-eval.ps1>"
```

Install the wrapper and its sibling `dsh_sync.py` in `%LOCALAPPDATA%\YonClaw\eval-sync-v1\bin`. The collector Python needs `zstandard`. The Oracle copy of `bin/dsh_sync.py` uses the standard library and receives uploads in `../inbox`. The wrapper accepts `-Since`, `-Python`, `-SourceHost` and `-StateDir` for another Windows installation. Keep a consistent host name and bootstrap date for each state directory.

The toolkit's Windows `install.ps1 -All` upgrade refreshes the sync wrapper when it is already installed in the standard location. Windows reviews its session logs locally and keeps the detailed daily reports and efficiency exports on this host. Each pass archives validated slot conclusions on Oracle, imports observations and refreshes the local improvement history. Scheduled fixes record their problem ID, rationale and expected outcome in the repository commit. The [daily review guide](daily_review.md) describes how the scheduled reviewer uses it.

To inspect a delayed transfer, compare the Windows scheduled task's last run with `state/last-delivery.json` and the report's `latest_intake`. The pending packet survives a lost SSH connection or a missing acknowledgement. The next trigger resends it. `window_coverage` states whether the report window falls inside the dates collected. Use `tools.<name>.error_codes` to trace a product's tool failures and `attempts` to find the source session and native sequence for each finish.

Requires Python 3.11+ and Git. Run commands in this directory. Testing and evaluation execution belong to Luna under the user's global instructions.

```powershell
python -X utf8 eval_runner.py --inventory
python -X utf8 eval_runner.py --date 2026-10-26
python -X utf8 eval_runner.py --from-date 2026-10-20 --to-date 2026-10-25
```

Without a date, the evaluator uses the previous complete HKT day (00:00 inclusive to next 00:00 exclusive). Every report states its own window in `window.completeness` (`complete` or `partial`) and `window.mode` (`single-day` or `backfill`); a day that is still running is `partial`, and a `--from-date/--to-date` run carries the requested range. Backfill works only while the original logs remain available. Reports for a date are recomputed on rerun; source logs are unchanged. Each report includes generation time, evaluator hash, skill hashes, evidence locators and source coverage. The operating system locks `data/run.guard` for each writer and releases it when the process exits. A marked `data/run.lock` directory also excludes older evaluators. The next run can reuse that directory after interruption. A legacy PID file at the same path still requires inspection.

### Backfill entry point

There is no scheduled job: the machine is not always on, and a daily timer would silently stop. Backfill is an explicit command, run by the person or agent who notices the gap - the first interactive session of a new day, before comparing two days, or after a long offline period.

```powershell
python -X utf8 eval_runner.py --from-date <last-complete-date> --to-date <today>
```

Rerun the same range at any time; each day is replaced with its own recomputation, never merged. A date whose logs have already been deleted stays uncovered, and its report says so instead of reporting zero failures.

## Scope

The skills-manager registry supplies the upstream Git URL. Skills whose upstream belongs to `owners` are included even if their installed directory belongs to the common backup repository. Additional configured checkouts expose skills under their root, `skills/*`, or one child directory. Newly installed skills with matching upstream provenance are discovered at each run. A plugin containing several skills retains both repository identity and per-skill results.

Explicit priority entries include `session-log-recovery` and `advanced-print-template`, even where installation metadata has no independent repository. They are labeled as local priorities, not misreported as independent repositories. Local imports without upstream provenance appear as excluded candidates; add their actual repository or explicit priority path after establishing ownership. Third-party bundled plugins are outside the requested scope.

## Context injection review

Use observed usage to decide what belongs in startup context. The daily evaluator's owned-repository scope excludes third-party bundled skills, so its zero counts cannot establish that every installed or injected skill is unused. A full catalog review needs the skills actually advertised by the primary harness, their installed paths, and exact tool identities. Installed files, advertised descriptions, loaded instructions and callable schemas are different inventories.

For a 30- or 60-day review, state the requested HKT window, the actual retained log span, active days and distinct primary sessions. Keep today's partial window separate. A missing archive root or short retention prevents a claim of a complete month or two months of non-use. Count targeted reads, script execution and attributable MCP calls; catalog mentions do not count as invocation. Keep direct tool calls separate from operations embedded in a wrapper such as `functions.exec`, with call IDs and file/line locators to avoid double-counting.

### Decisions and priority

| Class | Startup behavior | Evidence needed |
|---|---|---|
| Common operations | Keep a small set of directly callable tools and concise descriptions | Frequent use across primary sessions, or required session operations |
| Specialized or infrequent operations | Retain discovery metadata; load the relevant instructions and schemas when needed | Low or zero observed use, with the window and detection limits stated |
| Retirement candidates | Review overlap and remove obsolete registrations deliberately | Sufficient retained history, known installation/exposure history, and confirmed replacement or lack of intended use |

Usage and replacement are separate dimensions. An invoked skill may still have a successor; a rarely invoked skill may own a unique capability. Record `replaced_by`, `replacement_scope`, remaining unique capabilities, and the intended startup disposition alongside usage. Confirm the successor's implemented behavior rather than matching names such as "recovery".

Zero observed use is a reason to review permanent exposure, not a quality score. Keep a way to discover rare recovery or project-specific operations. Rank candidates by measured startup size, replacement coverage, observed usage and required task coverage rather than raw tool count. Deduplicate repeated skill registrations by canonical path or content identity while preserving intentional variants and declared precedence.

## Apply the local YonBuddy context profile

`context_profile.json` owns the selected optional skills and the narrower log-diagnostic scope. `apply_context_profile.py` applies it to an explicit workspace. It moves the twelve cold candidates plus `session-log-recovery` from `.yonbuddy/skills/` into `.yonbuddy/optional-skills/`, preserving their scripts, references, assets and UI metadata. One short `optional-skills` entry remains in the active scan; its body links to the matching optional instruction file when a task needs it.

The Chinese `高级版打印模板` duplicate is archived under `.yonbuddy/skill-archive/`; the canonical `advanced-print-template` stays available. Its instructions and operational resources were byte-identical; only the original import marker differed. The kickoff compatibility alias was absent from the active YonBuddy roots, so the separate Codex installation is outside this change.

The applier narrows both the relocated log diagnostic and the existing `.skill-sources/session-log-recovery/SKILL.md` distribution source. Routine registered-task continuation routes to YonTask. Existing log-format and repair procedures stay available for actual transcript or native-index problems.

```powershell
python -X utf8 apply_context_profile.py --workspace <workspace>
python -X utf8 apply_context_profile.py --workspace <workspace> --apply --record-dir <task-record-directory>
```

The first command previews absolute moves and content hashes. The apply command preflights every source and destination before moving anything, saves the original edited bytes and planned paths in the task record, then records the applied result. Repeating against the resulting layout with a fresh record directory leaves file contents unchanged. A conflicting active/destination pair requires reconciliation; existing evidence is not overwritten.

The installed app-server `0.154.0-yy.1` lists false-policy skills as discoverable but does not expose their implicit-invocation policy in `skills/list`. This profile therefore uses separate scan directories instead of relying only on `allow_implicit_invocation: false`. It does not edit the Bridge-generated global `config.toml`. Verify the resulting native catalog before measuring input usage in a new YonBuddy session; catalog size and full input-token savings are separate measurements.

The evaluator also searches `.yonbuddy/optional-skills` for known skill identities so relocation does not erase future invocation attribution. This does not expand the daily evaluator to all third-party skills. Vendor restart or platform synchronization may reintroduce default directories; persistence across those operations is unverified. Recheck the native catalog after a client restart or deployment sync before attributing a changed token count to this profile.

## Workbench operational extension

The evaluation page reads dated cached reports on GET. A manual refresh runs the deterministic evaluator once under the existing run lock. At startup and on its wall-clock schedule, the resident dashboard or tray service also prepares missing complete past dates for the 09:00 and 21:00 HKT AI reviews. These background runs launch the deterministic evaluator. The scheduled AI session described in daily_review.md performs the synthesis. Reports are stored under evaluation/data/<HKT-date>. The page opens the most recent available complete day and supports selecting today's partial report.

Live/archive copies retain one identity per harness; the copy with the most observed calls is selected (skill-attributed calls break ties), so unattributed plugin calls are not lost.

Schema version 2 adds per-harness operational summaries and an observed-call ledger with harness, session and role identities. The existing primary-only skill metrics and denominator remain unchanged. Secondary skill metrics, repositories, exact MCP service groups and exact tool identities are shown separately for each harness; calls shared by several skills are deduplicated when rolling up a repository. Exact repeats and later-success groups are scoped to both session and full namespace/tool identity.

An MCP service group is observed transport identity, not proof of an installed plugin package or version. Third-party MCP calls can appear in this transport view even when the owned-skill catalog excludes their skills. Code inside functions.exec is not treated as a proven nested call; wrapped references and absent instrumentation remain coverage limits. Installed or mentioned names never establish invocation, and no-sample means unobserved under these rules.

Missing, stale or unreadable roots, unknown outcomes, absent timing samples and today's partial HKT window stay visible. Failure rate includes unknown outcomes in its denominator; timing includes harness overhead. Component evidence includes file/line and call IDs. An explicit triage action appends an idempotent evidence-backed work item to the existing skill-evaluation task; it does not enable execution or replay a failing call. The report is frozen in the task output folder when an issue is filed. The same failure identities reuse one item even after recomputation; changed failure evidence creates a new item, rather than silently replacing earlier evidence.

## Metrics and interpretation

### Outcome, time and token contract

The evaluator keeps daily tool activity, daily observed model usage and lifetime work-item efficiency separate. The efficiency unit is one bounded work item inside a task, not a whole project, tool call or conversation. Runtime efficiency uses a read-only database snapshot as of the selected HKT day end (or now for a partial day); report timestamps and coverage remain explicit.

| Dimension | Definition | Boundary |
|---|---|---|
| Outcomes | Independently accepted completions in the selected day, caller-asserted completions separately; first-claim acceptance and multi-claim completion counts | A continuation claim is not automatically a failure or redo; historical work-item versions remain distinct |
| Time | Lifetime time from item registration to acceptance, claimed wall time, explicit waiting/blocked time and remaining unclassified time | Claim time includes thinking/tools, not CPU time; no inferred phase split or off-lease work; missing timing evidence stays unknown |
| Native model usage | Per-attempt provider-reported input/output/cache usage, including failed or uncertain attempts; missing fields remain unknown | Do not combine session totals with attempt totals or add cache subsets twice; reported cost is retained only with known currency |
| Session-log usage | Observed usage by harness, session and record identity, with cumulative/per-request semantics and source locators | Missing baseline, resets, duplicate streams and midnight-crossing intervals stay visible; no proportional allocation or character estimates |
| Task linkage | Native attempt item ID takes precedence; log deltas require an entire recorded interval inside exactly one session-bound claim | Unbound/ambiguous usage is retained as unattributed; a shared session total is never assigned wholesale to a task or plugin |
| Efficiency | Per accepted work-item time/token metrics only for the explicitly covered cohort; show denominators and sample counts | Incomplete usage yields observed lower bounds and unknown full totals; compare similar project/kind/scope and never rank quality by a single score |

Daily AI review consumes these measurements and proposes improvements. It does not invent token costs, savings, billing discounts, redo causes or business success. The deterministic aggregation itself invokes no model. Old reports without usage or task evidence remain readable with a missing-coverage explanation.

Receipt-based task linkage requires a successful native claim receipt in the same physical session as the usage record. The receipt must match the runtime task, work item, claim generation, worker and original lease timestamp.

The tool-call and usage ledgers share the physical thread identity. A forked Codex rollout can include a prefix copied from its parent. The child header's `subagent_history_start_ordinal` marks where its own activity begins. Imported calls, receipts and usage before that boundary are excluded. Conflicting physical IDs outside the prefix leave task attribution unknown. Regenerate a dated report to apply this rule to older data.

A usage interval must fit entirely inside one matching claim. Unobserved identities or intervals, conflicting receipts, overlapping claims and intervals outside the claim remain in the unattributed reason counts.

Historical DSH attempts with incomplete provider data retain the observed fields as partial samples.

### Native collaboration receipts

The Markdown report and workbench show one receipt per native `collaboration` call in its own harness. Call and receipt lines share a call ID in the same rollout and HKT window. The ledger records `coordination_receipt` and `receipt_line`. The harness summary `coordination_receipts.calls` is the sum of five counts.

| Count | Required evidence |
|---|---|
| `confirmed_ack` | A spawn returns its task name, an agent listing returns an agent list, an interrupt returns the previous state, or a wait returns `timed_out: false`. For send and follow-up, an empty output requires a matching completed interaction event identifying the agent. |
| `wait_timeout` | A native wait returns `timed_out: true`. Another wait is a separate call. |
| `aborted_before_dispatch` | The native output explicitly records `aborted before dispatch`. |
| `transport_failure` | The dispatcher returns an explicit error, including a rejected tool request or a connection error. |
| `unknown` | Output is missing, unrecognized or contradictory, or an empty output lacks its interaction event. |

The existing tool status, timing, failure and acceptance metrics keep their own definitions and denominators. A collaboration acknowledgment establishes only the recorded tool operation. Older reports without `operational.coordination_receipt_version = 1` show a coverage gap until refreshed.

### Skill and tool activity

- **Invoked sessions / usage share:** distinct active sessions with a targeted `SKILL.md` read or skill script execution, divided by the primary harness's observed active sessions that day. Catalog/developer content and name mentions are excluded. A skill that is invoked only through MCP tools is matched by its declared tool identity instead (`"mcp": true` in `profiles.json`), because there is no file to read. A renamed skill keeps evidence from its previous install paths through `legacy_paths`, so a rename does not zero out a day. This measures adoption; eligible-task trigger recall requires labeled task opportunities and remains unmeasured.
- **Calls / failures / unknown:** skill-attributable calls, correlated to output by call ID. Known nonzero exit/error records count as failures; a zero exit is tool success. Missing output and output without a recognized completion signal are unknown. A later successful call does not erase an earlier failure.
- **Function counters:** exact script/tool markers identify observed function usage after activation. Missing function samples are `no-sample`. Instruction-only work is measured by skill loads, without guessing semantic behavior.
- **Timing:** call-to-last-output elapsed milliseconds with sample count, nearest-rank p50 and p95. This includes harness/scheduling time; it is not isolated service latency. A yielded call can have an output without a known terminal outcome.
- **Exact repeats and later success:** group identical canonical arguments and tool name within the same session. Count repeats, groups with observed failures, and groups with a later successful identical call. These are reproducible proxies; polling is not automatically a retry, and later tool success is not business recovery. Different sessions never form a recovery group.
- **Failure types:** the tool status comes from its own result envelope. A code-mode `Script completed` header records outer success, including when the script prints an old CI failure or returns a failed subprocess. A yielded wrapper has an unknown terminal status. A direct shell tool records its own process exit.
- **Command and workbook evidence:** each `command_results` entry retains its output line, outer status, observed process exits and any recorded workbook checks. An Artifact Tool exit printed by the export driver describes the exporter. A subsequent workbook validation receipt with a digest records the driver's reported check. A promise to check, a file path, and a successful wrapper leave workbook validity unknown. These observations add no tool calls. To decide whether to repeat a live export, use the runtime's `xlsx_range` validator on the saved file.
- **References / coverage:** missing local skill links, unavailable log roots, malformed lines, unreadable files, unknown timestamps and unparsed row counts are visible. A valid JSONL line does not imply a successful task.

The parser supports Claude content blocks and Codex/YonBuddy response items. It streams files whose modification time overlaps the requested day. Archived/live copies share session identity within a harness. Known telemetry/context rows are ignored and counted separately from unrecognized rows. The JSON tool-call ledger includes unassigned failures as well as attributable failures; skill totals can overlap for batched calls. Invocations made without a targeted read/script or recognizable loaded-skill function can be missed.

## Hand-off to the task runtime

Measurement alone does not repair anything. `tasks_bridge.py` reads a finished `report.json` and appends one triage item per skill with failures, carrying the report locator, error types and `file:line` + call ID evidence for each failing call. It calls the runtime's public CLI, so neither repository imports the other's internals.

```powershell
python -X utf8 tasks_bridge.py --date 2026-10-26            # plan only, writes nothing
python -X utf8 tasks_bridge.py --date 2026-10-26 --apply    # append items
```

Keys are `triage-<skill>-<date>` with a deterministic payload, so rerunning the same report is a no-op and a recomputed report surfaces as content drift instead of silently overwriting evidence. Nothing is scheduled: the bridge runs when a person runs it, and the runtime only makes the resulting work visible at the next session handshake. The payload lists at most ten call locators but reports the full `failures` count; triage reads the complete `tool_calls` ledger.

Triage is written next to the report it explains: `data/<date>/triage.md` groups every unique failing call ID by observed symptom, cites `file:line` plus call ID, and records either the existing test that reproduces it or a numbered regression case (`RC-nn`) with owner and offline-runnable expectations. `triage.json` carries the same grouping in machine-readable form. A per-skill task item is complete only when its calls are either attributed to a reproducible case or excluded with a stated reason.

## Design references and decisions

The first implementation borrows trace/event structure and deterministic measurement rather than installing an observability platform. These sources were read on 2026-10-26:

| Primary source | Relevant finding | Local decision |
|---|---|---|
| [OpenTelemetry GenAI conventions repository](https://github.com/open-telemetry/semantic-conventions-genai) | Defines GenAI/MCP spans, metrics and events; the old GenAI docs point here | Retain stable operation identity, timestamps, call IDs and error types in the normalized ledger; no SDK/server deployment needed for historical logs |
| [MCP tools specification: Error Handling](https://modelcontextprotocol.io/specification/2025-06-18/server/tools#error-handling) | JSON-RPC protocol errors and `isError: true` execution results are distinct error channels | Inspect both channels instead of treating a delivered result as success |
| [opentel-mcp core](https://github.com/Thirumalaiboobathi/opentel-mcp/blob/main/packages/core/README.md) | Instruments individual tool calls and exposes embedded MCP failures; includes repeat/failure tracking | Use as an implementation reference, not an installed dependency or a claim of maturity |
| [Langfuse Code Evaluators](https://langfuse.com/docs/evaluation/evaluation-methods/code-evaluators) | Supports Python/TypeScript deterministic checks and separates them from model judging | Keep counting and classification local and reproducible; omit AI grading |
| [AgentOps paper, arXiv:2411.05285](https://arxiv.org/abs/2411.05285) | Provides a taxonomy of lifecycle artifacts and data worth tracing | Preserve session, operation and evidence identity before adding richer evaluation |
| [Aegis, arXiv:2508.19504](https://arxiv.org/abs/2508.19504) | Analyzes 142 traces / 3,656 turns across five benchmarks, including agent-environment failure modes | Do not label all observed tool failures as defective skill instructions; first report their directly observed error codes |

This framework measures usage and operational failures. Task success, instruction compliance, eligible-task trigger recall, semantic root-cause attribution and answer quality are outside this version. Use failing-call file/line/ID evidence to drive later fixes and framework regression cases, without replaying business mutations.

## Work records

Use the YonClaw task runtime for new evaluation work, checkpoints, file locators and verification. Reuse the existing skill-evaluation task before creating another, and preserve the historical shared-reporter payloads and receipts without replaying or migrating them. Git commits and push evidence are recorded separately from local evaluation reports; a local report is not a remote receipt.
## YonCode 主会话策略统计

运行 `python -X utf8 evaluation/strategy.py`，查看配置的 `output_dir` 下 `strategy/latest.md`（前七个完整香港日）及同名 JSON。常规 eval_runner 日报也按同一逻辑输出。配置项 `yoncode_strategy.transcripts`（或 `transcript_roots` 多目录列表）指定主会话目录；`since` 按各类快车道首次可用时间设下限。同时支持统计高级版（NC Cloud）主会话的 `ncc_config` / `ncc_core` / `ncc_opening` / `ncc_master` / `ncc-local-lane` 快车道占比与裸 `browser_run` 报错。自定义配置不设此项时保留原统计。输出仅留本机。

要看今天已经回传、还没接续的原项，在仓库根运行 `python -X utf8 evaluation/supervisor_review.py --since 2026-12-16T19:27:05+07:00`，替换为带时区的起点。它按 `yoncode_strategy.supervisor_binding` 只读原账本。未配置绑定时常规日报省略这一节。统计覆盖该账本的 YonCode 回传，不按会话目录推断派工人或模型。

从每次待复核的原请求出发，按原项、代次、入队请求追到下一轮。目标一致指下一代检查点确实携带同一派工和目标，工具轨迹另按会话核对。只计窗口结束前的事件；日末尚未返回的执行可在周报接上。技术结项按同代 completed 去重。复核自述来自[原单接续规程](../runtime/SUPERVISOR-RETURN-ACK.md)中的 note，只有目标匹配且下一轮再次回传才关联上轮结果。缺标注、缺轨迹均不推断成失败。

同一轮连续三个独立调用的工具、已知参数、终态和结果一致时，标记一次 `repeated_tool_result`。缺参数时忽略简短回包。同一调用的流式更新不累计。先判断是否必要轮询；诊断不停止原执行，也不释放席位。跨轮多次返回是另一条抽查线索，不能单凭次数判断在重复探索。

**直续与结项效率**：L1 只计派工器提交的有原回传定位的条件续作，不计技术恢复。Astra 只计唤醒日志中与原回传匹配且记录了实际模型的独立复核轮次。历史日志未记模型时单列，不能用当前设置倒推。复核给出定论后，按后续实际启动且目标一致的实施、核验、调查分类；原两段标签保留为动作未标注。

技术结项按窗口内原项完成事件去重，从该项第一次有 YonCode 会话的执行算到结项，含此前等待和跨日轮次。每项 Astra 轮数仅取可归因的复核；有无法归因轮次的原项不参与均值。耗时分组按是否执行过 L1 区分，使用 L1 后又请 Astra 复核的仍属于 L1 组。返工率按逐次接续计算，分母为下一轮明确标注定论、推进、未推进或返工的已传达目标；分子为明确标注返工的次数。数据不足时看原项证据，不据速度推断贡献。

高级版按原任务中的版本或项目标识、run_begin 的高级版标签或实际 NCC 调用识别。会计科目、模板设置等通用词不区分版本。高级版会话单独统计，不参与原有路径命中率、调用表和会话对比。配置 transcripts 时，其他目录只补充高级版样本，同名会话优先取主目录。

以会话开始时间归日，含会话后续事件。按派工 key 合并重试，缺 key 按会话；跨日汇总重新去重。规则只筛候选，不裁决授权与业务结果。UI / 脚本 / 审批标签看原项文字，排除只读、诊断和混合审批变更；发起 plan、preview 或 apply 才算进入配置流程，未检查命令是否执行成功。Ego Kit 看 bip 调用、browser_run 内联导入或同会话先成功写入后调用的文件，未见文件内容列未知。Handbook、知识查询、原生字段和预测按明确要求筛选。完全相同检索再次发起是重复探索线索，不等于已有路径适用。按路径比较完结会话，不据此推断节省量。JSON 的 hits、repeated 和 invalid 为原会话行号。

快车道尝试按原始 tool_use 与工具返回 ID 关联。被本机 hook 拦截的命令列出原因和回执行号，不算实际执行。适用项如仅被拦截、未另行进入变更流程，则单列，不计入漏用分母。界面中的“被拦截”仅追踪快车道命令。


浏览器脚本：按可见源码统计 ui、bip 或旧库导入，单次 browser_run 去重。固定等待是源码中的数字等待调用点，非运行次数。首次调用含参数校验和 Hook 拒绝；有 executionId 时关联 run_get，回包 ok:false 计失败，未取得终态列未知。browser_summary.mcp_by_key 和 task_span_ms 统计窗口内含浏览器调用的会话，跨度从同 key 最早开始到最晚结束（含间隔，缺结束时间不计），不代表业务已通过。
