@echo off
setlocal EnableExtensions

chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "ROOT_DIR=%~dp0.."
pushd "%ROOT_DIR%" >nul

if "%AGENTHUB_HOST%"=="" set "AGENTHUB_HOST=0.0.0.0"
if "%AGENTHUB_PORT%"=="" set "AGENTHUB_PORT=8765"

set "PY_EXE="
if exist ".venv\Scripts\python.exe" set "PY_EXE=.venv\Scripts\python.exe"
if not "%PY_EXE%"=="" goto :check_deps

where uv >nul 2>&1
if errorlevel 1 goto :find_python
uv run python scripts\_win_runner.py
set "EXIT_CODE=%ERRORLEVEL%"
popd >nul
endlocal & exit /b %EXIT_CODE%

:find_python
for %%P in (python py python3) do (
    if "%PY_EXE%"=="" (
        where %%P >nul 2>&1
        if not errorlevel 1 (
            for /f "usebackq delims=" %%I in (`call %%P -c "import sys; print(sys.executable)" 2^>nul`) do set "PY_EXE=%%I"
        )
    )
)

if "%PY_EXE%"=="" (
    echo [AgentHub] Error: Python 3 not found. Run 'uv sync' first.
    popd >nul
    exit /b 1
)

:check_deps
"%PY_EXE%" -c "import aiohttp, yaml" >nul 2>&1
if errorlevel 1 (
    echo [AgentHub] Error: Required packages aiohttp and pyyaml are not installed in "%PY_EXE%".
    echo Run: uv sync
    popd >nul
    exit /b 1
)

"%PY_EXE%" scripts\_win_runner.py
set "EXIT_CODE=%ERRORLEVEL%"

popd >nul
endlocal & exit /b %EXIT_CODE%
