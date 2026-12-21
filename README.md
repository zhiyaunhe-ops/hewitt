# Hewitt

[中文架构与讨论示例](docs/architecture.zh-CN.md) · [MIT License](LICENSE)

Hewitt coordinates agent work across sessions. You can assign a task in one client,
close it, and inspect the same item in another client. A SQLite ledger keeps the
goal, current owner, checkpoints and evidence. The Windows tray is one way to
open the board; the dispatcher can keep working without the board open.

## How the parts fit

For a bound project, the DSH plugin and MCP clients share a workspace, a project
and a ledger. The diagram follows one assignment through the managed dispatch path.

```mermaid
flowchart TD
    C["DSH plugin or MCP client"] -->|toolkit.assign| L[("SQLite ledger")]
    L -->|ready items and due reviews| D["DSH dispatcher"]
    D -->|claim and record attempt| L
    D -->|start work| W["YonCode worker"]
    W -->|return evidence| D
    D -->|record receipt| L
    L -->|request and evidence| R["Supervisor and acceptance checks"]
    R -->|complete or request follow-up| L
    L -->|status and history| V["Client or HUD"]
```

### What the scheduler does

1. **Register the assignment.** The [workspace bridge](dsh/README.md) resolves the
   workspace and project. Repeating an identical assignment with the same key in
   that scope returns the original item. Changing its contents raises a conflict.
2. **Find due work.** The [runtime scheduler](runtime/orchestration.py) handles
   schedules, waiting items and expired leases. A `scheduler_tick` updates the
   ledger; calling it alone does not launch a worker.
3. **Dispatch eligible work.** The [DSH service loop](dsh/bridge.py) checks work
   across bound workspaces. [Provider capacity](runtime/provider_capacity.py)
   uses the configured memory or fixed-count policy. Browser work also needs an
   eligible space. The dispatcher records the attempt's request ID and generation
   before opening the worker workspace.
4. **Reconcile the result.** The [supervisor](dsh/supervisor_dispatch.py) can
   review the return using a [separately configured harness](docs/supervisor-execution.md).
   The host checks the receipt against the original attempt and applies the
   [acceptance rules](runtime/business_acceptance.py). A worker exit alone
   never proves the requested change took effect.

**Example: a save times out.** The item stays in `needs_verification`. Check
the original attempt and confirm the process has stopped. Once the recovery
checks pass, use [read-only verification](dsh/README.md) to inspect the saved
value. If it already matches, return that evidence on the original item.
Replaying the save just because the lease expired could duplicate the change.

### Which processes do I need?

| Goal | Required path |
|---|---|
| Track tasks locally | [Runtime](runtime/README.md) via CLI, MCP or the HTTP board. Standalone tasks do not need DSH. |
| Dispatch project assignments | Configure the workspace binding and run one DSH dispatcher for the ledger. The optional [resident owner](dsh/resident_owner.py) runs inside that service's lock. Opening another client does not add another dispatcher. |
| Preserve context during OpenClaw compaction | The [hook](hooks/yonclaw-runtime-bridge/HOOK.md) records session events and extends live leases. |
| Find recurring failures | [Evaluation](evaluation/README.md) measures session logs. Run [tasks_bridge.py](evaluation/tasks_bridge.py) with `--apply` to create triage items from the report. |

The Python runtime requires Python 3.11+. The MCP and skill name remains
`yonclaw-tasks` for existing installations. See [runtime/version.py](runtime/version.py)
for the version. Optional integrations include the [Superagent router](runtime/SUPERAGENT.md)
and [GitHub intake and replies](runtime/SERVICE.md).

