#Requires -Version 7.0
<#
.SYNOPSIS
    Install the Hewitt skills, MCP server, runtime hook and Windows tray.

.DESCRIPTION
    Idempotent replication of one working machine onto another:

      1. Links both skills into every skill root a harness scans (junctions, no copy).
      2. Registers the stdio MCP server so Codex, YonBuddy, WorkBuddy, YonCode and Claude Code see it.
      3. Copies the OpenClaw hook to ~/.openclaw/hooks and writes its target.json.
      4. Optionally moves the task database and verifies the whole install.

    Personal data never enters Git; the database travels as an explicit bundle.

.PARAMETER Workspace
    Folder whose .claude/skills and .yonbuddy/skills receive links. Defaults to the
    parent of this repository.

.PARAMETER Python
    Override the detected interpreter. Without it the script tries YONCLAW_PYTHON, then
    python, python3 and the py -3 launcher, keeping the first that reports 3.11 or newer.
    The resolved absolute path is what gets registered and written to target.json.

.PARAMETER InstallHook
    Copy hooks/yonclaw-runtime-bridge to %USERPROFILE%/.openclaw/hooks and write the
    machine-specific target.json (runtime path + interpreter).

.PARAMETER EnableHook
    Run `openclaw hooks enable yonclaw-runtime-bridge` when the CLI is available.
    Without the CLI, prints the two manual alternatives.

.PARAMETER OpenClawCli
    Explicit path to the openclaw CLI when it is not on PATH.

.PARAMETER ExportData
    Write a portable bundle of runtime/data/tasks.sqlite3 to this path.

.PARAMETER ImportData
    Restore a bundle made by -ExportData, backing up the current database first.

.PARAMETER Verify
    Run both unit suites, the hook dispatch test and one CLI smoke call.

.PARAMETER All
    Shorthand for -RegisterMcp -InstallHook -EnableHook -Verify and, on Windows, -InstallTray.

.PARAMETER InstallTray
    Install desktop, Start Menu and sign-in shortcuts, then start the Windows tray.

.PARAMETER Status
    Print what is installed and where, then exit without writing. Combines the runtime
    version, database counts, skill links, MCP registrations and the hook.

.PARAMETER DryRun
    Report what would change and write nothing.

.EXAMPLE
    pwsh -File install.ps1 -DryRun

.EXAMPLE
    pwsh -File install.ps1 -All

.EXAMPLE
    pwsh -File install.ps1 -All -Python C:\Python312\python.exe

.EXAMPLE
    pwsh -File install.ps1 -Status

.EXAMPLE
    pwsh -File install.ps1 -ExportData D:\transfer\yonclaw-tasks.zip
    pwsh -File install.ps1 -ImportData D:\transfer\yonclaw-tasks.zip
#>
[CmdletBinding()]
param(
    [string]$Workspace = (Split-Path $PSScriptRoot -Parent),
    [string[]]$SkillRoots = @(),
    [string]$Python = '',
    [switch]$RegisterMcp,
    [switch]$InstallHook,
    [switch]$EnableHook,
    [string]$OpenClawCli,
    [string]$ExportData,
    [string]$ImportData,
    [switch]$Verify,
    [switch]$InstallTray,
    [switch]$All,
    [switch]$Status,
    [switch]$DryRun
)

if ($All) { $RegisterMcp = $true; $InstallHook = $true; $EnableHook = $true; $Verify = $true; if ($IsWindows) { $InstallTray = $true } }

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$db = Join-Path $root 'runtime/data/tasks.sqlite3'
$hookName = 'yonclaw-runtime-bridge'

# python -X utf8 writes UTF-8 bytes; decode them as UTF-8 or task titles with Chinese
# characters turn the JSON smoke check into mojibake.
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = @($env:NO_PROXY, '127.0.0.1,localhost') -join ',' -replace '^,', ''

$pythonPath = $null
$pythonVersion = $null

