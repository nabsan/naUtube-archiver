[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Root,
    [Parameter(Mandatory = $true)][string]$RunAs,
    [string]$DailyAt = '07:00'
)

$ErrorActionPreference = 'Stop'
if ($Root -notmatch '^[A-Za-z]:\\' -or $Root.Substring(2) -match '[:*?"<>|/\x00-\x1f]' -or
    ($Root.Split('\') | Where-Object { $_ -in '.', '..' })) {
    throw 'Supply an absolute Windows drive path without traversal or wildcard characters.'
}
if ($RunAs -notmatch '^[^\\\s\x00-\x1f]+\\[^\\\x00-\x1f]+$' -or $RunAs.Trim() -ne $RunAs) {
    throw 'Supply an explicit Windows account in DOMAIN\User form.'
}
if ($DailyAt -cnotmatch '^(?:[01][0-9]|2[0-3]):[0-5][0-9]$') {
    throw 'Supply the daily JST start time in HH:mm format.'
}

$project = Split-Path -Parent $PSScriptRoot
[ordered]@{
    mode = 'plan_only'
    approval_required = $true
    task_name = 'naUtube-archiver'
    user = $RunAs
    root = $Root
    action = [ordered]@{
        executable = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
        arguments = @('-NoProfile', '-NonInteractive', '-File',
            (Join-Path $PSScriptRoot 'run.ps1'), '--root', $Root, 'run')
        python = Join-Path $project '.venv/Scripts/python.exe'
        working_directory = $project
    }
    schedule = [ordered]@{
        frequency = 'daily'
        time = $DailyAt
        timezone = 'Tokyo Standard Time'
        start_when_available = $true
    }
    duplicate_run_policy = 'IgnoreNew'
    process_lock = 'config/run.lock'
    cooldown_policy = 'Skip mutations until the persisted retry deadline has elapsed.'
} | ConvertTo-Json -Depth 5
