@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0.."
set "AUTOWORK_HOST=127.0.0.1"

if defined AUTOWORK_PYTHON (
  if not exist "!AUTOWORK_PYTHON!" (
    echo AUTOWORK_PYTHON does not exist: !AUTOWORK_PYTHON!
    exit /b 1
  )
  "!AUTOWORK_PYTHON!" -c "import sys; raise SystemExit(0 if sys.version_info>=(3,11) else 1)"
  if errorlevel 1 (
    echo AUTOWORK_PYTHON is not Python 3.11+: !AUTOWORK_PYTHON!
    exit /b 1
  )
  "!AUTOWORK_PYTHON!" -m autowork %*
  exit /b !ERRORLEVEL!
)

set "BESTVER=0"
set "BESTEXE="
call :scan "%APPDATA%\uv\python"
call :scan "%LOCALAPPDATA%\uv\python"
if defined BESTEXE goto runbest

for /f "delims=" %%P in ('where python 2^>nul') do (
  echo %%P | findstr /I /C:"WindowsApps" >nul
  if errorlevel 1 call :consider "%%P"
)
if defined BESTEXE goto runbest

for /f "delims=" %%P in ('where py 2^>nul') do (
  echo %%P | findstr /I /C:"WindowsApps" >nul
  if errorlevel 1 (
    "%%P" -3 -c "import sys; raise SystemExit(0 if sys.version_info>=(3,11) else 1)" >nul 2>&1
    if not errorlevel 1 (
      "%%P" -3 -m autowork %*
      exit /b !ERRORLEVEL!
    )
  )
)

echo No Python 3.11+ was found.
echo Set AUTOWORK_PYTHON to an existing python.exe.
echo Example: %%APPDATA%%\uv\python\cpython-3.15.2-windows-x86_64-none\python.exe
echo AutoWork does not install Python and does not change PATH.
exit /b 1

:scan
if not exist "%~1" exit /b 0
for /d %%D in ("%~1\cpython-*-windows-*") do (
  if exist "%%~D\python.exe" call :consider "%%~D\python.exe"
)
exit /b 0

:consider
set "CAND=%~1"
echo !CAND! | findstr /I /C:"WindowsApps" >nul
if not errorlevel 1 exit /b 0
"!CAND!" -c "import sys; raise SystemExit(0 if sys.version_info>=(3,11) else 1)" >nul 2>&1
if errorlevel 1 exit /b 0
"!CAND!" -c "import sys; print(sys.version_info[0]*1000000+sys.version_info[1]*1000+sys.version_info[2])" > "%TEMP%\autowork-pyver.txt"
set /p VER=<"%TEMP%\autowork-pyver.txt"
if !VER! GTR !BESTVER! (
  set "BESTVER=!VER!"
  set "BESTEXE=!CAND!"
)
exit /b 0

:runbest
"!BESTEXE!" -m autowork %*
exit /b !ERRORLEVEL!
