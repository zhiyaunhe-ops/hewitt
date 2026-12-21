# Install in the same Windows account that already uses the Oracle SSH host.
param([Parameter(Mandatory)][string]$OracleHost)

$ErrorActionPreference = 'Stop'
$ssh = (Get-Command ssh.exe -CommandType Application).Source
$wscript = (Get-Command wscript.exe -CommandType Application).Source
$node = $env:COMPUTERNAME
if ($OracleHost -notmatch '^[a-zA-Z0-9][a-zA-Z0-9_.@-]*$') {
    throw 'Supply an SSH host alias or user@hostname. Configure any custom port in your SSH config.'
}
$remoteCommand = "python3 ~/.local/share/yonclaw-eval-sync-v1/bin/dsh_sync.py heartbeat --host $node"
$sshOptions = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ConnectionAttempts=1')
& $ssh @sshOptions $OracleHost $remoteCommand
if ($LASTEXITCODE -ne 0) { throw 'The Oracle SSH heartbeat did not return a receipt.' }

$launcherDirectory = Join-Path $env:LOCALAPPDATA 'YonClaw\SSH heartbeat'
$launcherPath = Join-Path $launcherDirectory 'run-ssh.js'
$null = New-Item -ItemType Directory -Path $launcherDirectory -Force

# The GUI script host gives the task no console and starts SSH with its window hidden.
$launcher = @'
var args = WScript.Arguments;
var shell = new ActiveXObject("WScript.Shell");
var command = '"' + args(0) + '" ' + args(1) + ' "' + args(2) + '"';
WScript.Quit(shell.Run(command, 0, true));
'@
[IO.File]::WriteAllText($launcherPath, $launcher)

$sshArguments = ($sshOptions -join ' ') + " $OracleHost"
$arguments = '//B //NoLogo //E:JScript "{0}" "{1}" "{2}" "{3}"' -f $launcherPath, $ssh, $sshArguments, $remoteCommand
$action = New-ScheduledTaskAction -Execute $wscript -Argument $arguments
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName 'YonClaw Oracle SSH heartbeat' -Action $action -Trigger $trigger -Settings $settings -Force
