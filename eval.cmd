@echo off
setlocal
cd /d "%~dp0"

rem Force UTF-8 output on Chinese Windows (console defaults to GBK).
chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv\Scripts\python.exe not found.
    echo Run: python -m venv .venv
    echo Then: .venv\Scripts\python.exe -m pip install -r requirements.txt
    exit /b 1
)

".venv\Scripts\python.exe" -m agent_shell.harness %*
exit /b %ERRORLEVEL%
