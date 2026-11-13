@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0"
if errorlevel 1 goto folder_error
echo Gas Interferometry Control v1.0.0 - environment installer
echo.
set "PYTHONUTF8=1"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import sys,struct; assert (3,11) <= sys.version_info[:2] <= (3,13) and struct.calcsize('P') == 8" >nul 2>&1
  if not errorlevel 1 goto use_venv
)
py -3.12 -c "import struct; assert struct.calcsize('P') == 8" >nul 2>&1
if not errorlevel 1 goto use_py312
py -3.13 -c "import struct; assert struct.calcsize('P') == 8" >nul 2>&1
if not errorlevel 1 goto use_py313
py -3.11 -c "import struct; assert struct.calcsize('P') == 8" >nul 2>&1
if not errorlevel 1 goto use_py311
python -c "import sys,struct; assert (3,11) <= sys.version_info[:2] <= (3,13) and struct.calcsize('P') == 8" >nul 2>&1
if not errorlevel 1 goto use_python
echo ERROR: Install 64-bit Python 3.12 from https://www.python.org/downloads/windows/
echo Enable the Python launcher or Add python.exe to PATH, then run this file again.
set "RESULT=1"
goto done

:use_venv
".venv\Scripts\python.exe" "tools\bootstrap.py" %*
set "RESULT=%ERRORLEVEL%"
goto done
:use_py312
py -3.12 "tools\bootstrap.py" %*
set "RESULT=%ERRORLEVEL%"
goto done
:use_py313
py -3.13 "tools\bootstrap.py" %*
set "RESULT=%ERRORLEVEL%"
goto done
:use_py311
py -3.11 "tools\bootstrap.py" %*
set "RESULT=%ERRORLEVEL%"
goto done
:use_python
python "tools\bootstrap.py" %*
set "RESULT=%ERRORLEVEL%"
goto done

:done
echo.
if not "%RESULT%"=="0" echo Installation failed. See logs\install_*.log for details.
if "%RESULT%"=="0" if /i not "%~1"=="--help" if /i not "%~1"=="-h" echo Installation completed. Use run_demo.bat first, then run.bat for hardware.
popd
if not defined DUALCAM_NO_PAUSE pause
exit /b %RESULT%

:folder_error
echo ERROR: Cannot access the application directory.
if not defined DUALCAM_NO_PAUSE pause
exit /b 1