function Resolve-Python {
    param([string]$Explicit)

    # Explicit -Python wins and must be valid; anything else is a best-effort search.
    if ($Explicit) {
        $candidates = @(@{ Cmd = $Explicit; Prefix = @(); Strict = $true })
    } else {
        $candidates = @()
        if ($env:YONCLAW_PYTHON) { $candidates += @{ Cmd = $env:YONCLAW_PYTHON; Prefix = @(); Strict = $true } }
        $candidates += @{ Cmd = 'python'; Prefix = @() }
        $candidates += @{ Cmd = 'python3'; Prefix = @() }
        $candidates += @{ Cmd = 'py'; Prefix = @('-3') }
    }

    foreach ($candidate in $candidates) {
        $resolved = Get-Command $candidate.Cmd -ErrorAction SilentlyContinue
        if (-not $resolved) {
            if ($candidate.Strict) { throw "interpreter not found: $($candidate.Cmd)" }
            continue
        }
        try {
            $output = & $resolved.Source @($candidate.Prefix) -c "import sys;print(sys.executable);print('%d.%d' % sys.version_info[:2])" 2>$null
            if ($LASTEXITCODE -ne 0 -or -not $output) {
                Write-Host "skip   $($candidate.Cmd): not a working interpreter (Store stub or missing runtime)"
                continue
            }
            $lines = @($output | Where-Object { $_ })
            $exe = $lines[0].Trim()
            $version = $lines[-1].Trim()
            if ($version -notmatch '^3\.(\d+)$' -or [int]$Matches[1] -lt 11 -or -not (Test-Path $exe)) {
                Write-Host "skip   $($candidate.Cmd): Python $version is older than 3.11"
                continue
            }
            return [pscustomobject]@{ Path = $exe; Version = $version }
        } catch {
            if ($candidate.Strict) { throw "cannot run interpreter: $($candidate.Cmd) ($_)" }
        }
    }
    return $null
}

$found = Resolve-Python -Explicit $Python
if (-not $found) {
    throw 'Python 3.11+ not found. Install it, or pass -Python <path to python.exe>, or set YONCLAW_PYTHON.'
}
$pythonPath = $found.Path
$pythonVersion = $found.Version

$skills = @(
    @{ Name = 'yonclaw-tasks';    Target = Join-Path $root 'runtime/yonclaw-tasks' },
    @{ Name = 'skill-evaluation'; Target = Join-Path $root 'evaluation/skill-evaluation' }
)

$roots = @(
    (Join-Path $HOME '.codex/skills'),
    (Join-Path $HOME '.agents/skills'),
    (Join-Path $HOME '.workbuddy/skills'),
    (Join-Path $HOME '.yoncode/skills'),
    (Join-Path $Workspace '.claude/skills'),
    (Join-Path $Workspace '.yonbuddy/skills')
) + $SkillRoots

function Write-Step([string]$Status, [string]$Path, [string]$Note) {
    # Write-Host, not a returned string: mixing the information and success streams reorders
    # lines when the script output is piped or captured.
    Write-Host ('{0,-10} {1}{2}' -f $Status, $Path, $(if ($Note) { "  ($Note)" } else { '' }))
}

function Invoke-Python {
    param([string[]]$Arguments, [string]$InputText)
    if ($InputText -ne $null) {
        return $InputText | & $pythonPath @Arguments
    }
    return & $pythonPath @Arguments
}

function Remove-Link([string]$Path) {
    # A Windows junction is removed with rmdir; a POSIX symlink with Remove-Item.
    if ($IsWindows) { & cmd /c rmdir "$Path" | Out-Null } else { Remove-Item -LiteralPath $Path -Force }
}

function Get-RuntimeVersion {
    $app = Join-Path $root 'runtime/app.py'
    if (-not (Test-Path $app)) { return 'unknown' }
    try { return (& $pythonPath -X utf8 $app --version 2>$null) } catch { return 'unknown' }
}

if ($Status) {
    Write-Host ("version : {0}" -f (Get-RuntimeVersion))
    Write-Host "python  : $pythonPath  ($pythonVersion)"
    Write-Host "repo    : $root"
    Write-Host

    if (Test-Path $db) {
        try {
            $parsed = (Invoke-Python -Arguments @('-X', 'utf8', (Join-Path $root 'runtime/app.py'), 'call', 'state') -InputText '{}') | ConvertFrom-Json
            Write-Step 'database' $db ("{0:N0} bytes, {1} open task(s), {2} ready" -f (Get-Item $db).Length, $parsed.data.open_tasks, $parsed.data.ready)
        } catch {
            Write-Step 'database' $db 'present, unreadable'
        }
    } else {
        Write-Step 'database' $db 'absent (created on first use)'
    }

    foreach ($skill in $skills) {
        $missing = @($roots | Where-Object { -not (Test-Path (Join-Path $_ $skill.Name)) })
        $linked = $roots.Count - $missing.Count
        Write-Step $(if ($missing.Count) { 'partial' } else { 'ok' }) $skill.Name "$linked/$($roots.Count) skill roots"
        foreach ($m in $missing) { Write-Host "           missing: $m" }
    }

    Write-Host
    Invoke-Python -Arguments @('-X', 'utf8', (Join-Path $root 'runtime/install_mcp.py'), '--workspace', $Workspace, '--check') | ForEach-Object { Write-Host $_ }

    $dst = Join-Path $HOME ".openclaw/hooks/$hookName"
    if (Test-Path (Join-Path $dst 'HOOK.md')) {
        Write-Step 'hook' $dst 'installed'
    } else {
        Write-Step 'hook' $dst 'absent (run with -InstallHook)'
    }
    return
}

