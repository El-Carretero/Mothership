@echo off
setlocal DisableDelayedExpansion
call "%~dp0run.bat" --demo %*
exit /b %ERRORLEVEL%
