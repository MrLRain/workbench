@echo off
setlocal
cd /d "%~dp0"

rem Force UTF-8 mode on Chinese Windows. LangGraph reads .env and its own
rem JSON assets with the system locale, which is GBK by default.
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist ".venv\Scripts\langgraph.exe" (
    echo [ERROR] .venv\Scripts\langgraph.exe not found.
    echo Run: python -m venv .venv
    echo Then: .venv\Scripts\python.exe -m pip install -r requirements.txt
    exit /b 1
)

".venv\Scripts\langgraph.exe" dev %*