Write-Host "python : $pythonPath  ($pythonVersion)"
Write-Host "repo   : $root"
Write-Host ("version: {0}" -f (Get-RuntimeVersion))
Write-Host

foreach ($skill in $skills) {
    if (-not (Test-Path $skill.Target)) {
        Write-Step 'missing' $skill.Target 'source folder does not exist'
        continue
    }
    foreach ($sr in $roots) {
        $link = Join-Path $sr $skill.Name
        $existing = Get-Item $link -Force -ErrorAction SilentlyContinue

        if ($existing -and $existing.LinkType) {
            $current = @($existing.Target)[0]
            if ($current -and (Resolve-Path $current -ErrorAction SilentlyContinue).Path -eq (Resolve-Path $skill.Target).Path) {
                Write-Step 'ok' $link 'already linked'
                continue
            }
            if ($DryRun) { Write-Step 'would-fix' $link "points at $current"; continue }
            Remove-Link $link
        } elseif ($existing) {
            Write-Step 'skip' $link 'real folder, not a link; move it away first'
            continue
        }

        if ($DryRun) { Write-Step 'would-add' $link $skill.Target; continue }
        if (-not (Test-Path $sr)) { $null = New-Item -ItemType Directory -Path $sr -Force }
        # A junction needs no elevation on Windows; macOS only has symlinks. Both keep edits
        # in the repository visible to the harness without copying.
        New-Item -ItemType $(if ($IsWindows) { 'Junction' } else { 'SymbolicLink' }) -Path $link -Target $skill.Target | Out-Null
        Write-Step 'linked' $link $skill.Target
    }
}

if ($RegisterMcp) {
    $installer = Join-Path $root 'runtime/install_mcp.py'
    $installArgs = @('-X', 'utf8', $installer, '--workspace', $Workspace)
    if ($DryRun) { $installArgs += '--check' }
    Invoke-Python -Arguments $installArgs | ForEach-Object { Write-Host $_ }
} else {
    Write-Step 'info' 'MCP server not registered' 're-run with -RegisterMcp'
}

if ($InstallHook) {
    $src = Join-Path $root "hooks/$hookName"
    $dst = Join-Path $HOME ".openclaw/hooks/$hookName"
    if (-not (Test-Path (Join-Path $src 'HOOK.md'))) {
        Write-Step 'missing' $src 'hook source not found'
    } elseif ($DryRun) {
        Write-Step 'would-add' $dst "copy from $src"
    } else {
        if (Test-Path $dst) {
            $owned = Test-Path (Join-Path $dst 'HOOK.md')
            if (-not $owned) { throw "refusing to overwrite $dst (no HOOK.md; not ours)" }
            Remove-Item $dst -Recurse -Force
        }
        $null = New-Item -ItemType Directory -Path (Split-Path $dst -Parent) -Force
        Copy-Item $src $dst -Recurse -Force
        Remove-Item (Join-Path $dst 'test-handler.mjs') -Force -ErrorAction SilentlyContinue
        $target = [ordered]@{
            runtime = (Join-Path $root 'runtime') -replace '\\', '/'
            python  = $pythonPath
        }
        $target | ConvertTo-Json | Set-Content (Join-Path $dst 'target.json') -Encoding utf8
        Write-Step 'installed' $dst "runtime -> $($target.runtime)"
    }
}

if ($EnableHook) {
    $cli = $OpenClawCli
    if (-not $cli) {
        $found = Get-Command openclaw -ErrorAction SilentlyContinue
        if ($found) { $cli = $found.Source }
    }
    if ($DryRun) {
        Write-Step 'would-run' "openclaw hooks enable $hookName"
    } elseif ($cli -and (Test-Path $cli)) {
        & $cli hooks enable $hookName
        Write-Step 'enabled' $hookName $cli
    } else {
        Write-Step 'manual' $hookName 'openclaw CLI not found; choose one:'
        Write-Host '           a) openclaw hooks enable yonclaw-runtime-bridge'
        Write-Host '           b) set hooks.internal.enabled=true in openclaw.json'
        Write-Host '           c) re-run with -EnableHook -OpenClawCli <path to openclaw.cmd>'
    }
}

