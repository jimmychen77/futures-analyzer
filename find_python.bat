@echo off
rem ==============================================================
rem find_python.bat - portable Python detection (ASCII only)
rem Called by start.bat / guardian.bat / the toggle VBS. No hardcoded
rem interpreter path anywhere in this project.
rem
rem Detection order (a machine that already has the packages wins):
rem   1) python on PATH
rem   2) every interpreter registered with the Windows py launcher
rem   3) common install locations (%LocalAppData%, C:\Python*, ...)
rem   4) project .venv (fallback)
rem A candidate only counts if "<python> -c "import sys"" works
rem (filters the WindowsApps store stub) and all required packages
rem are importable.
rem
rem stdout - exactly ONE line:
rem   <full path>|ok       python found, all packages present
rem   <full path>|missing  python found, packages need installing
rem   none|                no usable python on this machine
rem ==============================================================
cd /d "%~dp0"

set "FOUND="
set "ANY="

rem -- 1) python on PATH --
for /f "delims=" %%P in ('where python 2^>nul') do call :try "%%P"
rem -- 2) py launcher registrations (-V:x.y [*] path) --
if not defined FOUND for /f "tokens=1,2,3" %%A in ('py -0p 2^>nul') do call :try2 "%%B" "%%C"
rem -- 3) common install locations --
if not defined FOUND for /d %%D in ("%LocalAppData%\Programs\Python\Python*") do call :try "%%D\python.exe"
if not defined FOUND for /d %%D in ("C:\Python*") do call :try "%%D\python.exe"
if not defined FOUND for /d %%D in ("C:\Program Files\Python*") do call :try "%%D\python.exe"
if not defined FOUND for /d %%D in ("C:\Program Files (x86)\Python*") do call :try "%%D\python.exe"
rem -- 4) project virtualenv --
if not defined FOUND if exist "%~dp0.venv\Scripts\python.exe" call :try "%~dp0.venv\Scripts\python.exe"

if defined FOUND goto outok
if defined ANY goto outmissing
echo none^|
exit /b 1

:outok
echo %FOUND%^|ok
exit /b 0

:outmissing
echo %ANY%^|missing
exit /b 0

rem ---- py -0p line where the path sits in token 3 when token 2 is "*" ----
:try2
if "%~1"=="*" (call :try "%~2") else (call :try "%~1")
exit /b 0

rem ---- %1 = candidate interpreter path ----
:try
if defined FOUND exit /b 0
if not exist "%~1" exit /b 0
"%~1" -c "import sys" >nul 2>&1
if errorlevel 1 exit /b 0
if not defined ANY set "ANY=%~1"
"%~1" -c "import importlib.util as u,sys;sys.exit(0 if all(u.find_spec(m) for m in 'fastapi uvicorn httpx pandas pypinyin akshare'.split()) else 1)" >nul 2>&1
if not errorlevel 1 set "FOUND=%~1"
exit /b 0
