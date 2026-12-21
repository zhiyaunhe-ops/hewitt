# GitHub → Router → Worker → 回帖（0.8）

> This is an opt-in source pilot, not the live Hewitt owner. The installed Toolkit and its main ledger are never used. Start the optional commands only on a dedicated, marked ledger and only with approved source and delivery settings. The standalone MCP router is `python pilot_cli.py --db <pilot-ledger> mcp`; the worker fixture uses the `workers` subcommand. Older commands in this historical walkthrough refer to standalone pilot deployments.


0.8 在 [0.7 路由核心](SUPERAGENT.md)上增加了可常驻的闭环入口 `superagent.py`。
来源轮询、Router、Worker 槽位及发送各自调度；长任务不会阻塞其他控制通道。
本版使用单仓库 GitHub Issues / issue comments 作为来源，回帖仍进入原 issue。
PR 的普通 issue 对话可进入来源；代码 review threads、CI 和 PR 生命周期尚未接入。

## 本机准备

1. 复制 `superagent.example.json` 到 `superagent.local.json`。
2. 复制 `provider.superagent.example.json` 到 `provider.local.json`，并把 service 配置的
   `worker_provider` 改成 `provider.local.json`。相对路径均按各配置文件的所在目录解析。
3. 修改 repository、agent_login 和 Router model。model 必须使用你的服务实际提供的 ID，
   示例占位符不是可直接调用的模型名。不要把 token 写入配置。
4. 在启动服务的进程环境中配置 `GITHUB_TOKEN` 和 `DEEPSEEK_API_KEY`；也可通过配置中的
   token_env 使用其他变量名。Worker CLI 的账号和执行环境独立配置。

默认 `agent_login` 是专门用于回帖的账号，来源会忽略该账号的消息，避免回帖再次触发工作。
如果发起人和执行器共用一个 GitHub 账号，可配置 `github.allow_self_requests=true`：该账号
手动发出的请求可以入站，但带有服务消息 marker 的回帖仍会被忽略。
GitHub token 应属于配置的 agent_login，发送前通过 `/user` 核对身份。
个人访问令牌需要目标仓库的读取和 issue 评论写入权限；本版的身份检查使用用户 token，
尚未适配 GitHub App installation token。

已通过 `gh auth login` 登录的机器可以设置 `github.credential_provider="gh"`，服务启动时
直接调用 GitHub CLI 读取凭据到内存，无需复制 token 或写入服务 JSON。此模式只允许官方
`https://api.github.com` 端点，防止把 CLI 凭据转发到自定义服务器。默认仍是 `env` 模式，
按 token_env 读取环境变量。CLI 更换账号或重新授权后应重启服务以重新读取凭据。

本地 `*.local.json` 已加入 Git ignore。默认 `delivery_enabled=false`，只入站、路由、执行
并持久保存待发消息。将其设为 true 后，服务会发送该来源已经排队的消息，包含此前积压。

```sh
# 只检查本地配置，初始化缺失的来源策略；不访问网络或调用模型
python -X utf8 runtime/superagent.py --config runtime/superagent.local.json --check

# 有界单轮：轮询一次、最多路由 20 条、每个 worker 槽位运行一轮、最多发送 20 条
python -X utf8 runtime/superagent.py --config runtime/superagent.local.json --once

# 常驻
python -X utf8 runtime/superagent.py --config runtime/superagent.local.json

# 查看错误和发送队列
python -X utf8 runtime/app.py call service_status
python -X utf8 runtime/app.py serve
```

`--check` 输出凭据变量是否存在，不打印其值；配置通过不代表网络、模型账号或 Worker 已可用。
policy 仅在该来源首次出现时初始化。重启不会覆盖数据库中由操作者修改的准入策略，
后续调整使用原有 `configure_source` 和 expected_revision。

新服务默认从启动时刻开始，不导入全部旧 issue。显式配置 `github.start_at` 为带时区的
ISO 时间（例如 `2026-11-01T00:00:00Z`）可改变首次启动的起点；已有持久游标不会被覆盖。
在 allowed 中的人用 `/yonclaw 请求内容` 开头的一行或 `@agent_login` 发起请求。
首轮策略默认 observe：明确请求仍会执行，推断出的主动工作只记录 would_accept。

## Router 与 Worker

默认 Router 直接调用配置的 `/chat/completions`，不传入任何执行工具。
系统提示定义准入规则和六个返回字段；宿主严格校验字段、关联任务和当前策略版本后才接单。
每次 Router 调用有持久租约，过期调用即使稍后返回，也不能应用决定。
模型错误与非法输出采用持久指数退避，不阻塞其他请求；空闲时不调用模型。
输出预算默认为 2048 tokens，可配置 max_tokens（128–8192），另有输入字符与超时限制。

也可配置 `router.type="command"` 和 command argv 数组。命令从 stdin 读取包含
instructions、trigger、policy、related_tasks 的 JSON，stdout 只返回一个 JSON 对象：

