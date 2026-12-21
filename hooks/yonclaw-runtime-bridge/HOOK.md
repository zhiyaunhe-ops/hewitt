---
name: yonclaw-runtime-bridge
description: "Keep yonclaw-tasks claims alive across compaction and record why a session stopped."
metadata:
  {
    "openclaw":
      {
        "emoji": "🧷",
        "events":
          [
            "session:compact:before",
            "session:compact:after",
            "gateway:shutdown",
            "command:new",
            "command:reset",
            "command:stop",
          ],
        "always": true,
      },
  }
---

# yonclaw-runtime-bridge

Writes compaction, shutdown and stop events into the YonClaw task runtime, and renews the
lease on live claims before the transcript is summarized. Compaction and quota exhaustion
both end a turn without a tool call, so nothing in the conversation can report them; this
hook is the only writer the model does not have to remember.

- `session:compact:before` — `reattach`, renew every live claim to 900s, record a `compact`
  session event with `tokens.before`, and push one chat notice telling the next turn to call
  `task_reattach` instead of claiming again.
- `session:compact:after` — record `tokens.before`/`tokens.after` on the same task.
- `gateway:shutdown`, `command:new/reset` — record `exit`; `command:stop` records `stop`.
- Every failure is caught and logged. A broken hook never blocks compaction or shutdown.

## Install

```powershell
pwsh -File install.ps1 -All
```

`-InstallHook` copies this folder to `~/.openclaw/hooks/yonclaw-runtime-bridge`
(`%USERPROFILE%\.openclaw\hooks\...` on Windows) and writes `target.json` with the absolute
runtime path and Python executable, so the hook does not depend on the shell's `PATH`.
`-EnableHook` runs `openclaw hooks enable`.

To run it by hand instead, put the folder in `~/.openclaw/hooks/` and either enable it by
name or set `hooks.internal.enabled=true` in `openclaw.json`.

## Configuration

Resolution order for the runtime, first hit wins:

1. `YONCLAW_HOME` — a directory containing `app.py`.
2. `target.json` next to this handler (`runtime` and `python` keys).
3. `YONCLAW_PYTHON` or `python` on `PATH`, with `runtime` defaulting to
   `D:/work/hewitt/runtime`.

`YONCLAW_TASK_DB` overrides the database; otherwise `<runtime>/data/tasks.sqlite3` is used.

## Log

`%USERPROFILE%\.openclaw\logs\yonclaw-runtime-bridge.log`, one line per dispatched event,
truncated at 256 KB. Delete the file to reset.
