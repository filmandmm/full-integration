@echo off
rem One-time setup on Windows. Run from the repository folder (double-click works too).
cd /d "%~dp0\.."
py -3 -m pip install --upgrade pip
py -3 -m pip install -e .
if not exist .env (
  echo TMDB_API_KEY=PASTE_YOUR_KEY_HERE> .env
  echo LETTERBOXD_USER=mmaandfilm>> .env
  echo Created .env - open it in Notepad and paste your TMDB key.
  notepad .env
)
echo.
echo Next: python -m cinema import "C:\path\to\your-letterboxd-export.zip"
echo Then: scripts\windows-full.bat
pause
