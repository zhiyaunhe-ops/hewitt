# Manage deliveries from DSH or an MCP client

Call `toolkit({})` in the project workspace to see the assignment queue and the issues in its bound Excel log. To ask about an existing issue, use its `item_id` rather than creating another assignment:

```js
toolkit({plan: {item_id: id, operation: "show"}})
```

To start separate, authorized work, supply a stable key and a checkable result:

```js
toolkit({assign: {
  key: "release-notes", title: "Draft release notes",
  brief: "Compare the two release manifests.",
  criteria: "List each changed component once."
}})
```

Pass one operation at a time: `status`, `assign`, `release`, `plan`, `step`, `review` or `review_delivery`. Workspace and project selection go outside the operation. From Codex or another [stdio MCP client](../README.md#one-workspace-across-clients), supply the authorized absolute `workspace` in every call. The Python bridge CLI keeps its existing action names.

Local `toolkit.assign`, `task_create_task` and `task_add_item` calls wait in the caller for up to 45 seconds to enter a write transaction. This is not a durable background queue. An `intake_busy` timeout means the write never began. An assignment commits its workspace route, queue, item and resource metadata together. If the reply was lost, check `status` in the same workspace and project with the original key before retrying. Identical assignments reuse that item; changed content conflicts. Check for an existing parent before repeating a standalone task creation.

## Default dispatch to YonCode and YonCode global setup

- In DSH, treat substantive execution work (multi-step code/file/Excel work, BIP/browser operations, data reconciliation, imports and audits) as YonCode dispatches via `toolkit({assign: ...})` by default. Handle quick read-only lookups, scoping and independent evidence reviews directly in DSH.
- YonCode CLI discovers user-level MCP servers from `~/.yoncode/mcp.json` (or `~/.yoncode/settings.json`), user-level skills from `~/.yoncode/skills/<name>/SKILL.md`, and global/workspace instructions from `~/.yoncode/AGENTS.md` and `<workspace>/AGENTS.md`. Project `.mcp.json` applies only inside that workspace, and `.claude/skills` is not read by YonCode CLI; run `install.ps1 -RegisterMcp` (and link additional operational skills into `~/.yoncode/skills`) so dispatches to any workspace retain tools and instructions.
- Keep headless `dsh --profile supervisor` sessions separate from DSH Desktop (`workspace.json`): opening a headless supervisor session in Desktop holds its write lock and switches `agentPreset` to `standard`, which breaks one-shot supervisor runs.

## Use the normal dispatch path for candidate tests

A new isolated MCP validation is an ordinary `assign` task in its isolated,
existing absolute workspace, not a separate ACP launcher or an operator permit.
Configure the candidate MCP using the provider's supported workspace settings
before assigning; do not modify the installed service used by active work.
Select the isolated workspace and a stable key, state the candidate commit and
read-only or authorized UAT objective in the brief, and require actual provider
session and server-side tool-call evidence in the criteria. The same DSH owner,
Executor, existing host policy, provider capacity and receipt handling apply.
A direct stdio or standalone ACP diagnostic is useful for troubleshooting, but
cannot satisfy managed YonCode acceptance. If the configured provider cannot
isolate the candidate MCP in that workspace, report the exact limitation rather
than launching an alternate acceptance runner or changing host policy.

`one_shot` exists only to execute a current original Workbench item once when
its recurring automation is disabled. It is not a different launcher or a new
approval system. New work and isolated candidate tests use `assign`.

## Read the right source for each decision

The overview uses the `toolkit.overview.v1` format. For each stable item ID it reports three distinct facts:

- **Business:** the exact status, progress and sync note from the **Issue log** row, with its row number. The file ID is pinned in private configuration (`issue_log.file_id`); on Windows the reader verifies the mounted file's Drive ID before and after reading it. The source includes the time the mounted copy was modified and read. If it is unavailable or has been replaced, business status is unknown. The local mount can lag Drive.
- **Execution:** the local Toolkit item's actual state and recorded evidence. A sheet cell or a returned agent message cannot complete a technical check.
- **Member decision:** the latest signed receipt mirrored from the member portal. A blank receipt means no decision is recorded locally. A worksheet entry cannot sign for a member.

Match by the hidden **Task ID** (including `intake:<UUID>`), never by title or step order. Inspect `attention` and `unresolved_rows` before reporting a discrepancy. Two rows with the same ID stay unresolved. A reported issue without a local item is not authority to start work. On a workspace without a bound log, `issue_log` is null.

## Select the workspace and project

The tools use the current session's working directory. If the user authorized a different directory, pass its absolute path as `workspace`. If a host has no working directory, this argument is required.

Omit `project_tag` to use the workspace's configured default; new workspaces are unlabelled. Pass `project_tag: "Release"` to select that project or `project_tag: null` for unlabelled work. Repeat the same selection for status and review. The same key in another workspace or under another label is a *different* assignment. A label groups work for reporting. It grants no browser, Oracle or publication permissions.

## Fill vacant seats from the original queue

With resident ordinary dispatch enabled, the primary queue and authorized workspaces take turns, one original per queue per round. A queue with more work can fill the remaining seats without a separate poll. Plan steps are a checklist, not additional claims. A return triggers settlement of the exact execution; an unknown exit still holds its seat.

The owner commits up to ten already waiting ledger commands together. Each keeps its own authorization, rollback and durable acknowledgement. An approval failure waits for the original host to change or for new evidence. A repeated identical failure without a timed or explicit dependency also waits rather than replaying the same action.

## Split independent work within one assignment

YonCode can delegate independent ready steps through its native `Task` (`Agent`) tool without creating another Toolkit claim. Give each child a distinct output and keep shared files, external resources and dependent steps under one owner. The original session stays open to collect and check each child's result, then returns evidence by step. The Toolkit does not introduce an additional tool or per-item approval. Handle only genuine host/provider confirmation requests through the supported response channel; member sign-off stays on the project page.

Delegation requires a configured child model at or below Sol and a child profile with explicit low or medium `effort` that inherits the existing configured execution policy. The native tool takes the profile as `subagent_type` and the model as `model`; it has no per-call `effort` argument. The managed Billion Context launcher maps YonCode's `default`, `pro` and `mini` aliases to DeepSeek Flash; none establishes the Sol cap or an enforced child effort tier. With that launcher configuration YonCode performs the work directly. Concurrent Toolkit assignments are independent of this child-model requirement.

## Follow a return through acceptance

- Use the `plan` operation to record the breakdown for an existing item ID and `step` to update a step. Keep titles and steps suitable for the project's readers; keep private instructions and evidence in the brief or review.
- A YonCode reply sets the item to **needs_verification**. Use `toolkit({status: {key}})` to read its checkpoint, session ID and reply. New handoffs request a `toolkit.return.v1` receipt for the assignment ID and all outstanding delivery keys. An observed result requires source, summary and matching typed expected/observed values; partial or blocked results require a next action. A malformed receipt leaves the raw reply and an error for review. If a genuine host/tool confirmation cannot be resolved through its supported channel, preserve the raw error and return it for review; do not mark the assignment complete. An expired or interrupted claim needs inspection before retry.
- Each dispatched YonCode turn registers a provider attempt before opening the workspace. Its request ID and generation locate an atomic `run.json` under `<ledger-directory>/dsh-attempts/<request-id>/`; `list_attempts` and `inspect_attempt` expose the saved record. The original process handle is checked after workspace cleanup. Only an observed integer exit code establishes `finished/failed`; a missing handle, a still-running process or an inspection error leaves termination unknown. A reply, adapter exception or expired lease does not prove the process stopped. Existing business checkpoint fields survive the new turn. Historical attempts without these records remain unknown.
- Use `verified` only for the entire assignment. For an SAMPLE YonCode return, compare every delivery with the original criteria. Send `item_id`, `generation`, `request_id`, `source`, `summary` and identical typed `expected`/`observed` business values in `evidence`. Match the original observed result (a map keyed by delivery for multiple results). For a batch, cover every key in the actual dispatch; deliveries already completed or accepted by a member before dispatch stay credited. Never use "no write", process exit, a matched negative acceptance or a partial return as a pass. Independent preconfigured validators retain their own readback path. Member sign-off stays separate.
- To pin configuration before dispatch, set `assign.config_target`, for example `{"template_id":"T","version":7,"fields":{"amount.required":true}}`. Return persisted values in `observed.config_readback`. The host checks the ID, version, fields and types. For VAT save/reopen assignments, `observed.bill_readback` contains separate `save` and `reopened` records with matching code, currency, attachment count and net/VAT/total. A negative control can pass when the intended business observation matches.
- A new receipt, answer or evidence revision wakes supervision. With no change, one probe can lead to one review, not an endless probe/review loop. Backstop checks after 15 minutes, 1 hour and then 6 hours cover conditions outside the ledger. In the HUD task drawer, rate a particular judgment and state why. Feedback is local guidance for subsequent reviews within the selected scope, never business evidence or a dispatch instruction.
- For an uncertain YonCode assignment use `review` with decision `resume`, the exact `expected_attempt`, and a note describing what to reconcile. The preflight rejects an unknown exit, mismatched provider receipt, or missing exclusive resource. The existing DSH daemon atomically retains the resource and claims that original item. A fresh YonCode session performs **read-only verification**, using the deployment's existing tool policy so permitted MCP reads can run. The task scope prohibits writes and replay; actual host/tool confirmations still apply. A configured PLAN policy stays PLAN. Legacy queued PLAN requests also stay PLAN.
- After independently reconciling the previous effects, use decision `continue` with the exact `expected_attempt` and `expected_request_id`, a bounded remaining `objective` and `criteria`, and `evidence` containing `item_id`, `generation`, `request_id`, `source`, `summary`, and matching typed `expected`/`observed`. This resumes the **same original item** under existing authorization. It retains the checkpoint, immutable reviewed evidence, conflict protection and terminal execution history. It does not mark the business result complete. If the prior effects remain unknown, request another targeted verification instead of continuing a write.
- Requests are bound to their purpose, route, policy, original generation and goal/plan revisions. Identical submissions are idempotent; a different objective, evidence or policy cannot silently replace an existing request. The dispatcher rechecks the binding at claim and immediately before provider launch. `status` exposes the request and disposition without its claim token. Legacy `retry` is for known blocked work; unknown DSH work must not use the old drop-and-reclaim route.
- A rejected request does not dispatch anything: read its reason and inspect the original assignment. If the dispatcher stops after claiming but before it can prove that the new executor finished, the new generation becomes uncertain and retains the same resource. Recovery never invents a prior receipt.
- If the reviewed checkpoint, plan or binding changed, explicitly replace a **rejected** request by supplying its `replace_request_id` and `expected_request_revision` from status with a fresh review. The host archives the prior contract and atomically advances that request's revision after rechecking termination and current scope. A stale replacement, queued request or claimed request is rejected; normal duplicate submission never changes authority.

When a manual item must keep an exclusive resource during recovery, use the Runtime's
[`resume_item` entry](../runtime/README.md#保留资源的人工任务接手) after inspecting the old
attempt. It returns a new owned claim for the caller to execute; it does not start a YonCode
thread. The DSH `review(retry)` operation retains its existing requeue behavior and releases
the resource before the worker's next claim. Local process termination does not establish
that a remote browser run has stopped or that business validation succeeded.
- For an installed batch, use `release` with the configured batch reference in its bound workspace and project. It returns the existing IDs on repeat. `review_delivery` records a verdict against an original deliverable, not the worker packet. Other workspaces do not inherit this batch.

## Connect the Windows plugin

From the Toolkit checkout, bind a new installation to a ledger and its primary workspace:

```powershell
python -X utf8 dsh/configure.py <ledger.sqlite3> <primary-workspace> <billion-context/contrib/yoncode>
```

New primary queues start unlabelled. On an existing installation, use the same ledger and primary workspace to preserve the queue, project settings and active work. Workspace defaults live in the binding's `workspace_defaults`, keyed by absolute directory. Both clients read the [same binding](../README.md#one-workspace-across-clients).

Install with the bundled CLI on Windows DSH NEXT 2.0.24 (PowerShell 7):

```powershell
$app = Join-Path $env:LOCALAPPDATA 'Programs/DSH NEXT'
$env:ELECTRON_RUN_AS_NODE = '1'
$env:DSH_HOME = Join-Path $HOME '.dsh'
& "$app/DSH NEXT.exe" "$app/resources/app.asar/lib/desktop-cli.js" plugin --profile desktop add (Resolve-Path ./dsh).Path
```

Use `--profile headless` for the CLI profile. Configure its model sign-in or API key through DSH. An already open Desktop loads the new tool names at its next plugin load; let active conversations finish before restarting it. The bridge CLI reads the new routing code on each invocation:

```powershell
$config = python -c "import sys; sys.path.insert(0, 'runtime'); from workspace_tool import binding_path; print(binding_path())"
@{workspace=(Get-Location).Path} | ConvertTo-Json | python -X utf8 dsh/bridge.py $config status
```

For an MCP-only installation, run `python -X utf8 dsh/bridge.py $config serve` from the Toolkit checkout in a persistent service or terminal. This dispatcher picks up both the primary queue and workspaces registered later, even after the client that submitted the work exits.

Existing CLI batch scripts that pass neither workspace nor project still address the configured primary queue. Ready items run concurrently, even when they share a queue and workspace. Each claim opens its own YonCode session (or resumes that item's checkpoint) and can finish after DSH closes. The dispatcher lock prevents duplicate polling processes; the ledger enforces per-item ownership, dependencies and budgets. Separate queues, workspace copies and compression services are not required for parallel turns. Assign distinct outputs to concurrent writers; sequence work that must edit the same file or operate the same page.

## Publish a member board

A configured publisher sends only the board's project label, public titles, states, tracking references and activity times to the member portal. Its `board_project_tag` selects the *exact* project label across the ledger. Untagged or differently tagged items are excluded. The SAMPLE deployment serves `/delivery` and `/api/sample-delivery` to authenticated project members. Private briefs, paths, replies and evidence stay out of the board.

The primary worker refreshes this projection on change and sends a heartbeat every five minutes; an offline worker leaves the last snapshot in place. Optional `member_board` settings start the separate member sign-off service. Only the deployment's own settings can enable Oracle receipts, publishing or a pre-authorized browser batch. To combine historical dispatches with live deliveries, configure `history.session`, `history.directory`, and `history.node` for the DSH v4 log, brief directory and a Node executable with Zstandard support. A historical job is linked by its registered source file; a finished run is not business acceptance.

## Keep a shared Excel issue log in sync

Enter an issue on **Issue log** and choose its status. Reporter, date, description and attachment are optional. **Delivery steps** groups the current breakdown under each task; expand a group to see what is verified and what is still open. Only a signed decision from the member page can mark an issue **Accepted**.

In cloud-managed projects, the portal host reconciles the bound Drive workbook every five minutes. A valid new row receives a stable intake key; the DSH member-board service mirrors its ID and issue details into the local Toolkit. Technical progress travels back to the workbook. See [cloud ownership and recovery](CLOUD_ISSUES.md). Keep the desktop workbook writer off in this mode.

For a desktop-only project, copy [the empty issue log](templates/Issue%20log.xlsx) into the shared folder and configure `issue_log.path`, `issue_log.intake` and the verified Drive file ID. Run `python -X utf8 dsh/issue_sync.py <config.json>` as the Drive user. For a read-only comparison with the designated business source, run `python -X utf8 dsh/business_sheet_sync.py`. Its optional `--apply` now uses the regular sync path; it no longer sets technical verdicts, rewrites steps or supersedes issues from a sheet snapshot.

Keep the workbook's two sheet names, headers and hidden ID columns. Blank or unknown statuses are skipped. If someone changes both sides between passes, the **Sync note** displays the webpage value; enter **Use Excel** or **Use webpage** in that cell to settle it. The last successful run is recorded in `issue-log-sync-status.json` beside the ledger. A locked or offline workbook waits for the next run.

### YonCode 派单暂停与恢复

YongGPT 提示重新扫码时，调度器在认领前暂停新派单，保留在途执行与回执处理。Windows 弹框中选择“否”会继续暂停并在 15 分钟后再提醒。登录成功后选择“是”，先放行下一条符合条件的原项。暂停标记与绑定文件同目录、扩展名为 .login-required，重启后仍生效。业务系统登录失败只按原任务处理。

连续 3 个以上游故障结束的回合（310071、断流、空 SSE 或隧道连接失败）触发 300 秒退避，之后单项试运行。每回合只计一次，早先的工具调用不抵消末尾断流；重试后正常返回则清零。恢复不重放历史写入。SAMPLE 表单使用已有 runSteps 和保存回读脚本，写入不明先按单号核对。

### 吞吐反馈和内存保护

在 Windows 的 memory 模式，派单、恢复、独立复核需要至少 3072 MiB 可用物理内存和 16384 MiB 剩余提交额度。任一不足就等下一次采样；不释放未核明的席位，不中止在途任务。这是新启动检查，不能阻止已启动的进程继续申请内存。

调度器只统计自己启动的 YonCode 会话。最近 5 分钟至少有 20 个输出不少于 128 token 的完整请求时，每 15 秒按有效输出速度中位数调整新启动间隔：低于 40 tokens/s 调到 60 秒；40 至不足 50 时至少间隔 20 秒；达到 50 后每次缩短 10 秒，最短 10 秒。样本不足时使用原间隔。服务错误、登录和内存限制独立生效。

在 serve 日志查 YonCode rate。effective_tps 包含排队等待时间；first_chunk_s 是能匹配到的客户端首个消息或思考片段延迟，不是服务端首 token 指标。运行中不保存提示词、消息或工具输出到速率日志。
