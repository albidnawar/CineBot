@echo off
rem One click: starts the Cineplex bot (watching + holding) and opens its page in your browser.
rem Close this window (or press Ctrl+C) to stop the bot. Double-click again to start it.
rem If the bot crashes or gets stuck, this window restarts it by itself (run_forever.py).
title Cineplex Bot - watching and holding
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1

where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3 from python.org and tick "Add python.exe to PATH".
  pause
  exit /b 1
)

rem First run only: install the packages the bot needs.
python -c "import requests, playwright" >nul 2>nul
if errorlevel 1 (
  echo Installing the required packages, first time only...
  python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo Could not install the packages. Check your internet connection and try again.
    pause
    exit /b 1
  )
)

rem Already running? Then just open its page; a second copy would fight over Telegram.
powershell -NoProfile -Command "try { $c = New-Object Net.Sockets.TcpClient('127.0.0.1', 8765); $c.Close(); exit 0 } catch { exit 1 }"
if not errorlevel 1 (
  echo The bot is already running. Opening its page...
  start "" http://127.0.0.1:8765
  ping -n 4 127.0.0.1 >nul
  exit /b 0
)

echo Starting the bot. Its page opens in your browser. Keep this window open while you want it running.
echo If it ever crashes or gets stuck it is restarted automatically.
echo.
python run_forever.py

echo.
echo The bot has stopped. Press any key to close this window.
pause >nul
