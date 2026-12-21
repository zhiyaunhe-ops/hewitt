#Requires -Version 5.1
<#
.SYNOPSIS
    卸载 bili 上下文压缩网关：先还原直连，再停任务、杀进程。

.DESCRIPTION
    卸载顺序很重要：必须先让 guard.py 把 config.toml 的 base_url 从
    /bili/... 还原成裸 relay 地址，否则下一次启动应用会连不上模型。

.EXAMPLE
    .\uninstall.ps1
    .\uninstall.ps1 -Purge     # 连安装目录（配置/日志）一起删
#>
[CmdletBinding()]
param(
    [string]$TaskName = "YonBuddyBillionContext",
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "YonClaw\billion-context"),
    [string]$Python = "C:\Python312\python.exe",
    [int]$Port = 18790,
    [switch]$Purge
)

$ErrorActionPreference = "Stop"
$guardPath = Join-Path $InstallDir "guard.py"

if (Test-Path $guardPath) {
    if (-not (Test-Path $Python)) { $Python = "python" }
    & $Python $guardPath disable | Out-Null
    Write-Host "已还原 config.toml 为直连 relay。"
} else {
    Write-Host "[warn] 找不到 guard.py，请手工确认 config.toml 的 base_url 没有 /bili/ 前缀。"
}

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host ("已删除计划任务：{0}" -f $TaskName)
} else {
    Write-Host "计划任务不存在，跳过。"
}

Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*guard.py*" } |
    ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host ("已结束守护进程：{0}" -f $_.ProcessId)
    }

Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique |
    ForEach-Object {
        Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
        Write-Host ("已结束 bili 泳道进程：{0}" -f $_)
    }

$legacyLink = Join-Path ([Environment]::GetFolderPath("Startup")) "billion-context-yonbuddy.lnk"
if (Test-Path $legacyLink) {
    Remove-Item $legacyLink -Force
    Write-Host "已删除遗留的启动文件夹快捷方式。"
}

if ($Purge) {
    if (Test-Path $InstallDir) {
        Remove-Item $InstallDir -Recurse -Force
        Write-Host ("已删除安装目录：{0}" -f $InstallDir)
    }
} else {
    Write-Host ("保留了安装目录（泳道配置/日志）：{0}" -f $InstallDir)
}

Write-Host "完成。bili 的会话存档不在这里，仍在 ~/.local/share/billion-context/sessions。"
