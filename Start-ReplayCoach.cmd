@echo off
chcp 65001 >nul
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
  echo ReplayCoach 已在运行：%APP_URL%/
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
  echo 未找到 Python 3.11 或更新版本，ReplayCoach 无法启动。
  echo 已尝试：py -3.13/-3.12/-3.11/-3, python, python3.
  echo.
  echo 可选择以下任一方式：
  echo   1^) 从 https://www.python.org/downloads/ 安装 Python 3.11 或更新版本。
  echo   2^) 将 REPLAY_COACH_PYTHON 指向 Python 3.11 或更新版本的 python.exe，例如：
  echo        setx REPLAY_COACH_PYTHON "C:\path\to\python.exe"
  echo      然后打开新的终端并重新运行此脚本。
  echo.
  pause
  exit /b 1
)

echo 正在启动 ReplayCoach，地址：%APP_URL%/
echo 使用 ReplayCoach 时请保持此窗口打开。关闭窗口即可停止服务。
echo.
set "OPEN_BROWSER_ARG=--open-browser"
if defined REPLAY_COACH_NO_BROWSER set "OPEN_BROWSER_ARG="
%REPLAY_PY% -u -m mtga_replay_coach app --port %APP_PORT% %OPEN_BROWSER_ARG%

echo.
echo ReplayCoach 已停止。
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
