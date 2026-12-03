@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Start-WinMCPGuard.ps1"
if errorlevel 1 (
    echo.
    echo [WinMCP Guard] Startup failed. Check the error message above.
    pause
    exit /b 1
)
ping -n 2 127.0.0.1 >nul
exit /b 0
