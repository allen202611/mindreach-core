@echo off
rem 一次性环境安装：建 venv 并装依赖（numpy / pillow / pywin32 / comtypes）
setlocal
set "DP_HOME=%~dp0"
where python >nul 2>&1 || (echo [qiaoshou] 找不到 python & exit /b 1)
if not exist "%DP_HOME%.venv" python -m venv "%DP_HOME%.venv"
"%DP_HOME%.venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q numpy pillow pywin32 comtypes
"%DP_HOME%.venv\Scripts\python.exe" -c "import numpy,PIL,win32gui,comtypes;print('[qiaoshou] 依赖就绪')"
exit /b %ERRORLEVEL%

