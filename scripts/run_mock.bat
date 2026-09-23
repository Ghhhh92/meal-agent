@echo off
REM ===========================================================================
REM  meal-agent Mock API  --  start it on this machine (Windows)
REM
REM  Usage:
REM      Double-click this file,  OR  run it from any directory.
REM      Extra arguments are passed through to the server, e.g.
REM          run_mock.bat --port 9000
REM
REM  This only proves the interface works locally. To let the graders reach it,
REM  you still need a public server (see docs: A1 task). On the server, run:
REM          python api/mock_server.py --host 0.0.0.0 --port 8000
REM
REM  NOTE: messages are in English on purpose. A .bat file's Chinese text gets
REM        garbled under the default Windows console code page.
REM ===========================================================================
chcp 65001 >nul
cd /d "%~dp0.."

REM  Interpreter lookup order:
REM      1) MEAL_AGENT_PYTHON environment variable (explicit override)
REM      2) python  on PATH
REM      3) py      launcher
REM  Python is very often installed but NOT on PATH. That is the single most
REM  common way this script dies, so the failure branch must explain the fix
REM  instead of just saying "not found".
set "PY=%MEAL_AGENT_PYTHON%"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    where py >nul 2>nul && set "PY=py"
)

if not defined PY (
    echo [ERROR] No Python interpreter found.
    echo.
    echo         Python 3.11+ is required. Two ways to fix it:
    echo           1. If Python is not installed:
    echo                install from python.org and TICK "Add Python to PATH".
    echo           2. If Python IS installed but not on PATH:
    echo                set MEAL_AGENT_PYTHON=C:\path\to\python.exe
    echo                run_mock.bat
    echo.
    pause
    exit /b 1
)

"%PY%" --version >nul 2>nul
if errorlevel 1 (
    echo [ERROR] "%PY%" is not runnable. Check the path or reinstall Python 3.11+.
    pause
    exit /b 1
)

echo ==========================================================
echo   meal-agent Mock API
echo   local address : http://127.0.0.1:8000  [default; override with --port N]
echo   health check  : curl http://127.0.0.1:8000/healthz
echo   chat endpoint : POST http://127.0.0.1:8000/v1/chat/completions
echo   stop          : press Ctrl+C
echo ==========================================================
echo.

"%PY%" api\mock_server.py --host 127.0.0.1 --port 8000 %*
pause
