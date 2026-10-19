@echo off
title FuturesAnalyzer Guardian
cd /d "%~dp0"

:loop
rem Port 8300 already listening? -> recheck in 5 min
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 8300 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
  powershell -NoProfile -Command "Start-Sleep -Seconds 300" >nul 2>nul
  goto loop
)

rem Rotate log if over 10MB
if exist server.log for %%F in (server.log) do if %%~zF GTR 10485760 move /y server.log server_old.log >nul

rem Detect a local python that already has the required packages
rem (find_python.bat: PATH -> py launcher -> common install dirs -> .venv)
set "PY="
set "DEPS="
for /f "tokens=1,* delims=|" %%A in ('find_python.bat') do (set "PY=%%A" & set "DEPS=%%B")
if "%PY%"=="none" goto nopython
if /i not "%DEPS%"=="ok" goto nodeps

echo [%date% %time%] starting server with %PY% >> server.log
"%PY%" "%~dp0app.py" >> server.log 2>&1
echo [%date% %time%] server exited, restarting in 5s >> server.log
powershell -NoProfile -Command "Start-Sleep -Seconds 5" >nul 2>nul
goto loop

:nopython
echo [%date% %time%] no python interpreter found - retry in 5 min >> server.log
powershell -NoProfile -Command "Start-Sleep -Seconds 300" >nul 2>nul
goto loop

:nodeps
echo [%date% %time%] python found but packages missing (%PY%) - run pip install -r requirements.txt - retry in 5 min >> server.log
powershell -NoProfile -Command "Start-Sleep -Seconds 300" >nul 2>nul
goto loop
