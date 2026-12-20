@echo off
rem Every 30 minutes: check Letterboxd RSS; retrain only when something new was logged.
cd /d "%~dp0\.."
call "%~dp0windows-python.bat" || goto :eof
%PY% -m cinema sync >> data\sync.log 2>&1
