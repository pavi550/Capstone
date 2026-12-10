[CmdletBinding()]
param(
    [string]$Service = "application",
    [string]$Level = "",
    [string]$Jira = "",
    [string]$RunId = "",
    [string]$Phase = "",
    [string]$Search = "",
    [int]$Lines = 100,
    [switch]$Follow
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = "python"
}

$env:PYTHONPATH = if ($env:PYTHONPATH) { "$RepoRoot\src;$env:PYTHONPATH" } else { "$RepoRoot\src" }
$ArgsList = @("-m", "coding_agent.core.service_manager", "logs", "--service", $Service, "--lines", "$Lines")
if ($Level) { $ArgsList += @("--level", $Level) }
if ($Jira) { $ArgsList += @("--jira", $Jira) }
if ($RunId) { $ArgsList += @("--run-id", $RunId) }
if ($Phase) { $ArgsList += @("--phase", $Phase) }
if ($Search) { $ArgsList += @("--search", $Search) }
if ($Follow) { $ArgsList += "--follow" }

& $PythonExe @ArgsList
exit $LASTEXITCODE
