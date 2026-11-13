@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0"
if errorlevel 1 goto folder_error
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
  echo Please run install.bat first.
  set "RESULT=1"
  goto done
)
".venv\Scripts\python.exe" "app.py" %*
set "RESULT=%ERRORLEVEL%"
:done
popd
if not "%RESULT%"=="0" (
  echo Application exited with error %RESULT%. Keep this window for troubleshooting.
  if not defined DUALCAM_NO_PAUSE pause
)
exit /b %RESULT%
:folder_error
echo ERROR: Cannot access the application directory.
if not defined DUALCAM_NO_PAUSE pause
exit /b 1
