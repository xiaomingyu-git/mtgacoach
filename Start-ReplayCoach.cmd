@echo off
setlocal enabledelayedexpansion
title Replay Coach

cd /d "%~dp0"
if not defined APP_PORT set "APP_PORT=8765"
set "APP_URL=http://127.0.0.1:%APP_PORT%"
set "PYTHONPATH=%CD%\src;%PYTHONPATH%"

rem Force-restart path used after code edits: free the port and always start a new server.
if defined REPLAY_COACH_RESTART goto free_port_and_start

rem If Replay Coach is already running and current, just open it.
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $runtime = Invoke-RestMethod -Uri '%APP_URL%/api/runtime' -TimeoutSec 2; if ($runtime.app -eq 'mtga_replay_coach' -and -not $runtime.source_stale -and -not $runtime.package_stale) { exit 0 }; exit 1 } catch { exit 1 }" >nul 2>nul
if not errorlevel 1 (
  echo Replay Coach is already running at %APP_URL%/
  if not defined REPLAY_COACH_NO_BROWSER start "" "%APP_URL%/"
  exit /b 0
)

rem Stale or broken listener: free the port, then start fresh.
goto free_port_and_start

:free_port_and_start
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Stop-ReplayCoach.ps1" -Port %APP_PORT% >nul 2>nul

set "REPLAY_PY="

rem 1) Explicit override wins (REPLAY_COACH_PYTHON may be a path with spaces).
if defined REPLAY_COACH_PYTHON (
  call :pick_path "%REPLAY_COACH_PYTHON%"
)

rem 2) This machine often has Codex's bundled Python even when py/python are not on PATH.
if not defined REPLAY_PY if exist "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" (
  call :pick_path "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
)

rem 3) Probe common interpreters; keep the first that is 3.11 or newer.
for %%C in ("py -3.13" "py -3.12" "py -3.11" "py -3" "python" "python3") do (
  if not defined REPLAY_PY call :pick "%%~C"
)

if not defined REPLAY_PY (
  echo.
  echo Replay Coach needs Python 3.11 or newer, but none was found.
  echo Tried: py -3.13/-3.12/-3.11/-3, python, python3.
  echo.
  echo To fix, either:
  echo   1^) Install Python 3.11+ from https://www.python.org/downloads/, or
  echo   2^) Point REPLAY_COACH_PYTHON at a 3.11+ python.exe, for example:
  echo        setx REPLAY_COACH_PYTHON "C:\path\to\python.exe"
  echo      then open a new terminal and run this script again.
  echo.
  pause
  exit /b 1
)

echo Starting Replay Coach at %APP_URL%/
echo Keep this window open while using the app. Close it to stop Replay Coach.
echo.
set "OPEN_BROWSER_ARG=--open-browser"
if defined REPLAY_COACH_NO_BROWSER set "OPEN_BROWSER_ARG="
%REPLAY_PY% -u -m mtga_replay_coach app --port %APP_PORT% %OPEN_BROWSER_ARG%

echo.
echo Replay Coach stopped.
pause
exit /b %ERRORLEVEL%

:pick_path
"%~1" -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)" >nul 2>nul
if not errorlevel 1 set "REPLAY_PY="%~1""
exit /b 0

:pick
rem %~1 is a candidate command such as "py -3.12" or "python".
%~1 -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)" >nul 2>nul
if not errorlevel 1 set "REPLAY_PY=%~1"
exit /b 0
