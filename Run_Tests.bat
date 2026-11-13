@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0"
if errorlevel 1 exit /b 1
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
  echo Run install.bat first.
  popd
  exit /b 1
)
".venv\Scripts\python.exe" run_tests.py %*
set "RESULT=%ERRORLEVEL%"
popd
pause
exit /b %RESULT%
