# billion-context-yonbuddy — 给 YonBuddy 装 bili 上下文压缩

把模型流量改道到本机 [billion-context](https://github.com/ranxianglei/billion-context)（bili）泳道：
模型自己用 `compress` 把一段历史折成摘要、用 `decompress` 随时展开，窗口按 240K 计。

## 状态：当前 YonBuddy 构建上接不通（已实测）

2026-11-06 在本机实测，**链路被桥的 relay 挡住**，hook 保留但不建议启用：

```
[WARN] [relaybroker] reject: peer is not an App descendant: 127.0.0.1:62064
```

YonBuddy 的 `127.0.0.1:<随机端口>` 不是普通 HTTP 服务，而是桥里的 `relaybroker`：它只服务
**YonyouBridge 进程树里的进程**，任何外来进程（计划任务拉起的 guard、bili、我们自己的 shell）
连接都会被 RST 或直接丢弃。实测三种走法：直连 401/重置、经 TCP 转发器重置、经 bili 转发
`upstream-reset ECONNRESET`；同一时刻 App 自己的 `codex-app-server` 连接一直是 ESTABLISHED。

结论：只要 bili / 转发器不是 App 的后代进程，就进不了这条链路；而现在没有把子进程挂进
`codex-app-server` 名下再发请求的接口。绕不过去的地方在这里，不在 bili 也不在 guard。

要真正接通，需要下面任一条成立：

- 桥提供 relay 的 peer 白名单（或对本机回环放开「只看 token」）；
- 桥允许在 `[model_providers.yy-relay]` 里指向一个**自定义上游**，而不是只给 `127.0.0.1:<内部端口>`；
- 桥把子进程父链规则改为按用户/会话判定，而不是按进程后代。

拿到上述任一条后，按本文末尾「重测」跑一遍即可确认，不用改代码。

## 为什么只能用这个接缝

`YonyouBridge.exe` 拉起 `codex-app-server.exe`，模型走 `config.toml` 的
`[model_providers.yy-relay]`：`base_url` 指向 `127.0.0.1:<随机端口>/v1`，`wire_api = responses`，
纯 HTTP，端口每次启动都变，整份文件由桥托管、启动前重写，认证靠进程环境里的 `YY_CODEX_TOKEN`
（不落盘、每次新签）。

所以 bili 官方给 Codex 的证书 MITM 姿势无效（只挡 HTTPS），能用的只有 `/bili/<上游地址>` 前缀改写：

```
codex-app-server ──► 127.0.0.1:18790/bili/http://127.0.0.1:18791/v1 ──► 转发器 18791 ──► relay ──► aiimpl
```

中间那个 `shim.py` 是必须的：relay 对 bili 自己的直连会 RST，隔一层纯 TCP 转发才稳定。

## 组件

| 文件 | 作用 |
| --- | --- |
| `guard.py` | 常驻守护：盯 `config.toml`、管 bili 泳道、管转发器；子命令 `status` / `enable` / `disable` |
| `shim.py` | 回环 TCP 转发器（18791），每次连接从 `shim.json` 读当前 relay 端口 |
| `install.ps1` | 复制脚本、写 `bili.json`（窗口 240000）、注册登录自启计划任务 |
| `uninstall.ps1` | 先还原直连，再停任务、杀进程 |
| `test_guard.py` | 改写/还原/原子写/端口解析自测（17 项） |
| `probe.py` | 带真 token 的链路探针：直连 / 转发器 / bili 三条路各打一次 |
| `reset.py` | 一键清场：停任务、杀 guard/bili/转发器、把 `config.toml` 还原成直连 |

运行期文件都在 `%LOCALAPPDATA%\YonClaw\billion-context\`：

| 文件 | 内容 |
| --- | --- |
| `bili.json` | 泳道配置：端口 18790、`modelContextLimit: 240000` |
| `relay.json` | 最近一次看到的真实 relay 地址（还原时用） |
| `shim.json` | 转发器目标端口 |
| `guard.log` / `shim.log` / `bili.log` | 三份日志 |
| `sessions\` | 本泳道独立的 bili 会话库 |
| `disabled` | 停用标记，存在即停用 |

## 安装

```powershell
.\install.ps1                  # 装脚本 + 泳道配置 + 计划任务 YonBuddyBillionContext
.\install.ps1 -Disabled        # 装好但不接线（当前构建建议用这个）
.\install.ps1 -Window 240000   # 显式指定窗口
.\install.ps1 -TestOnly        # 只看装没装
```

装完必须完整重启 YonBuddy 才可能生效（配置只在 app-server 启动时读）。

## 为什么窗口写 240K 而不是 256K

目录里标的 256K 是模型上限，留约 16K 给输出和工具调用更稳；本机按用户要求取 **240000**。
`maxContextLimit: 65%` 是开始折叠的线，`emergencyThresholdPercent: 90%` 是强制折叠线。

## 常用命令

```powershell
$py = "C:\Python312\python.exe"; $d = "$env:LOCALAPPDATA\YonClaw\billion-context"

& $py -X utf8 "$d\guard.py" status     # 健康、端口、窗口、是否绕行、bili 收到多少请求
& $py -X utf8 "$d\guard.py" disable    # 还原直连并停泳道
& $py -X utf8 "$d\guard.py" enable     # 重新接线
& $py -X utf8 "$d\reset.py"            # 一键回到直连（排障用）

curl.exe -s http://127.0.0.1:18790/__bili/health
curl.exe -s http://127.0.0.1:18790/__bili/stats
```

## 重测（拿到桥的放开之后）

```powershell
# 1. 接线
& $py -X utf8 "$d\guard.py" enable
# 2. 在「App 内的 shell」里跑带 token 的探针（token 只在 App 进程树里有）
& $py -X utf8 "$d\probe.py"
```

判读：

- `direct` 与 `shim` 都返回 200/400/401 之一 → 链路是通的，`bili+shim` 也返回同样形态即可收工；
- 仍是 `URLError` / `ConnectionResetError` / `upstream-reset` → relay 还在按后代进程拒绝，看
  `%APPDATA%\YonyouBridge\logs\bridge.log` 里有没有新的 `not an App descendant`。

注意：`routed_through_bili: true` 只证明文件被改写，不证明请求真的走通；唯一硬证据是
`bili_requests_seen` 随对话增长。

## 已知边界

- **只在新启动的 app-server 生效**：config 只在启动时读一次。
- **毫秒级竞态**：桥重写与 guard 改写之间有 10–40ms 裸地址窗口，期间请求直连，不影响正确性。
- **假死处理**：bili 进程活着但不监听时，连续 3 次探活失败会被 kill 重拉；端口被僵尸实例占住时
  先等端口释放再拉起，不再反复 fork。
- **独立会话库**：不与 dsh 泳道（18789）共用 `sessions/`。共用时那边一个 1462 条消息 /18.6MiB 的
  会话会把 bili 的 event loop 拖到卡死（bili 自己会打 #4762/#4528 警告）。
- **卸载顺序**：先 `uninstall.ps1`（内部先 `disable` 还原直连）再删目录，否则模型连不上。

## 自测

```powershell
& C:\Python312\python.exe test_guard.py
```

覆盖：加前缀、幂等、还原字节级一致、不碰别的 provider 段、忽略注释行、relay 端口解析、原子写、240000 常量。

## 卸载

```powershell
.\uninstall.ps1            # 还原直连、删任务、杀进程，保留配置和日志
.\uninstall.ps1 -Purge     # 连安装目录一起删
```
