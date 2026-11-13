@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0"
if errorlevel 1 exit /b 1
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
  echo Put the update into your existing application folder, or run install.bat first.
  set "RESULT=1"
  goto done
)
".venv\Scripts\python.exe" -m dualcam.trigger_check %*
set "RESULT=%ERRORLEVEL%"
:done
echo.
echo Exit code: %RESULT%. Results: trigger_check_output
popd
if not defined DUALCAM_NO_PAUSE pause
exit /b %RESULT%
