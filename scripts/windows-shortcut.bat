@echo off
rem Puts a "Cinematic Intelligence" shortcut on your Desktop and in the Start menu.
cd /d "%~dp0\.."
set "TARGET=%CD%\scripts\windows-app.bat"
set "ICON=%CD%\web\icon.ico"
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell); foreach($d in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))){ $l=$s.CreateShortcut((Join-Path $d 'Cinematic Intelligence.lnk')); $l.TargetPath=$env:TARGET; $l.WorkingDirectory=(Split-Path $env:TARGET); $l.WindowStyle=7; if(Test-Path $env:ICON){$l.IconLocation=$env:ICON}; $l.Save() }"
echo Shortcut added to your Desktop and Start menu.
pause
