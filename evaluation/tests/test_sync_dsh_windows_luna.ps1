$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetTempPath()) ("yonclaw-sync-test-" + [guid]::NewGuid().ToString('N'))
try {
    $state = Join-Path $root 'state'
    $data = Join-Path $root 'data'
    $reviews = Join-Path $root 'reviews'
    New-Item -ItemType Directory -Force $data, $reviews, (Join-Path $data '2026-11-23') | Out-Null
    . (Join-Path $PSScriptRoot '../sync-dsh-eval.ps1') -StateDir $state -DailyEvalData $data -DailyReviewRoot $reviews -SourceHost 'fixture' -DailyFrom '2026-11-23'

    [IO.File]::WriteAllText((Join-Path $data '2026-11-23/report.json'), '{"date_hkt":"2026-11-23","operational":{"observed_tool_calls":[]}}')
    $efficiencyFolder = Join-Path $reviews '2026-11-24-21'
    New-Item -ItemType Directory -Force $efficiencyFolder | Out-Null
    [IO.File]::WriteAllText((Join-Path $efficiencyFolder 'efficiency.json'), '{"date":"2026-11-23","items":[]}')

    $script:uploads = [System.Collections.Generic.List[string]]::new()
    $script:commands = [System.Collections.Generic.List[string]]::new()
    function Send-PacketFile([string]$LocalPath, [string]$Destination) {
        $script:uploads.Add($LocalPath)
        if ($LocalPath -like '*review.json') { $script:uploadedReview = Get-Content -LiteralPath $LocalPath -Raw | ConvertFrom-Json }
    }
    function Invoke-Oracle([string]$Command) {
        $script:commands.Add($Command)
        if ($Command -eq '~/.local/bin/yonclaw-telegram history') { return '{"source":"fixture","problems":[{"id":"claim-fixture"}],"unlinked":[]}' }
        if ($Command -match 'submit-eval --batch (daily-eval-\d{4}-\d{2}-\d{2}-(09|21)(@[A-Za-z0-9._-]+)?)') {
            $batch = $Matches[1]
            $count = $script:uploadedReview.observations.Count
            $recs = $script:uploadedReview.recommendations.Count
            return ('{"source":"fixture","recorded":' + $count + ',"replayed":0,"batch":"' + $batch + '","recommendations":' + $recs + '}')
        }
        if ($Command -notmatch 'observe-review') { throw "Unexpected remote command: $Command" }
        return '{"source":"fixture","recorded":1,"replayed":0}'
    }
    function Write-Review([string]$Day, [string]$Validation, [string]$Payload = '{"source_host":"fixture","business_findings":[],"observations":[{"id":"fixture"}],"recommendations":[]}') {
        $folder = Join-Path $reviews $Day
        New-Item -ItemType Directory -Force $folder | Out-Null
        [IO.File]::WriteAllText((Join-Path $folder 'review.json'), $Payload)
        if ($Validation) { [IO.File]::WriteAllText((Join-Path $folder 'validation.json'), $Validation) }
    }
    Write-Review '2026-11-23' '{"passed":true}' '{"source_host":"fixture","business_findings":[{"conclusion":"finding","session_id":"sess-fixture","locators":["turn:4"]}],"observations":[{"id":"fixture"}],"recommendations":[]}'
    Write-Review '2026-11-24' '{"passed":false}'
    Write-Review '2026-11-25' ''
    Write-Review '2026-11-26' '{"passed":"true"}'
    Sync-DailyEval
    Sync-DailyEval
    if ($script:uploads.Count -ne 1 -or $script:uploads[0] -ne (Join-Path $reviews '2026-11-23/review.json')) { throw 'Only the validated review should upload once; daily report and efficiency files stay local' }
    if (@($script:commands | Where-Object { $_ -match 'observe-review' }).Count -ne 1) { throw 'Observation receipt must prevent repeat delivery' }
    if (@($script:commands | Where-Object { $_ -match 'send-review|enqueue| send ' }).Count -ne 0) { throw 'Sync must not enqueue approval cards' }
    if (@($script:uploads | Where-Object { $_ -match 'report\.json|efficiency\.json' }).Count -ne 0) { throw 'Daily report and efficiency files must not be sent' }
    if ($script:uploadedReview.source_host -ne 'fixture' -or $script:uploadedReview.business_findings[0].conclusion -ne 'finding' -or $script:uploadedReview.business_findings[0].locators[0] -ne 'turn:4') { throw 'Review submission must retain source host, findings, and locators' }
    $history = Get-Content -Raw (Join-Path $data 'improvement-history.json') | ConvertFrom-Json
    if ($history.history.problems[0].id -ne 'claim-fixture') { throw 'History must be saved in the evaluation output for claims' }
    $receipt = Get-Content -Raw (Join-Path $state 'daily-receipts/2026-11-23.observations.json') | ConvertFrom-Json
    if ($receipt.intake.recorded -ne 1) { throw 'Observation receipt must preserve the intake count' }
    $slot = '2026-11-25-21'
    $folder = Join-Path $reviews $slot
    New-Item -ItemType Directory -Force $folder | Out-Null
    [IO.File]::WriteAllText((Join-Path $folder 'review.json'), '{"review_slot_hkt":"2026-11-25-21","source_host":"fixture","business_findings":[],"observations":[],"recommendations":[]}')
    [IO.File]::WriteAllText((Join-Path $folder 'validation.json'), '{"passed":true}')
    Sync-DailyEval
    Sync-DailyEval
    $batch = 'daily-eval-2026-11-25-21@fixture'
    if (@($script:commands | Where-Object { $_ -match 'submit-eval --batch ' + [regex]::Escape($batch) }).Count -ne 1) { throw 'Validated slot with no recommendations must still be submitted once using a host-scoped batch' }
    $archive = '/home/ubuntu/.local/share/yonclaw-eval-sync-v1/reviews/fixture/2026-11-25-21.json'
    $archiveCommands = @($script:commands | Where-Object { $_.Contains('mkdir -p -- /home/ubuntu/.local/share/yonclaw-eval-sync-v1/reviews/fixture') -and $_.Contains('mv -f --') -and $_.EndsWith($archive) })
    if ($archiveCommands.Count -ne 1) { throw 'Scheduled review must be moved into the host and slot archive' }
    $slotReceipt = Get-Content -Raw (Join-Path $state "daily-receipts/$slot.observations.json") | ConvertFrom-Json
    if ($slotReceipt.submitted_batch -ne $batch) { throw 'Slot receipt must preserve host-scoped submitted batch' }
    if ($slotReceipt.archive -ne $archive) { throw 'Slot receipt must preserve the scheduled archive path' }
    $otherHostArchive = '/home/ubuntu/.local/share/yonclaw-eval-sync-v1/reviews/fixture-2/2026-11-25-21.json'
    $SourceHost = 'fixture-2'
    [IO.File]::WriteAllText((Join-Path $folder 'review.json'), '{"review_slot_hkt":"2026-11-25-21","source_host":"fixture-2","business_findings":[],"observations":[],"recommendations":[]}')
    Sync-DailyEval
    if (@($script:commands | Where-Object { $_ -match 'submit-eval --batch daily-eval-2026-11-25-21@fixture-2' }).Count -ne 1) { throw 'The same HKT slot from another host must use a distinct batch' }
    if (@($script:commands | Where-Object { $_.Contains('mv -f --') -and $_.EndsWith($otherHostArchive) }).Count -ne 1) { throw 'Other host review must have a separate archive path' }
    $nonemptySlot = '2026-11-26-09'
    $nonemptyFolder = Join-Path $reviews $nonemptySlot
    New-Item -ItemType Directory -Force $nonemptyFolder | Out-Null
    [IO.File]::WriteAllText((Join-Path $nonemptyFolder 'review.json'), '{"review_slot_hkt":"2026-11-26-09","source_host":"fixture-2","business_findings":[{"conclusion":"finding","session_id":"sess-fixture","locators":["turn:9"]}],"observations":[{"id":"fixture"}],"recommendations":[{"title":"fixture","change":"fixture"}]}')
    [IO.File]::WriteAllText((Join-Path $nonemptyFolder 'validation.json'), '{"passed":true}')
    Sync-DailyEval
    if (@($script:commands | Where-Object { $_ -match 'submit-eval --batch daily-eval-2026-11-26-09@fixture-2' }).Count -ne 1) { throw 'Validated nonempty slot must retain scheduled submission behavior' }
    if ($script:uploadedReview.source_host -ne 'fixture-2' -or $script:uploadedReview.business_findings[0].conclusion -ne 'finding' -or $script:uploadedReview.business_findings[0].locators[0] -ne 'turn:9') { throw 'Nonempty slot submission must retain source host, findings, and locators' }
    Write-Host 'Windows sync functional check passed'
} finally {
    Remove-Item -Recurse -Force $root -ErrorAction SilentlyContinue
}
