@echo off
rem Qiaoshou MCP thin shell (stdio) - six tools, every capability still goes through dp.cli.
rem stdout is the protocol channel: anything else must go to stderr.
setlocal
set "DP_HOME=%~dp0"
set "PY=%DP_HOME%.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [qiaoshou-mcp] missing .venv, create it first - see README: python -m venv .venv 1>&2
  exit /b 1
)
cd /d "%DP_HOME%"
"%PY%" -X utf8 -m dp.mcp_server
exit /b %ERRORLEVEL%
