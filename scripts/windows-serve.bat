@echo off
rem Serves the app at http://127.0.0.1:8765 (leave this window open, or run it at logon).
cd /d "%~dp0\.."
call "%~dp0windows-python.bat" || goto :eof
%PY% -m cinema serve --host 127.0.0.1 --port 8765
