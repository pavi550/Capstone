[CmdletBinding()]
param(
    [switch]$DebugMode,
    [switch]$Reload,
    [switch]$Force,
    [double]$Timeout = 45
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = "python"
}

$env:PYTHONPATH = if ($env:PYTHONPATH) { "$RepoRoot\src;$env:PYTHONPATH" } else { "$RepoRoot\src" }
$ArgsList = @("-m", "coding_agent.core.service_manager", "restart", "--timeout", "$Timeout")
if ($DebugMode) { $ArgsList += "--debug" }
if ($Reload) { $ArgsList += "--reload" }
if ($Force) { $ArgsList += "--force" }

& $PythonExe @ArgsList
exit $LASTEXITCODE
