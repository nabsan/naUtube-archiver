$ErrorActionPreference = 'Stop'
$root = 'F:\youtube_archiver_root'
$logDirectory = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logDirectory | Out-Null
$log = Join-Path $logDirectory ('scheduled-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.log')
Start-Transcript -LiteralPath $log | Out-Null
try {
  Write-Output ('START ' + (Get-Date -Format o))
  $lockFile = Join-Path $logDirectory ('lock_files/quota-' + (Get-Date -Format 'yyyy-MM-dd') + '.lock')
  if (Test-Path -LiteralPath $lockFile) {
    Write-Output 'SKIP daily upload limit marker exists'
    return
  }
  & (Join-Path $PSScriptRoot 'batch_pilot.ps1') -Root $root
  Write-Output ('END ' + (Get-Date -Format o))
} catch {
  Write-Output ('FAILED ' + $_.Exception.Message)
  exit 1
} finally {
  Stop-Transcript | Out-Null
}
