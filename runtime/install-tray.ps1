#Requires -Version 5.1
<#
.SYNOPSIS
    Install Hewitt shortcuts and start its Windows tray host.
.DESCRIPTION
    Installs a Start Menu entry, a desktop shortcut, and a silent sign-in shortcut.
    Use -NoStartup or the tray menu to opt out of sign-in startup.
    Existing shortcuts are updated in place. Task data and MCP settings are unchanged.
#>
[CmdletBinding()]
param(
    [string]$Python = '',
    [string]$Database = '',
    [string]$DataDirectory = '',
    [ValidateRange(1, 65535)][int]$Port = 9341,
    [string]$ShortcutDirectory = [Environment]::GetFolderPath('Programs'),
    [string]$StartupDirectory = [Environment]::GetFolderPath('Startup'),
    [string]$DesktopDirectory = [Environment]::GetFolderPath('Desktop'),
    [switch]$NoStartup,
    [switch]$NoDesktop,
    [switch]$NoLaunch
)
$ErrorActionPreference = 'Stop'
if (-not $DataDirectory) { $DataDirectory = Join-Path $PSScriptRoot 'data' }
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { throw 'The tray installer requires Windows.' }
if (-not $Python) { $Python = $env:YONCLAW_PYTHON }
if (-not $Python) {
    $command = Get-Command python, python3 -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) { throw 'Python 3.11+ was not found. Pass -Python with its executable path.' }
    $Python = $command.Source
}
if (-not [IO.Path]::IsPathRooted($Python)) { $Python = (Get-Command $Python -CommandType Application -ErrorAction Stop).Source }
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Python executable not found: $Python" }
if (-not $Database) {
    $Database = if ($env:YONCLAW_TASK_DB) { $env:YONCLAW_TASK_DB } else { Join-Path $PSScriptRoot 'data/tasks.sqlite3' }
}
$Database = [IO.Path]::GetFullPath($Database)
$DataDirectory = [IO.Path]::GetFullPath($DataDirectory)
New-Item -ItemType Directory -Force -Path $DataDirectory | Out-Null
$startupPath = Join-Path $StartupDirectory 'Hewitt.lnk'
$powershellPath = (Get-Item -LiteralPath "$env:ProgramFiles/PowerShell/7/pwsh.exe").FullName

function Quote-Argument([string]$Value) {
    # Windows command-line quoting; duplicate backslashes before quotes and the closing quote.
    return '"' + ([regex]::Replace($Value, '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
}
$arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -STA -File ' + (Quote-Argument (Join-Path $PSScriptRoot 'tray.ps1')) +
    ' -Python ' + (Quote-Argument $Python) + ' -Database ' + (Quote-Argument $Database) +
    ' -DataDirectory ' + (Quote-Argument $DataDirectory) + ' -Port ' + $Port +
    ' -StartupShortcut ' + (Quote-Argument $startupPath)
$shell = New-Object -ComObject WScript.Shell
try {
    foreach ($directory in $ShortcutDirectory, $StartupDirectory, $DesktopDirectory) {
        $legacy = Join-Path $directory 'Persistant_Worker.lnk'
        if (!(Test-Path -LiteralPath $legacy)) { continue }
        $old = $shell.CreateShortcut($legacy)
        try {
            if ($old.Arguments -notlike "*\tray.ps1* -Port $Port *") { continue }
            Rename-Item -LiteralPath $legacy -NewName 'Hewitt.lnk'
        } finally { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($old) | Out-Null }
    }
    function Write-TrayShortcut([string]$Directory, [bool]$OpenBoard) {
        New-Item -ItemType Directory -Force -Path $Directory | Out-Null
        $path = Join-Path $Directory 'Hewitt.lnk'
        $shortcut = $shell.CreateShortcut($path)
        try {
            $shortcut.TargetPath = $powershellPath
            $shortcut.Arguments = $arguments + $(if ($OpenBoard) { ' -Show' } else { '' })
            $shortcut.WorkingDirectory = $PSScriptRoot
            $shortcut.IconLocation = (Join-Path $PSScriptRoot 'hewitt.ico') + ',0'
            $shortcut.WindowStyle = 7
            $shortcut.Description = 'Hewitt - persistent task board and tray'
            $shortcut.Save()
        } finally { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($shortcut) | Out-Null }
        Write-Output "Installed: $path"
    }
    Write-TrayShortcut $ShortcutDirectory $true
    if (-not $NoDesktop) { Write-TrayShortcut $DesktopDirectory $true }
    else {
        $desktopPath = Join-Path $DesktopDirectory 'Hewitt.lnk'
        if (Test-Path -LiteralPath $desktopPath) { Remove-Item -LiteralPath $desktopPath }
    }
    if (-not $NoStartup) { Write-TrayShortcut $StartupDirectory $false }
    elseif (Test-Path -LiteralPath $startupPath) { Remove-Item -LiteralPath $startupPath }
} finally { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($shell) | Out-Null }

if (-not $NoLaunch) {
    $process = Start-Process -FilePath $powershellPath -ArgumentList $arguments -WindowStyle Hidden -PassThru
    Write-Output "Hewitt tray requested (PID $($process.Id)). Status: $DataDirectory\tray-status-$Port.json"
}
Write-Output "Board: http://127.0.0.1:$Port | Double-click the tray icon to open."