[Try a standalone board first](#inspect-a-standalone-board) · [Deployment settings](docs/deployment.md)

## Quick links

| What you want | Where |
|---|---|
| Install on this machine | [Install](#install) |
| Check what is installed | `pwsh -File install.ps1 -Status` |
| Dispatch project work and review the same return in DSH, Codex or another MCP client | [Shared workspace tool](#one-workspace-across-clients) |
| Copy it to another machine | [Replicate](#replicate-and-upgrade) |
| Upgrade an existing bound deployment from one Git commit | [Git release procedure](docs/releases.md) |
| Understand the unified source and retired overlays | [Source decisions](docs/source-unification.md) |
| Install the Windows tray and sign-in startup | `pwsh -File runtime/install-tray.ps1` |
| Open the task board from the tray | `pwsh -File runtime/start.ps1` |
| Run the task board in a terminal | `python -X utf8 runtime/app.py serve` |
| Share file tickets and Eval across machines | [Shared ticket pilot](runtime/ARCHITECTURE.md#shared-file-tickets-v1) |
| Count running YonBuddy sessions and inspect claim coverage | [Live sessions and claims](runtime/README.md#真实会话与领取约束) |
| Generate a daily report | `python -X utf8 evaluation/eval_runner.py` |
| Tool reference | [Tool surface](#tool-surface) |
| Review and verify local Browser improvements | [Local Browser Eval](runtime/README.md#本机-browser-eval-改进与复验) |
| Runtime internals | [runtime/README.md](runtime/README.md) |
| Metric definitions | [evaluation/README.md](evaluation/README.md) |

## One workspace across clients

DSH's native plugin and the existing `yonclaw-tasks` stdio MCP server expose the same `toolkit` tool on a bound installation. A ticket created by one client is visible to the other by its original key and assignment ID. For example, use this tool input in Codex, Claude Code or another local MCP client to read a returned ticket:

```json
{"workspace":"D:\\work\\project","status":{"key":"release-notes"}}
```

Use the project's absolute directory. DSH can infer it from the current session; an MCP client must send it. Omit `status` for the project overview or use `assign` for new, authorized work. Match the same `project_tag` when choosing a non-default project. [Operations and receipt fields](dsh/README.md) are identical across clients.

To connect a client, register `python -X utf8 /absolute/path/to/runtime/app.py mcp` as a local **stdio** server. On a new Windows deployment, [bind the dispatcher](dsh/README.md#connect-the-windows-plugin) once; no DSH installation is needed for an MCP client. Set `YONCLAW_TOOLKIT_CONFIG` to an absolute binding file to choose a deployment explicitly. Otherwise clients reuse the existing `~/.dsh/yonclaw-tasks.json` when present; new installations use `~/.yonclaw/toolkit.json`. Without a binding, the server still provides the ordinary `task_*` tools on their original database.

## Install

Prerequisites: Windows or macOS with PowerShell 7, Python 3.11+ (found automatically —
`YONCLAW_PYTHON`, then `python`, `python3`, `py -3`; the first that reports 3.11+ wins), Node 18+
only if you want the hook dispatch test, and at least one client — YonClaw, Codex or Claude Code.

```powershell
git clone https://github.com/zhiyaunhe-ops/hewitt.git D:\work\yonclaw-toolkit
cd D:\work\yonclaw-toolkit
pwsh -File install.ps1 -All
```

No interpreter path is needed. Pass `-Python C:\Python312\python.exe` only when detection picks
the wrong one — the resolved absolute path is what gets registered and written to `target.json`.

### macOS

The runtime, MCP server, hook and evaluation are Python 3.11+ standard library only, so they run
unchanged. Install PowerShell 7 first (`brew install --cask powershell`), then the same command;
the installer creates symlinks instead of junctions. Two differences:

- There is no YonBuddy `codex-home` config on macOS, so that target reports
  `skipped (no APPDATA outside Windows)`.
- `evaluation/config.json` lists Windows session paths (`%APPDATA%/...`). Edit the sources there to
  your Codex or Claude log directories; the runtime is unaffected.

Whether YonClaw itself ships a macOS build is a separate question — Codex and Claude Code do. The
macOS branches (symlinks, path handling, `start.ps1`) are written but **have not been run on a
Mac**; everything below was verified on Windows only.

`-All` is shorthand for `-RegisterMcp -InstallHook -EnableHook -Verify`, plus `-InstallTray` on Windows. On an unfamiliar machine
run `-DryRun` first: it prints the same plan and writes nothing.

### What the installer writes

| Target | Content | Repeatable |
|---|---|---|
| `~/.codex/skills`, `~/.agents/skills`, `~/.workbuddy/skills`, `~/.yoncode/skills`, `<workspace>/.claude/skills`, `<workspace>/.yonbuddy/skills` | Links to `runtime/yonclaw-tasks` and `evaluation/skill-evaluation` (junction on Windows, symlink on macOS) | yes, reports `ok` |
| `~/.codex/config.toml`, YonBuddy `codex-home/config.toml`, `~/.claude.json`, `~/.workbuddy/mcp.json`, `~/.yoncode/mcp.json`, project `.mcp.json` | The `yonclaw-tasks` stdio server entry | yes, with a timestamped backup |
| `~/.openclaw/hooks/yonclaw-runtime-bridge` | Hook copy plus `target.json` (absolute runtime and interpreter paths) | yes, refuses to overwrite a folder without `HOOK.md` |
| Windows Start Menu, desktop and Startup folder | `Hewitt.lnk`, with the detected interpreter and existing database path | yes, updated in place |
| `runtime/data/tasks.sqlite3` | Task database, created on first use, ignored by Git | never touched |

The hook is a copy, not a junction, because `target.json` is machine-specific. Skills are
junctions, so `git pull` updates them immediately.

The YonBuddy `codex-home` entry is written as `required = false` with no startup budget, matching
what yonyou-bridge regenerates before each start; the other clients get `startup_timeout_sec = 60`.
Entries are compared by value, so the host's own quoting does not register as drift.

### Flags

| Flag | Effect |
|---|---|
| `-All` | `-RegisterMcp -InstallHook -EnableHook -Verify`, plus `-InstallTray` on Windows |
| `-InstallTray` | Install Windows tray shortcuts, enable sign-in startup and launch the tray |
| `-Python <path>` | Override the auto-detected interpreter |
| `-RegisterMcp` | Rewrite only the `yonclaw-tasks` MCP entry in the six configs |
| `-InstallHook` | Copy the hook to `~/.openclaw/hooks` and write `target.json` |
| `-EnableHook` | Run `openclaw hooks enable yonclaw-runtime-bridge` |
| `-OpenClawCli <path>` | Use a specific `openclaw` CLI when it is not on `PATH` |
| `-ExportData` / `-ImportData <zip>` | Move the task database between machines |
| `-Verify` | Both unit suites, the hook dispatch test, one `state` smoke call |
| `-Status` | Read-only summary: version, database, skill links, MCP entries, hook |
| `-Workspace <dir>` | Which project receives `.claude/skills` and `.mcp.json` |
| `-SkillRoots <dirs>` | Extra skill roots beyond the six defaults |
| `-DryRun` | Print the plan, write nothing |

### After installing

1. **Start a new session.** The MCP tool list and the handshake digest are read once at
   `initialize`; an existing session keeps the old list.
2. `task_state` should return the board, and `task_reattach` / `task_session_event` should be in
   the tool list.
3. `openclaw hooks info yonclaw-runtime-bridge` should print `✓ Ready` with six events.
4. Run `/compact` once: the item's lease extends to 15 minutes and the next digest shows
   `(last compact HH:MM)`.

If the hook is listed but silent, internal hooks are off: enable it by name or set
`hooks.internal.enabled=true` in `openclaw.json`.

### Clients that are not registered automatically

Any stdio-capable client can use the server directly — see `runtime/mcp.example.json`:

```json
{"mcpServers": {"yonclaw-tasks": {"command": "python",
  "args": ["-X", "utf8", "<repo>/runtime/app.py", "mcp"]}}}
```

## Replicate and upgrade

Code travels with Git; the database travels only when you ask it to.

```powershell
# source machine
pwsh -File install.ps1 -ExportData D:\transfer\yonclaw-tasks.zip   # optional

# target machine (offline? git bundle create <file> --all, then clone the bundle)
git clone https://github.com/zhiyaunhe-ops/hewitt.git D:\work\yonclaw-toolkit
cd D:\work\yonclaw-toolkit
pwsh -File install.ps1 -All
pwsh -File install.ps1 -ImportData D:\transfer\yonclaw-tasks.zip
```

`-ImportData` backs up the current database as `tasks.sqlite3.bak-<timestamp>` first. For an existing
bound DSH/MCP deployment, use the [Git release procedure](docs/releases.md): prepare the reviewed
commit in a new version directory and preserve its original binding and absolute ledger path.
The general `-All` installer is for setup; it does not perform that controlled service/client transition.

Never synced: `runtime/data/`, `evaluation/data/`, `target.json`, and client-side settings such as
provider accounts and auth profiles.

## Daily use

On Windows, run `pwsh -File runtime/install-tray.ps1` once to install desktop, Start Menu,
and sign-in shortcuts. The tray starts immediately; sign-in startup opens no browser window.

Double-click the **H** tray icon to open the board. The **Hewitt** shortcut opens it
on first launch; later launches leave the existing tray and browser unchanged.
Right-click the icon to restart its task service, open logs, turn sign-in startup on or off, or exit.

One tray instance runs per port, and repeated launches reuse it. It restarts a crashed service;
exiting stops only the service it started, leaving an already-running external service alone.

The tray keeps the business workbench and its goal executor available. New goals submitted in the
workbench start automatically; existing tasks start only when you choose **开始推进**.

The task view contains only goals, progress, deliveries and questions that need your input. The
executor maintains runtime parameters and resumes after your answers; idle checks do not call a model.

See [the business workbench](runtime/README.md#业务工作台与自动接续) and
[tray options and lifecycle](runtime/README.md#windows-托盘) for configuration and execution boundaries.

```powershell
python -X utf8 runtime/app.py serve                       # board on 127.0.0.1:9341
python -X utf8 runtime/app.py call state                  # the same digest a session sees
python -X utf8 evaluation/eval_runner.py --date 2026-10-26
python -X utf8 evaluation/tasks_bridge.py --date 2026-10-26 --apply
```

### Business acceptance ledger

To review a batch of YonCode deliveries, map the source cards to stable business keys and record
each delivery's criteria, verdict and evidence in a local JSON batch. Split cards only when
their outputs can be accepted independently. Pass/fail is a review of the business result;
session and card status are not inputs.

```powershell
python -X utf8 runtime/acceptance_ledger.py runtime/data/my-batch/ledger.json
```

The batch contains `batch` (a unique revision ID), `title`, `project`, `workspace` (absolute
evidence root), `source_tasks` (objects with `id` and `title`), and `deliveries`. Each delivery
has `key`, `title`, `source_task` (a source ID), `criteria`, `finding`, `verdict`, and
`evidence` (objects with a workspace-relative `path` and a `label`). Verdicts are `passed`,
`partial`, `failed`, `blocked`, and `pending`. For `passed`, provide matching typed
`expected` and `observed` values from the review; otherwise provide an actionable `next` step.
Record evidence for an alternative that does not satisfy the original delivery criteria in
that delivery's optional `supplemental` list (`title`, `finding`, and `evidence`). These notes
appear separately from the counted deliveries.

The command validates evidence references and writes a Markdown summary and a native SQLite
task ledger alongside the batch. Re-running an unchanged batch does not duplicate deliveries.
Put a revised review in a new batch folder with a new revision ID to retain the prior result.
Keep business data under the ignored `runtime/data/` directory. Import does not run the original
work or rewrite any YonCode card.

## Tool surface

The MCP handshake includes a short digest of open work. Use `task_state` for
the current board and [Task HUD](runtime/README.md#hewitt-hud)
to inspect activity and tool evaluations.

The table lists runtime actions for the CLI (`call <action>`), HTTP
(`POST /api/call`) and full MCP profile (`task_<action>`). In compact MCP,
use `task_catalog` to inspect additional actions and `task_call` to invoke them.
For workspace assignments use [toolkit](#one-workspace-across-clients).

| Purpose | Actions |
|---|---|
| Source admission and routing | `configure_source`, `ingest_trigger`, `get_trigger`, `routing_state`, `route_trigger` |
| Coordinator and reply health | `service_status` |
| Establish and advance | `create_task`, `add_item`, `claim`, `checkpoint`, `complete`, `import_run`, `resolve` |
| Session continuity | `state`, `get_task`, `reattach`, `session_event`, `heartbeat`, `abandon` |
| Plans and versions | `set_plan`, `get_plan`, `update_input`, `get_input`, `revise_goal`, `list_revisions` |
| Unattended scheduling | `configure_task`, `claim_any`, `defer`, `wake_item`, `ingest_event`, `resume_packet`, `automation_status`, `set_schedule`, `cancel_schedule`, `scheduler_tick` |
| Independent verification | `set_validator`, `verify_item`, `recover_item`, `resume_item`, `recover_pending`, `recovery_status`, `inspect_attempt`, `list_attempts`, `set_recovery_policy`, `set_resources` |
| Board and history | `list_tasks`, `pause_task`, `resume_task`, `get_history`, `get_event`, `recover` |

`reattach` is the recovery entry: after compaction or a restart it returns the live item, its
`claim_token`, the saved checkpoint and the last events, so a session does not re-claim work it
already owns. Expired items come back `stale` with no token. Inspect the original attempt and
current business state before retrying. For a manual item that must retain an exclusive resource,
`resume_item` atomically grants a new claim on the same item after proving the previous local
provider exited; it requires the inspected attempt generation, and any supplied session identity
must be fresh.
The item, checkpoint, evidence and resources survive, while the claim token and generation change.
Browser items need independent Recorder verification through `recover_item` or `import_run`.
The legacy `resolve(decision="retry")` followed by `claim` commits a Pending state between calls;
use it only when releasing resources during requeue is intended. See
[recovery requirements and an API example](runtime/README.md#保留资源的人工任务接手).

## Deliberate boundaries

- **Measurement is not repair.** A report states counts and error codes, never a semantic reason.
- **Evidence beats assertion.** Manual items complete with matching typed `expected`/`observed`
  values, optionally re-checked by an independent validator. Browser items are credited only from
  a finished, business-verified Recorder run.
- **Injection is one-way and bounded.** The digest is read-only, capped at 1200 characters, and
  degrades to static help text if the database is unavailable.
- **Quota exhaustion is still not attributed automatically.** Internal hooks have no model-failure
  event; only a client plugin hook (`agent_end`, `model_call_ended`) can see it. Until then an
  exhausted account leaves a `stale` claim and a `lease_expired` event, and a human or the next
  session writes `session_event(quota)`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `Remote end closed connection` in tests or `import_run` | Ambient `http_proxy` captured loopback | Fixed in code (no-proxy opener); the installer also sets `NO_PROXY` for 127.0.0.1 |
| MCP tools missing in the client | Session started before registration | Start a new session |
| Hook listed but never fires | Internal hooks disabled | `openclaw hooks enable <name>` or `hooks.internal.enabled=true` |
| Link creation fails | Windows developer mode / policy, or macOS symlink permission | Check the plan with `-DryRun`; on Windows use an elevated shell, on macOS use a writable target or `sudo` |
| `python` is a Store stub or the wrong version | App execution alias, or several installs | Detection skips anything below 3.11 and reports what it chose; pass `-Python <path>` to decide yourself |
| Board shows stale numbers | Board process holds an old database handle | Restart `app.py serve` |

## Layout and verification

| Path | Contents |
|---|---|
| `runtime/` | store, CLI, HTTP board, stdio MCP server, scheduling, recovery, `yonclaw-tasks` skill |
| `dsh/` | workspace routing, worker dispatch, supervisor review and recovery |
| `native/` | Rust helpers for Windows compact MCP and source discovery |
| `evaluation/` | log parser, metric profiles, `tasks_bridge.py`, `skill-evaluation` skill |
| `hooks/yonclaw-runtime-bridge/` | OpenClaw hook: compaction, shutdown, stop |
| `install.ps1` | links, MCP registration, hook install, data move, status, verify |
| `runtime/data/`, `evaluation/data/` | database and reports — ignored by Git |

```powershell
python -X utf8 -m unittest discover -s runtime/tests
python -X utf8 -m unittest discover -s dsh/tests -p 'test_autonomous_supervision.py'
python -X utf8 -m unittest discover -s evaluation/tests
node hooks/yonclaw-runtime-bridge/test-handler.mjs
```

## Public distribution

This repository starts with a clean source snapshot. It includes the runtime,
scheduler, DSH adapter, supervisor, HUD, evaluation, hook and native helpers.
It contains no deployment ledger or session logs. Use a new workspace and a
fresh database; do not point a new installation at a running deployment.

For a local first run, use Python 3.11+ from the repository root:

### Inspect a standalone board

    python -X utf8 runtime/app.py call state
    python -X utf8 runtime/app.py serve

Open http://127.0.0.1:9341. Managed dispatch additionally needs a configured
worker, [workspace binding](dsh/README.md) and a running dispatcher.
The example project tags SAMPLE and SAMPLE-Private demonstrate project-specific
routing and review. Optional services need your own provider settings, mailboxes,
workspace paths and account bindings. See [deployment settings](docs/deployment.md).

## License

Hewitt is licensed under the [MIT License](LICENSE). External clients, model
providers and services are separate from this repository.
