@echo off
setlocal
cd /d "%~dp0.."
if not defined MOBILEPERFMONITOR_BUILD_DIR set "MOBILEPERFMONITOR_BUILD_DIR=%LOCALAPPDATA%\MobilePerfMonitor"
set "PY=python"
python --version >nul 2>nul
if errorlevel 1 set "PY=py -3"
%PY% -m PyInstaller --version >nul 2>nul
if errorlevel 1 (
    echo Install PyInstaller in your build environment with: %PY% -m pip install pyinstaller
    exit /b 1
)
%PY% -m PyInstaller --noconfirm ^
    --distpath "%MOBILEPERFMONITOR_BUILD_DIR%\dist" ^
    --workpath "%MOBILEPERFMONITOR_BUILD_DIR%\build\desktop" ^
    packaging\myperfdog.spec
if errorlevel 1 exit /b 1
echo Built "%MOBILEPERFMONITOR_BUILD_DIR%\dist\MyPerfdog.exe"
