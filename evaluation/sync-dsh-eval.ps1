[CmdletBinding()]
param(
    [string]$StateDir = "$env:LOCALAPPDATA\YonClaw\eval-sync-v1\state",
    [string]$Python = 'C:\Python312\python.exe',
    [string]$Since = '2026-11-24T00:00:00+08:00',
    [string]$SourceHost = $env:COMPUTERNAME,
    [string]$SshAlias = 'example-host',
    [string]$RemoteRoot = '/home/ubuntu/.local/share/yonclaw-eval-sync-v1',
    [string]$DailyEvalData,
    [string]$DailyReviewRoot,
    [string]$OracleEvalData = '/home/ubuntu/src/yonclaw-pm-backend/evaluation/data',
    [string]$DailyFrom = '2026-11-23'
)
$ErrorActionPreference = 'Stop'
if ($RemoteRoot -notmatch '^/[A-Za-z0-9._/-]+$' -or $OracleEvalData -notmatch '^/[A-Za-z0-9._/-]+$' -or $SourceHost -notmatch '^[A-Za-z0-9_][A-Za-z0-9._-]*$') {
    throw 'Unsupported remote path or source host.'
}
$syncModule = Join-Path $PSScriptRoot 'dsh_sync.py'
$packet = Join-Path $StateDir 'pending.json'
$receiver = "python3 $RemoteRoot/bin/dsh_sync.py"

function Invoke-Collector([string[]]$Arguments) {
    $stdout = & $Python -X utf8 $syncModule @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Collector failed with exit code $LASTEXITCODE" }
    return ($stdout -join "`n" | ConvertFrom-Json)
}

function Find-DshEndpoint {
    $owners = @(Get-Process -Name 'DeepSeek Harness' -ErrorAction Stop | Select-Object -ExpandProperty Id)
    $ports = Get-NetTCPConnection -LocalAddress '127.0.0.1' -State Listen |
        Where-Object OwningProcess -in $owners | Select-Object -ExpandProperty LocalPort -Unique
    foreach ($port in $ports) {
        $base = "http://127.0.0.1:$port/api/dsh-ssh"
        try {
            $hostsReply = Invoke-RestMethod "$base/hosts" -NoProxy -TimeoutSec 3
            if (@($hostsReply.hosts.alias) -contains $SshAlias) { return $base }
        } catch { continue }
    }
    throw "DSH SSH listener with saved alias $SshAlias is unavailable"
}

function Invoke-Oracle([string]$Command) {
    $body = @{alias=$SshAlias; command=$Command; timeoutMs=120000} | ConvertTo-Json -Compress
    $reply = Invoke-RestMethod "$endpoint/exec" -Method Post -ContentType 'application/json' -Body $body -NoProxy -TimeoutSec 140
    if ($reply.result.success -ne $true -or $reply.result.exitCode -ne 0 -or $reply.result.timedOut) {
        throw "Oracle command failed: $($reply.result.stderr)"
    }
    return $reply.result.stdout
}

function Save-Json([string]$Path, $Object) {
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Path)) | Out-Null
    $tempPath = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    [IO.File]::WriteAllText($tempPath, ($Object | ConvertTo-Json -Depth 25), [Text.UTF8Encoding]::new($false))
    [IO.File]::Move($tempPath, $Path, $true)
}

function Send-PacketFile([string]$LocalPath, [string]$Destination) {
    $url = "$endpoint/upload?alias=$([uri]::EscapeDataString($SshAlias))&remotePath=$([uri]::EscapeDataString($Destination))"
    $upload = Invoke-WebRequest $url -Method Post -InFile $LocalPath -ContentType 'application/octet-stream' -NoProxy -TimeoutSec 180
    $body = if ($upload.Content -is [byte[]]) { [Text.Encoding]::UTF8.GetString($upload.Content) } else { $upload.Content }
    $transfer = ($body.Trim() -split '\r?\n')[-1] | ConvertFrom-Json
    if ($transfer.type -ne 'result' -or $transfer.ok -ne $true -or $transfer.transferredBytes -ne (Get-Item -LiteralPath $LocalPath).Length) {
        throw 'DSH upload has no matching completion receipt'
    }
}

