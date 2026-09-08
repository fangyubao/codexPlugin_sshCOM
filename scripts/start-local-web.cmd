@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-local-web.ps1" %*
exit /b %ERRORLEVEL%
