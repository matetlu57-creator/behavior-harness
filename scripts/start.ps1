param([switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Run setup.cmd first to create the local environment.' }
if ($NoBrowser) {
  & $pythonPath (Join-Path $PSScriptRoot 'manage.py') start --no-browser
} else {
  & $pythonPath (Join-Path $PSScriptRoot 'manage.py') start
}
exit $LASTEXITCODE
