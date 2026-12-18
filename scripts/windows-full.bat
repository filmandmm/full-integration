@echo off
rem First run (and roughly monthly): metadata, validation, training. Takes 30-90 minutes the first time.
cd /d "%~dp0\.."
py -3 -m cinema doctor || goto :end
py -3 -m cinema full || goto :end
py -3 -m cinema report
:end
pause
