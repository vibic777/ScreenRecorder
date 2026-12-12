@echo off
setlocal
cd /d "%~dp0.."
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\clean_artifacts.ps1 %*
set "result=%ERRORLEVEL%"
endlocal & exit /b %result%
