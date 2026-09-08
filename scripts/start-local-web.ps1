param(
  [int]$Port = 0,
  [switch]$NoOpen
)

$ErrorActionPreference = "Stop"
$pluginRoot = Split-Path -Parent $PSScriptRoot
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { $python = Get-Command py -ErrorAction SilentlyContinue }
if (-not $python) { throw "Python 3.10+ is required." }

$argsList = @((Join-Path $pluginRoot "mcp-server\local_web.py"), "--host", "127.0.0.1", "--port", $Port)
if (-not $NoOpen) { $argsList += "--open" }
& $python.Source @argsList
exit $LASTEXITCODE
