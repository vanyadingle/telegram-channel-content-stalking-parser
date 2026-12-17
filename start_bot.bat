@echo off
title Telegram Channel Parser Bot
cd /d "%~dp0"

powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | Where-Object { $_.CommandLine -like '*bot.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1

set "PY_EXE=python"
if exist ".venv\Scripts\python.exe" set "PY_EXE=.venv\Scripts\python.exe"

"%PY_EXE%" -c "import aiogram, aiohttp, bs4" >nul 2>&1
if errorlevel 1 (
    echo Installing dependencies...
    "%PY_EXE%" -m pip install -r requirements.txt
)

chcp 65001 >nul
echo ==================================================
echo   Bot is running! Close this window to stop it.
echo ==================================================
"%PY_EXE%" -u bot.py
pause
