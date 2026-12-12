@echo off
rem Double-click to remove lockin (your settings and history are kept).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1" %*
echo.
pause
