@echo off
rem Serves the app at http://127.0.0.1:8765 (leave this window open, or run it at logon).
cd /d "%~dp0\.."
py -3 -m cinema serve --port 8765