if ($ExportData) {
    if (-not (Test-Path $db)) { throw "no database at $db" }
    $staging = Join-Path ([IO.Path]::GetTempPath()) ("yonclaw-export-" + [guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $staging -Force
    $copy = Join-Path $staging 'tasks.sqlite3'
    if ($DryRun) {
        Write-Step 'would-export' $ExportData "from $db"
    } else {
        Invoke-Python -Arguments @('-X', 'utf8', '-c',
            'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute("VACUUM INTO ?", (sys.argv[2],)); c.close()',
            $db, $copy) | Out-Null
        $exportDir = Split-Path -Parent $ExportData
        if ($exportDir -and -not (Test-Path $exportDir)) {
            $null = New-Item -ItemType Directory -Path $exportDir -Force
        }
        Compress-Archive -Path $copy -DestinationPath $ExportData -Force
        Write-Step 'exported' $ExportData ("{0:N0} bytes" -f (Get-Item $ExportData).Length)
    }
    Remove-Item $staging -Recurse -Force -ErrorAction SilentlyContinue
}

if ($ImportData) {
    if (-not (Test-Path $ImportData)) { throw "bundle not found: $ImportData" }
    if ($DryRun) {
        Write-Step 'would-import' $ImportData "into $db"
    } else {
        $staging = Join-Path ([IO.Path]::GetTempPath()) ("yonclaw-import-" + [guid]::NewGuid().ToString('N'))
        Expand-Archive -Path $ImportData -DestinationPath $staging -Force
        $incoming = Get-ChildItem $staging -Filter '*.sqlite3' -Recurse | Select-Object -First 1
        if (-not $incoming) { throw "bundle has no .sqlite3 file: $ImportData" }
        $null = New-Item -ItemType Directory -Path (Split-Path $db -Parent) -Force
        if (Test-Path $db) {
            $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
            Copy-Item $db "$db.bak-$stamp"
            Write-Step 'backup' "$db.bak-$stamp"
        }
        Copy-Item $incoming.FullName $db -Force
        Write-Step 'imported' $db ("{0:N0} bytes" -f (Get-Item $db).Length)
        Remove-Item $staging -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if ($Verify) {
    Write-Host
    Write-Host 'verify'
    if ($DryRun) {
        Write-Step 'would-run' 'runtime tests, evaluation tests, hook test, state smoke'
    } else {
        Invoke-Python -Arguments @('-X', 'utf8', '-m', 'unittest', 'discover', '-s', (Join-Path $root 'runtime/tests'))
        if ($LASTEXITCODE -ne 0) { throw 'runtime tests failed' }
        Invoke-Python -Arguments @('-X', 'utf8', '-m', 'unittest', 'discover', '-s', (Join-Path $root 'evaluation/tests'))
        if ($LASTEXITCODE -ne 0) { throw 'evaluation tests failed' }

        $hookTest = Join-Path $root "hooks\$hookName\test-handler.mjs"
        if (Test-Path $hookTest) {
            $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
            if ($nodeCmd) {
                & node $hookTest
                if ($LASTEXITCODE -ne 0) { throw 'hook dispatch test failed' }
            } else {
                Write-Step 'skipped' $hookTest 'node not on PATH'
            }
        }

        $smoke = Invoke-Python -Arguments @('-X', 'utf8', (Join-Path $root 'runtime/app.py'), 'call', 'state') -InputText '{}'
        $parsed = $smoke | ConvertFrom-Json
        if (-not $parsed.ok) { throw "state smoke failed: $($parsed.error)" }
        Write-Step 'ok' 'state' ("{0} open task(s)" -f $parsed.data.open_tasks)
    }
}

if ($All -and $IsWindows) {
    $syncBin = Join-Path $env:LOCALAPPDATA 'YonClaw/eval-sync-v1/bin'
    $sender = Join-Path $syncBin 'sync-dsh-eval.ps1'
    if (Test-Path -LiteralPath $sender -PathType Leaf) {
        foreach ($name in @('dsh_sync.py', 'sync-dsh-eval.ps1')) {
            $source = Join-Path $root "evaluation/$name"
            $target = Join-Path $syncBin $name
            if ((Test-Path -LiteralPath $target -PathType Leaf) -and
                (Get-FileHash -LiteralPath $target).Hash -eq (Get-FileHash -LiteralPath $source).Hash) { continue }
            if ($DryRun) { Write-Step 'would-update' $target }
            else {
                $temp = "$target.$([guid]::NewGuid().ToString('N')).tmp"
                Copy-Item -LiteralPath $source -Destination $temp
                [IO.File]::Move($temp, $target, $true)
                Write-Step 'updated' $target
            }
        }
    }
}

if ($InstallTray) {
    if (-not $IsWindows) { throw '-InstallTray requires Windows; use runtime/app.py serve on this platform.' }
    if ($DryRun) { Write-Step 'would-install' 'Hewitt Windows tray, shortcuts and sign-in startup' }
    else { & (Join-Path $root 'runtime/install-tray.ps1') -Python $pythonPath }
}

Write-Host
Write-Host "runtime: $root\runtime"
Write-Host 'next   : pwsh -File runtime/start.ps1   # Hewitt tray on Windows'
Write-Host 'status : pwsh -File install.ps1 -Status'
Write-Host 'docs   : README.md (Install) for the full procedure'
