param(
    [string]$Provider = (Join-Path $PSScriptRoot 'provider.example.json'),
    [string]$Database = (Join-Path $PSScriptRoot 'data/tasks.sqlite3')
)
$ErrorActionPreference = 'Stop'
$dataFolder = Join-Path $PSScriptRoot 'data'
New-Item -ItemType Directory -Force $dataFolder | Out-Null

$pythonPath = if ($env:YONCLAW_PYTHON) {
    $env:YONCLAW_PYTHON
} elseif (Get-Command python -CommandType Application -ErrorAction SilentlyContinue) {
    (Get-Command python -CommandType Application | Select-Object -First 1).Source
} else {
    (Get-Command python3 -CommandType Application | Select-Object -First 1).Source
}

$options = @{
    FilePath               = $pythonPath
    ArgumentList           = @('-X', 'utf8', (Join-Path $PSScriptRoot 'daemon.py'), '--provider', $Provider, '--db', $Database)
    WorkingDirectory       = $PSScriptRoot
    RedirectStandardOutput = (Join-Path $dataFolder 'daemon.stdout.log')
    RedirectStandardError  = (Join-Path $dataFolder 'daemon.stderr.log')
    PassThru               = $true
}
if ($IsWindows) { $options.WindowStyle = 'Hidden' }
$process = Start-Process @options
$process.Id | Set-Content -LiteralPath (Join-Path $dataFolder 'daemon.pid') -Encoding utf8
Write-Output ('YonClaw scheduler started (PID ' + $process.Id + '). Only enabled tasks with ready work invoke the provider.')
