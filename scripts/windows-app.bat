@echo off
rem Opens the app in its own window (server + Add to Plex run inside it).
cd /d "%~dp0\.."
call "%~dp0windows-python.bat" || goto :eof
start "" /min %PY% -m cinema app
