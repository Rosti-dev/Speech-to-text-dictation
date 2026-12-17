@echo off
title VoxNote - Download Models
cd /d "%~dp0"
echo ============================================
echo   VoxNote - Download All ASR Models
echo ============================================
echo.
venv\Scripts\python.exe scripts\download_models.py %*
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo Download failed with error code %ERRORLEVEL%
    pause
)
