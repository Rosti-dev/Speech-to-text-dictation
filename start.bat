@echo off
REM VoxNote silent launcher (Windows).
REM
REM This file is the single Windows entry point.  It invokes
REM ``launch.pyw`` via ``pythonw.exe`` (registered by the Python
REM installer to handle ``.pyw`` files) so no console window ever
REM appears -- even when started from a .lnk shortcut or a console.
REM
REM If ``pythonw.exe`` cannot be found the script falls back to
REM ``python.exe launch.pyw``; that path does flash a console briefly
REM but at least the app launches.
REM
REM ``launch.pyw`` is in-process (no detached subprocess, no second
REM Python startup), so this wrapper does nothing beyond invoking it.

setlocal EnableExtensions
title VoxNote
set "PROJECT_ROOT=%~dp0"

REM Prefer the project venv's pythonw.exe (the only interpreter with the
REM pinned working stack: numpy<2.5 + numba 0.66 + CUDA torch).  The
REM system Python often carries numpy 2.5, which breaks numba -> librosa
REM -> NeMo's parakeet preprocessor, so the model can never load.  If the
REM venv is missing, fall back to a per-user Python install, then PATH.
set "PY="
set "PYTHONW=%PROJECT_ROOT%venv\Scripts\pythonw.exe"
if exist "%PYTHONW%" set "PY=%PYTHONW%"
if not defined PY set "PYTHONW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if not defined PY if exist "%PYTHONW%" set "PY=%PYTHONW%"
if not defined PY set "PYTHONW=%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
if not defined PY if exist "%PYTHONW%" set "PY=%PYTHONW%"
if not defined PY set "PYTHONW=%LOCALAPPDATA%\Programs\Python\Python310\pythonw.exe"
if not defined PY if exist "%PYTHONW%" set "PY=%PYTHONW%"
if not defined PY (
    for %%I in (pythonw.exe) do if not "%%~$PATH:I"=="" set "PY=%%~$PATH:I"
)
if not defined PY (
    for %%I in (python.exe) do if not "%%~$PATH:I"=="" set "PY=%%~$PATH:I"
)
if not defined PY (
    echo [VoxNote] No Python interpreter was found.
    echo Run install.bat ^(or install.ps1^) first to set up VoxNote.
    endlocal
    exit /b 1
)

REM Start VoxNote detached. `start` returns immediately, so this console
REM window closes as soon as the batch ends while pythonw keeps running
REM with no console attached.  Calling pythonw directly (without `start`)
REM makes the batch wait for the app to exit, which leaves a terminal
REM window open for the whole session.
start "" "%PY%" "%PROJECT_ROOT%launch.pyw" %*
endlocal