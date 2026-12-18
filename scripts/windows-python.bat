@echo off
rem Finds Python 3 for the other scripts: sets PY to the py launcher when it is installed, else to python on PATH.
rem Use it as:  call "%~dp0windows-python.bat" || goto :eof   then   %PY% -m cinema ...
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo Python 3 was not found. Install it from python.org and tick "Add python.exe to PATH".
  exit /b 1
)
exit /b 0
