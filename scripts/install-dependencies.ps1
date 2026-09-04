param(
  [switch]$Upgrade
)

$ErrorActionPreference = "Stop"
$PluginRoot = Split-Path -Parent $PSScriptRoot
$Requirements = Join-Path $PluginRoot "mcp-server\requirements.txt"
$Args = @("-m", "pip", "install")
if ($Upgrade) { $Args += "--upgrade" }
$Args += @("-r", $Requirements)
& python @Args
if ($LASTEXITCODE -ne 0) { throw "Python dependency installation failed with exit code $LASTEXITCODE" }
Write-Host "Remote Device Agent dependencies are ready."
