@echo off
rem Stops the Cineplex bot from starting by itself when you log in to Windows.
del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Cineplex Bot (auto-start).lnk" 2>nul
if exist "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Cineplex Bot (auto-start).lnk" (echo Could not remove it.) else (echo Auto-start removed. The bot will no longer start at login.)
pause
