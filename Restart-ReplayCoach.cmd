@echo off
chcp 65001 >nul
setlocal
title Replay Coach
cd /d "%~dp0"

if not defined APP_PORT set "APP_PORT=8765"
set "APP_URL=http://127.0.0.1:%APP_PORT%"
set "PYTHONPATH=%CD%\src"

echo.
echo === 重新启动 ReplayCoach ===
echo 应用目录：%CD%
echo 访问地址：%APP_URL%
echo.

echo 正在关闭先前的 ReplayCoach 进程…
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
  echo 错误：未找到 Python 3.11 或更新版本。
  echo 请将 REPLAY_COACH_PYTHON 指向 python.exe。
  pause
  exit /b 1
)

echo Python: %PY%
echo.
echo 正在启动服务…
echo 请保持此窗口打开。关闭窗口即可停止 ReplayCoach。
echo.

"%PY%" -u -m mtga_replay_coach app --host 127.0.0.1 --port %APP_PORT% --open-browser
echo.
echo ReplayCoach 已停止。 退出码：%ERRORLEVEL%
pause
exit /b %ERRORLEVEL%
