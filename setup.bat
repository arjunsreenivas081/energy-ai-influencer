@echo off
setlocal
cd /d "%~dp0"
echo.
echo ===== Energy Reel: one-time setup =====
echo.

rem --- 1. Python (prefers 3.12, falls back to any Python 3) ---
set "PYCMD="
py -3.12 --version >nul 2>nul && set "PYCMD=py -3.12"
if not defined PYCMD ( py -3 --version >nul 2>nul && set "PYCMD=py -3" )
if not defined PYCMD ( python --version >nul 2>nul && set "PYCMD=python" )
if not defined PYCMD (
  echo [X] Python was not found. Install Python 3.12 from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
  pause
  exit /b 1
)
echo Using: %PYCMD%
%PYCMD% --version

rem --- 2. private virtual environment inside this folder ---
if not exist ".venv\Scripts\python.exe" (
  %PYCMD% -m venv .venv
  if errorlevel 1 ( echo [X] Could not create the virtual environment. & pause & exit /b 1 )
)
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo [X] Package installation failed. If you used Python 3.14, install Python 3.12 as well and run setup.bat again.
  pause
  exit /b 1
)

rem --- 3. ffmpeg (needed for video) ---
where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo.
  echo [!] ffmpeg is not installed. Installing it with winget ^(free^)...
  winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
  echo.
  echo [!] CLOSE this window and run setup.bat once more so Windows can find ffmpeg.
  pause
  exit /b 0
)

rem --- 4. settings file for your free keys ---
if not exist ".env" copy ".env.example" ".env" >nul

echo.
echo ===== Self-test with fictional sample news ^(offline, takes about 2 minutes^) =====
".venv\Scripts\python.exe" -m energy_reel run --dry-run --langs en,ml
echo.
echo Setup finished. Next: open the file named .env in Notepad, paste your free GEMINI_API_KEY, then follow FREE_SETUP.md step 4.
pause
