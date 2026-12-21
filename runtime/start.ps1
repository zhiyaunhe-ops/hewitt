[CmdletBinding()]
param(
    [string]$Python = '',
    [string]$Database = '',
    [ValidateRange(1, 65535)][int]$Port = 9341,
    [switch]$Quiet
)
$ErrorActionPreference = 'Stop'
$runtimeRoot = $PSScriptRoot
if (-not $Python) { $Python = $env:YONCLAW_PYTHON }
if (-not $Python) {
    $Python = (Get-Command python, python3 -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
}
if (-not $Python) { throw 'Python 3.11+ was not found. Pass -Python with its executable path.' }
if (-not [IO.Path]::IsPathRooted($Python)) { $Python = (Get-Command $Python -CommandType Application).Source }
if (-not $Database) {
    $Database = if ($env:YONCLAW_TASK_DB) { $env:YONCLAW_TASK_DB } else { Join-Path $runtimeRoot 'data/tasks.sqlite3' }
}
$Database = [IO.Path]::GetFullPath($Database)
$dataFolder = Join-Path $runtimeRoot 'data'
New-Item -ItemType Directory -Force -Path $dataFolder | Out-Null
function Quote-Argument([string]$Value) {
    return '"' + ([regex]::Replace($Value, '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
}
if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
    $powershellPath = (Get-Item -LiteralPath "$env:ProgramFiles/PowerShell/7/pwsh.exe").FullName
    $arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -STA -File ' + (Quote-Argument (Join-Path $runtimeRoot 'tray.ps1')) +
        ' -Python ' + (Quote-Argument $Python) + ' -Database ' + (Quote-Argument $Database) + ' -Port ' + $Port
    if (-not $Quiet) { $arguments += ' -Show' }
    $process = Start-Process -FilePath $powershellPath -ArgumentList $arguments -WindowStyle Hidden -PassThru
    Write-Output "Hewitt tray requested (PID $($process.Id)): http://127.0.0.1:$Port"
} else {
    $arguments = '-X utf8 ' + (Quote-Argument (Join-Path $runtimeRoot 'app.py')) + ' --db ' + (Quote-Argument $Database) + ' serve --port ' + $Port
    $process = Start-Process -FilePath $Python -ArgumentList $arguments -WorkingDirectory $runtimeRoot -RedirectStandardOutput (Join-Path $dataFolder 'server.stdout.log') -RedirectStandardError (Join-Path $dataFolder 'server.stderr.log') -PassThru
    $process.Id | Set-Content -LiteralPath (Join-Path $dataFolder 'server.pid') -Encoding utf8
    Write-Output "Hewitt started: http://127.0.0.1:$Port (PID $($process.Id))"
}
