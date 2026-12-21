# 持续代理架构与演进方案

2026-11-01 / 0.8：新增常驻 GitHub 来源、自动无工具 Router、持久消息发送及可选 worktree
准备，见 [SERVICE.md](SERVICE.md)。真实部署仍需平台凭据与模型/Worker 配置；PR review/CI
生命周期、独立 Watchdog、学习和多主机仍是后续工作。

2026-11-01 更新：0.7 已新增参考 DeepSeek superagent 的持久 Trigger/准入/路由、Mandate、
线程上下文分发、Router MCP 角色及并发 worker 槽位；实现与未接线部分见
[SUPERAGENT.md](SUPERAGENT.md)。下文保留此前阶段的设计记录；多主机、平台监听和独立
Watchdog 仍未实现。

本页维护 YonClaw Task Runtime 的架构方向、外部参考和实现次序；当前使用方法由 [README](README.md) 负责。调研日期：2026-10-23 HKT。0.2 实现 P0，0.3 实现下文标明的 P1 输入变化与恢复能力；P2/P3 继续作为设计建议。已实现阶段不代表已达到 Dots/Grok Bot 的整体能力或长期可靠性。

## 用户界面与 AI 管控职责

### 默认界面的职责

| 当前内容 | 责任归属 | 建议的用户入口 |
|---|---|---|
| 任务目标、项目标签、完成标准、交付物 | 用户决定，AI 帮助整理 | 保留在主页面，允许直接修改业务描述 |
| 来源键、变更 ID、事件 ID、输入快照 JSON | AI/runtime | 用户只提交文件、链接或变化说明；内部关联与去重由系统完成 |
| 步骤 JSON、逻辑键、依赖 ID、输入订阅 | AI 生成和维护 | 展示可读的工作计划和当前步骤，不要求用户编辑 DAG |
| 追加工作中的业务唯一键、manual/browser 验证方式 | AI/runtime | 改为“补充需求/新增工作”；证据路线由执行方选择 |
| 轮数、秒数、上下文长度、检查点、原始版本号 | AI/runtime 默认值与诊断 | 主页面只展示真实进度、已用额度和限制原因；原始参数移出默认页面 |
| 恢复收据、资源锁、退避、checkpoint/payload JSON | AI/runtime | 默认展示“正在核对结果/等待什么/需要你回答什么”，诊断按需只读查看 |
| 暂停后续工作、修改目标、提交材料、回答业务疑问 | 用户 | 保留清晰直接的动作，不把内部 resolve/retry 选择交给用户 |

“修订完成标准”目前藏在“输入与自动重规划”内，而来源键和 JSON 表单默认展开，主次应当调换。最近活动也应解释发生了什么，原始事件名与任务 UUID 留在诊断信息中。

字段与按钮依据为 [dashboard.html](dashboard.html)，共享调用入口为 [app.py](app.py)。页面是否需要一个表单，与底层动作是否应保留，分别判断。

### 落实 AI 管控时的实现边界

内部参数可以先移出主页面，由现有 agent 通过 MCP/CLI 维护。若希望用户只在网页提交目标就能自动持续推进，还需要补齐以下衔接。

- **真实运行状态。** `configure_task` 只保存执行资格与参数，不启动 daemon/provider；界面不能把“已启用”显示成“正在执行”。应区分等待执行器、已就绪、执行中、等待输入和待核对结果。
- **从目标到计划的控制流程。** 现有重规划只重算已经提交的步骤模板，没有模板就不会生成步骤。网页目标提交后，需要有 agent 接续、生成计划并把缺失的业务信息返回给用户。
- **结果不明时的处置。** `recover_item`、`resolve(retry)` 和 `wake_item` 的语义不同，不能合并成一个无条件“继续”按钮。先由 AI/runtime 核对已有证据，仍缺信息时只问具体业务问题。
- **限制与用量的真实含义。** 当前强制限制是累计轮数和 provider 耗时，记录的费用并不构成金额限额。未来若展示金额预算，须实现相应控制，不能把秒数直接改名为费用预算。

建议先精简默认页面，再实现材料提交、计划维护、执行器状态和待办问题之间的闭环。底层 API 与证据记录继续保留，避免把“少给用户看参数”误做成“删除持续执行能力”。

实现边界依据为 [versioning.py](versioning.py)、[orchestration.py](orchestration.py)、[recovery.py](recovery.py)、[daemon.py](daemon.py) 与 [providers.py](providers.py)。普通页面的目标是让用户理解工作进度并做业务决定，内部维护继续通过 agent/runtime 完成。

