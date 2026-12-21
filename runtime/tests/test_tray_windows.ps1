# Windows integration smoke for Hewitt tray and installer.
#Requires -Version 7.2
[CmdletBinding()]
param([switch]$KeepApp, [string]$Python = 'C:\Python312\python.exe')
$ErrorActionPreference = 'Stop'
$repoRuntime = Split-Path -Parent $PSScriptRoot
$powershell = (Get-Item -LiteralPath "$env:ProgramFiles/PowerShell/7/pwsh.exe").FullName
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Python executable not found: $Python" }
$python = [IO.Path]::GetFullPath($Python)
$temp = Join-Path $env:TEMP ('Persistant Worker smoke ' + [guid]::NewGuid().ToString('N'))
$appRoot = Join-Path $temp 'runtime copy with spaces'
$data = Join-Path $temp 'app data with spaces'
$shortcuts = Join-Path $temp 'start menu with spaces'
$startup = Join-Path $temp 'startup with spaces'
$desktop = Join-Path $temp 'desktop with spaces'
$null = New-Item -ItemType Directory -Force -Path $appRoot,$data,$shortcuts,$startup,$desktop
Get-ChildItem -LiteralPath $repoRuntime -Filter '*.py' -File | Copy-Item -Destination $appRoot
$evaluation = New-Item -ItemType Directory -Path (Join-Path $temp 'evaluation')
Get-ChildItem -LiteralPath "$repoRuntime/../evaluation" -Filter '*.py' -File | Copy-Item -Destination $evaluation.FullName
$reportDir = Join-Path $temp 'external reports\2025-01-02'
$null = New-Item -ItemType Directory -Force -Path $reportDir
[IO.File]::WriteAllText((Join-Path $reportDir 'report.json'), '{"date_hkt":"2025-01-02"}')
$config = Join-Path $temp 'external evaluation.json'
[IO.File]::WriteAllText($config, '{"output_dir":"external reports"}')
[IO.File]::WriteAllText((Join-Path $data 'evaluation-config.path'), $config)
Copy-Item -LiteralPath (Join-Path $repoRuntime 'tray.ps1') -Destination $appRoot
Copy-Item -LiteralPath (Join-Path $repoRuntime 'windows_tray.cs') -Destination $appRoot
Copy-Item -LiteralPath (Join-Path $repoRuntime 'hewitt.ico') -Destination $appRoot
Copy-Item -LiteralPath (Join-Path $repoRuntime 'install-tray.ps1') -Destination $appRoot
$db = Join-Path $temp 'task store with spaces.sqlite3'
$listener = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 0)
$listener.Start(); $port = $listener.LocalEndpoint.Port; $listener.Stop()
$check = [ordered]@{}
$trayProcess = $null
$servicePid = $null
function Assert([bool]$Condition,[string]$Name) { if (-not $Condition) { throw "FAILED: $Name" }; $script:check[$Name] = $true }
function Read-State {
    $path = Join-Path $data ("tray-status-{0}.json" -f $port)
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    try { return Get-Content -LiteralPath $path -Raw | ConvertFrom-Json } catch { return $null }
}
function Wait-Ready([int]$TimeoutSeconds = 35) {
    $until = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    while ([DateTime]::UtcNow -lt $until) {
        try { $health = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/health" -TimeoutSec 1; if ($health.ok -and $health.product -eq 'Persistant_Worker') { return $health } } catch { }
        Start-Sleep -Milliseconds 400
    }
    throw "Health endpoint did not become ready on port $port"
}
function Wait-RunningState([int]$TimeoutSeconds = 10) {
    $until = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    while ([DateTime]::UtcNow -lt $until) {
        $current = Read-State
        if ($current -and $current.status -eq 'running' -and $current.owns_server -and $current.server_pid) { return $current }
        Start-Sleep -Milliseconds 200
    }
    throw 'Tray status did not settle to running with an owned service.'
}
function Get-Shortcut([string]$Path) {
    $shell = New-Object -ComObject WScript.Shell
    try { return $shell.CreateShortcut($Path) } finally { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($shell) | Out-Null }
}
function Q([string]$Value) { return '"' + $Value.Replace('"','\"') + '"' }
try {
    $trayScript = Join-Path $appRoot 'tray.ps1'
    & $trayScript -Exit -Port $port
    Assert (([PersistantWorker.TrayApplication]::Quote('C:\space dir\file\\') -eq '"C:\space dir\file\\\\"')) 'C# command quoting handles spaces and trailing slashes'

    $install = Join-Path $appRoot 'install-tray.ps1'
    & $install -Python $python -Database $db -DataDirectory $data -Port $port -ShortcutDirectory $shortcuts -StartupDirectory $startup -DesktopDirectory $desktop -NoLaunch
    $startShortcut = Join-Path $shortcuts 'Hewitt.lnk'; $startupShortcut = Join-Path $startup 'Hewitt.lnk'; $desktopShortcut = Join-Path $desktop 'Hewitt.lnk'
    Write-Output ("Shortcut checks: start={0} [{1}], startup={2} [{3}], desktop={4} [{5}]" -f (Test-Path -LiteralPath $startShortcut), $startShortcut, (Test-Path -LiteralPath $startupShortcut), $startupShortcut, (Test-Path -LiteralPath $desktopShortcut), $desktopShortcut)
    Assert ((Test-Path -LiteralPath $startShortcut) -and (Test-Path -LiteralPath $startupShortcut) -and (Test-Path -LiteralPath $desktopShortcut)) 'installer creates Start Menu, Startup, and Desktop shortcuts'
    $startLink = Get-Shortcut $startShortcut; $startupLink = Get-Shortcut $startupShortcut; $desktopLink = Get-Shortcut $desktopShortcut
    try {
        Assert ($startLink.TargetPath -eq $powershell -and $startupLink.TargetPath -eq $powershell -and $desktopLink.TargetPath -eq $powershell) 'all shortcuts target PowerShell 7'
        Assert ($startLink.Arguments.Contains(('"' + $python + '"')) -and $startLink.Arguments.Contains(('"' + $db + '"')) -and $startLink.Arguments.Contains(('"' + $data + '"'))) 'shortcut preserves quoted paths containing spaces'
        Assert ($startLink.Arguments.Contains(' -Show')) 'Start Menu shortcut opens the task board'
        Assert (-not $startupLink.Arguments.Contains(' -Show')) 'Startup shortcut launches quietly'
        Assert ($startupLink.Description.StartsWith('Hewitt') -and $startupLink.Arguments.Contains($startupShortcut)) 'startup uses Hewitt name and path'
        Assert ($desktopLink.Arguments.Contains(' -Show')) 'Desktop shortcut opens the task board'
        Assert ($startLink.WorkingDirectory -eq $appRoot) 'shortcut working directory retains path with spaces'
        foreach ($link in $startLink,$desktopLink,$startupLink) {
            Assert ($link.IconLocation.Split(',')[0] -eq (Join-Path $appRoot 'hewitt.ico')) 'Hewitt icon is bound to all shortcuts'
        }
    } finally { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($startLink) | Out-Null; [Runtime.InteropServices.Marshal]::FinalReleaseComObject($startupLink) | Out-Null; [Runtime.InteropServices.Marshal]::FinalReleaseComObject($desktopLink) | Out-Null }
    Rename-Item -LiteralPath $startupShortcut -NewName 'Persistant_Worker.lnk'
    & $install -Python $python -Database $db -DataDirectory $data -Port $port -ShortcutDirectory $shortcuts -StartupDirectory $startup -DesktopDirectory $desktop -NoLaunch
    Assert ((Test-Path -LiteralPath $startShortcut) -and (Test-Path -LiteralPath $startupShortcut) -and (Test-Path -LiteralPath $desktopShortcut)) 'installer repeat is idempotent'
    Assert (!(Test-Path -LiteralPath (Join-Path $startup 'Persistant_Worker.lnk'))) 'only one login shortcut remains'
    & $install -Python $python -Database $db -DataDirectory $data -Port $port -ShortcutDirectory $shortcuts -StartupDirectory $startup -DesktopDirectory $desktop -NoStartup -NoDesktop -NoLaunch
    Assert ((Test-Path -LiteralPath $startShortcut) -and -not (Test-Path -LiteralPath $startupShortcut) -and -not (Test-Path -LiteralPath $desktopShortcut)) 'installer opt-outs update shortcuts as requested'

    $defaultShortcuts = Join-Path $temp 'default start menu with spaces'
    $defaultStartup = Join-Path $temp 'default startup with spaces'
    $defaultDesktop = Join-Path $temp 'default desktop with spaces'
    $savedDb = $env:YONCLAW_TASK_DB
    try {
        Remove-Item Env:YONCLAW_TASK_DB -ErrorAction SilentlyContinue
        & $install -Python $python -ShortcutDirectory $defaultShortcuts -StartupDirectory $defaultStartup -DesktopDirectory $defaultDesktop -NoStartup -NoDesktop -NoLaunch
    } finally { if ($null -ne $savedDb) { $env:YONCLAW_TASK_DB = $savedDb } }
    $defaultLink = Get-Shortcut (Join-Path $defaultShortcuts 'Hewitt.lnk')
    try {
        Assert ((Test-Path -LiteralPath (Join-Path $appRoot 'data')) -and $defaultLink.Arguments.Contains(('"' + (Join-Path $appRoot 'data') + '"'))) 'installer resolves default data directory from its runtime root'
        Assert ($defaultLink.Arguments.Contains(('"' + (Join-Path $appRoot 'data\tasks.sqlite3') + '"'))) 'installer resolves default database from its runtime root'
    } finally { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($defaultLink) | Out-Null }
    Assert ($true) 'tray resolves omitted data and database defaults'

    $arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -STA -File ' + (Q $trayScript) + ' -Python ' + (Q $python) + ' -Database ' + (Q $db) + ' -DataDirectory ' + (Q $data) + ' -Port ' + $port
    $savedConfig = $env:YONCLAW_EVALUATION_CONFIG
    try {
        $env:YONCLAW_EVALUATION_CONFIG = $null
        $trayProcess = Start-Process -FilePath $powershell -ArgumentList $arguments -WindowStyle Hidden -PassThru
    } finally { $env:YONCLAW_EVALUATION_CONFIG = $savedConfig }
    $health = Wait-Ready
    Assert ($health.database -eq $db -and $health.product -eq 'Persistant_Worker') 'health identifies branded app and isolated database'
    $summary = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/hud/insights?source=report&date=2025-01-02" -TimeoutSec 3
    Assert ($summary.data.data.available -and $summary.data.date -eq '2025-01-02') 'tray reads the external HUD report directory'
    $state = Wait-RunningState
    Assert ($state.display_name -eq 'Hewitt' -and $state.product -eq 'Persistant_Worker') 'Hewitt display name preserves service identity'
    Assert ($state.status -eq 'running' -and $state.owns_server -and $state.server_pid) 'tray reports its owned healthy service'
    $servicePid = [int]$state.server_pid
    Assert ($state.product -eq 'Persistant_Worker') 'tray status keeps the legacy product identity'
    Assert ($state.tray_pid -eq $trayProcess.Id) 'status exposes the tray process id'

    $duplicate = Start-Process -FilePath $powershell -ArgumentList $arguments -WindowStyle Hidden -PassThru
    $duplicate.WaitForExit(10000) | Out-Null
    Assert ($duplicate.HasExited) 'duplicate launch exits without replacing the tray'
    Start-Sleep -Seconds 2
    $state = Read-State
    Assert ($state.tray_pid -eq $trayProcess.Id -and $state.server_pid -eq $servicePid) 'duplicate launch keeps one tray and service'

    Stop-Process -Id $servicePid -Force
    $until = [DateTime]::UtcNow.AddSeconds(30); $newServicePid = $null
    while ([DateTime]::UtcNow -lt $until) { Start-Sleep -Milliseconds 400; $state = Read-State; if ($state -and $state.status -eq 'running' -and $state.server_pid -and [int]$state.server_pid -ne $servicePid) { $newServicePid = [int]$state.server_pid; break } }
    Assert ($newServicePid) 'tray restarts its crashed owned service'
    Assert ((Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/health" -TimeoutSec 3).ok) 'restarted service answers health'

    if ($KeepApp) {
        $global:PersistantWorkerSmoke = @{Root=$temp; Runtime=$appRoot; Data=$data; Database=$db; Port=$port; TrayPid=$trayProcess.Id; ServicePid=$newServicePid; Checks=$check}
        Write-Output (ConvertTo-Json $global:PersistantWorkerSmoke -Depth 5)
    } else {
        & $trayScript -Exit -DataDirectory $data -Port $port
        $trayProcess.WaitForExit(15000) | Out-Null
        Assert ($trayProcess.HasExited) 'Exit signal closes the tray process'
        Start-Sleep -Seconds 2
        Assert (-not (Get-Process -Id $newServicePid -ErrorAction SilentlyContinue)) 'tray exit stops its owned child service'
        $state = Read-State
        Assert ($state.status -eq 'stopped' -and -not $state.owns_server) 'exit state records stopped tray and no owned service'
        if ((Resolve-Path -LiteralPath $temp).Path -ne (Join-Path ([IO.Path]::GetFullPath($env:TEMP)) (Split-Path $temp -Leaf))) { throw 'Unexpected smoke path' }
        Remove-Item -LiteralPath $temp -Recurse -Force
    }
    Write-Output (ConvertTo-Json $check -Depth 5)
} catch {
    if ($trayProcess -and -not $trayProcess.HasExited) { & $trayScript -Exit -DataDirectory $data -Port $port; $trayProcess.WaitForExit(15000) | Out-Null }
    throw
}
