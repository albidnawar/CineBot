@echo off
rem Starts the Cineplex bot quietly (no browser page) when you log in to Windows. Installed in your Startup folder.
rem If the bot is already running this does nothing. To stop it starting at login, run "Remove auto-start.bat".
title Cineplex Bot - auto-start
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
where python >nul 2>nul
if errorlevel 1 exit /b 1
powershell -NoProfile -Command "try { $c = New-Object Net.Sockets.TcpClient('127.0.0.1', 8765); $c.Close(); exit 0 } catch { exit 1 }"
if not errorlevel 1 exit /b 0
rem Give the network a moment to come up after login.
ping -n 21 127.0.0.1 >nul
python run_forever.py --no-browser
