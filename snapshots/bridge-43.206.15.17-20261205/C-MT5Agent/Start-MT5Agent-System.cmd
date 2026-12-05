@echo off
setlocal EnableExtensions DisableDelayedExpansion

set "AGENT_ROOT=C:\MT5Agent"
set "AGENT_PYTHON=%AGENT_ROOT%\venv\Scripts\python.exe"
set "AGENT_MAIN=%AGENT_ROOT%\main_v3.py"
set "AGENT_CONFIG=%AGENT_ROOT%\config.json"
set "AGENT_LOG_DIR=%AGENT_ROOT%\logs"
set "AGENT_WRAPPER_LOG=%AGENT_LOG_DIR%\system-startup.log"
set "AGENT_STATE=%AGENT_LOG_DIR%\system-startup-state.txt"

if not exist "%AGENT_LOG_DIR%" mkdir "%AGENT_LOG_DIR%" 2>nul
>"%AGENT_STATE%.tmp" (
  echo phase=preflight
  echo local_time=%DATE% %TIME%
  echo task_user=%USERNAME%
)
move /y "%AGENT_STATE%.tmp" "%AGENT_STATE%" >nul
>>"%AGENT_WRAPPER_LOG%" echo [%DATE% %TIME%] phase=preflight user=%USERNAME%

if not exist "%AGENT_PYTHON%" exit /b 20
if not exist "%AGENT_MAIN%" exit /b 21
if not exist "%AGENT_CONFIG%" exit /b 22
cd /d "%AGENT_ROOT%" || exit /b 23

set "PYTHONUNBUFFERED=1"
set "PYTHONUTF8=1"
>"%AGENT_STATE%.tmp" (
  echo phase=python_launch
  echo local_time=%DATE% %TIME%
  echo task_user=%USERNAME%
)
move /y "%AGENT_STATE%.tmp" "%AGENT_STATE%" >nul
>>"%AGENT_WRAPPER_LOG%" echo [%DATE% %TIME%] phase=python_launch

"%AGENT_PYTHON%" -u "%AGENT_MAIN%" 1>>"%AGENT_LOG_DIR%\agent-stdout.log" 2>>"%AGENT_LOG_DIR%\agent-stderr.log"
set "AGENT_RC=%ERRORLEVEL%"
>"%AGENT_STATE%.tmp" (
  echo phase=python_exit
  echo local_time=%DATE% %TIME%
  echo exit_code=%AGENT_RC%
)
move /y "%AGENT_STATE%.tmp" "%AGENT_STATE%" >nul
>>"%AGENT_WRAPPER_LOG%" echo [%DATE% %TIME%] phase=python_exit exit_code=%AGENT_RC%
exit /b %AGENT_RC%
