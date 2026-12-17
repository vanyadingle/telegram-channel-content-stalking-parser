@echo off
chcp 65001 >nul
title Telegram Channel Parser Bot
cd /d "%~dp0"

powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | Where-Object { $_.CommandLine -like '*bot.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1

set "PY_EXE=python"
if exist ".venv\Scripts\python.exe" (
    set "PY_EXE=.venv\Scripts\python.exe"
)

"%PY_EXE%" -c "import aiogram, aiohttp, bs4" >nul 2>&1
if errorlevel 1 (
    echo Устанавливаю необходимые библиотеки...
    "%PY_EXE%" -m pip install -r requirements.txt
)

echo ==================================================
echo   Бот запущен!
echo   Не закрывайте это окно, пока пользуетесь ботом.
echo ==================================================
"%PY_EXE%" bot.py
pause
