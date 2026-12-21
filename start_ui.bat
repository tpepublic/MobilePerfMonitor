@echo off
setlocal
cd /d "%~dp0"
call scripts\prepare_python.bat
if errorlevel 1 goto failed

if not "%~1"=="" if /i not "%~1"=="--ui" goto run
%PY% -u scripts\build_exe.py --prepare-only
if errorlevel 1 goto failed

:run
if /i "%~1"=="--demo" (
    %PY% src\MobilePerfMonitor.py --load examples\sample_session.json --ui
) else if "%~1"=="" (
    %PY% src\MobilePerfMonitor.py --ui
) else (
    %PY% src\MobilePerfMonitor.py %*
)
if not errorlevel 1 exit /b 0

:failed
if "%~1"=="" pause
exit /b 1
