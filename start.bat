@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem ---- already running? just open browser ----
netstat -ano -p tcp | findstr "127.0.0.1:8300" | findstr "LISTENING" >nul
if %errorlevel%==0 (
  echo Already running - opening http://127.0.0.1:8300
  start "" "http://127.0.0.1:8300"
  call :sleep 2
  exit /b 0
)

echo ============================================
echo   futures-analyzer starting...
echo   console window = service, close it to STOP
echo ============================================
rem ---- detect a local python that already has the required packages ----
rem (find_python.bat: PATH -> py launcher -> common install dirs -> .venv)
set "PY="
set "DEPS="
for /f "tokens=1,* delims=|" %%A in ('find_python.bat') do (set "PY=%%A" & set "DEPS=%%B")
if "%PY%"=="none" goto nopython
if /i not "%DEPS%"=="ok" goto nodeps
start "futures-analyzer" /min "%PY%" app.py
goto waitloop

:nopython
echo No Python interpreter found on this machine.
echo Install Python 3.10+ (64-bit), make sure it is on PATH, then run start.bat again.
pause
exit /b 1

:nodeps
echo Python found: %PY%
echo The required packages are missing. Install them once with:
echo     "%PY%" -m pip install -r "%~dp0requirements.txt"
echo then run start.bat again.
pause
exit /b 1

:waitloop
set /a tries=0
:wait
call :sleep 1
set /a tries+=1
netstat -ano -p tcp | findstr "127.0.0.1:8300" | findstr "LISTENING" >nul
if %errorlevel%==0 goto ready
if %tries% lss 20 goto wait
echo port 8300 not ready after 20s - check the python window for errors
pause
exit /b 1

:ready
start "" "http://127.0.0.1:8300"
echo READY - http://127.0.0.1:8300
call :sleep 2
exit /b 0

rem ---- portable sleep (timeout needs an interactive console) ----
:sleep
powershell -NoProfile -Command "Start-Sleep -Seconds %~1" >nul 2>nul
exit /b 0
