@echo off
rem Every 5 minutes (Task Scheduler): start the app server or Plex again if either has stopped. Log: data\watchdog.log
cd /d "%~dp0\.."
call "%~dp0windows-python.bat" || exit /b 1
%PY% scripts\watchdog.py %*