function Sync-Reviews([string]$Reviews) {
    $failures = @()
    foreach ($folder in Get-ChildItem -LiteralPath $Reviews -Directory) {
        $slot = $folder.Name
        if ($slot -notmatch '^\d{4}-\d{2}-\d{2}(-(09|21))?$' -or $slot.Substring(0, 10) -lt $DailyFrom) { continue }
        try { Sync-ValidatedReview $folder.FullName $slot }
        catch { $failures += "$slot $_" }
    }
    if ($failures.Count) { throw ($failures -join "`n") }
}

function Sync-ValidatedReview([string]$Folder, [string]$Slot) {
    $path = Join-Path $Folder 'review.json'
    $validation = Join-Path $Folder 'validation.json'
    if (!(Test-Path -LiteralPath $path) -or !(Test-Path -LiteralPath $validation)) { return }
    $passed = (Get-Content -LiteralPath $validation -Raw | ConvertFrom-Json).passed
    if ($passed -isnot [bool] -or !$passed) { return }
    $hash = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
    $receiptPath = Join-Path $StateDir "daily-receipts/$Slot.observations.json"
    $batch = "daily-eval-$Slot@$SourceHost"
    $scheduled = $Slot.Length -gt 10 -and $Slot -cge '2026-11-25-21'
    $archive = "$RemoteRoot/reviews/$SourceHost/$Slot.json"
    $submitted = $false
    if (Test-Path -LiteralPath $receiptPath) {
        $old = Get-Content -LiteralPath $receiptPath -Raw | ConvertFrom-Json
        if ($old.sha256 -ceq $hash -and $old.alias -ceq $SshAlias -and (!$scheduled -or $old.archive -ceq $archive)) { return }
        if ($old.alias -ceq $SshAlias -and $old.submitted_batch -ceq "daily-eval-$Slot") {
            $batch = $old.submitted_batch
        }
        $submitted = $old.alias -ceq $SshAlias -and $old.submitted_batch -ceq $batch
    }
    $review = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
    if ($scheduled -and $batch -cne "daily-eval-$Slot" -and ($review.source_host -ne $SourceHost -or $review.business_findings -isnot [array])) {
        throw "Review must declare source_host $SourceHost and a business_findings array for $Slot"
    }
    $intake = $null
    $submit = !$submitted -and $scheduled
    if ($scheduled -or $review.observations.Count) {
        $helper = '~/.local/bin/yonclaw-telegram'
        $action = if ($submit) { "$helper submit-eval --batch $batch" } else { "$helper observe-review" }
        $remote = "$RemoteRoot/inbox/review-$([guid]::NewGuid().ToString('N')).json"
        Send-PacketFile $path $remote
        $cmd = "trap 'rm -f -- $remote' EXIT; echo '$hash  $remote' | sha256sum --check --status && $action --file $remote"
        if ($scheduled) {
            $cmd += " && mkdir -p -- $RemoteRoot/reviews/$SourceHost && mv -f -- $remote $archive"
        }
        $intake = Invoke-Oracle $cmd | ConvertFrom-Json
        if (($intake.recorded + $intake.replayed) -ne $review.observations.Count -or
            ($submit -and ($intake.batch -cne $batch -or $intake.recommendations -ne $review.recommendations.Count))) {
            throw "Incomplete review receipt for $Slot"
        }
    }
    $receipt = @{sha256=$hash; alias=$SshAlias; intake=$intake}
    if ($scheduled) { $receipt.archive = $archive }
    if ($submit -or $submitted) { $receipt.submitted_batch = $batch }
    Save-Json $receiptPath $receipt
}

