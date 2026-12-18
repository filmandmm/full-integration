@echo off
rem Every 30 minutes: check Letterboxd RSS; retrain only when something new was logged.
cd /d "%~dp0\.."
py -3 -m cinema sync >> data\sync.log 2>&1
