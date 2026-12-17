@echo off
REM SpeechRecognitionSystem silent launcher (Windows).
REM
REM This file is the single Windows entry point.  It invokes
REM ``launch.pyw`` via ``pythonw.exe`` (registered by the Python
REM installer to handle ``.pyw`` files) so no console window ever
REM appears -- even when started from a .lnk shortcut or a console.
REM
REM If ``pythonw.exe`` is not on PATH for some reason, the script
REM falls back to ``python.exe launch.pyw``; that path does flash a
REM console briefly but at least the app launches.
REM
REM ``launch.pyw`` is in-process (no detached subprocess, no second
REM Python startup), so this wrapper does nothing beyond invoking it.

setlocal
set "PROJECT_ROOT=%~dp0"

REM Prefer the project venv's pythonw.exe (the only interpreter with the
REM pinned working stack: numpy<2.5 + numba 0.66 + CUDA torch).  The
REM system Python often carries numpy 2.5, which breaks numba -> librosa
REM -> NeMo's parakeet preprocessor, so the model can never load.  If the
REM venv is missing, fall back to the system pythonw, then plain python.
set "PYTHONW=%PROJECT_ROOT%venv\Scripts\pythonw.exe"
if not exist "%PYTHONW%" set "PYTHONW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if not exist "%PYTHONW%" set "PYTHONW=pythonw"
where %PYTHONW% >nul 2>&1
if errorlevel 1 (
    REM pythonw is not on PATH; try plain python.
    set "PY=python"
) else (
    set "PY=%PYTHONW%"
)

REM Start the tray app detached. `start` returns immediately, so this
REM console window closes as soon as the batch ends while pythonw keeps
REM running with no console attached. Calling pythonw directly (without
REM `start`) makes the batch wait for the app to exit, which leaves a
REM terminal window open for the whole session.
start "SpeechRecognitionSystem" "%PY%" "%PROJECT_ROOT%launch.pyw" %*
endlocal