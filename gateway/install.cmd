@echo off
setlocal
cd /d "%~dp0"
echo ============================================
echo  xcapi-gateway installer
echo  wires DSH / Codex / Magpie found on this PC
echo ============================================
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" -All
echo.
pause
