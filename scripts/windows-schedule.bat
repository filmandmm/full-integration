@echo off
rem Nightly retrain at 04:17 (Task Scheduler) + app server at logon (Startup folder; no admin rights needed).
cd /d "%~dp0\.."
schtasks /Create /F /SC DAILY /ST 04:17 /TN "Cinema nightly retrain" /TR "\"%CD%\scripts\windows-nightly.bat\""
schtasks /Create /F /SC MINUTE /MO 30 /TN "Cinema Letterboxd sync" /TR "\"%CD%\scripts\windows-sync.bat\""
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
> "%STARTUP%\Cinema app server.bat" echo @start "Cinema app server" /min "%CD%\scripts\windows-serve.bat"
echo App server will start (minimised) each time you log in: "%STARTUP%\Cinema app server.bat"
echo Done. The nightly task is in Task Scheduler as "Cinema nightly retrain".
pause
