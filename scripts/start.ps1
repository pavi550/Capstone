[CmdletBinding()]
param(
    [switch]$DebugMode,
    [switch]$Reload,
    [switch]$SkipInstall,
    [switch]$RecreateVenv,
    [double]$Timeout = 45,
    [string]$Python
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvExample = Join-Path $RepoRoot ".env.example"
$EnvFile = Join-Path $RepoRoot ".env"
if ((Test-Path $EnvExample) -and -not (Test-Path $EnvFile)) {
    Write-Host "Creating .env from .env.example..." -ForegroundColor Cyan
    Copy-Item $EnvExample $EnvFile
}

$VenvPath = Join-Path $RepoRoot ".venv"
$PythonExe = Join-Path $VenvPath "Scripts\python.exe"

if ([string]::IsNullOrWhiteSpace($Python)) {
    $Python = $env:CAPSTONE_PYTHON
}

function Resolve-BasePython {
    param([string]$RequestedPython)

    if (-not [string]::IsNullOrWhiteSpace($RequestedPython)) {
        $Command = Get-Command $RequestedPython -ErrorAction SilentlyContinue
        if (-not $Command) { throw "Python executable '$RequestedPython' was not found." }
        return (Resolve-Path $Command.Source).Path
    }

    $Launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($Launcher) {
        foreach ($Selector in @("-3.11", "-3")) {
            $Resolved = & py $Selector -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($Resolved)) {
                return $Resolved.Trim()
            }
        }
    }

    $Command = Get-Command python -ErrorAction Stop
    $Resolved = & $Command.Source -c "import sys; print(sys.executable)"
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($Resolved)) {
        throw "Unable to resolve a Python interpreter."
    }
    return $Resolved.Trim()
}

$BasePython = Resolve-BasePython -RequestedPython $Python
$NeedsRecreate = $RecreateVenv -or -not (Test-Path $PythonExe)
$PyvenvCfg = Join-Path $VenvPath "pyvenv.cfg"

if (-not [string]::IsNullOrWhiteSpace($Python) -and (Test-Path $PyvenvCfg)) {
    $ExecutableLine = Get-Content $PyvenvCfg | Where-Object { $_ -match '^executable\s*=\s*(.+)$' } | Select-Object -First 1
    if ($ExecutableLine -match '^executable\s*=\s*(.+)$') {
        $Recorded = $Matches[1].Trim()
        $RecordedResolved = if (Test-Path $Recorded) { (Resolve-Path $Recorded).Path } else { $Recorded }
        $BaseResolved = (Resolve-Path $BasePython).Path
        if (-not [string]::Equals($RecordedResolved, $BaseResolved, [System.StringComparison]::OrdinalIgnoreCase)) {
            $NeedsRecreate = $true
        }
    }
}

if (Test-Path $PyvenvCfg) {
    $RecordedLine = Get-Content $PyvenvCfg | Where-Object { $_ -match '^executable\s*=\s*(.+)$' } | Select-Object -First 1
    if ($RecordedLine -match '^executable\s*=\s*(.+)$') {
        $Recorded = $Matches[1].Trim()
        if (-not (Test-Path $Recorded)) { $NeedsRecreate = $true }
    }
}

if ($NeedsRecreate) {
    Write-Host "Creating .venv with $BasePython..." -ForegroundColor Cyan
    if (Test-Path $VenvPath) { Remove-Item $VenvPath -Recurse -Force }
    & $BasePython -m venv $VenvPath
    if ($LASTEXITCODE -ne 0) { throw "Failed to create the virtual environment." }
}

if (-not $SkipInstall) {
    Write-Host "Installing/updating project dependencies..." -ForegroundColor Cyan
    & $PythonExe -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) { throw "Failed to upgrade pip." }
    Push-Location $RepoRoot
    try {
        & $PythonExe -m pip install -e ".[dev]"
        if ($LASTEXITCODE -ne 0) { throw "Package installation failed." }
    } finally {
        Pop-Location
    }
}

$env:PYTHONPATH = if ($env:PYTHONPATH) { "$RepoRoot\src;$env:PYTHONPATH" } else { "$RepoRoot\src" }
$ArgsList = @("-m", "coding_agent.core.service_manager", "start", "--timeout", "$Timeout")
if ($DebugMode) { $ArgsList += "--debug" }
if ($Reload) { $ArgsList += "--reload" }

Write-Host "Starting services..." -ForegroundColor Green
& $PythonExe @ArgsList
exit $LASTEXITCODE
