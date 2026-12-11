@echo off
setlocal
for %%I in ("%~dp0..") do set "REPO_ROOT=%%~fI"
set "VENV_PATH=%REPO_ROOT%\.venv"
set "PYTHON_EXE=%VENV_PATH%\Scripts\python.exe"
set "RECREATE_VENV=0"
set "SKIP_INSTALL=0"
set "SERVICE_ARGS="

if exist "%REPO_ROOT%\.env.example" if not exist "%REPO_ROOT%\.env" (
    echo Creating .env from .env.example...
    copy /Y "%REPO_ROOT%\.env.example" "%REPO_ROOT%\.env" >nul
)

for %%A in (%*) do (
    if /I "%%~A"=="--recreate-venv" set "RECREATE_VENV=1"
    if /I "%%~A"=="--skip-install" set "SKIP_INSTALL=1"
)

for %%A in (%*) do (
    if /I not "%%~A"=="--recreate-venv" if /I not "%%~A"=="--skip-install" call set "SERVICE_ARGS=%%SERVICE_ARGS%% %%~A"
)

if defined CAPSTONE_PYTHON set "RECREATE_VENV=1"
if not exist "%PYTHON_EXE%" set "RECREATE_VENV=1"

if "%RECREATE_VENV%"=="1" (
    echo Creating .venv...
    if exist "%VENV_PATH%" rmdir /s /q "%VENV_PATH%"
    if defined CAPSTONE_PYTHON (
        "%CAPSTONE_PYTHON%" -m venv "%VENV_PATH%"
    ) else (
        py -3.11 -m venv "%VENV_PATH%" || py -3 -m venv "%VENV_PATH%" || python -m venv "%VENV_PATH%"
    )
)

if not exist "%PYTHON_EXE%" (
    echo ERROR: Failed to create .venv or find its Python executable.
    exit /b 1
)

if "%SKIP_INSTALL%"=="0" (
    echo Installing/updating project dependencies...
    "%PYTHON_EXE%" -m pip install --upgrade pip
    if errorlevel 1 exit /b 1
    pushd "%REPO_ROOT%"
    "%PYTHON_EXE%" -m pip install -e ".[dev]"
    set "PIP_EXIT=%ERRORLEVEL%"
    popd
)

if defined PIP_EXIT if not "%PIP_EXIT%"=="0" exit /b %PIP_EXIT%

if defined PYTHONPATH (
    set "PYTHONPATH=%REPO_ROOT%\src;%PYTHONPATH%"
) else (
    set "PYTHONPATH=%REPO_ROOT%\src"
)

echo Starting services...
"%PYTHON_EXE%" -m coding_agent.core.service_manager start %SERVICE_ARGS%
exit /b %ERRORLEVEL%
