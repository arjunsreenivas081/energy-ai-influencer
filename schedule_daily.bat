@echo off
setlocal
cd /d "%~dp0"
set "TIME_OF_DAY=%~1"
if "%TIME_OF_DAY%"=="" set "TIME_OF_DAY=08:00"
schtasks /Create /SC DAILY /ST %TIME_OF_DAY% /TN "EnergyReelDaily" /TR "\"%~dp0run_daily.bat\" auto" /F
if errorlevel 1 ( echo [X] Could not create the task. & pause & exit /b 1 )
echo.
echo Done: the pipeline will run every day at %TIME_OF_DAY% while this PC is on and you are logged in.
echo Change the time:   schedule_daily.bat 07:30
echo Remove the task:   schtasks /Delete /TN "EnergyReelDaily" /F
pause