```json
{"decision":"accept","note":"allowed actor explicitly requested this work","title":"Fix issue 7","scope":"Only fix issue 7 and verify the result","task_id":null,"matched_rules":[]}
```

command Router 保存 context/stdout/stderr artifacts；该模式的命令权限由宿主控制，
Runtime 不会把任意第三方 CLI 自动限制成无工具模型。
每次只把当前线程最多 8 个关联任务交给 Router；`attach` 不允许指向未提供的任务。
超出 max_chars 的请求保留错误供人工检查，不会静默截断关键授权信息。

Worker 继续复用已有 Codex/command provider、租约、检查点和证据机制。
服务只领取自己的 source 所授权的任务，不会顺便启动同一数据库中的其他自动化目标。
同一个任务仍只有一个 daemon claim；独立任务可并发。
`continue` 继续派发、`wait` 释放槽位、`blocked` 通知人工、结果不明通知核验并保留原恢复约束。
等待 `thread_context` 的任务可以由后续线程上下文继续；blocked 仍需显式人工 wake，
已完成任务不会因普通消息自动重开。完整 follow-up ownership/handback 属于后续生命周期工作。

## 自动准备代码目录

如需执行代码任务，给 Worker 配置增加本地仓库路径：

```json
{
  "type": "codex",
  "executable": "codex",
  "repository_path": "/absolute/path/to/local/repository",
  "base_ref": "HEAD",
  "workspace_root": "data/work",
  "artifact_dir": "data/provider-runs"
}
```

首轮从配置的 base_ref 准备 `yonclaw/<task-id>` 分支和独立 worktree；不自动 fetch、clone、
push、建 PR 或合并。base_ref 按已有本地引用解析，因此操作者应确保其对应希望使用的版本。
重试验证仓库和分支后复用目录，不 reset、不覆盖未提交工作。不属于该任务的既有目录会拒绝使用。
工作目录不是 OS 沙箱，凭据也不是隔离的；既有 provider 仍以启动进程的 OS 用户运行。

## 入站与持久发送

- issues 和 repository issue comments 各自分页读取，两个流都读完才推进游标。
  轮询时间保留重叠窗口；部分成功后崩溃可以重读，已保存消息由 source + event_key 去重。
- 请求身份、线程编号与机器人类型来自平台字段。正文不能声明自己具有另一个人的权限。
  相同 issue/comment 的纯状态或标签更新不生成新请求；正文/标题编辑生成新版本事件。
- 初始接单消息在 accept 事务中排队。结果、阻塞及未知效果通知通过持久事件游标收集，
  收集游标和发送收据同事务提交；普通进度和等待保持静默。
- 每个 issue 的消息按入队顺序发送，先接单再结果。发送失败持久退避（5 秒起，上限 300 秒），
  lease 防止两个健康进程同时处理同一收据。
- 每条消息有稳定 HTML marker。发送前先读取目标线程并查找本账号的 marker；如果上次 POST
  已成功但确认丢失，可以凭平台记录补写本地收据。查找失败不盲目 POST，分页超过上限也保留队列。

GitHub 没有为这条调用链提供跨 SQLite 和远程评论的事务。marker 核对减少重复，
不能承诺端到端 exactly-once：平台读取延迟、超出租约的请求或人为删除 marker 都会影响判断。
发送租约覆盖配置分页与网络超时；重启后未到期的租约需等待到期后再核对。
401/403、限流、网络错误都保留待发消息；失败的前序消息会挡住同一 issue 的后续消息。
通过 `service_status` 或面板检查原因，修复配置/权限后服务会重试。

通知中会包含保存的证据摘要和来源。未配置独立验证器的 manual 工作会明确标注证据来自
执行器报告；不能把这类完成声明等同于独立业务核验。配置文件/Recorder 验证器时继续遵循原有检查。

退出常驻服务会等待在途网络请求和 Worker 结束；强制杀进程后按持久租约及原有未知效果恢复处理。
本版没有 OS 开机服务、多主机统一槽位、独立 Watchdog、PR review/CI 闭环或平台 webhook。

## 验证与依据

新增测试使用真实本地 HTTP 服务和真实命令子进程，覆盖自动入站→模型接口→Worker→回帖、
空闲不调用模型、长 Worker 期间继续路由、部分分页失败、身份核对、旧策略/租约拒绝、
确认丢失/进程重启后的 marker 恢复、发送顺序及 worktree 重试保留修改。
本地测试的模型 API 是 fixture，不是已连接生产 DeepSeek 模型。

API 依据：[GitHub Issues](https://docs.github.com/en/rest/issues/issues)、
[issue comments](https://docs.github.com/en/rest/issues/comments)、
[用户身份](https://docs.github.com/en/rest/users/users)、
[DeepSeek JSON Output](https://api-docs.deepseek.com/guides/json_mode/)。
