@echo off
setlocal
cd /d "%~dp0"

chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv\Scripts\python.exe not found.
    echo Run: python -m venv .venv
    echo Then: .venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller
    exit /b 1
)

echo ==> 版本号 +1
".venv\Scripts\python.exe" "packaging\bump_version.py"
if errorlevel 1 exit /b %ERRORLEVEL%

".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean Workbench.spec
if errorlevel 1 exit /b %ERRORLEVEL%

copy /Y ".env.example" "dist\.env.example" >nul
if not exist "dist\materials" mkdir "dist\materials"
copy /Y "materials\business.example.md" "dist\materials\business.example.md" >nul

echo.
echo [OK] Built: dist\Workbench.exe
echo [OK] Config template: dist\.env.example
echo [OK] Materials sample: dist\materials\business.example.md
echo.
echo Copy dist\Workbench.exe and its data\ folder to any Windows 10/11 machine.
echo No Python required. Edit .env.example to .env to change DB / code root.
endlocal
