# Superagent 路由与并发执行（0.7）

> This is an opt-in source pilot, not the live Hewitt owner. The installed Toolkit and its main ledger are never used. Start the optional commands only on a dedicated, marked ledger and only with approved source and delivery settings. The standalone MCP router is `python pilot_cli.py --db <pilot-ledger> mcp`; the worker fixture uses the `workers` subcommand. Older commands in this historical walkthrough refer to standalone pilot deployments.


0.8 已在此基础上接入常驻来源、自动 Router、持久回帖与自动 worktree，使用方法见
[SERVICE.md](SERVICE.md)。本页保留 0.7 核心 API 和当时的实现范围。

参考 DeepSeek 官方 [dsh-superagent-prototype](https://github.com/deepseek-ai/dsh-superagent-prototype/tree/6337fc823ce20251c8de8085948165c81aaa701e)，
源码参考固定到 `6337fc823ce20251c8de8085948165c81aaa701e`（2026-11-01 阅读）。
主要借鉴 [domain](https://github.com/deepseek-ai/dsh-superagent-prototype/blob/6337fc823ce20251c8de8085948165c81aaa701e/docs/001-domain.md)、
[authorization](https://github.com/deepseek-ai/dsh-superagent-prototype/blob/6337fc823ce20251c8de8085948165c81aaa701e/docs/002-authorization.md) 和
[execution](https://github.com/deepseek-ai/dsh-superagent-prototype/blob/6337fc823ce20251c8de8085948165c81aaa701e/docs/003-execution.md)。
这是适配现有 Runtime 的独立实现，没有复制上游代码，也不依赖 DeepSeek Harness。

## 当前链路

```mermaid
flowchart LR
    S[可信 Source adapter] --> I[不可变 Trigger / 来源事件去重]
    P[版本化准入策略] --> I
    I --> R[Router MCP 会话]
    R -->|accept| T[现有 task + item + Mandate]
    R -->|attach| C[已有任务的线程上下文]
    I -->|订阅 fan-out| C
    T --> D[daemon 有界 worker 池]
    C --> D
    D --> W[独立 provider 调用 / 稳定任务目录]
    W --> V[原有证据核验 / 检查点 / 未知效果恢复]
    V --> H[面板：阻塞 / 授权变化 / 待核验]
```

SQLite 仍是唯一任务状态源。一个获准请求对应一个现有 task（相当于 Ticket），其初始
`request` item 交给原有 provider。后续可使用原有计划与版本工具继续分解任务。
claim/attempt、累计预算、资源互斥及未知效果恢复保持原有语义。新增表均通过
`CREATE TABLE IF NOT EXISTS` 加入旧数据库，无需重建或导出业务数据。

## 接线示例

在仓库根目录用 Python 演示一次可信来源入站；生产 adapter 应验证平台身份和事件签名，
从平台元数据获得 actor、thread、addressed、bot，不能从消息正文提取这些权限字段。
本地 CLI/HTTP/operator MCP 均是可信管理入口，不应直接提供给外部消息发送人。

```python
import sys
sys.path.insert(0, 'runtime')
from runtime import Store

store = Store('runtime/data/tasks.sqlite3')
store.configure_source('github:owner/repo', allowed=['your-login'], mode='observe',
                       rules={'ci-fix': 'Only repair failing CI on this repository.'})
trigger = store.ingest_trigger(
    source='github:owner/repo', event_key='issue-comment:123',
    thread='issues/7', actor='your-login', body='修复这个问题，并提供核验结果。', addressed=True)
print(trigger['id'])
```

同一来源的 event_key 幂等；内容冲突拒绝。编辑消息须使用新的平台版本事件 ID。
来源实例 ID 应包含仓库/租户，避免不同仓库的同名 issue 线程混合。

为 Router 模型会话注册一个独立 MCP 服务：

```json
{"mcpServers":{"yonclaw-router":{"command":"python","args":["-X","utf8","/absolute/path/yonclaw-toolkit/runtime/app.py","--db","/absolute/path/tasks.sqlite3","mcp","--role","router"]}}}
```

Router MCP 只提供收件箱、原始 Trigger、路由和任务历史读取，不提供 claim、执行、策略编辑。
initialize 会返回 Router 的工作指令。宿主还需去掉该会话的 shell、浏览器等执行工具；
MCP 角色过滤只限制本服务，并不能限制宿主提供的其他工具。已有默认 `mcp` 仍是 operator。

Router 调用示例：

```python
view = store.routing_state()
t = view['pending'][0]
receipt = store.route_trigger(t['id'], 'accept', note='本人明确请求修复 issue 7',
    expected_revision=view['policies'][0]['revision'], title='修复 issue 7',
    scope='只修复 issue 7，核验后交付结果；不合并或发布。')
print(receipt['task_id'])
```

这些动作也全部支持 CLI `app.py call <action>`、MCP `task_<action>` 和现有 HTTP API。
Router 通过 `routing_state` 获取当前策略 revision；调用时按对应 source 选择，不能混用
其他来源的 revision。`get_trigger` 可展开被接续包省略的原始请求。

## 准入和权限

| 情况 | 结果 |
|---|---|
| allowed 中的人直接请求（addressed） | explicit；off/observe/auto 下均可接单 |
| allowed 中的人未直接请求 | observe/auto 下为 inferred；off 过滤 |
| bots 中的机器人 | 只能 inferred；off 过滤 |
| 其他人/机器人 | 不产生工作候选；仍可作为已有线程的上下文 |
| inferred 的 accept | Router 必须研判并填写当前策略中存在的 matched_rules |
| observe（默认）下的 inferred accept | 记录 would_accept，不创建任务 |
| auto 下的 inferred accept | 创建带规则快照的 Mandate 和任务 |

`matched_rules` 是可信 Router 提交的研判结果；Runtime 核验规则 ID 和策略版本，
不独立证明自然语言规则在语义上匹配。空闲时不需要模型轮询。
configure_source 支持 expected_revision 比较交换；待路由候选随策略变化重新准入。
每次领取前也重新检查 Mandate：请求人被移除，或主动接单模式/匹配规则发生变化，
后续轮次不会启动，并出现在面板的授权变化提示中。正在执行的轮次不被撤销。

accept 在同一事务中保存决定、task、item、Mandate、自动化预算、订阅和初始输入。
相同路由重送返回原收据；不同决定拒绝。非法输入整体回滚，不留下半成品工单。
scope 和规则快照进入每轮 resume_packet，计划换版也不会丢掉授权来源。

attach 只把请求附加为上下文，不扩大现有 Mandate。后续线程消息通过 `thread_context`
事件分发，和 Trigger 保存同事务提交；重复入站不会重复投递。
worker 可返回 `wait` + `wait_for="thread_context"` 释放槽位。模型执行期间先到的事件
不会因随后返回 wait 而丢失。blocked/未知效果项不会被普通上下文自动重新执行，
需要原有显式 wake/检查恢复操作。已完成任务也不会因普通消息自动重开。

## 并发与目录

复制 `provider.superagent.example.json` 为本机 provider 配置，再启动：

```sh
python -X utf8 runtime/daemon.py --provider runtime/provider.local.json --concurrency 3
python -X utf8 runtime/app.py serve
```

默认 concurrency=1 保持原行为，允许 1–32；限制是每个 daemon 进程的 worker 数。
多个 daemon 仍由 SQLite claim 避免重复领取，但槽位上限不跨进程共享。
同一个 task 同时只有一个 daemon claim，独立 task 可以并行。每个槽位使用独立 provider
对象。外部共享资源请使用现有 `set_resources`，未知效果占用仍阻止冲突工作。
`--once --concurrency N` 最多调度 N 个单轮执行。退出并发 daemon 时会等待活动轮次结束；
强制杀进程后仍按租约失效和已有未知效果恢复流程处理，不能假定外部操作没发生。

新增可选 `workspace_root`：每个 task 使用 `<workspace_root>/<task-id>`，重试仍使用同一
目录，attempt artifacts 另存。目录默认是空的；需要代码仓库时，操作者先准备相应 checkout
或 worktree。未配置此项继续使用原 cwd，开启并发前须评估共享目录写冲突。
目录不是沙箱；模型仍以当前 OS 用户运行。provider、CLI 和实际模型账号需要另行安装配置。

## 已实现范围和后续接口

已实现持久准入/路由、受限 Router MCP、线程上下文、Mandate、领取时权限复核、并发池、
稳定任务目录、面板收件箱和人工关注项。保留原有证据与恢复逻辑。

本版没有 GitHub/飞书网络监听器、自动唤醒 Router 的宿主插件、独立 Router 模型进程、
消息 outbox/回帖、PR 生命周期管理、Executor follow-up ownership/handback、自动 worktree
准备、分布式槽位或独立 Watchdog。需要宿主会话实际运行 Router，再由 daemon 执行接受的
任务；仅启动 daemon 不会自动研判收件箱。上述差异意味着这是可运行的核心适配，
不等于完整复刻 DeepSeek 原型。

## 验证

```sh
python -m unittest discover -s runtime/tests
python -m unittest discover -s evaluation/tests
node hooks/yonclaw-runtime-bridge/test-handler.mjs
```

新增回归覆盖并发重复建单、入站冲突、重启持久性、observe/off/auto、机器人权限、
策略修订与失效授权、上下文去重和等待竞态、双 worker 同时运行、真实 command 子进程
写入任务目录及保存 artifacts、Router MCP 绕过隐藏工具的调用拒绝。
这些测试不使用真实模型，不代表 GitHub/飞书或长期无人值守部署已经验证。
