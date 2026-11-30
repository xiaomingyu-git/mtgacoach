@echo off
setlocal
title Replay Coach
cd /d "%~dp0"

if not defined APP_PORT set "APP_PORT=8765"
set "APP_URL=http://127.0.0.1:%APP_PORT%"
set "PYTHONPATH=%CD%\src"

echo.
echo === Replay Coach restart ===
echo App folder: %CD%
echo URL:        %APP_URL%
echo.

echo Closing previous Replay Coach window(s)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Stop-ReplayCoach.ps1" -Port %APP_PORT%

set "PY="
if defined REPLAY_COACH_PYTHON if exist "%REPLAY_COACH_PYTHON%" set "PY=%REPLAY_COACH_PYTHON%"
if not defined PY if exist "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" set "PY=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)

if not defined PY (
  echo ERROR: No Python 3.11+ found.
  echo Set REPLAY_COACH_PYTHON to your python.exe
  pause
  exit /b 1
)

echo Python: %PY%
echo.
echo Starting server...
echo Keep this window open. Close it to stop Replay Coach.
echo.

"%PY%" -u -m mtga_replay_coach app --host 127.0.0.1 --port %APP_PORT% --open-browser
echo.
echo Replay Coach stopped. Exit code: %ERRORLEVEL%
pause
exit /b %ERRORLEVEL%
