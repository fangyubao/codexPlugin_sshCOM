$ErrorActionPreference = "Stop"
$PluginRoot = Split-Path -Parent $PSScriptRoot
python -m unittest discover -s (Join-Path $PluginRoot "mcp-server") -p "test_*.py"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
python -m unittest discover -s (Join-Path $PluginRoot "integration") -p "test_*.py" -t $PluginRoot
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
node --check (Join-Path $PluginRoot "mcp-server\launch.js")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if (Test-Path -LiteralPath (Join-Path $PluginRoot "ui\node_modules\rollup")) {
    node (Join-Path $PluginRoot "ui\build.mjs") --check
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
Write-Host "Remote Device Agent smoke tests passed."
