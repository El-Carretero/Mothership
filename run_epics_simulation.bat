@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Create the project Python environment first. See docs\EPICS_SIMULATION_KO.md.
  exit /b 1
)
if not exist "control_ui\dist\index.html" (
  echo Build the UI first: cd control_ui ^&^& npm ci ^&^& npm run build
  exit /b 1
)
".venv\Scripts\python.exe" -m epics_server --simulate --data-dir simulation-data
