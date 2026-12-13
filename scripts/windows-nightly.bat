@echo off
rem Scheduled nightly: pulls new Letterboxd diary entries (RSS), fetches new films, retrains.
cd /d "%~dp0\.."
py -3 -m cinema nightly >> data\nightly.log 2>&1
