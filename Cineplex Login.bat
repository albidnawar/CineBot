@echo off
rem One click: log in to Star Cineplex again so the bot can hold seats for you.
rem Use this when the bot says your login stopped working, then start the bot again.
title Cineplex Bot - log in
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1

where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3 from python.org and tick "Add python.exe to PATH".
  pause
  exit /b 1
)

powershell -NoProfile -Command "try { $c = New-Object Net.Sockets.TcpClient('127.0.0.1', 8765); $c.Close(); exit 0 } catch { exit 1 }"
if not errorlevel 1 (
  echo NOTE: the bot is running. After you log in here, close the bot window and start it again,
  echo because it only reads the saved login when it starts.
  echo.
)

python hold.py login-chrome

echo.
echo Done. If it said "Logged in", start the bot with "Start Cineplex Bot".
pause
