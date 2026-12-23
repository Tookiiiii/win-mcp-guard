@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Install-WinMCPGuard.ps1" %*
if errorlevel 1 (
    echo.
    echo [WinMCP Guard] Installation did not complete. Check the message above.
    pause
    exit /b 1
)
exit /b 0
