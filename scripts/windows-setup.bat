@echo off
rem One-time setup on Windows. Run from the repository folder (double-click works too).
cd /d "%~dp0\.."
call "%~dp0windows-python.bat" || goto :eof
%PY% -m pip install --upgrade pip
%PY% -m pip install -e .
if not exist .env (
  echo TMDB_API_KEY=PASTE_YOUR_KEY_HERE> .env
  echo LETTERBOXD_USER=your-letterboxd-username>> .env
  echo Created .env - open it in Notepad and paste your TMDB key and Letterboxd username.
  notepad .env
)
echo.
echo Next: python -m cinema import "C:\path\to\your-letterboxd-export.zip"
echo Then: scripts\windows-full.bat
pause
