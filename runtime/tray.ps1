#Requires -Version 7.2
[CmdletBinding()]
param(
    [string]$Python = '',
    [string]$Database = '',
    [string]$DataDirectory = '',
    [ValidateRange(1, 65535)][int]$Port = 9341,
    [string]$StartupShortcut = '',
    [switch]$Show,
    [switch]$Exit
)
$ErrorActionPreference = 'Stop'
if (-not $DataDirectory) { $DataDirectory = Join-Path $PSScriptRoot 'data' }
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    throw 'Hewitt tray requires Windows. Use app.py serve on other platforms.'
}
New-Item -ItemType Directory -Force -Path $DataDirectory | Out-Null
$DataDirectory = [IO.Path]::GetFullPath($DataDirectory)
# Keep the host's existing evaluator and report directory across tray restarts
# without changing the environment of other applications or release checkouts.
$evaluationPath = Join-Path $DataDirectory 'evaluation-config.path'
if (-not $Exit -and -not (Test-Path Env:YONCLAW_EVALUATION_CONFIG) -and (Test-Path -LiteralPath $evaluationPath -PathType Leaf)) {
    $config = [IO.File]::ReadAllText($evaluationPath).Trim()
    if (-not [IO.Path]::IsPathRooted($config) -or -not (Test-Path -LiteralPath $config -PathType Leaf)) {
        throw "Invalid evaluation configuration in $evaluationPath"
    }
    $env:YONCLAW_EVALUATION_CONFIG = $config
}
if (-not $Database) {
    $Database = if ($env:YONCLAW_TASK_DB) { $env:YONCLAW_TASK_DB } else { Join-Path $PSScriptRoot 'data/tasks.sqlite3' }
}
$Database = [IO.Path]::GetFullPath($Database)
if (-not $StartupShortcut) {
    $StartupShortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'Hewitt.lnk'
}
if (-not $Python) { $Python = $env:YONCLAW_PYTHON }
if (-not $Python -and -not $Exit) {
    $command = Get-Command python, python3 -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) { throw 'Python 3.11+ was not found. Pass -Python with its executable path.' }
    $Python = $command.Source
}
if ($Python -and -not [IO.Path]::IsPathRooted($Python)) {
    $Python = (Get-Command $Python -CommandType Application -ErrorAction Stop).Source
}
try {
    $refs = (Get-ChildItem "$PSHOME/ref/*.dll").FullName
    $refs += (Get-ChildItem "$PSHOME/System.Windows.Forms*.dll","$PSHOME/System.Drawing.Common.dll","$PSHOME/System.Private.Windows*.dll").FullName
    Add-Type -Path (Join-Path $PSScriptRoot 'windows_tray.cs') -ReferencedAssemblies $refs
    [PersistantWorker.TrayApplication]::Run($PSScriptRoot, $Python, $Database, $DataDirectory, $Port, $StartupShortcut, [bool]$Show, [bool]$Exit)
} catch {
    $message = $_ | Out-String
    $failure = $_.Exception
    while ($null -ne $failure) {
        $message += [Environment]::NewLine + $failure.ToString()
        $failure = $failure.InnerException
    }
    [IO.File]::AppendAllText((Join-Path $DataDirectory "tray-$Port.log"), ([DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8)).ToString('o') + ' ' + $message))
    if ($Show -and -not $Exit) {
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show('Hewitt encountered an error. Details were saved in the application log.', 'Hewitt') | Out-Null
    }
    throw
}
