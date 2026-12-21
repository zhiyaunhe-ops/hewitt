#Requires -Version 5.1
[CmdletBinding()]
param([switch]$WriteReport)
$ErrorActionPreference = 'Stop'
$runtime = Split-Path -Parent $PSScriptRoot
$cs = Join-Path $runtime 'windows_tray.cs'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing, System.Web.Extensions
Add-Type -TypeDefinition ([IO.File]::ReadAllText($cs)) -ReferencedAssemblies System.Windows.Forms, System.Drawing, System.Web.Extensions
$type = [PersistantWorker.TrayApplication]
$flags = [Reflection.BindingFlags]::Instance -bor [Reflection.BindingFlags]::NonPublic
$dispose = @($type.GetMethods($flags) | Where-Object {
    $_.Name -eq 'Dispose' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType -eq [bool]
}) | Select-Object -First 1
if (-not $dispose) { throw 'TrayApplication.Dispose(bool) was not found.' }
$results = @()

function Set-TestField([object]$Target, [string]$Name, [object]$Value) {
    $field = $type.GetField($Name, $flags)
    if (-not $field) { throw "Expected field '$Name' was not found." }
    $field.SetValue($Target, $Value)
}
function Invoke-TestDispose([object]$Target) {
    try { [void]$dispose.Invoke($Target, [object[]]@($true)) }
    catch {
        $inner = $_.Exception.InnerException
        if ($inner) { throw $inner }
        throw
    }
}

# Exercise cleanup when construction stopped before any UI resources existed.
$partial = [Runtime.Serialization.FormatterServices]::GetUninitializedObject($type)
try {
    Invoke-TestDispose $partial
    $results += [pscustomobject]@{ name = 'partial-initialization-dispose'; passed = $true; detail = 'No UI created.' }
} catch {
    $results += [pscustomobject]@{ name = 'partial-initialization-dispose'; passed = $false; detail = $_.Exception.ToString() }
}

# A NotifyIcon can exist before its ContextMenuStrip has been assigned.
$noMenu = [Runtime.Serialization.FormatterServices]::GetUninitializedObject($type)
$notifyWithoutMenu = New-Object System.Windows.Forms.NotifyIcon
Set-TestField $noMenu 'timer' (New-Object System.Windows.Forms.Timer)
Set-TestField $noMenu 'tray' $notifyWithoutMenu
try {
    Invoke-TestDispose $noMenu
    $results += [pscustomobject]@{ name = 'null-menu-dispose'; passed = $true; detail = 'Null ContextMenuStrip is accepted.' }
} catch {
    $results += [pscustomobject]@{ name = 'null-menu-dispose'; passed = $false; detail = $_.Exception.ToString() }
}

# Construct only non-visible resources. No NotifyIcon.Visible=true, Form, or Run call.
$app = [Runtime.Serialization.FormatterServices]::GetUninitializedObject($type)
$menu = New-Object System.Windows.Forms.ContextMenuStrip
$notify = New-Object System.Windows.Forms.NotifyIcon
$notify.ContextMenuStrip = $menu
Set-TestField $app 'timer' (New-Object System.Windows.Forms.Timer)
Set-TestField $app 'tray' $notify
Set-TestField $app 'icon' ([System.Drawing.SystemIcons]::Application.Clone())
try {
    Invoke-TestDispose $app
    Invoke-TestDispose $app
    $results += [pscustomobject]@{ name = 'double-dispose'; passed = $true; detail = 'Two cleanup calls completed; notify icon remained invisible.' }
} catch {
    $results += [pscustomobject]@{ name = 'double-dispose'; passed = $false; detail = $_.Exception.ToString() }
}

$report = [pscustomobject]@{
    passed = (@($results | Where-Object { -not $_.passed }).Count -eq 0)
    observed_hkt = [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8)).ToString('o')
    performed_by = 'Luna (gpt-6-luna)'
    compile = 'Windows PowerShell 5.1 Add-Type compile passed.'
    visible_ui_created = $false
    checks = $results
}
$json = $report | ConvertTo-Json -Depth 8
if ($WriteReport) {
    $out = Join-Path $runtime 'data/tray-lifecycle-validation-luna.json'
    [IO.File]::WriteAllText($out, $json + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding -ArgumentList $false))
}
$json
if (-not $report.passed) { exit 1 }
