param(
  [Parameter(Mandatory=$true)][string]$Root,
  [string[]]$Candidate,
  [string]$Channel = 'UCyU-y5n9KgFCav1ufQT0hqQ'
)
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$progress = Join-Path (Split-Path -Parent $project) 'harness/scripts/progress.py'
$python = Join-Path $project '.venv/Scripts/python.exe'
function Write-ProgressEvent([string]$Status, [string]$Detail) {
  & $python $progress --role supervisor --status $Status --task 'Serial live batch' --detail $Detail
  if ($LASTEXITCODE -ne 0) { throw 'Progress persistence failed' }
}
Write-ProgressEvent 'running' 'Started serial batch'
try {
if (!$Candidate) {
  $income = (Resolve-Path -LiteralPath (Join-Path $Root 'income')).Path
  $Candidate = @(Get-ChildItem -LiteralPath $income -Recurse -File |
    Where-Object { $_.Extension.ToLowerInvariant() -in @('.mov','.mp4','.m4v','.avi','.mkv','.mts','.m2ts') } |
    Sort-Object FullName | ForEach-Object { $_.FullName.Substring($income.Length + 1).Replace('\','/') })
}
foreach ($relative in $Candidate) {
  Write-ProgressEvent 'running' 'Processing next candidate: upload or resume, API verification, archival'
  $journal = Join-Path $Root 'config/pilot-upload.jsonl'
  if (Test-Path -LiteralPath $journal) {
    $rows = @(Get-Content -LiteralPath $journal | ConvertFrom-Json)
    $intent = $rows | Where-Object state -eq 'intent' | Select-Object -First 1
    $video = $rows | Where-Object video_id | Select-Object -Last 1
    if ($intent.candidate -eq $relative -and (Test-Path -LiteralPath (Join-Path $Root ('income/' + $relative)))) {
      # The uploader resumes the existing session/video, never creates a replacement.
    } else {
    if (!$intent -or !$video -or
        (Test-Path -LiteralPath (Join-Path $Root ('income/' + $intent.candidate))) -or
        !(Test-Path -LiteralPath (Join-Path $Root ('done/' + $intent.candidate)))) {
      throw 'Existing checkpoint requires reconciliation; no new upload started'
    }
    Move-Item -LiteralPath $journal -Destination (Join-Path $Root ('config/pilot-upload.completed-' + [guid]::NewGuid().ToString() + '.jsonl'))
    }
  }
  $args = @('--root',$Root,'pilot-upload','--live','--expected-channel',$Channel,
            '--candidate',$relative,'--approval-token','APPROVE-ONE-VIDEO-PLAN',
            '--confirm','PRIVATE-ONE-VIDEO')
  $raw = & powershell.exe -ExecutionPolicy Bypass -File (Join-Path $project 'scripts/run.ps1') @args
  $result = $raw | ConvertFrom-Json
  if ($LASTEXITCODE -ne 0 -or !$result.verified -or $result.outcome -ne 'verified') {
    throw "Upload stopped for $relative"
  }
  if ((Test-Path -LiteralPath (Join-Path $Root ('income/' + $relative))) -or
      !(Test-Path -LiteralPath (Join-Path $Root ('done/' + $relative)))) {
    throw "Archival destination not confirmed for $relative"
  }
  Write-Output ($result | ConvertTo-Json -Compress)
  Write-ProgressEvent 'end' 'Candidate verified and archival destination confirmed'
}
Write-ProgressEvent 'end' 'Serial batch completed'
} catch {
  Write-ProgressEvent 'end' 'Serial batch stopped; inspect local checkpoint and command error'
  throw
}
