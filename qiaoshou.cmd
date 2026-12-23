@echo off
rem Qiaoshou launcher (ascii-only build)
setlocal
set "DP_HOME=%~dp0"
set "PY=%DP_HOME%.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [qiaoshou] missing venv, run setup.cmd first
  exit /b 1
)
"%PY%" -X utf8 "%DP_HOME%dp\cli.py" %*
exit /b %ERRORLEVEL%
