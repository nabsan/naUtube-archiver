$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
$app = Join-Path $PSScriptRoot '..\naUtube-Linka\app.py'
if (!(Test-Path -LiteralPath $python) -or !(Test-Path -LiteralPath $app)) {
    throw 'The archiver Python environment and sibling naUtube-Linka are required.'
}
Start-Process -FilePath $python -ArgumentList ('"' + $app + '" --upload') -WorkingDirectory (Split-Path -Parent $app)
