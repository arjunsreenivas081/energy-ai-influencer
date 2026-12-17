@echo off
rem Runs the whole daily pipeline. Double-click it, or let Windows Task Scheduler call it (see schedule_daily.bat).
cd /d "%~dp0"
if not exist output mkdir output
echo ===== %date% %time% =====>> output\scheduler.log
".venv\Scripts\python.exe" -m energy_reel run
set "CODE=%errorlevel%"
echo exit code %CODE%>> output\scheduler.log
rem Window stays open only when you started it by hand (the scheduler passes the word "auto").
if /i not "%~1"=="auto" pause
exit /b %CODE%
