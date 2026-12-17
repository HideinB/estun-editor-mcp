# estun-editor-mcp setup: install Python deps and run the offline self-check. No system changes.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host '== 1. Python' -ForegroundColor Yellow
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { throw 'python not found; install Python 3.10+ or use the .venv Python directly' }
& python -c "import sys; assert sys.version_info >= (3,10), sys.version; print(sys.version)"
if ($LASTEXITCODE) { throw 'Python 3.10+ required' }
Write-Host '== 2. pip install' -ForegroundColor Yellow
& python -m pip install -r (Join-Path $here 'requirements.txt')
if ($LASTEXITCODE) { throw 'pip install failed' }
Write-Host '== 3. self-check' -ForegroundColor Yellow
& python -X utf8 (Join-Path $here 'tests\offline_check.py')
if ($LASTEXITCODE) { throw 'self-check failed' }
Write-Host '== Done. Register server\estun_editor_mcp.py in your MCP client (see README.md).' -ForegroundColor Green
