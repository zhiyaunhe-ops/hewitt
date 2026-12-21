#Requires -Version 7.0
<#
.SYNOPSIS
  Project the local YonClaw Task HUD (127.0.0.1:9341) over Tailscale HTTPS.
.EXAMPLE
  pwsh -File D:\work\repos\yonclaw-toolkit\runtime\tailscale-hud.ps1
  pwsh -File D:\work\repos\yonclaw-toolkit\runtime\tailscale-hud.ps1 -Action enable
  pwsh -File D:\work\repos\yonclaw-toolkit\runtime\tailscale-hud.ps1 -Action disable
  pwsh -File D:\work\repos\yonclaw-toolkit\runtime\tailscale-hud.ps1 -Action install
#>
[CmdletBinding()]
param(
    [ValidateSet('status', 'enable', 'disable', 'install')]
    [string]$Action = 'status',
    [ValidateRange(1, 65535)]
    [int]$Port = 9341
)

$ErrorActionPreference = 'Stop'

function Find-Tailscale {
    $cmd = Get-Command tailscale -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    foreach ($candidate in @(
        'C:\Program Files\Tailscale\tailscale.exe',
        'C:\Program Files (x86)\Tailscale\tailscale.exe'
    )) {
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}

if ($Action -eq 'install') {
    $existing = Find-Tailscale
    if ($existing) {
        Write-Host "Tailscale 已安装：$existing" -ForegroundColor Green
        exit 0
    }
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $winget) {
        Write-Error "未找到 winget，请前往 https://tailscale.com/download/windows 手动安装 Tailscale。"
    }
    Write-Host "正在通过 winget 安装 Tailscale（可能需要管理员确认 UAC）…" -ForegroundColor Cyan
    & winget install --id Tailscale.Tailscale -e --accept-package-agreements --accept-source-agreements
    exit $LASTEXITCODE
}

$ts = Find-Tailscale
if (-not $ts) {
    Write-Host "本机尚未安装 Tailscale。" -ForegroundColor Yellow
    Write-Host "1) 安装：pwsh -File `"$PSCommandPath`" -Action install"
    Write-Host "2) 登录 Tailscale 客户端后，再执行：pwsh -File `"$PSCommandPath`" -Action enable"
    exit 1
}

$raw = & $ts status --json 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Error "读取 Tailscale 状态失败：$raw"
}
$status = $raw | ConvertFrom-Json
$backend = $status.BackendState
$dns = ($status.Self.DNSName ?? '').TrimEnd('.')
$ip = ($status.Self.TailscaleIPs | Where-Object { $_ -like '*.*' } | Select-Object -First 1)

Write-Host "Tailscale 状态 : $backend"
if ($ip)  { Write-Host "Tailscale IP   : $ip" }
if ($dns) { Write-Host "MagicDNS       : $dns" }

if ($Action -eq 'status') {
    Write-Host "`n当前 tailscale serve 配置："
    & $ts serve status
    if ($dns) {
        Write-Host "`n启用投射命令：pwsh -File `"$PSCommandPath`" -Action enable -Port $Port"
        Write-Host "启用后手机浏览器访问：https://$dns/hud"
    }
    exit 0
}

if ($backend -ne 'Running') {
    Write-Error "Tailscale 当前未登录或未运行（$backend），请先在系统托盘登录 Tailscale。"
}

if ($Action -eq 'enable') {
    Write-Host "正在通过 Tailscale Serve 投射 http://127.0.0.1:$Port …" -ForegroundColor Cyan
    & $ts serve --bg "http://127.0.0.1:$Port"
    if ($LASTEXITCODE -ne 0) {
        Write-Error "tailscale serve 启用失败。若首次使用，请在 Tailscale 管理后台开启 HTTPS Certificates 与 MagicDNS。"
    }
    Write-Host "`n投射已生效（9341 仍仅绑定本机回环，不开放公网与防火墙）：" -ForegroundColor Green
    if ($dns) {
        Write-Host "  Task HUD  : https://$dns/hud" -ForegroundColor Green
        Write-Host "  经典工作台 : https://$dns/" -ForegroundColor Green
    }
    & $ts serve status
    exit 0
}

if ($Action -eq 'disable') {
    Write-Host "正在关闭 Tailscale Serve 投射…" -ForegroundColor Yellow
    & $ts serve --https=443 off
    & $ts serve status
    exit 0
}
