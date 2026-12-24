$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe')) {
  python -m venv .venv
  if ($LASTEXITCODE -ne 0) { throw 'Python 3.11+ is required.' }
}
& '.\.venv\Scripts\python.exe' -m pip install -r requirements.lock.txt
if ($LASTEXITCODE -ne 0) { throw 'Local dependency installation failed.' }
& '.\.venv\Scripts\python.exe' -m pip install --no-deps -e .
if ($LASTEXITCODE -ne 0) { throw 'Application installation failed.' }
if (-not (Test-Path -LiteralPath 'frontend\dist\index.html')) {
  & pnpm --dir frontend install --frozen-lockfile
  if ($LASTEXITCODE -ne 0) { throw 'Frontend dependencies failed. Node.js and pnpm are required to build.' }
  & pnpm --dir frontend build
  if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed.' }
}
Write-Host 'Setup ready. Double-click start.cmd.'
