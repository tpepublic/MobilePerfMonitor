@echo off
setlocal
cd /d "%~dp0.."
call scripts\prepare_python.bat
if errorlevel 1 exit /b 1
%PY% -u scripts\build_exe.py
if errorlevel 1 exit /b 1
echo Built "%MOBILEPERFMONITOR_BUILD_DIR%\MobilePerfMonitor.exe"
if /i "%~1"=="--run" start "" /d "%MOBILEPERFMONITOR_BUILD_DIR%" "%MOBILEPERFMONITOR_BUILD_DIR%\MobilePerfMonitor.exe"
