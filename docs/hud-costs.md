# 在 Hewitt 核对 Token 和实际支出

打开 [HUD → 成本](http://127.0.0.1:9341/hud#costs)，选择今天、近 7 天、本月、上月、累计或自选日期。日期均按 UTC+8，包含起止日。展开一个执行端，能看到每个模型的调用量、普通输入、缓存读写、输出和单价。「分析 → 活跃与成本」可进一步查到小时。

- **用量**来自本地记录。Token = 输入 + 输出，命中率 = 缓存读取 ÷ 输入。缓存读写已经包含在总输入中；推理已经计入总输出。同一响应在日志里重复出现时，按响应标识去重。
- **API 等值**是按公开标准文本单价估算的参考数。普通输入、缓存读、缓存写、输出分别乘每百万 Token 单价，合计后除以一百万。未匹配费率仍统计用量，金额留空。报价不含工具费、税费、赠送额度、折扣或套餐抵扣，不能用来推断用户实付。
- **付款日**按付款日期汇总已确认的 API 扣款和套餐账单。**服务期**按天分摊同一批账单，跨月时用累计分摊额相减，保证各段相加等于原金额。两种口径不相加，不换汇。没有账单是未登记，只有明确填了 0 才是零元。

例如一笔 31 美元的月费，服务期是 12 月 20 日至 1 月 19 日。如果 12 月 20 日付款，12 月实付 31 美元；分摊到 12 月 12 美元、1 月 19 美元。若两个执行端共用，在同一笔账单中都勾选，只算一次。按服务期查看时，每百万分摊 = 该币种本期分摊金额 ÷ 所关联的 Token × 1,000,000。同一币种下重叠的执行端和日期只计一次用量。该比值反映已登记费用与所关联用量的关系，不能区分同一执行端中的多个账号。

## 记一笔账单

1. 点「记账单」，选择「套餐」或「API」，填写名称、币种、实付金额和付款日。用实际扣款凭据；预充值和同一笔消费不要重复登记。
2. 确认服务期。套餐可选一个月或一年，API 默认单日；按月结算的 API 请填写实际起止日。不会自动生成下期扣款。
3. 选择关联执行端，保存。选择「账单明细 → 全部」可找到其他月份的账单。点原记录可更正或作废，取消作废即可恢复。

账单保存在与当前任务库同目录的 `<库名>.hud-costs.sqlite3`。刷新用量时也会在这里缓存最近一次完整的分时计数，服务重启后可先看上次结果。缓存不含对话、请求编号或原始日志路径。更换机器或备份时带上此文件。不要在名称和标识中填写凭据、卡号或个人账号。

## 脚本接入执行端

自动发现沿用用户目录、应用数据目录和现有评估日志配置。典型来源如下：

| 来源 | 读取的记录 |
| --- | --- |
| Codex、YonBuddy | Rollout 中的 `token_usage_record`，旧记录使用未重复的 `token_count.last_token_usage`；排除继承的前缀和桥接副本 |
| YonCode | Billion Context 的 SQLite `egress_usage`，只算 S 结算，排除复制的父会话记录和 DSH 代理库 |
| DSH | v4 `*.jsonl.zstd` 的回复用量，优先取回复本身的模型，需要本机 zstd |
| Antigravity | 本地轨迹 SQLite 的 `steps`、`gen_metadata` |
| Claude Code | JSONL 中助手消息的 `message.usage`，不重复加入 CLI 会话总计 |
| Gemini CLI | `.gemini/tmp` 下带有用量的会话 JSON / JSONL |
| OpenCode | V1 SQLite 的 `step-finish` 部件，不重复加入上层消息 |
| Pi、OpenClaw | `.pi`、`.openclaw` 会话的助手消息 `usage` |
| Cursor | `cursor-usage*.csv` 或 `usage-events*.csv` 导出；需 Date、Model、Input (w/o Cache Write)、Input (w/ Cache Write)、Cache Read、Output Tokens、Total Tokens 列 |

其他执行端只需将每次调用写成一行 UTF-8 JSON。例如将下列**结构示例**中的数据换成真实值后，在运行 Hewitt 的用户目录 `~/.hewitt/usage/` 存为 `dots.hewitt-usage.jsonl`。不要把同一调用再从别的渠道导入。

```json
{"harness":"dots","request_id":"receipt-42","timestamp":"2026-12-01T14:00:00+08:00","model":"gpt-6.2-sol","input":1000,"cached":750,"write":50,"output":100}
```

- `harness` 用未被内置读取器占用的小写 ID，以字母开头，最多 36 位，可含数字和连字符。相同执行端和 `request_id` 的重复导出只计一次。时间戳带时区，也可用 Unix 秒或毫秒。
- 总输入 `input` 包含 `cached` 和 `write`；`output` 包含推理。以上例为准，普通输入是 200，总 Token 是 1,100。字段均为非负整数。
- 也可以提供 `format` 与原始 `usage` 代替这四个计数。`responses` 对应 OpenAI Responses，`chat` 对应 Chat Completions（含 DeepSeek），`anthropic` 对应 Messages，`gemini` 对应 Gemini 的 `usageMetadata`。只需要计数字段，无需对话、完整返回或密钥。

```json
{"harness":"my-cli","request_id":"receipt-43","timestamp":"2026-12-01T06:00:00Z","model":"deepseek-flash","format":"chat","usage":{"prompt_tokens":1000,"prompt_cache_hit_tokens":750,"completion_tokens":100,"total_tokens":1100}}
```

在仓库根目录运行下面的命令只检查指定目录。省略 `--no-defaults` 会同时发现本机其他来源。`--summary` 和 HUD 共用读取器，`--json` 的文件列表含本机路径，分享结果时只取 `summary`。

```powershell
python -X utf8 runtime/token_sources.py --root "$HOME/.hewitt/usage" --no-defaults --summary --json |
    ConvertFrom-Json | Select-Object -ExpandProperty summary
```

其他导出目录可以通过 Hewitt 进程的 `HEWITT_TOKEN_SEARCH_ROOTS` 指定，多个目录使用系统路径分隔符。HUD 初次读取会扫描本机文件；切换日期复用采样。放入新文件后，点成本页右上角刷新可立即重新发现。不可读记录在「计价与数据来源」提示。

## 脚本核对和导入实付

`GET /api/hud/costs?period=month` 读取账单和最近一次用量快照。首次尚未采样时 `usage` 是 `null`；加 `refresh=1` 读取本机用量，`refresh=force` 同时重新发现文件。`period` 可取 `today`、`week`（近七天）、`month`、`last_month`、`all`；指定日期用 `start=YYYY-MM-DD&through=YYYY-MM-DD`。

```powershell
$hud = "http://127.0.0.1:9341/api/hud"
$report = (Invoke-RestMethod "$hud/costs?period=month&refresh=1").data
$report.usage.by_harness | Select-Object source, tokens, cached, estimated_cost
$report.billing.paid
```

将已付款的账单整理为一个 JSON 对象，字段如下。`id` 用不含隐私的稳定凭据编号；金额 `amount` 为最多两位小数的字符串。接口返回的 `cents`、`paid`、`allocated` 金额使用各币种的百分之一单位，`estimated_cost` 使用元、美元等主单位。

```json
{"id":"invoice-2026-12-001","label":"共享月费","kind":"plan","amount":"31.00","currency":"USD","harnesses":["codex","dots"],"paid_on":"2026-12-20","start":"2026-12-20","through":"2027-01-19"}
```

以下命令会写入当前 HUD，请将 `confirmed-bill.json` 换成自己的真实账单。相同编号与内容重复提交不新增。修改时带上最新的 `version`；遇到版本冲突先重读原记录。`kind` 可取 `api` 或 `plan`，可用币种见报告的 `currencies`。

```powershell
$bill = Get-Content -Raw -LiteralPath ./confirmed-bill.json | ConvertFrom-Json
$body = @{action="save_charge"; arguments=$bill} | ConvertTo-Json -Depth 4
Invoke-RestMethod -Method Post -Uri $hud -ContentType "application/json; charset=utf-8" -Body $body
```

## 怎么核对 API 等值

[费率表](../runtime/hud_costs.py)按标准文本价格估值，使用同一版价目表重算历史用量。GPT 长上下文按**单次**请求判断，含缓存的输入超过 272,000 才应用长档。GPT-6 缓存写按 30 分钟、Claude 缓存写按 5 分钟基准估值。DeepSeek 按北京时间周一至周五 09:00–12:00、14:00–18:00 为高峰，其余半价，法定节假日按内置日期表排除。参见 [OpenAI](https://developers.openai.com/api/docs/pricing)、[DeepSeek](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)、[Gemini](https://ai.google.dev/gemini-api/docs/pricing)、[Claude](https://platform.claude.com/docs/en/about-claude/pricing)。
