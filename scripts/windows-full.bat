@echo off
rem First run (and roughly monthly): metadata, validation, training. Takes 30-90 minutes the first time.
cd /d "%~dp0\.."
call "%~dp0windows-python.bat" || goto :eof
%PY% -m cinema doctor || goto :end
%PY% -m cinema full || goto :end
%PY% -m cinema report
:end
pause