function Sync-DailyEval {
    $rootFile = Join-Path $StateDir 'daily-eval-source.txt'
    $root = $DailyEvalData
    if (!$root -and (Test-Path -LiteralPath $rootFile)) { $root = ([IO.File]::ReadAllText($rootFile)).Trim() }
    if (!$root) { $root = Join-Path $PSScriptRoot 'data' }
    $reviews = $DailyReviewRoot
    $evalDir = Split-Path $root -Parent
    $config = Join-Path $evalDir 'daily_review_config.json'
    if (!$reviews -and (Test-Path -LiteralPath $config)) {
        $taskId = (Get-Content $config -Raw | ConvertFrom-Json).task_id
        $reviews = Join-Path (Split-Path $evalDir -Parent) "runtime/data/outputs/$taskId/reviews"
    }
    try {
        if ($reviews -and (Test-Path -LiteralPath $reviews -PathType Container)) {
            Sync-Reviews $reviews
        }
    } finally {
        $history = Invoke-Oracle '~/.local/bin/yonclaw-telegram history' | ConvertFrom-Json
        Save-Json (Join-Path $root 'improvement-history.json') @{
            retrieved_at=[DateTimeOffset]::UtcNow.ToString('o'); history=$history
        }
    }
}

if ($MyInvocation.InvocationName -eq '.') { return }

$prepared = Invoke-Collector @('collect','--state-dir',$StateDir,'--sessions',"$env:USERPROFILE\.dsh\sessions",
    '--recorder',"$env:USERPROFILE\.browser-ai\browser-ai.sqlite",'--host',$SourceHost,'--since',$Since,
    '--baseline',"$StateDir\baseline.json",'--packet',$packet)
$sha = $prepared.sha256
if ($sha -notmatch '^[0-9a-f]{64}$') { throw 'Collector produced an invalid digest' }
$remoteFile = "$RemoteRoot/inbox/$sha.$([guid]::NewGuid().ToString('N')).json"
for ($attempt = 1; $attempt -le 2; $attempt++) {
    try {
        $endpoint = Find-DshEndpoint
        Send-PacketFile $packet $remoteFile
        $receipt = Invoke-Oracle "$receiver ingest --db $RemoteRoot/ledger.sqlite --packet $remoteFile --sha256 $sha" | ConvertFrom-Json
        if ($receipt.sha256 -cne $sha) { throw 'Oracle returned a different packet digest' }
        $nowHkt = [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8))
        $days = @($prepared.event_days) + @($nowHkt.ToString('yyyy-MM-dd'), $nowHkt.AddDays(-1).ToString('yyyy-MM-dd'))
        foreach ($day in ($days | Sort-Object -Unique)) {
            $from = [DateTimeOffset]::ParseExact("$($day)T00:00:00+08:00", 'yyyy-MM-ddTHH:mm:sszzz', [cultureinfo]::InvariantCulture)
            $startAt = $from.ToString('yyyy-MM-ddTHH:mm:sszzz')
            $endAt = $from.AddDays(1).ToString('yyyy-MM-ddTHH:mm:sszzz')
            $projection = Invoke-Oracle "$receiver report --db $RemoteRoot/ledger.sqlite --host $SourceHost --from $startAt --until $endAt" | ConvertFrom-Json
            if ($projection.host -cne $SourceHost -or $projection.start -ne $startAt) { throw 'Oracle report window mismatch' }
            Save-Json (Join-Path $StateDir "reports\$day.json") $projection
        }
        Invoke-Oracle "rm -f -- $remoteFile" | Out-Null
        Invoke-Collector @('ack','--state-dir',$StateDir,'--sha256',$sha) | Out-Null
        $record = @{host=$SourceHost; received_at=$nowHkt.ToString('o'); ssh_alias=$SshAlias; packet=$prepared; oracle=$receipt}
        Save-Json (Join-Path $StateDir 'last-delivery.json') $record
        $record | ConvertTo-Json -Depth 5 -Compress
        break
    } catch {
        if ($attempt -eq 2) { throw }
    }
}
Sync-DailyEval
