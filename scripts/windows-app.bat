@echo off
rem Opens the app in its own window (server + Add to Plex run inside it).
cd /d "%~dp0\.."
start "" /min py -3 -m cinema app
