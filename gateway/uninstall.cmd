@echo off
setlocal
cd /d "%~dp0"
echo Removing xcapi-gateway wiring and stopping the gateway...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1"
echo.
pause