### 0.8 后续实现状态

工作台已实现目标、进度、交付结果、待我处理四个区域，技术参数由后台与 agent 接续协议维护。新目标自动交办，旧任务保持原有状态，只有明确开始后才进入单库执行器。

问题、回答与材料输入已持久化，支持回答后唤醒对应工作；暂停不取消当前段，显式继续保留累计用量。新的自动工作完成须通过独立核验，交付文件可下载，结果不明的工作保持待核对。

隔离命令 provider 的接续、关闭、单实例、HTTP 与下载流程已有测试覆盖。真实 Codex 已完成提问与收到回答，但当前桌面启动上下文在写文件前报 Core 启动错误；完整真实模型交付仍待从 Windows 正常启动后的核验。

该限制不更改上文的历史使用快照，也不把工程测试当作真实模型交付成功。当前部署保留未就绪提示，未批量启用既有业务任务。

## 对标的能力

目标是持续承担一项工作：接收新信息，判断下一步，唤起执行，保存进度，核验结果，并在条件变化后继续推进。

[Dots 官方说明](https://learn.chatgpt.com/docs/dots)描述跨对话跟进、主动暂停和唤醒、并行后台工作及独立云端电脑。[Grok Bot 官方说明](https://docs.x.ai/grok-bot/overview)描述持久上下文、电脑工具、Bot 协作和示范学习；其[技能与例程文档](https://docs.x.ai/grok-bot/skills-routines-and-automations)将“如何执行的 Skill”与“按时间或事件启动的 Routine”分开。这些是公开产品能力，不能据此推断其内部实现或复刻后的可靠性。

对本项目的工程判断：Skill/MCP 提供统一工具接入；持续调度器负责发现和推动工作；实际 harness 提供模型推理和执行会话。三层需要同时成立。保持外置架构，无需先修改公司客户端源码。

## 当前基线与缺口

0.2 增加持久事件与定时器、全局自动领取、Codex/command provider、结构化接续和预算。0.3 增加不可变输入/目标/计划版本、声明式增量工作图、本地结果检查、独立文件验证器、资源互斥和有界异常恢复。此前演示与工程测试不等于长期自主工作评估。

| 能力 | 当前实际实现 | 下一阶段缺口 |
|---|---|---|
| 目标与工作图 | [versioning.py](versioning.py) 保存目标/输入/计划修订，按声明式 DAG 的来源及依赖指纹增量替换物理 item，保留历史证据 | 独立语义 Planner、全目标覆盖与完成标准的专用核验 |
| 领取与接续 | 事务领取、claim token、检查点、续租、过期后待核验；[daemon.py](daemon.py) 自动派发启用任务，恢复检查先于领取；[recovery.py](recovery.py) 排除冲突资源与退避中项 | 操作系统开机服务、跨主机执行资源路由 |
| 事件 | `events` 表审计；`inbox` 事务去重并唤醒匹配条件；持久 schedules 合并错过的周期 tick | 文件、邮件等来源主动监听适配器；审计与 inbox 责任继续分开 |
| 模型执行 | [worker.py](worker.py) 保留单任务命令；[providers.py](providers.py) 调用真实 Codex CLI 或通用 JSON 命令；`inspect_attempt` 读取已持久化的本地运行/结果文件 | 原生会话恢复、远程 provider 结果轮询和公司私有 harness 的专用接线 |
| 上下文 | `resume_packet` 有字符预算，保留必需输入并提供事件/历史回查；`get_history` 分页保留原记录 | 语义分层摘要与学习内容检索 |
| 验证与恢复 | 浏览器项读取真实 Recorder run；manual 可重读文件摘要或完整/选定 JSON；已知继续结果直接恢复，明确未启动才有界重排；未知效果继续待核验 | ERP 等更多业务查询验证器；未配置验证器的 legacy manual 仍为调用方声明，不能独立证明业务完成 |
| 学习 | Recorder Knowledge Review 与 Domain Memory | 将已核验结果转为可修正、可评估的程序知识；跟踪采用后的效果 |
| 常驻环境 | 本地 HTTP、可选 worker 与隐藏启动 daemon；持久数据支持进程重启后接续 | 开机服务、多主机路由；本机休眠时本地任务不会继续 |

[Codex Goals 官方说明](https://developers.openai.com/cookbook/examples/codex/using_goals_in_codex)也将目标设计为持久完成约定：结果、证据及停止条件是独立状态。这里借鉴其完成语义；不假设公司 harness 已暴露该能力。

## GitHub：优先借鉴的实现

以下为源码阅读所得，不代表已部署这些仓库。列出的四个项目/SDK 在所查版本均标注 MIT；直接复用源码时仍需保留其许可证与署名。引用固定提交，避免主分支后续变化改变本页依据。

| 参考 | 已读到的机制 | 本项目取舍 |
|---|---|---|
| [OpenDots](https://github.com/Shashankss1205/OpenDots)，`de37e74` | [engine.py](https://github.com/Shashankss1205/OpenDots/blob/de37e7445418ace9862daf33b7ac7014064790de/opendots/engine.py#L375) 持久化定时 tick、生成确定性事件 ID、跨目标领取；[store.py](https://github.com/Shashankss1205/OpenDots/blob/de37e7445418ace9862daf33b7ac7014064790de/opendots/store.py#L109) 事务去重及低成本信号处理 | 第一优先：学习 inbox、scheduler、确定性预筛选。其 README 明确定位本地原型；定时事件仍可能调用模型评估，不能据此声称空闲零模型成本已经解决 |
| [Beads](https://github.com/gastownhall/beads)，`9d6fff7` | [ready_work.go](https://github.com/gastownhall/beads/blob/9d6fff760b7a314b476539198504d77ce0959656/internal/storage/issueops/ready_work.go#L44) 集中计算就绪工作；[queries.go](https://github.com/gastownhall/beads/blob/9d6fff760b7a314b476539198504d77ce0959656/internal/storage/dolt/queries.go#L79) 唤醒到期延期项；[compaction.go](https://github.com/gastownhall/beads/blob/9d6fff760b7a314b476539198504d77ce0959656/internal/storage/issueops/compaction.go#L40) 压缩前保留可恢复快照 | 借鉴 ready/defer 与压缩快照；保留当前 SQLite 为任务权威。当前 Beads 使用 Go/Dolt，直接接入会增加第二份任务状态。旧 `steveyegge/beads` 已迁移到此仓库 |
| [Hermes Agent](https://github.com/NousResearch/hermes-agent)，`63c1d81` | [session_hosted_rpc.py](https://github.com/NousResearch/hermes-agent/blob/63c1d815dde2879cd5bf5bebb37bafca2ded55e4/gateway/session_hosted_rpc.py#L143) 组合 task identity 与执行代数，未知执行阻止重复提交；[会话方法](https://github.com/NousResearch/hermes-agent/blob/63c1d815dde2879cd5bf5bebb37bafca2ded55e4/gateway/session_hosted_rpc.py#L302) 包含恢复、结果查询、中断等；[context_compressor.py](https://github.com/NousResearch/hermes-agent/blob/63c1d815dde2879cd5bf5bebb37bafca2ded55e4/agent/context_compressor.py#L987) 给摘要保留原始会话检索入口 | 借鉴 typed session 与未知结果处理。它是特定托管会话的实现参考，不是所有 provider 都已支持的统一协议；各 adapter 应声明真实能力 |
| [Temporal Python SDK](https://github.com/temporalio/sdk-python/tree/c4de91ddf26501a4932522ca0d3ea49ebbfe6ab7)，`c4de91d` | [README](https://github.com/temporalio/sdk-python/blob/c4de91ddf26501a4932522ca0d3ea49ebbfe6ab7/README.md#asyncio-and-determinism) 分开确定性 workflow 与外部 activity，支持 timer/signal/wait；[activity.py](https://github.com/temporalio/sdk-python/blob/c4de91ddf26501a4932522ca0d3ea49ebbfe6ab7/temporalio/activity.py#L327) 保存 heartbeat details | 先借鉴持久等待与恢复语义；跨主机调度和运维需求足够明确后再评估服务依赖。Workflow 重放不会自动使浏览器提交具有 exactly-once 效果 |

保留一个业务任务状态源。未来如更换任务存储，应设计显式迁移；不让 Beads、Runtime、MemoryRun 各自维护同一份业务进度。

## arXiv：无需训练即可先用的方法

| 论文 | 读过的方法及可迁移点 | 证据边界 |
|---|---|---|
| [MemGPT，2310.08560v2](https://arxiv.org/html/2310.08560v2)，§2–3 | 工作记忆、历史/档案检索、记忆写入工具和事件驱动的继续/让出执行。组装当前工作所需的接续包 | 主要验证多会话对话及检索；不能证明长期业务调度正确或数月无人干预 |
| [Reflexion，2303.11366v4](https://arxiv.org/html/2303.11366v4)，§3–5 | 将实际尝试、评估反馈和简短反思分开，将具体教训带入下一次尝试；不更新模型权重 | 论文报告反馈误判与不可靠反思的损害。反思不能替代业务验证，重试提升不能自动当成跨任务终身学习 |
| [ACE，2510.04618v3](https://arxiv.org/html/2510.04618v3)，§2–5 | Generator/Reflector/Curator 分工；知识条目有稳定 ID 与有益/有害反馈，采用增量修订和去重 | 基于 AppWorld 等任务评估；坏反馈会污染知识。适合作为程序记忆改进方法，不证明生产系统持续自治 |
| [A-MEM，2502.12110v11](https://arxiv.org/html/2502.12110v11)，§3–4、6 | 为原子笔记生成上下文、关键词、链接并按需检索；积累多后再加入语义索引 | 主要是长对话 QA；LLM 生成的关联不能视作真实因果，也不代表业务任务完成率提升 |

对当前项目的推论：优先采用 MemGPT 式接续上下文、Reflexion 式结果反馈和 ACE 式增量程序知识。保留业务进度、原始执行记录、可复用知识三类数据各自的责任与来源。A-MEM 的检索组织放在知识量增长之后。

两篇有价值、但不宜直接承诺复现收益的参考：

- [AgentFold，2510.24699v1](https://arxiv.org/html/2510.24699v1)，§3–4：保留最近交互和未解决细节，按明确步骤范围折叠旧上下文。其表现依赖 SFT 训练；论文也说明单靠 prompt 未可靠地产生所需结构。可借鉴表示法，效果属于待验证工程假设。
- [Connect the Dots，2606.20002v2](https://arxiv.org/html/2606.20002v2)，§2–3、5：在相关任务序列中交替解决任务和更新上下文，并训练这种能力。采用 RL/蒸馏，主记忆可以只是 hint 字符串；它不提供现成调度器，缺少跨任务共享信息时也未获得相同后续增益。

本轮不引入模型训练；先完成运行时能力，积累真实任务与可信反馈，再判断是否有训练价值。

## 建议的模块边界

```mermaid
flowchart TD
    E[新消息 / 文件变化 / 外部事件 / 定时到期] --> I[持久 inbox 与确定性筛选]
    I --> G[目标状态 / 输入版本 / 就绪工作图]
    G --> C[接续上下文编译]
    C --> P[Planner / Supervisor]
    P --> H[Harness adapter: 提交 / 继续 / 查询 / 中断]
    H --> X[Skill / MCP / 文件工具 / Recorder]
    X --> V[独立业务核验]
    V --> G
    V --> M[有来源的程序知识增量]
    M --> C
    P --> W[持久等待条件与下次唤醒时间]
    W --> I
```

图中 inbox、确定性就绪调度、接续包、结构化决策和 Codex/command adapter 已在 0.2 实现。0.3 实现输入/计划版本、声明式变更重规划、独立文件/Recorder 核验与局部恢复；图中的独立语义 Planner、原生会话继续/远程查询/中断和知识学习仍为后续边界。文件变化等来源由显式 API 送入，当前没有文件监听适配器。

### 持久事件与主动推进

0.2 已新增 `inbox`、`schedules` 和领取时的 inbox 游标。事件保存与匹配等待项的唤醒在一个事务完成；事件 ID 防止重复消费，游标覆盖“模型运行中先来事件、随后才返回等待”的边界。0.3 的 ready 还要求当前版本、无资源冲突且已到重试时间；`update_input` 保存新快照、重规划和发布来源事件在同一事务中完成。

现有 `heartbeat` 是领取租约续期。0.2 的周期唤醒是另一种机制；二者不能共用含义。先用确定性规则处理“无变化”“未到期”和重复事件，仅在有可行动工作时调用模型。没有新事件不必一律等于无工作，已到期等待项和可继续步骤也会产生工作。

0.2 已定义 `continue`、`wait`、`blocked`、`done` 的结构化返回。就绪工作继续派发；等待外部结果时保存条件，不消耗模型轮询；阻塞状态保留原因。领取轮次和尝试耗时累计到目标，重新配置不清零。provider 报告的 token/费用可留存，金额与 token 硬上限尚未实现。独立 Planner 与无进展语义分析留待后续。

### Harness 会话与外部效果

0.2 分别保存任务 ID、工作项 ID、provider session ID、request ID、执行代数和 Recorder memoryRunId。adapter 暴露真实能力；当前 Codex 采用新进程加接续包，不宣称原生会话恢复或远程 status 查询。后续再扩展完整 `start/continue/status/cancel` 契约。

0.3 的 `inspect_attempt` 只读取该 request 已记录路径中的 `run.json`、规范化 `result.json` 与日志/session 位置，不发起 provider 调用，也不声称查询远程原生执行。`recover_item` 以当前 item 尝试代数为栅栏，恢复保存的 `continue/wait/blocked` 检查点和条件；自动完成同时要求执行终态证据与独立业务核验。终态依据为有效规范化结果、`failed/finished` 加具体整数退出码，或明确无 PID 的 `not_started`；manual 必须有独立文件验证，browser 必须重新读取真实 Recorder run。文件恰好匹配也不能释放可能仍运行的执行，缺失 artifact 保持未知。恢复收据保存观测、判断和原检查点/证据，原版本历史不被改写。

提交后丢失响应时先检查已有结果或业务状态。超时和进程重启都不证明副作用失败，`preparing/starting` 无 PID 也不足以证明没有启动。仅明确 `not_started`、没有进程 ID 且标记可重试的失败才自动重排，默认两次、30 秒起指数退避；不可重试或耗尽时保存阻塞原因。未知效果保持待核验并占用资源。daemon 对启用任务作有批量/间隔限制的恢复扫描，扫描本身不调用模型。消息去重与 run 防重复计分只能解决部分问题，不能承诺端到端 exactly-once。

### 目标与计划修订

0.3 已保存 `goal_revision`、按 `source_key` 的不可变输入修订、`plan_revision`、计划模板及成员和修订原因。`update_input` 显式提交 JSON 快照，`set_plan` 保存声明式 DAG，`revise_goal` 修订目标；相同 `change_id` 重送幂等，内容冲突拒绝，并可通过 expected revision 执行比较交换。路径与文件摘要可以构成来源快照，但来源方须提供摘要与可回查内容；Runtime 不自动复制、监视或读取来源文件来发现变化。

计划步骤与依赖使用稳定逻辑键。`input_keys` 默认 `["*"]` 订阅全部来源，显式 `[]` 表示无直接来源依赖；目标、本步或前置项变化仍会替换它。重规划按步骤定义、来源修订、目标修订和前置物理 item 指纹复用未受影响项，替换受影响项及下游；缺少具名输入的项先阻塞。没有模板时，保存输入不会自动发明业务步骤。

`get_task` 把当前 `items` 与 `historical_items` 分开，`unresolved_history` 单列仍运行/待核验的旧项。历史完成证据保留；过时的未知执行仍需解决，不能因新版本存在而重放。同一逻辑步骤的新版本被旧版资源占用挡住；旧版日后验证成功只完成旧 item，新版继续按当前输入执行。

当前进度按现有当前工作图计数，并对未解决历史保持待核验；它不独立证明工作图已覆盖整个业务目标。全目标完成标准和输入覆盖仍需对应业务的检查，不能仅凭队列已空推断。

### 接续上下文与知识

0.2 已生成有字符预算的 resume packet：当前目标、领取项及必需输入/检查点、预算、近期事件和输入以及原记录回查入口。0.3 的计划 item 附带精确输入修订与 `get_input` 回查位置。必需部分过大时显式阻塞。语义摘要、知识版本和选择性程序知识检索仍为后续能力；原始历史继续保留。

知识修订从实际核验结果生成候选，记录来源 run/观测、适用场景、版本和后续有益/有害反馈。修订已有条目、合并重复项、撤销被反证内容。运行时“learned”声明是学习流程入口，知识质量还要由后续使用结果支持。

### 资源与运行位置

0.3 已实现单主机资源互斥：计划声明或 `set_resources` 注册共享键，任意任务中持有相同键的 running/needs_verification 项排除新的领取。每个计划逻辑键自动附加 `logical-step:<task-id>:<key>`，资源配置更新不能清除它；运行或未知效果期间不能改写资源集合。未启动的已知失败阻塞后释放资源，过时且无效果的项变为 superseded。当前机制是互斥就绪门禁，不承诺 FIFO 公平队列或多主机路由。

独立常驻进程负责接收事件和调度；执行可留在用户本机或路由到常开主机。主机可用性、进程存活、模型调用接线和浏览器连通是实际持续运行的必要条件，Skill 文件本身不会让离线机器继续工作。

## 实现顺序

| 阶段 | 交付 | 设计决策 |
|---|---|---|
| P0：0.2 已实现的运行层 | 持久 inbox、定时/条件唤醒、全局就绪队列、Codex/command adapter、结构化继续/等待、接续包与轮次/耗时预算 | SQLite 单主机；真实调用仍取决于已安装 provider 的可用配置。独立 Planner 不在本阶段 |
| P1：0.3 已实现的变化与恢复 | 不可变目标/输入/计划版本、声明式 DAG 增量重规划、本地 provider 文件检查、文件/Recorder 独立核验、资源互斥和有界恢复 | 先核验未知效果；本地检查不等于远程 provider 查询或原生会话恢复；未配置 legacy manual 验证仍为调用方声明 |
| P2：有证据的学习 | 程序知识候选/修订/去重、使用效果反馈、有预算的历史检索 | 先采用 ACE/Reflexion 的无训练方法，再按真实数据决定检索复杂度 |
| P3：多角色与多主机 | 长期角色上下文、子任务移交、资源路由和按变化通知 | 达到本地运行瓶颈后再评估 Temporal 等依赖，避免复制多份任务状态 |

P0/P1 标明已实现范围；P2/P3 是后续建议，不是工期承诺。独立语义 Planner、来源监听、更多业务核验器及跨主机接线尚未包含。实际验收与限制应以对应版本的运行证据为准，不用已存在的模块替代端到端证据。

## 后续验收设计

以下由 Luna 提出的验收设计继续作为各阶段标准；当前轮次应记录实际执行结果，不能将所有场景一概标为已通过。P1 的输入/计划与恢复场景必须使用对应版本的实际证据，不借用此前测试通过状态。

| 场景 | 应证明的行为 | 留存证据 |
|---|---|---|
| 无人工继续及重启唤醒 | 模型一轮结束后和 daemon 重启后，就绪/到期工作自动派发；从持久目标和检查点接续，已完成项不重做 | provider 自动调用轨迹、触发事件、resume packet、claim 与状态事件 |
| 重复事件与丢失确认 | 同一来源事件重复送达、确认丢失后重送，只产生一次逻辑推进和一次 run 计分 | inbox 去重记录、状态变迁、run 与 item 映射 |
| 输入变化与重规划 | 输入版本变化后显式更新计划，保留历史证据；重复追加稳定键保持幂等 | 输入版本、计划差异、原工作键/检查点/证据 |
| 外部效果未知 | 在动作后、响应前中断，恢复后先待核验；实际结果确认后才计入完成或允许后续执行 | Recorder run/业务查询、验证命令、导入结果、失效 claim 记录 |
| 上下文增长 | 随历史增长，接续包按配置预算组装且可重复解释；所有遗漏历史仍可回查 | 包大小、纳入/排除的来源 ID、摘要与原记录入口 |
| 空闲与条件唤醒 | 无就绪工作和无到期模型任务时不发模型请求；条件事件到来后自动推进，避免重复领取 | provider 调用计数、等待条件、事件消费及领取记录 |

长期质量指标应另外记录目标最终核验、无人工推进的完成情况、重复业务动作、恢复结果、每项已核验工作耗时和费用。具体目标值应在真实工作样本上制定，不能凭论文分数宣布达到 Dots/Grok Bot 的整体水平。

## Related documents

- [README：当前能力与启动方式](README.md)
- [任务接续 Skill](yonclaw-tasks/SKILL.md)
- [当前任务与核验实现](runtime.py)
- [输入与计划版本实现](versioning.py)
- [独立验证与恢复实现](recovery.py)
- [当前命令 worker](worker.py)

## Shared file tickets V1

Use Windows to submit tickets, download accepted files and read Eval directly from Oracle over Tailscale. Oracle hosts the hub, the dedicated pilot database and the DSH worker. Other harnesses can use the same HTTP contract.



The original three-machine acceptance also verified a download from Tencent Cloud. That check is a historical result. Run future delivery and Eval checks from Windows.

1. Start the hub with `python runtime/shared_hub.py serve --db /path/to/pilot.sqlite3 --host <hub-address> --port 18746`. Point clients at this URL. The server opens an empty or previously initialized pilot database.
2. Create a ticket with `python runtime/shared_hub.py call --url <url> --operation-id <unique-id> --input ticket.json create`. Supply `title`, `goal`, `filename` and the creating machine's `host_id`. To direct it to one machine, include `required_host`. Set either `expected_sha256` or an `acceptance` object such as `{"type":"json_file","json_path":"total","expected":42}`. The hub sets the validator's file path.
3. An existing harness can call `POST /api/call` with `operation_id`, `action` and `arguments`. Claim using `task_id`, `worker`, `host_id` and `harness`. Save progress using `checkpoint` with the returned `item_id`, `claim_token`, the next `sequence` and a checkpoint object. Finish with `deliver`, the same item and token, `content_b64`, and the native session ID and usage when available. The CLI accepts `--file` to supply the bytes.
4. For DSH, run `python runtime/shared_dsh_worker.py --url <url> --work-dir <local-directory> --host-id <execution-host>`. Each invocation takes one pending ticket assigned to the named host. Pass `--task <id>` for an explicitly selected ticket. DSH uses its installed headless profile and a fresh working directory.
5. Open `/tickets/<task-id>` for the file and Eval, or fetch `/tickets/<task-id>/artifact`, `/tickets/<task-id>/eval` and `/tickets/<task-id>/json`. A compact inventory is available at `/api/tickets`. The hub reopens the submitted file for the configured byte, JSON or workbook check, and verifies its recorded digest on download.

The pilot supports one file of up to 8 MiB per ticket. Each network mutation uses a stable operation ID and stores its response in the same transaction. After a lost response, resend the same envelope. The DSH worker records it locally as `<action>.request.json` before sending. An expired or uncertain execution goes to `needs_verification`; inspect the original attempt before authorizing another execution. Eval retains the coverage of the native usage record.

When the original DSH run directory is on the hub, `python runtime/shared_dsh_worker.py --reconcile <run-directory> --db <pilot-database>` can settle an uncertain result. It reads the native terminal event, matches the session directory and claim generation, and applies the original file validator before crediting the same attempt.

## Oracle 共享任务与状态（完整方案）

建议由 Oracle 常驻任务中心保存唯一权威状态，Windows 和 Oracle 的 Agent 都通过同一 API 领取、保存进展和提交结果。Windows 保留浏览器、桌面应用及本地目录执行能力，Oracle 承担常驻服务及具备运行环境的脚本；共享任务状态并不自动迁移浏览器登录态或 AI 执行环境。

### 同步方式选择

| 方式 | 能解决什么 | 主要限制 | 判断 |
|---|---|---|---|
| Oracle 任务中心 + 两端 API 客户端 | 一处事务分配任务，两端及时看到相同的目标、领取、进展与结果 | 需要远程客户端、宿主路由、断线语义及成果通道 | 推荐的目标方案 |
| 暂时保留 Windows 为中心，Oracle 通过 API 接入 | 可先验证接口和一份状态，迁移范围较小 | Windows 休眠或断网时不能持续获取任务 | 可用作短期过渡 |
| 两端各写 SQLite，再复制/合并文件 | 只复制文件字节 | 无法合并同时领取、资源锁、验收和不确定结果 | 不作为任务同步方案 |

[SQLite 官方网络使用说明](https://www.sqlite.org/useovernet.html)建议将数据库引擎和文件放在同一主机，通过客户端/服务端或代理传输调用；网络文件的锁与同步语义可能破坏数据库假设。初期可继续使用 Oracle 本机 SQLite，无需仅因两台客户端就立刻迁移数据库；若后续实测出现写竞争或多服务实例需求，再评估服务器数据库。[WAL 文档](https://www.sqlite.org/wal.html)也明确 WAL 依赖同主机共享内存，并非跨机器文件共享机制。

### 目标结构

~~~mermaid
flowchart LR
  PC[Windows Agent / 浏览器] <-->|任务 API| HUB[Oracle 任务中心]
  OA[Oracle Agent / 脚本] <-->|任务 API| HUB
  UI[托盘与看板] <-->|读取同一状态| HUB
  HUB --> DB[(Oracle 本机任务库)]
  PC --> ART[成果上传 / 宿主目录索引]
  OA --> ART
  HUB --> ART
~~~

### 最小接口与数据约定

#### 统一写入口

- 增加远程 MCP/CLI action 转发，客户端不再同时写旧本地库。Windows 托盘代理工作台语义 API，不能把 RemoteStore 直接交给依赖 SQL 的 Workbench。
- Oracle 中心提供不自动启动 provider 的控制模式，执行 worker 另行配置。初期采用单一控制实例，不预设跨节点集群。
- DSH SSH 继续承担既有连接、部署和维护，日常业务状态通过任务 API 或复用现成 connector 的 RPC 传输。主机会话观测和 Toolkit 业务任务状态分别存放，避免把进程存在直接当成任务已完成。

#### 断线与一致性

- 写请求携带稳定 operation_id 与请求摘要，收据在业务事务中保存。相同请求重发返回同一结果，内容不一致则拒绝。
- claim 回包丢失先查询该 operation_id，不盲目再次领取。检查点用递增序号或预期版本阻止旧队列覆盖新进展，沿用已有 event_id/change_id 去重及 expected_revision/CAS。
- 缓存可供断线时查看，但标明更新时间且不承接离线领取。未知结果保留 needs_verification 与资源占用，观察后再决定接续。

#### 执行宿主

- 登记 host_id、agent_id、真实 session_id、工作区与能力，任务声明 Windows 浏览器或 Oracle 脚本等需求。服务端决定可领取项，并用服务端时间管理 lease。
- 失联后不在两端同时续跑业务副作用，由实际宿主的观察适配器核实结果。现有 require_claim 可作为执行适配器门禁，任务 MCP 并不拦截所有外部工具，因此不能宣称外部业务操作已具备 exactly-once 语义。

#### 成果与验收

- 使用逻辑 task 输出目录加各 host 的根目录映射，旧 D:/ 与 C:/ 路径保留原宿主。Linux 不把这些路径当作可访问目录，也不创建同名目录来冒充成果。
- 文件记录 artifact_id、host_id、原路径、大小、哈希和上传状态，上传后才提供中央下载。哈希仅证明字节一致，不替代业务核验。
- Recorder 的 localhost Bridge 由 Windows 观察适配器实际读取，Oracle 保存可追溯收据并按 run ID 去重。Oracle 自己的环回地址不能充当 Windows 浏览器的核验来源。

#### 增量读取与 Eval

- 事件按 event_seq 增量读取，日志留在原宿主。定量报告携带来源宿主、harness、HKT 窗口、口径版本和哈希，重复报告不重复加总。
- 当前已提供调用、失败、重复、工具耗时和按运行端统计的会话 Token 记录；任务效率另按本日独立验收工作项统计完整周期耗时及原生用量完整样本。旧记录或会话绑定不足时只保留部分观测，跨机设计继续保留任务、会话和轮次关联，未归属用量不平均分配给插件。
- 每日 AI 复盘目前由本地 Codex heartbeat 安排。迁到 Oracle 前，需验证 Oracle 的 AI 执行器及现有 Radar/Drive 读取能力，状态上云不等于电脑关闭后 AI 已能自动运行。

### 实施次序与验收门槛

- 先实现远程 action 客户端、写收据和可关闭执行器的中心服务，用独立数据库验证两台 worker 同时领取只成功一次、请求回包丢失不多领、旧检查点不覆盖新状态、过期 token 不能提交。任何测试由 Luna 负责，不重放历史业务操作。
- 再增加宿主路由、成果上传和本地验证收据，验证 Windows 与 Oracle 各取正确能力的工作，云端能重新读取上传文件；未上传和仅本地文件明确标出。
- 切换前盘点所有 MCP、CLI、worker、daemon 和定时任务写入口，短暂关闭新领取。已有执行的最终检查点、等待和不确定状态全部保留。
- 导出一致快照，保留 task/item/run ID、版本、事件、目录与收据，核对后一次切换权威。旧本地库作为只读历史，网络异常不把不确定项自动改回待执行。
- 最后把已有 SAMPLE 展示快照改为从中心读模型生成，并按需迁移可在 Oracle 执行的日报/脚本。当前9点每日 AI 自动化和8小时 Radar 在新执行端完成验证前保持原运行位置。迁移后只保留一个每日调度所有者，避免两台机器同时生成同日复盘。

这一方案未做远程部署、数据库迁移或运行中任务接管；现场核查记录保存在本次 Toolkit 工作项中。

### 合并后的试点边界

共享票据 CLI 仅保留为显式选择的文件交付试点。它不由 Hewitt 安装器、现役 owner、HUD 或定时调度自动启动。Hub 只绑定 127.0.0.1，必须使用带试点标记的独立账本；需要跨机器连接时，仅走另行授权的 SSH 转发。它不领取、迁移或更新现役 SAMPLE 原项。环境身份和主机验收另行验证，不将试点测试当作已部署。
