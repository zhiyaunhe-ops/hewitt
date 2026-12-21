#Requires -Version 5.1
<#
.SYNOPSIS
    安装 bili 上下文压缩网关：写泳道配置、复制守护脚本、注册登录自启的计划任务。

.DESCRIPTION
    YonBuddy 的 codex-app-server 每次启动都会由 YonyouBridge 重写 config.toml，
    并把 base_url 指向当次随机端口的本机 relay。本 hook 常驻改写这一行，把模型
    流量绕到 18790 的 billion-context 泳道，bili 挂掉时自动还原直连。

.EXAMPLE
    .\install.ps1
    .\install.ps1 -Window 240000 -Port 18790
    .\install.ps1 -Disabled        # 装好但不接线（当前构建 relay 会拒绝外来进程）
    .\install.ps1 -TestOnly
    .\install.ps1 -InstallBili
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "YonClaw\billion-context"),
    [string]$TaskName = "YonBuddyBillionContext",
    [string]$Python = "C:\Python312\python.exe",
    [string]$Pythonw = "C:\Python312\pythonw.exe",
    [int]$Port = 18790,
    [int]$Window = 240000,
    [switch]$Disabled,
    [switch]$InstallBili,
    [switch]$NoTask,
    [switch]$TestOnly
)

$ErrorActionPreference = "Stop"
$source = $PSScriptRoot
$guardPath = Join-Path $InstallDir "guard.py"
$biliConfig = Join-Path $InstallDir "bili.json"
$legacyLink = Join-Path ([Environment]::GetFolderPath("Startup")) "billion-context-yonbuddy.lnk"

function Get-BiliEntry {
    $candidates = @()
    if ($env:APPDATA) { $candidates += (Join-Path $env:APPDATA "npm\node_modules\billion-context\dist\index.js") }
    $npmRoot = (npm root -g 2>$null)
    if ($npmRoot) { $candidates += (Join-Path $npmRoot "billion-context\dist\index.js") }
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}

if (-not (Test-Path $Python)) { throw "找不到 Python：$Python；请用 -Python 指定解释器路径。" }
if (-not (Test-Path $Pythonw)) { $Pythonw = $Python; Write-Host "[warn] 找不到 pythonw.exe，计划任务会用 python.exe（运行时会闪一下控制台窗口）。" }

$biliEntry = Get-BiliEntry
if (-not $biliEntry -and $InstallBili) {
    Write-Host "安装 billion-context ..."
    npm install -g billion-context
    $biliEntry = Get-BiliEntry
}

if ($TestOnly) {
    Write-Host ("守护脚本：{0}" -f $(if (Test-Path $guardPath) { $guardPath } else { "(未安装)" }))
    Write-Host ("泳道配置：{0}" -f $(if (Test-Path $biliConfig) { $biliConfig } else { "(未安装)" }))
    Write-Host ("bili 入口：{0}" -f $(if ($biliEntry) { $biliEntry } else { "(未安装)" }))
    if (Test-Path $guardPath) {
        Write-Host ""
        & $Python $guardPath status
    }
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Write-Host ""
    if ($task) {
        Write-Host ("计划任务：{0} / 状态 {1}" -f $task.TaskName, $task.State)
    } else {
        Write-Host "计划任务：未注册"
    }
    exit 0
}

if (-not $biliEntry) {
    throw "找不到 billion-context：先运行 npm install -g billion-context，或加 -InstallBili。"
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Copy-Item (Join-Path $source "guard.py") $guardPath -Force
Copy-Item (Join-Path $source "shim.py") (Join-Path $InstallDir "shim.py") -Force

$config = [ordered]@{
    port   = $Port
    host   = "127.0.0.1"
    compress = [ordered]@{
        modelContextLimit      = $Window
        maxContextLimit        = "65%"
        emergencyThresholdPercent = "90%"
    }
}
[IO.File]::WriteAllText($biliConfig, ($config | ConvertTo-Json -Depth 6), (New-Object Text.UTF8Encoding($false)))
Write-Host ("泳道配置已写入：{0}（窗口 {1}）" -f $biliConfig, $Window)

$disabledFlag = Join-Path $InstallDir "disabled"
if ($Disabled) {
    [IO.File]::WriteAllText($disabledFlag, "1`n", (New-Object Text.UTF8Encoding($false)))
    Write-Host "已写入停用标记：装好但不会改写 base_url。"
} elseif (Test-Path $disabledFlag) {
    Remove-Item $disabledFlag -Force
    Write-Host "已移除停用标记。"
}

if (Test-Path $legacyLink) {
    Remove-Item $legacyLink -Force
    Write-Host "已移除旧的启动文件夹快捷方式（改用计划任务）。"
}

if (-not $NoTask) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    $action = New-ScheduledTaskAction -Execute $Pythonw -Argument ('"{0}"' -f $guardPath) -WorkingDirectory $InstallDir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
        -Description "billion-context 压缩网关：守住 yonbuddy 的 yy-relay base_url，bili 挂了自动还原直连" | Out-Null
    Write-Host ("计划任务已注册：{0}（登录时自动启动）" -f $TaskName)
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 3
}

Write-Host ""
& $Python $guardPath status
Write-Host ""
Write-Host "生效需要完整重启一次用友智能交付平台（配置只在 app-server 启动时读）。"
Write-Host "临时停用：& '$Python' '$guardPath' disable"
