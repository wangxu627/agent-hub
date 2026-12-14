@echo off
cd /d "%~dp0.."
uv run python -m daemon.collector --gui %*
if %errorlevel% neq 0 pause
