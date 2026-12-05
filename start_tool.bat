@echo off
title Download Short Film V18+ (Console Debug)
cd /d "%~dp0"
echo ========================================================
echo       DOWNLOAD SHORT FILM V18+ (CONSOLE RUNNER)
echo ========================================================
echo.
echo Terminating stale processes...
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8000" ^| findstr "LISTENING"') do (
    taskkill /F /PID %%a >nul 2>&1
)
taskkill /F /IM mihomo.exe /T >nul 2>&1
taskkill /F /IM flaresolverr.exe /T >nul 2>&1
echo.

set "PY_EXE=python"
if exist "%~dp0python311\python.exe" (
    set "PY_EXE=%~dp0python311\python.exe"
)

echo Starting backend server...
echo Browser UI: http://127.0.0.1:8000/
echo Keep this window open while using the application.
echo.

start "" "http://127.0.0.1:8000/"

"%PY_EXE%" run.py

echo.
echo Backend server process ended.
pause
