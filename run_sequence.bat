@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Install Mothership with install.bat first.
    exit /b 2
)
".venv\Scripts\python.exe" -u -m integrated.sequence %*
exit /b %errorlevel%
