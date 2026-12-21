# Hewitt Runtime

热力图支持活跃时间、轮数与 Token，按 Harness 和模型筛选；Hewitt 提供调度记录，不是执行端。活跃时间按 HKT 有执行活动的分钟去重，轮数按各端有证据的独立轮次累加。Codex 使用交互会话中的用户轮次，YonCode 按有进展或返回证据的请求，DSH 按 turn/start，Antigravity 按用户输入步骤。

## Superagent extension (0.7)

0.8 adds a standalone [GitHub source, automatic Router and durable reply service](SERVICE.md).

Source admission, Router MCP, mandates, thread context and bounded concurrent workers are
documented in [SUPERAGENT.md](SUPERAGENT.md). Existing direct task and single-worker APIs remain
available; network sources and automatic Router wake-ups require host integration.

让业务目标跨 Claude / Codex / YonClaw 会话持续推进。任务状态存入 SQLite，浏览器操作与知识继续由 Chrome AI Recorder 负责。Python 3.11+，仅使用标准库；无需 npm install。

| 要做的事 | 入口 |
|---|---|
| 交办目标、看进度与交付、回答问题后继续 | [业务工作台与自动接续](#业务工作台与自动接续) |
| 一页看任务、Token、三个工具的评估与 PR | [Hewitt HUD](#hewitt-hud) |
| 查看 Agent 接单、时长和产出目录 | [接单统计与产出目录](#接单统计与产出目录) |
| 查看技能、插件工具组的调用、失败与证据 | [工具评估](#工具评估) |
| Windows 常驻托盘、登录启动、退出 | [Windows 托盘](#windows-托盘) |
| 项目标签、做着好玩、已完成收起、章节跳转 | [项目标签与目录](#项目标签与目录) |
| 评估哪些参数应由 AI 管控 | [用户界面与 AI 管控职责](ARCHITECTURE.md#用户界面与-ai-管控职责)（设计建议） |
| 排查零项、假排队与无推进，查看已修复边界和后续方案 | [接单、派工与持续推进](DISPATCH_LIVENESS.md) |
| 让 agent 接续已有任务 | [接入现有-harness](#接入现有-harness)、[任务 Skill](yonclaw-tasks/SKILL.md) |
| 查看真实运行会话、关联领取与强制执行边界 | [真实会话与领取约束](#真实会话与领取约束) |
| 调用任务工具 | [CLI 与 HTTP](#cli-与-http)、`runtime.py` 的 `ACTIONS` |
| 将 Recorder 验证结果交给任务层 | [Recorder 接入](#recorder-接入) |
| 自动派发已有 harness 命令 | [命令 worker](#命令-worker) |
| 自动接续、事件唤醒与真实模型调用 | [P0 自动推进](#p0-自动推进) |
| 输入变化、增量计划与异常恢复 | [P1 变化与恢复](#p1-变化与恢复) |
| 修改代码或运行回归 | [开发与验证](#开发与验证) |
| 多台机器共享任务与状态（Oracle 方案） | [Oracle 任务中心方案](ARCHITECTURE.md#oracle-共享任务与状态方案尚未部署) |
| 对标长期代理、查看已实现边界与后续方向 | [持续代理架构](ARCHITECTURE.md)（P0/P1 已实现，P2/P3 为建议） |

## 架构与范围

```mermaid
flowchart LR
    H[公司 YonClaw / Claude / Codex] -->|Skill / MCP / CLI| T[Persistent Task Runtime]
    T --> DB[(SQLite: Task / Item / Checkpoint / Events)]
    H --> R[Chrome AI Recorder]
    R --> M[MemoryRun / 业务核验 / 知识反馈]
    T -->|GET 已结束的 MemoryRun| M
    W[可选 command worker] -->|JSON stdin / stdout| H
    W --> T
```

- **Task** 保存目标、进度和暂停状态；一个 Task 可以关联很多次 MemoryRun。
- **Item** 是可领取工作单元。直接追加使用稳定业务键和已有 item ID 依赖；声明式计划使用稳定逻辑键，Runtime 为变化部分创建新的物理 item，保留历史版本与累计尝试记录。追加新批次会重新打开已经完成的任务。
- **Checkpoint** 保存接续上下文。它不等于业务完成，也不会自动转成 Domain Memory。
- **验证结果**：浏览器工作从 Recorder 实际读取；manual 项可配置文件 SHA-256 或 JSON 独立验证器，由 Runtime 重新读取实际文件。未配置验证器的旧 manual 项继续接受 agent 的相等字段声明，不能将其视作独立核验。自动异常恢复的完成判定始终要求独立验证。



## Hewitt HUD

打开 `/hud`，在「总览」切换三种视图。电脑首次打开是「清单」，手机是「专注」。选择会保存在当前浏览器；也可以用下列链接直接打开某种视图。

- [清单](http://127.0.0.1:9341/hud?view=list)：按状态扫读最近更新，右侧查看需要你决定的事项和最近完成的任务。按 `/` 搜索全部任务。
- [看板](http://127.0.0.1:9341/hud?view=board)：按五种状态分列，每列先显示最近五项。手机点状态切换列，点列标题查看该状态的全部独立工作项。
- [专注](http://127.0.0.1:9341/hud?view=focus)：优先显示需要你决定的事项。点「查看依据并答复」定位到原待办，查看选项与依据，填写后由你发送。

SAMPLE 原单验收与跨项目的独立工作项分开统计。手机上点「状态分布」展开原单状态。进入「任务」后可以按项目、状态和关键字组合筛选；搜索覆盖全部已加载的工作项，包括尚未展开和显示的组。单项证据在打开详情时读取。

点总览中的「工作记录」或「分析 → [SAMPLE 工作记录](http://127.0.0.1:9341/hud#worklog)」，查看每天用 Codex 解决的问题数和分阶段平均用时。点七日图中的日期筛选；展开一行可查每轮用时、复制会话 ID。右上角「导出 CSV」导出该日记录。

一个人发起的 SAMPLE 会话最多计一个问题。程序按会话标题、项目目录、用户消息和 UAT 操作等线索识别 SAMPLE，排除自动巡检、子 Agent 和继承的会话前缀。首次明确交付就计入解决，不要求单独验收；只派单或报进度不计。如果用户明确反馈问题仍在，按重新解决的时间计。误判可在该行选择「排除此会话」或指定解决轮次，也可以恢复自动判断。调整只作用于个人统计，不写入 SAMPLE 原单验收。

- **解决**：按解决日（HKT）归集，从首次提问累加处理时间，含失败重试，扣除轮次间的空档与能单独识别的验收时段。每轮优先读取 Codex 报告的 `duration_ms`，缺失时按起止事件计。若交付轮最后转入验收，取转入前的处理结束时间。
- **验收**：依据单独的验收请求、明确转入复测的进度消息或验收操作划分时段。仅在结论中提到测试时不拆估时。这里统计的是 Codex 用时，不表示业务验收通过。
- **跟进**：解决后追加的非验收处理。验收与跟进跨日时按发生时段切分。各阶段按有可计时记录的会话分别求平均，缺失显示「—」。
- **当日总用时**：按每个会话在当天覆盖的时段累加，再除以有计时的会话数得到平均值。并行会话各计一份，不是员工工时。

访问页面或手动刷新时读取现有 Codex 日志目录及归档。个人工作记录保存在原任务库旁的 `<库名>.hud-worklog.sqlite3`，保留已整理的标题、会话与轮次 ID、时间和分类，不复制对话正文、工具输出或日志路径。脚本可用 `GET /api/hud/worklog?date=YYYY-MM-DD&refresh=1` 更新并读取当天汇总；加 `format=csv` 导出。仅查看已存记录时省略 `refresh=1`。

打开[成本管理](http://127.0.0.1:9341/hud#costs)，选日期后展开执行端，看每个模型的 Token、缓存和 API 等值。点「记账单」登记 API 扣款或已付套餐。共用套餐在一笔账单里勾选多个执行端；切到「服务期」查看这段时间的分摊。详见[接入新执行端、导入账单和核对金额](../docs/hud-costs.md)。

「运行」显示托管执行和派单记录。「分析」按需加载活跃热力图、按小时的 API 等值、每日评估、配置变更与 PR 入口。旧的 `/evaluation?date=YYYY-MM-DD` 链接会保留日期并打开每日评估。

远程打开较慢时，先看连接状态。标注「快照」的是上次读取的内容，实时同步后自动替换。点刷新，再点九点图标「Tailscale 与连接耗时」查看最近一次任务读取的总耗时、服务端耗时与传输量。两项耗时之差还包括浏览器解析和等待时间。

任务效率按所选 HKT 日期完成且独立验收的工作项统计整个工作周期的历时、领取耗时、明确等待时间和 Token。自行声明完成单列；完整 Token 均值仅使用所有领取轮次都有原生用量记录的样本，保留样本数、部分观测和未知值。多次领取可以是正常接续，不直接算作失败或返工。

`GET /api/evaluation` 同时返回任务效率与独立的当天会话用量，`GET /api/evaluation/efficiency?date=YYYY-MM-DD` 可下载只读任务证据。热力图读取本机用量记录；查看已有报告不会触发重新评估。


工作台顶部的“工具评估”打开独立页面，按 HKT 日期和运行端查看技能、自有技能仓库、原生 MCP 服务组及具体工具的调用、失败、未知结果、耗时样本与精确重复。使用率以所选运行端的观测会话为分母；原有日报的主来源口径保留，缺失或过期的日志来源明确提示，不能把零样本解释成未使用。

查看已有报告只读缓存；点击“更新此日统计”才启动一次本地计算，重复点击合并，不调用模型，也不注册定时任务。报告可下载摘要和完整证据，失败项可手动登记到已有评估任务，并保存当时的报告快照；登记不发出自动执行请求，同一失败证据不会重复建项。

另有用户明确要求的[每日 Eval × AI Radar 复盘](../evaluation/daily_review.md)：每天按香港时间 09:00 和 21:00 运行，结合前一天完整日志、最近 24 小时的速报和上一轮改进结果。可执行的改进自动进入候选分支，通过 CI 后推送到目标分支，后续复盘跟踪实际效果。

统计复用 [evaluation](../evaluation/README.md)；MCP 服务组不是插件安装包清单，封装代码中的名称不会冒充独立调用。答案质量、应触发却未触发的比例、业务成功率尚无评估；技术参数和日志根配置留给维护端，页面只选日期、运行端与查看内容。

## 接单统计与产出目录

工作台的“进度 → 执行情况”展示接单 Agent、本次与累计接单时长、开始时间、最近响应和最近进展；目录同时显示当前接单者。统计只读取本地任务事件与轻量心跳，不调用模型、不消耗模型 Token；响应仅代表执行端联系，成果以进展和独立核验为准。

接单时长包括思考和工具操作，在本段结束或领取到期时停止，不累计后续等待；旧数据缺少时间或会话关联时显示未知。每次领取保留一行最新联系时间，服务重启后仍可恢复，读取统计不会新增领取或自动继续任务。

新任务自动固定 `<数据库目录>/outputs/<任务 ID>` 为产出目录，旧任务在下一次接单前补齐。AI 可在第一次接单前调用 `set_output_folder(task_id, path)` 指向项目目录，接单后不能悄悄改址；`get_task`、接续上下文和交付区都保留路径，页面可直接打开目录。

旧任务可通过 `record_output_history` 从原任务、检查点或事件中的路径关联现存目录，每个关联保存来源和定位。回填不会创建目录或移动文件，已有固定目录保持不变；页面可打开各历史目录，并对部分找到、仅有输入材料、路径失效或没有目录记录的任务显示待补原因。

新生成的本地交付文件必须真实存在于约定目录，并写入 `checkpoint.deliveries`，相对路径按产出目录解析；完成检查会拒绝目录外或缺失的交付文件。已有项目源文件仍可原位修改，链接和环境操作结果无需制造额外文件；统计中的心跳不构成文件或业务核验。

## 真实会话与领取约束

`task_sessions_status` 统计本机 YonBuddy / YonClaw 的真实运行会话。默认读取 `%APPDATA%/yonyou-bridge/codex-home/state_5.sqlite` 的会话索引和 rollout 生命周期，并核对 `bin/codex-app-server.exe` 的实际路径、进程存活和启动时间。`YONCLAW_YONBUDDY_HOME` 可指定另一数据根目录。它只读客户端数据，不领取或完成任务。

| 返回字段 | 含义 |
|---|---|
| `running_count` | 正在执行的主会话数 |
| `child_running_count` / `total_running_count` | 子代理数 / 两者合计 |
| `observed_at` / `source` / `availability` | 观测时间、来源及可用程度 |
| `valid_task_claims` | 任务库里的有效领取数，独立于会话数量 |
| `unclaimed_running_count` | 没有关联有效领取的运行中主会话数 |

会话开始事件需有同一轮次的完成或中断事件才能结束；旧进程留下的开始事件不算当前运行。不根据最后修改时间的新近程度推定正在运行。读取失败、多后端或当前日志无法确定时返回 `null`（未知），而非 0。确认后端已经退出时，可报告 0 个实际执行会话。主会话与子代理分别计数，列表的 `limit` 不截断统计总数。该来源是本机生命周期观测，不是客户端实时 RPC 快照；日志不完整时会明确报告未知。

领取时传实际 `session_id`：`task_claim(task_id, worker, session_id=...)`。已有领取用 `task_bind_session(item_id, claim_token, session_id)` 关联；压缩后使用 `task_reattach(worker, session_id=...)`。有效领取到期前通过 checkpoint / heartbeat 续期。一个 session 同时只能绑定一个有效领取。未传 session ID 的旧调用继续兼容，但不算已关联会话。

强制执行需要由执行入口调用 `task_require_claim(session_id, item_id)`，没有有效绑定或租约到期就拒绝运行。现有 `worker.py` / `daemon.py` 已先领取再启动 provider，并持续续租；MCP 无法拦截 YonBuddy 其他服务提供的 shell / 浏览器工具。当前工具包的 OpenClaw 生命周期 hook 不是 YonBuddy 的工具执行前 hook，因此普通聊天的全局强制仍需客户端提供受支持的执行钩子，不能仅靠提示词实现。

已有 MCP 进程加载的是启动时的代码和工具表。升级后在当前工作结束时重新连接 `yonclaw-tasks` MCP，或新建会话，才能发现新工具；运行中的任务无需为了查看状态而重启客户端。重新连接前可直接调用 CLI：

```powershell
'{}' | python -X utf8 app.py call sessions_status
```

## 启动看板

在此目录执行：

```powershell
python -X utf8 app.py serve
```

打开 [本地任务看板](http://127.0.0.1:9341)。Windows 执行 `./start.ps1` 首次启动托盘时打开看板；已有托盘时不再打开页面。前台 `app.py serve` 仍用 Ctrl+C 关闭；非 Windows 的 `start.ps1` 保留后台服务和 `data/server.pid`。

默认数据库为本目录 `data/tasks.sqlite3`，与启动时工作目录无关。自定义数据库：

```powershell
python -X utf8 app.py --db D:/work/tasks.sqlite3 serve --port 9342
```

0.8 的默认页面只保留目标、进度、交付结果和待我处理，技术参数由 agent/runtime 维护。原有计划、输入版本、领取、核验和恢复接口继续供 CLI/MCP 使用。

## 本机 Browser Eval 改进与复验

Toolkit 和 Browser MCP 可以接手同一个本机改进项。安装 browser-ai-mcp v1.2.3 或更高版本并运行 `npm ci`，把两个仓库放在同一父目录。也可以把 `YONCLAW_BROWSER_REVIEW_PROVIDER` 设为 Browser 的 `scripts/review-provider.js` 绝对路径；两个客户端使用相同的 `BROWSER_AI_DATA_DIR`。

| 阶段 | Toolkit 工具 | 结果 |
| --- | --- | --- |
| 取证 | `task_eval_pending`、`task_eval_packet`、`task_eval_session_context`、`task_evidence_query` | 从交接包查找本机原始会话和浏览器回读 |
| 登记 | `task_eval_submit`、`task_eval_improve` | 随评估提交 improvements，或为已有 reviewId 登记代码、脚本、记忆、请求构造器改进 |
| 实施 | `task_eval_apply` | 核对改动的 Git 文件或写入本机记忆修订；请求构造器另需原运行实际捕获的请求 ID |
| 复验 | Browser 的 `run_begin`、`browser_run`、`run_finish`，再用 `task_eval_submit` | 新运行绑定 improvementId、交付版本和原验收条件。独立回读及版本证据满足要求后进入 verified |
| 继续跟踪 | `task_eval_improvements`、`task_eval_history`、`task_eval_observe` | 查开放项、失败原因、交付历史，或追加后续样本的效果 |

执行方在求助或最终答复前，用 `run_finish` 提交结果；卡住时传 `outcome: "unknown"` 并记录阻塞。查询 `task_eval_pending` 时，Browser 会补交等待用户或闲置 30 分钟的漏交运行。用 `task_eval_packet` 核对原始会话、业务回读及未完成的条件；继续执行后重新取当前交接。

已有本机评估可以直接调用 `task_eval_improve`。例如，要给保存脚本补上业务回读，可提交以下参数。

```json
{"reviewId":"<源评估 ID>","requestId":"plan-save-readback-1","problemId":"save-readback","kind":"script","change":"在保存后重新查询目标记录","criterion":{"id":"persisted","path":"persisted","equals":true}}
```

CLI 使用同名 action，去掉 `task_` 前缀，例如 `python runtime/app.py call eval_improvements`，从标准输入传入 `{"state":"applied"}`。用固定 requestId 重试写入。完成后建议通过 PR 交付可复用成果并记录版本和复验依据。

## 业务工作台与自动接续

新建任务时填写项目或选择“做着好玩”，写清目标与完成标准，再点“创建并开始推进”。旧任务保留原有进展，只有明确点击“开始推进”才交给后台，现有领取不会被重新执行。

| 页面区域 | 用户可做的事 | 系统负责的事 |
|---|---|---|
| 目标 | 修改目标与完成标准、项目标签，暂停后续工作 | 维护版本、接续上下文与执行资格 |
| 进度 | 查看当前步骤、阶段和进展说明 | 维护工作项、依赖、检查点及真实执行状态 |
| 交付结果 | 阅读结果说明，打开或下载实际文件 | 区分独立核验通过、待核验和历史说明 |
| 待我处理 | 回答具体问题，提交新要求、材料链接或本地路径 | 保存输入、生成内部关联，衔接对应等待工作 |

任务需要业务信息时，AI 保存问题并等待；提交回答后，系统只唤醒对应的已知等待项。结果不明的工作继续保留待核对状态，不会因为补充信息或“开始推进”而直接重跑。

“暂停”停止安排后续执行段，不中断正在进行的段落。累计执行额度耗尽时，“继续推进”允许一个新的有界执行段，保留已有用量；不会显示轮数、上下文或检查点参数给用户。

### 执行服务与本机配置

`app.py serve` 同时托管看板与后台执行器，托盘只需维持这一服务。执行器只领取工作台明确交办的任务，空闲时不调用模型，同一数据库由一个实际持锁的执行器负责。

provider 由 `--provider`、`YONCLAW_WORKBENCH_PROVIDER` / `YONCLAW_PROVIDER_CONFIG`、本机 `data/workbench-provider.json` 或已安装的 Codex CLI 入口发现。Codex 使用本机默认模型配置，不另行覆盖模型。

机器上的 provider 文件保存实际 CLI 路径、工作目录和运行记录目录，不纳入 Git。没有可用执行器时，目标和输入仍会保存，页面显示等待执行服务，不把配置成功算作正在执行。

[Codex 官方非交互说明](https://learn.chatgpt.com/docs/non-interactive-mode)规定 `exec` 默认只读；工作台的本机 provider 使用 `sandbox: workspace-write` 生成实际交付文件。没有更改本机账号、默认模型或全局执行设置。

本机桌面内置 CLI 的真实接续测试已完成提问和回答保存，但生成文件时遇到 `registered Core launch requires an installed app`，尚未取得真实模型交付通过证据。该启动上下文保留为未就绪状态，等待从 Windows 桌面正常启动现有托盘后再核验；没有清除或绕过 Core 标记。

新交办的 manual 工作完成前须配置并通过实际文件验证器，browser 工作继续使用 Recorder 核验。旧任务中的调用方说明可以阅读，但不会伪装成独立核验通过。

兼容原有 `daemon.py` / `start-daemon.ps1` 和底层工具接口；它们不会代替工作台的单库执行器状态。正常退出服务会停止所持有的 provider 进程并保留结果不明状态，暂停任务不会取消当前 provider。

### AI 接续协议

provider 通过 `checkpoint.user_question` 或 `checkpoint.questions` 提交可回答的业务问题，等待类型使用当前 `workbench.human_event`。回答与材料经持久输入版本和事件衔接，即使用户回答发生在本段转入等待之前，也保留下一段所需的信息。

实际输出写入 `checkpoint.deliveries`，包括标题、简短说明和真实绝对文件路径或结果 URL。运行上下文提供明确的 `runtime_command` 与数据库位置，agent 维护内部参数时不得误用另一个 MCP 默认数据库。

HTTP 入口为 `GET /api/workbench`、`GET /api/workbench/task?id=...`、`POST /api/workbench`。业务动作包括 `create`、`start`、`pause`、`resume`、`continue`、`update_goal` 和 `submit`；现有 `/api/call` 与任务工具继续兼容。

### Windows 托盘

应用名称为 **Hewitt**。先安装 PowerShell 7（7.2 以上），安装脚本和启动脚本使用 `%ProgramFiles%\PowerShell\7\pwsh.exe`。从 5.1 迁移时，使用原数据库、数据目录和端口更新快捷方式，再退出旧托盘并启动新版。

以下命令从仓库根目录执行：

```powershell
# 安装开始菜单、桌面与登录启动快捷方式，并立即启动托盘
pwsh -File runtime/install-tray.ps1
# 已安装后随时打开；-Quiet 只启动托盘
pwsh -File runtime/start.ps1
# 安装但不设登录启动；也可在托盘菜单中切换
pwsh -File runtime/install-tray.ps1 -NoStartup
```

双击 **闪电 H** 图标打开看板；右键菜单可启动服务、重启本托盘启动的服务、打开日志、切换登录启动及退出。登录时只显示托盘图标，不自动打开浏览器。

同一端口只运行一个托盘；服务意外退出后会按 5–60 秒退避重启。退出会停止本托盘启动的 HTTP 服务；若连接的是同数据库已有服务，退出保留该服务。

托盘维持看板、API 与工作台执行器；只有已明确交办且就绪的工作才调用模型。启动托盘本身不会启用全部旧任务。

已部署常驻 DSH 的 Windows 工作区可在同一份绑定文件中设置
`"hewitt_host": {"root": "D:/work/src/hewitt", "port": 9341}`。
使用本机实际仓库根目录和托盘端口。回环看板服务启动后每 5 秒核对派工器与已配置的
SAMPLE Supervisor，沿用各自的单实例锁；已有进程继续运行，缺哪个只补哪个。连续启动失败时退避至 60 秒。
`/api/health` 和托盘状态文件的 `workers` 分别显示两把锁的状态，`owned` 表示锁已占用，不代表原单已验收。
维护前移除 `hewitt_host` 并等待 `workers` 变为空对象，再按原流程交接。重启或退出看板不会强杀在途执行。

状态保存在 `runtime/data/tray-status-9341.json`，日志为同目录 `tray-9341.log`、`service-9341.stdout.log` 和 `service-9341.stderr.log`。`tray.ps1 -Exit` 请求对应端口的托盘退出。

直接调用 `tray.ps1` 时使用 PowerShell 7 的 STA 线程：

```powershell
pwsh -NoProfile -WindowStyle Hidden -STA -File runtime/tray.ps1 -Show
```

`tray.ps1` 与安装脚本支持 `-Python`、`-Database`、`-DataDirectory`、`-Port`；安装脚本还支持 `-NoLaunch`、`-NoDesktop` 和三个快捷方式目录参数。自定义端口、数据库的快捷方式会保存这些参数；同端口已是其他服务或数据库时，托盘记录原因并保留原服务。

## 项目标签与目录

左侧目录按项目分组，支持搜索任务和项目、筛选项目、展开或收起项目分组。已完成任务统一放在目录最下方，默认收起；完成状态与交付结果是否独立核验分开显示。

右侧章节目录用短横线跳转目标、进度、交付结果和待我处理，当前章节加长高亮，悬停或键盘聚焦显示标题与内容预览。窄屏仍固定为页边窄条，任务列表独立滚动，自动刷新保留未提交的输入。

新建任务选择一个项目标签，或选择“做着好玩 · 无项目”；已有任务可在概览中修改标签。项目标签与阶段计划相互独立，不改变领取、核验或完成状态。

CLI、HTTP 和 MCP 共用同一套分类接口：

```json
{"action":"create_task","arguments":{"title":"整理素材","goal":"完成素材整理","project_tag":"内容项目"}}
{"action":"task_classify","arguments":{"task_id":"<id>","project_tag":"SAMPLE"}}
{"action":"task_classify","arguments":{"task_id":"<id>","for_fun":true}}
```

`get_task`、`list_tasks` 返回 `project_tag` 和 `for_fun`。旧调用仍可省略分类字段；项目名支持中文，最多 80 字符，“做着好玩”与项目标签不能同时设置。

## 接入现有 harness

DSH 的原生插件和 Codex 等客户端的 stdio MCP 都能调用 [同一个项目工具 `toolkit`](../README.md#one-workspace-across-clients)。例如在 Codex 调用 `{"workspace":"D:\\work\\project","status":{"key":"release-notes"}}`，可读到 DSH 派单后的同一任务 ID 和结构化回执。工作区目录及项目标签决定路由，成员签收仍以项目签收记录为准。

本机任务 Skill 已通过目录联接安装到工作区 `.claude/skills/yonclaw-tasks`、`.yonbuddy/skills/yonclaw-tasks` 和 `~/.codex/skills/yonclaw-tasks`。唯一源文件为 [yonclaw-tasks/SKILL.md](yonclaw-tasks/SKILL.md)，指令采用英文。客户端需重新加载技能或开启新会话后发现它；公司客户端是否扫描这些目录尚待实际调用确认。

支持 stdio MCP 的客户端可使用 [mcp.example.json](mcp.example.json) 中的 server 定义；这是通用 JSON 示例，客户端的配置外层格式以其现有格式为准。启动命令为：

```powershell
python -X utf8 ./runtime/app.py mcp   # 从 Toolkit 仓库根目录运行；客户端配置用绝对路径
```

原有任务工具继续保留；0.2 增加调度工具，0.3 增加 `task_update_input`、`task_set_plan`、`task_revise_goal`、`task_get_plan`、`task_list_revisions`、`task_set_validator`、`task_inspect_attempt`、`task_recover_item` 等版本与恢复工具。0.3.1 增加 `task_state` 与会话握手注入。0.4.0 增加 `task_reattach` 与 `task_session_event`，摘要携带上次会话结束原因。0.5.0 把版本号收敛到 `version.py`，安装入口合并为根目录 `install.ps1`（`-All` 一次装完、`-Status` 一次自查）。完整工具定义来自 `runtime.py`、`orchestration.py`、`versioning.py`、`recovery.py`、`session.py` 的 `ACTIONS`。stdio 按 [MCP 传输规范](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports) 使用逐行 JSON-RPC；工具定义遵循 [MCP Tools](https://modelcontextprotocol.io/specification/2025-06-18/server/tools)。

### 状态注入

新会话不需要有人提醒"去看任务"。`initialize` 的 `instructions` 与 `task_state` 的工具描述都携带实时摘要，由 `Store.state()` 生成：开放任务数、可领取数、待核验数、任务标题与进度、`ready`/`running`/`needs_verification` 键，以及下一步动作与任务 ID 前 8 位。摘要在握手时读一次库，失败则退回静态说明，不影响连接。已实测该字段进入 Codex 客户端开发者消息的工具清单行（`- mcp__yonclaw_tasks: …`），因此模型在第一步就能看到它。

- 摘要只读、不领取、不改状态；`task_state` 供会话中途刷新，`/api/state` 供看板读取同一结构。
- 摘要上限 1200 字符、默认 2 个任务；空库时明确写 "No open tasks; create one with task_create_task"。
- MCP 进程会监视启动它的父进程，父进程消失即自行退出，避免管道未关闭导致僵尸常驻。

可交给新会话的提示：

> 使用 yonclaw-tasks，先列出已有任务，找到我正在做的目标。读取检查点并领取下一个可执行单元；先核验上次结果不明的工作，再接续执行。完成后提交业务证据或导入 Recorder 已核验的 MemoryRun。

### 压缩与异常终止后重连

压缩（256K 上限）和额度耗尽都不会产生工具调用，`claim_token` 随上下文一起消失，这正是很多任务"断一次就接不上"的原因。两个动作补上这条缝：

- `task_reattach(worker, task_id?)`：返回仍持有租约的 item、它的 `claim_token`、已保存的检查点与最近 3 条事件，并写一条 `reattached` 事件。输出有上限（单条检查点 900 字符、整包 6000 字符），不会把压缩后的上下文再次撑爆。租约已过期的 item 以 `stale` 返回且不带 token，提示先 `resolve(decision=retry)` 再重新 claim —— 检查点不丢。
- `task_session_event(reason, task_id|item_id, tokens?, note?)`：只写事件、不改领取状态。`reason` 取 `compact`/`quota`/`exit`/`stop`/`resume`/`error`，事件里同时记录当时正在运行的 item。下一个会话的握手摘要会显示 `(last quota 14:02)`。

额度类失败基本到不了工具层，所以写入方是 harness 钩子而非模型。仓库内 `hooks/yonclaw-runtime-bridge` 已实现：`session:compact:before` 续租 900 秒并写 `compact`，`after` 补 `tokensAfter`，`gateway:shutdown` 与 `command:new/reset` 写 `exit`，`command:stop` 写 `stop`；进程被直接杀死时，由 MCP 进程在父进程消失后补写 `exit`。安装见根目录 `README.md` 的 Install 一节。

## CLI 与 HTTP

CLI 接受 stdin JSON（包括 PowerShell 管道的 UTF-8 BOM）或 `--input <UTF-8 JSON 文件>`；成功输出 `{ok:true,data:...}`，失败输出错误并返回非零退出码。

```powershell
@{ title='资料迁移'; goal='所有批次已完成且逐项核验' } | ConvertTo-Json | python -X utf8 app.py call create_task
@{ task_id='<返回的任务 ID>'; key='batch-001'; title='处理第一批资料'; kind='manual' } | ConvertTo-Json | python -X utf8 app.py call add_item
@{ task_id='<任务 ID>'; worker='Codex' } | ConvertTo-Json | python -X utf8 app.py call claim
```

`claim` 返回 item、`claim_token`、checkpoint 与租约截止时间，默认租约 300 秒。`checkpoint` 或 `heartbeat` 续租。`complete` 的证据格式：

```json
{"item_id":"<item-id>","claim_token":"<claim-token>","evidence":{"summary":"从目标文件重新读取，记录数正确","source":"D:/work/output.json","expected":{"count":80},"observed":{"count":80}}}
```

`expected` 与 `observed` 必须 JSON 类型和值完全相同。退出码、点击成功或 HTTP 200 本身不是业务核验。

配置独立验证器后，`complete` 仍接收上述证据参数，并由 Runtime 重读实际文件；验证失败时拒绝完成，成功时保存独立观测证据。验证器示例见 [P1 变化与恢复](#独立验证与异常恢复)。

HTTP 看板与 CLI 共用相同数据库和 action：

| 方法 / 路径 | 用途 |
|---|---|
| `GET /api/health` | 版本与数据库位置 |
| `GET /api/tasks` | 所有任务进度 |
| `GET /api/task?id=<task-id>` | 当前工作项、历史工作、未解决历史、版本、恢复明细及最近 100 条事件 |
| `GET /api/automation` | 自动任务预算、时间表、inbox 与 provider 尝试数量 |
| `POST /api/call` | JSON `{action, arguments}`；action 不带 `task_` 前缀 |

## Recorder 接入

适配器按当前本地 Recorder 实现读取 `GET /memory/runs/<uuid>`；不更改 Recorder。先创建 `kind=browser` 的 item，领取后执行：

1. 在 Recorder 正常 begin MemoryRun，将返回的 ID 和 Bridge 地址保存到 item checkpoint 的 `memory_run_id`、`bridge_url`，供中断后独立核验。
2. 在 Recorder 执行浏览器工作，完成业务观测和 Knowledge Review，再 finish MemoryRun。
3. 调用 `import_run`，传入 `item_id`、`claim_token`、`bridge_url`（例如 `http://127.0.0.1:9223`）和 `memory_run_id`。

Runtime 实时读取 run，要求 `status=completed`、`feedback.outcome=succeeded`、知识反馈已结束、没有 pending 命令，且业务 verification 指向 evidenceCommandIds 中的观测命令。每个 run UUID 只能计入一个 item，即使换一个 Bridge URL 也不能重复计数；run 快照一并落库，避免 Recorder 后续清理影响历史记录。checkpoint 绑定用于关联工作；Runtime 不会从自然语言推断 run 是否覆盖了整个业务单元，agent 仍需正确拆分与关联。

如果上次 run 已成功但 item 租约过期，先调用 `recover_item`。Runtime 可读取已保存的 Bridge/run 引用，核验后把原 run 直接计入原 item，无需重领或重复浏览器动作。缺少完整引用或 run 未完成时继续待核验；人工核实后仍可使用 `resolve` 的旧接续路径。`browser` 项不能用人工 evidence 绕过 Recorder 导入。

## 命令 worker

`worker.py` 为已有 harness 提供模型无关的进程适配入口。它不会猜测公司私有 CLI，也不自带 Claude/Codex 登录或模型会话。对话式 agent 通过 MCP/Skill 主动领取即可；需要持续自动执行时，再提供实际 harness adapter 命令。

将 adapter 命令参数保存为 UTF-8 JSON 数组，例如 `D:/work/adapter-command.json`：

```json
["python", "D:/work/my_harness_adapter.py"]
```

```powershell
python -X utf8 worker.py --task <task-id> --command-file D:/work/adapter-command.json
```

支持 `--once`、`--timeout <秒>`、`--poll <秒>`、`--worker <名字>`、`--db <路径>`。worker 轮询就绪项，每次启动一个 adapter；进程重启后从持久状态继续调度。它每 30 秒单独续租，不覆盖 agent 已保存的检查点。

adapter 从 stdin 读取一个 `yonclaw-task/1` JSON，包含 task、完整 item、数据库位置与接续说明。stdout 必须输出一个 JSON 对象，过程日志写 stderr。manual 结果返回 `{checkpoint, evidence}`；browser 返回 `{checkpoint, bridge_url, memory_run_id}`。adapter 可在执行中通过同一数据库的 CLI/MCP 写入阶段检查点。已有 CLI 的输出若不同，需要由 adapter 转换，不能直接把普通聊天文本当成结果。

执行失败、超时或输出无效时，item 进入 `needs_verification`。进程被强制杀死时，租约到期后同样进入待核验。worker 不会重放这些 item；核验后再 resolve。暂停阻止新领取，但已领取工作可继续完成。此入口兼容旧的单任务命令协议；自动推进多个目标使用下方的 daemon。

## P0 自动推进

0.2 增加持久 inbox、定时事件、条件等待、跨任务就绪调度、累计轮次/耗时预算和有大小预算的接续包。保持当前 SQLite，旧数据库启动时增加新表，原任务与证据保留。

先创建目标与工作项，再启用该目标的自动调度资格：

```powershell
@{ task_id='<任务 ID>'; enabled=$true; max_turns=10; max_seconds=600; context_chars=16000; checkpoint_every=3 } | ConvertTo-Json | python -X utf8 app.py call configure_task
python -X utf8 daemon.py --provider provider.example.json
```

`checkpoint_every` 是硬约束：累计 `N` 轮未保存检查点后，`claim` 直接失败（`Checkpoint due`），`claim_any` 跳过该任务，直到 `checkpoint` 或 `defer` 写入进度；`checkpoint_every` 不得大于 `max_turns`。`resume_packet.budget` 返回 `turns_since_checkpoint`、`checkpoint_due` 与 `final_turn`，最后一轮应落检查点并 `defer`，不要在预算边缘开新工作。轮次与耗时计数只增不减，重新配置不会清零。

后台启动：`./start-daemon.ps1`。日志与 PID 位于 `data/daemon.*`。看板新增启用/停用自动任务、预算、事件提交和等待状态；开关控制任务资格，daemon 进程需要单独运行。模型调用仅发生在有符合条件的工作时；轮询空闲状态不会调用模型。每个自动任务同时派发一个工作项，多个进程竞争同一数据库也通过事务领取。

[provider.example.json](provider.example.json) 使用本机 PATH 上的 `codex`。Codex adapter 依据[官方非交互模式](https://learn.chatgpt.com/docs/non-interactive-mode)调用 `codex exec --json --output-schema ...`，沿用用户现有模型及 CLI 配置；逐轮启动新进程，通过接续包恢复业务上下文。它不声称恢复同一原生会话，也不提供远程运行查询；进程失联后先保留未知结果。公司私有 harness 可配置 `type=command` 和 `command` 参数数组，沿用 JSON stdin/stdout 契约。

### 结构化轮次与等待

provider 每轮返回一个对象：

```json
{"decision":"continue","checkpoint":{"cursor":80},"note":"这一批已保存，继续下一批"}
```

| decision | 行为 |
|---|---|
| `continue` | 保存检查点并重新就绪，daemon 自动开始下一轮 |
| `wait` | 保存 `wake_at`（Unix 秒）或 `wait_for`（事件类型），条件满足后唤醒 |
| `blocked` | 显式阻塞；可附条件，也可在核实后用 `wake_item` 唤醒 |
| `done` | manual 提供 `evidence`，browser 提供已核验的 `bridge_url` + `memory_run_id`；daemon 负责完成与导入 |

`checkpoint` 默认保留当前对象。Codex 的 strict schema 在传输中使用 `checkpoint_json` / `evidence_json` JSON 字符串，adapter 会解码为上述对象。自动 provider 中的 agent 可以保存中间检查点，最终应返回决策给 daemon，避免自行完成或释放领取后再由 daemon 重复处理。

外部事件调用：

```powershell
@{ task_id='<任务 ID>'; event_id='source-event-001'; event_type='input.ready'; payload=@{ file='D:/work/batch-2.json' } } | ConvertTo-Json -Depth 10 | python -X utf8 app.py call ingest_event
```

相同事件 ID 与相同内容幂等，内容冲突拒绝。事件持久保存后在同一事务中唤醒匹配的已知等待项。若事件在当前模型轮次内先到达、模型随后才返回等待条件，领取时保存的 inbox 游标会识别它并立即重新就绪。旧事件不会反复唤醒之后的新一轮等待。此版本提供事件接收接口；自动监控文件/邮件/GitHub 的来源适配器尚未实现。

`set_schedule` 接受 `task_id/key/run_at`，可选 `interval_seconds/event_type/payload`；定时事件使用确定性 ID。服务停机错过多个周期时合并为最近一个到期 tick，不补跑所有旧周期。`cancel_schedule` 停用时间表。时间表发出事件而不创建业务工作项；需要先建立等待该事件的工作项，或由外部来源追加新工作。时间条件与事件条件任一满足即可唤醒。

### 预算、接续与追溯

领取自动任务时原子预留一轮，`used_turns` 因而表示已领取轮次；上下文过大而未调用 provider 的轮次也已预留。`used_seconds` 累计尝试墙钟耗时，异常恢复时可能保守计入至租约回收或已知状态变更；不包含已保存的等待时间。重新配置预算保留已用计数，可显式提高上限。provider 返回的 token/费用字段会保存，但本版不强制执行 token 或金额上限。

`resume_packet` 保留当前目标、工作项、payload、checkpoint 和证据回查入口，优先加入近期输入与事件；大小不超过配置的 `context_chars`。必需部分超出预算时阻塞并说明原因，不静默截断关键上下文。较大的输入可保留事件位置后按 `get_event` 读取；`get_history` 分页读取超过近期 100 条的审计记录。

`list_attempts` 保存每轮 request ID、领取代数、provider session ID、状态、耗时与 usage。`data/provider-runs/<request>/` 保存输入、stdout/JSONL、stderr、结构化结果和运行元数据。同一 request ID 已有文件时不会重新派发。进程超时或异常后 item 进入待核验；租约过期也采用相同规则。

本地 daemon 需要主机在线。此版本未安装开机服务；P1 的输入/计划版本、声明式增量重规划与局部恢复见下文，P2 的知识学习闭环仍未实现。详见 [架构演进](ARCHITECTURE.md)。

## P1 变化与恢复

0.3 保存不可变目标、输入和计划修订。先用 `update_input` 提交命名来源的 JSON 快照，再用 `set_plan` 登记工作图。已有模板收到新输入或目标修订时自动重算：复用未受影响的 item，只为受影响步骤及下游创建新 item，保留旧检查点与完成证据。这是声明式 DAG 的确定性增量重规划；业务步骤仍由调用方定义。

```json
{"action":"update_input","arguments":{"task_id":"<task-id>","source_key":"batch","change_id":"batch-change-001","expected_revision":0,"content":{"path":"D:/work/batch-1.json","sha256":"<实际文件摘要>"}}}
```

`content` 是实际存入数据库的对象，`content_hash` 是该对象的规范 JSON 摘要。路径与文件摘要可以作为来源快照，但 Runtime 不会自动复制文件、计算该来源文件的摘要或监控文件变化；需要来源方显式提交新快照，并在执行时读取对应不可变内容或核对文件摘要。`get_input` 可读取指定版本。

```json
{"action":"set_plan","arguments":{"task_id":"<task-id>","change_id":"plan-change-001","expected_plan_revision":0,"steps":[{"key":"prepare","title":"生成批次结果","input_keys":["batch"],"resources":["output:batch"]},{"key":"review","title":"核验批次结果","depends_on":["prepare"],"input_keys":[]}]}}
```

`steps[].key` 和 `depends_on` 都是逻辑键；此处依赖不是 item ID。每步默认 `kind=manual`、`payload={}`、`input_keys=["*"]`，表示订阅全部输入来源。显式 `input_keys=[]` 表示不直接依赖输入；本步定义、前置项或目标变化仍会产生新版本。具名来源尚不存在时该步骤阻塞，来源提交后重新规划。`resources` 为共享资源键；可在步骤中同时配置 `validator`。

`change_id` 在同一 task 内保持稳定：相同请求重送返回原结果，内容冲突拒绝。`expected_revision` 对输入来源或目标修订执行版本比较；`expected_plan_revision` 对计划执行版本比较，冲突时读取最新状态后提交新变更 ID。`revise_goal` 修订标题/目标并重算模板，`get_plan`、`list_revisions` 回查计划成员和版本来源。没有模板时，输入更新仍保存快照，但不会自行生成业务步骤。

`get_task.items`、`done/total` 展示当前工作；`historical_items` 保留过时版本，`unresolved_history` 列出仍运行或待核验的旧 item。旧项不确定时不会因新计划而被视作失败或重放；同一逻辑步骤自动使用 `logical-step:<task-id>:<key>` 资源键，旧项的运行/待核验状态阻止新版本领取。旧结果后来独立核验成功，仍完成原 item 并留作历史证据，不抵算新计划工作。

### 独立验证与异常恢复

`set_validator` 或计划的 `validator` 支持下列配置；`verify_item` 只观测，不完成或重放工作。多个检查可用 `{"validators":[...]}` 组合，全部通过才成功。

```json
{"type":"file_sha256","path":"D:/work/result.json","expected":"<64 位实际 SHA-256>"}
```

```json
{"type":"json_file","path":"D:/work/result.json","json_path":"result.count","expected":80}
```

```json
{"type":"xlsx_range","path":"D:/work/result.xlsx","sheet":"Expense Mapping","range":"A1:B1","expected":[["Expense item","Budget"]]}
```

Excel 导出结束后执行 `verify_item`，包括导出工具异常退出的情况。Runtime 重新打开工作簿，检查文件包完整性、指定工作表和单元格范围。预期值按行提供，即使只有一个单元格也使用二维数组。有效文件返回 `keep`，文件缺失、损坏或内容不符返回 `retry_export`，暂时无法读取或无法判定的文件返回 `inspect`。每个可单独重试的输出使用独立工作项。

`json_path` 为可选的点路径，也可索引数组；省略时比较整个 JSON，比较保留类型。Runtime 读取真实文件，调用方提交的 `observed` 不参与独立验证。已配置的验证器不能在运行、待核验或完成后改成另一预期，应创建新工作版本。未配置验证器的 legacy manual `complete/resolve` 仍接受调用方声明；自动恢复不会用这种声明证明完成。

`inspect_attempt(request_id)` 读取该请求已保存的 `run.json`、`result.json`、日志位置与 session ID，不调用模型，不轮询远程原生执行，也不恢复原生会话。`recover_item(item_id)` 用当前尝试代数核对结果并保存观测收据：

| 已有事实 | 恢复行为 |
|---|---|
| 持久结果为 `continue/wait/blocked` | 恢复原检查点和等待条件，无需模型重新执行 |
| 本地执行已确定结束；同时，manual 独立文件验证通过或 browser 真实 Recorder run 已完成业务核验 | 执行终态与业务核验同时满足才完成原 item；Recorder run 继续只能计分一次 |
| 明确 `not_started`、无进程 ID 且 `retryable=true` | 同一 item 有界重排，默认最多 2 次，退避 30 秒起；`set_recovery_policy` 可配置 |
| 明确未启动但不可重试，或已用完重试次数 | 保存阻塞原因，释放资源；已过时项改为 `superseded` |
| 执行仍可能运行、文件不完整、验证失败或结果未知 | 保持 `needs_verification` 和资源占用，先查实际业务状态 |

`preparing/starting` 没有进程 ID 不足以证明未启动。自动完成还要求本地执行终态证据：有效规范化结果，或 `failed/finished` 加具体整数退出码，或明确无 PID 的 `not_started`。即使文件内容已经匹配，仍可能运行的旧进程也继续占用资源；缺失 artifact 不能自动完成。人工实际检查后仍可使用 `resolve`。过时项若只需重排会变成 `superseded`，不会进入新计划的待执行队列。`set_resources` 声明其他互斥资源；不同任务共享同一键也互斥，运行/待核验时不能清空资源，自动逻辑步骤键始终保留。恢复不终止 provider 进程。

daemon 在领取前自动扫描已启用任务的待核验项，扫描有批量和时间间隔限制；`recover_pending(task_id=...)` 可显式检查某任务。空闲扫描和恢复读取不调用模型。`recovery_status` 返回验证器、资源、重试策略和带 ID 的观测收据；这些收据证明 Runtime 观察与决定了什么，不能代替未取得的业务证据。

### 保留资源的人工任务接手

`resume_item` 为 `needs_verification` 的 `manual` 项发放新的执行租约。状态迁移和正常 claim 在同一个 SQLite 写事务内提交，其他任务无法在两次调用之间抢占原资源。原 item ID、checkpoint、evidence 与资源声明保留；新 claim 使用新 token、递增的 attempt generation，并执行正常预算、输入捕获、会话绑定和领取回执逻辑。它不调用 provider，也不判定业务完成。

先用 `get_task`、`list_attempts`、`inspect_attempt` 检查原 item 与执行证据，再提交观测到的 generation：

```json
{"action":"resume_item","arguments":{"item_id":"<item-id>","worker":"recovery-worker","note":"已确认原进程退出；先读回当前业务状态，再决定下一步","expected_attempt":7,"lease_seconds":300,"session_id":"<new-session-id>"}}
```

MCP 对应 `task_resume_item`；CLI 和 HTTP 使用同一 action。`session_id` 可省略；提供时必须是新身份，不能复用原执行者或另一个有效 claim 的会话。成功结果包含新 claim 和 `recovery_receipt`，记录原/新 generation、owner、session、资源及退出证明。读取证明和提交之间，item generation、状态或 attempt 记录发生变化时，请求被拒绝；应重新读取，不能沿用旧观测。

接手有以下前提：

- 原 generation 已记录 provider attempt，且其 `run.json` 绑定同一 request ID、状态为 `finished/failed`、退出码是实际整数。租约过期、适配器异常、规范化结果文件或没有 PID，都不能单独证明旧执行者已退出。缺失的历史证据不会自动补造。
- 任务未暂停、未过时，依赖、预算、checkpoint 门禁、退避、资源和会话检查全部通过。已验证或读回不明的 Excel 导出继续受原 `retry_hold` 限制。
- `not_started` 以及已保存的 `continue/wait/blocked` 交给 `recover_item`，沿用其有界重试或等待条件。`browser` 项继续使用 Recorder 的独立核验路径：本地 provider 退出不能证明远端 MemoryRun 与排队命令已停止。

接手后先核对 checkpoint 与实际业务状态，确认先前写入的结果，再决定是否继续写。旧 token 不能更新新 claim。`resolve(decision="retry")` 与随后 `claim` 是两个独立事务，会提交释放资源的 Pending 状态；需要持续保有资源时使用本入口。恢复前提不满足时原待核验状态和资源继续保留。

## 开发与验证

`runtime.py` 管理基础状态，`orchestration.py` 管理事件/调度/预算，`versioning.py` 管理输入/目标版本与计划，`recovery.py` 管理独立验证/资源/恢复；`daemon.py` 自动派发 `providers.py` 中的 adapter；`app.py` 提供 CLI/MCP/HTTP；`worker.py` 保留旧命令协议；`dashboard.html` 是无依赖看板。测试由 Luna 编写与执行：

```powershell
python -X utf8 -m unittest discover -s tests -v
```

本组件位于独立仓库 `yonclaw-toolkit` 的 `runtime/` 目录，与 `evaluation/`（每日 skill 评估）同仓，便于一次性安装。`data/` 和进程日志不纳入版本。工作记录的项目映射见同仓顶层 README；未配置 `.agent/project.json` 的目录不会产生远端回执。

## Related documents

- [持续代理架构与演进方案](ARCHITECTURE.md)
- [任务接续 Skill](yonclaw-tasks/SKILL.md)
- [MCP server 配置示例](mcp.example.json)
- [共享仓库入口](../../../README.md)

## PM 后台排班与专家求助

`project_operations.py --db <独立 PM 试点数据库> serve` 提供纯后台 JSON API（默认 `127.0.0.1:9343`），复用原有目标、版本化计划、领取、检查点和结果状态，不运行看板。`POST /call` 的结构为 `{operation,arguments}`；CLI 为 `... call <operation>`，参数从 stdin 读取。

此试点不会随 Hewitt 安装或启动，拒绝现役数据库。默认仅响应环回 API，不自动启动工作者、不发邮件、不推送回执。经单独授权后才显式传 `--run-workers` 或 `--allow-outbound`；不将例子当作授权。

- `register_node({node})`：登记 `id/platform/capabilities/transport(local|email)/slots/enabled`。本地节点配置 `provider_path`；邮件节点配置 `address/center_url/mail_account`。未连接的机器设为 disabled。验证节点声明 `model=gpt-6-luna`、`reasoning_effort=low`，执行包会将该设置传给 Codex CLI。
- `catalogue({project_id,entries?})`：维护有来源的功能及配置台账。每项包含 `key/depends_on/source_refs/current_configuration/cases`；资料未核实时明确状态，不由目录名称推定系统支持。
- `plan({project_id,change_key,title,goal,changed_features,cases?,source_refs?,revision_key?})`：按依赖扩展受影响功能，复用同一变更任务。case 包含 `key/title/work_kind(research|configure|verify|consult)/required_capabilities/estimated_seconds/estimate_basis/expected/depends_on`。没有已知case的功能先生成资料研究；学习后以新的 revision_key 补充配置和验证计划。
- `consult({project_id,request_key,question,attempted,source_refs?,estimated_seconds?})`：向已配置 Codex 节点提交有上下文的求助，结果由内部 Trigger 送回主 Session。
- `schedule/status`：查看机器容量、依赖、预计起止时间、估算依据与已完成样本数。初始时长是估计；后续采用同类已完成工作的观测均值。
- `mail_request({node_id,center_url,from_account?,send?})`：准备或通过已有 Message Client 发送 `[PM-WORK]` 唤醒邮件；后台向已启用且配置完整的邮件节点发送就绪工作，邮件不复制数据库。
- `claim({node_id})`、`report({node_id,item_id,claim_token,result,receipt_id,elapsed_seconds})`：节点按中央领取身份回报，receipt_id 去重。失败验证保留原失败并新增 YonZone/IKM 原因核查，不直接标完成。
- `task({action,arguments})`：访问已有 Runtime 工具；`notifications({ack?})` 保留未送达主 Session 的结果。

Windows 邮件 trigger 保存原邮件为 EML 后运行 `python project_node.py --mail-file <邮件.eml> --provider <本机provider.json>`；也可给 `--center` 和 `--node`。中心地址必须是该机器真实可达的后台 API。Recorder 回报由 Windows 节点读取本机 Bridge，保留 host_id、读取时间及原 run；Oracle 不访问自身 localhost 来冒充 Windows 观测。外观验收仍交给用户。

当前 Oracle 容器实跑遇到 `workspace-write` 的 bwrap loopback 启动错误；该节点采用 [pm-provider.oracle.example.json](pm-provider.oracle.example.json) 的本机执行配置，Codex 全局配置不变。每个本地执行包提供精确 `runtime_cli`，在没有任务 MCP 时也能对原任务调用 checkpoint/set_validator；不会因为缺工具就创建第二份任务库。已保留首次阻塞回报，再接续原任务。其他节点按各自实际环境配置，不能从本机执行成功推定 ERP 已核验。
