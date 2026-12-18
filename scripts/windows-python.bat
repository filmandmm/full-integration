@echo off
rem Finds Python 3 for the other scripts: sets PY to the py launcher when it is installed and works, else to python on PATH.
rem Use it as:  call "%~dp0windows-python.bat" || goto :eof   then   %PY% -m cinema ...
rem Each candidate is run once, because "where" also finds the Microsoft Store stubs in WindowsApps, which exist but do not run Python.
set "PY="
where py >nul 2>&1 && py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
if not defined PY where python >nul 2>&1 && python -c "import sys; sys.exit(sys.version_info[0] != 3)" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo Python 3 was not found. Install it from python.org and tick "Add python.exe to PATH".
  exit /b 1
)
exit /b 0
