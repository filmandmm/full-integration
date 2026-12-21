@echo off
rem Nightly retrain at 04:17 (Task Scheduler) + app server at logon (Startup folder; no admin rights needed).
rem Pass --no-pause when running it from another script or a terminal, so it never waits for a key press.
set "NOPAUSE="
if /i "%~1"=="--no-pause" set "NOPAUSE=1"
cd /d "%~dp0\.."
rem /F replaces a task of the same name, including an old one that still points at a previous checkout's folder.
schtasks /Create /F /SC DAILY /ST 04:17 /TN "\Cinema nightly retrain" /TR "\"%CD%\scripts\windows-nightly.bat\""
schtasks /Create /F /SC MINUTE /MO 30 /TN "\Cinema Letterboxd sync" /TR "\"%CD%\scripts\windows-sync.bat\""
rem Watchdog: every 5 minutes, start the app server or Plex again if either stopped. Runs hidden (no window flashes up).
schtasks /Create /F /SC MINUTE /MO 5 /TN "\Cinema watchdog" /TR "wscript.exe //B //Nologo \"%CD%\scripts\windows-hidden.vbs\" windows-watchdog.bat"
rem Also on battery or UPS power, catch up after a missed run, give up on a stuck pass, and start programs at normal priority.
powershell -NoProfile -Command "$t=Get-ScheduledTask -TaskName 'Cinema watchdog'; $s=$t.Settings; $s.DisallowStartIfOnBatteries=$false; $s.StopIfGoingOnBatteries=$false; $s.StartWhenAvailable=$true; $s.ExecutionTimeLimit='PT15M'; $s.Priority=5; Set-ScheduledTask -TaskName 'Cinema watchdog' -Settings $s | Out-Null"
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
> "%STARTUP%\Cinema app server.bat" echo @if exist "%CD%\scripts\windows-serve.bat" ^(start "Cinema app server" /min "%CD%\scripts\windows-serve.bat"^) else ^(echo The Cinema app is no longer in "%CD%". Run scripts\windows-schedule.bat from its new folder. ^& pause^)
echo App server will start (minimised) each time you log in: "%STARTUP%\Cinema app server.bat"
echo Done. Task Scheduler now has "\Cinema nightly retrain" (04:17 daily) and "\Cinema Letterboxd sync" (every 30 minutes),
echo both running from %CD%\scripts.
echo "\Cinema watchdog" checks every 5 minutes that the app server and Plex are running, and starts them if not.
if not defined NOPAUSE pause
