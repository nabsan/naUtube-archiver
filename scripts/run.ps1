$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv/Scripts/python.exe'
$diagnostics = $args.Count -gt 0 -and $args[0] -ceq '--release-diagnostics'
if ($diagnostics) {
    if (-not (Get-Command git -CommandType Application -ErrorAction SilentlyContinue)) {
        Write-Error 'Git is required for release ignore checks.'
        exit 1
    }
    if ($args.Count -gt 2 -or ($args.Count -eq 2 -and $args[1] -notmatch '^[A-Za-z]:[\\/]')) {
        Write-Error 'Use --release-diagnostics with an optional absolute Python executable path.'
        exit 2
    }
    if ($args.Count -eq 2) { $python = $args[1] }
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    Write-Error 'Project .venv Python is unavailable.'
    exit 1
}
$previousPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $project 'src'
    if ($diagnostics) {
        $checks = @(
            ((Join-Path $project 'tests/unit/test_p4p5_ops.py') + '::test_release_privacy')
            (Join-Path $project 'tests/integration/test_packaging.py')
            (Join-Path $project 'tests/unit/test_ignore.py')
            ((Join-Path $project 'tests/unit/test_p4p5_ops.py') + '::test_release_offline_cli')
        )
        & $python -B -P -m pytest -q -x --noconftest -c (Join-Path $project 'pyproject.toml') -p no:cacheprovider @checks
    } else {
        & $python -B -P -m nautube_archiver @args
    }
    $result = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPythonPath
}
exit $result
