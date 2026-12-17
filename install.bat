@echo off
REM VoxNote Windows installer launcher.
REM Forwards all arguments to install.ps1 in this folder.
setlocal EnableExtensions
title VoxNote Installer
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set "EXITCODE=%ERRORLEVEL%"
if not "%EXITCODE%"=="0" (
    echo.
    echo VoxNote installation failed with exit code %EXITCODE%.
    pause
)
endlocal & exit /b %EXITCODE%
