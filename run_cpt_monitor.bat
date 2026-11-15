@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0"
if errorlevel 1 exit /b 1
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Please run install.bat first.
  pause
  popd
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "%~dp0cpt_monitor.py" %*
popd

