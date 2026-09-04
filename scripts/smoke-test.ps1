$ErrorActionPreference = "Stop"
$PluginRoot = Split-Path -Parent $PSScriptRoot
python -m unittest discover -s (Join-Path $PluginRoot "mcp-server") -p "test_*.py"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
node --check (Join-Path $PluginRoot "mcp-server\launch.js")
Write-Host "Remote Device Agent smoke tests passed."
