@echo off
rem Nightly retrain at 04:17 (Task Scheduler) + app server at logon (Startup folder; no admin rights needed).
rem Pass --no-pause when running it from another script or a terminal, so it never waits for a key press.
set "NOPAUSE="
if /i "%~1"=="--no-pause" set "NOPAUSE=1"
cd /d "%~dp0\.."
rem /F replaces a task of the same name, including an old one that still points at a previous checkout's folder.
schtasks /Create /F /SC DAILY /ST 04:17 /TN "\Cinema nightly retrain" /TR "\"%CD%\scripts\windows-nightly.bat\""
schtasks /Create /F /SC MINUTE /MO 30 /TN "\Cinema Letterboxd sync" /TR "\"%CD%\scripts\windows-sync.bat\""
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
> "%STARTUP%\Cinema app server.bat" echo @start "Cinema app server" /min "%CD%\scripts\windows-serve.bat"
echo App server will start (minimised) each time you log in: "%STARTUP%\Cinema app server.bat"
echo Done. Task Scheduler now has "\Cinema nightly retrain" (04:17 daily) and "\Cinema Letterboxd sync" (every 30 minutes),
echo both running from %CD%\scripts.
if not defined NOPAUSE pause
