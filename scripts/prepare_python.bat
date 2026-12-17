@echo off
rem Called inside the launcher's setlocal. Keep all downloaded tools private.
if not defined MOBILEPERFMONITOR_BUILD_DIR set "MOBILEPERFMONITOR_BUILD_DIR=%LOCALAPPDATA%\MobilePerfMonitor"
set "TOOLS=%MOBILEPERFMONITOR_BUILD_DIR%\build\cpython-3.13.18"
set "CHECK_PY=import sys, tkinter; sys.exit(sys.version_info < (3, 7))"
if exist "%TOOLS%\ready" if exist "%TOOLS%\python\python.exe" goto portable
set "PY=python"
python -c "%CHECK_PY%" >nul 2>nul
if not errorlevel 1 exit /b 0
set "PY=py -3"
py -3 -c "%CHECK_PY%" >nul 2>nul
if not errorlevel 1 exit /b 0

echo Preparing a private Windows x64 Python with Tk...
if not exist "%TOOLS%" (
    mkdir "%TOOLS%"
    if errorlevel 1 exit /b 1
)
set "PY_ARCHIVE=%TOOLS%\python.tar.gz"
if not exist "%PY_ARCHIVE%" (
    curl.exe --fail --location --retry 2 --output "%PY_ARCHIVE%.part" "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.13.18%%2B20261215-x86_64-pc-windows-msvc-install_only.tar.gz"
    if errorlevel 1 exit /b 1
    set "PY_ARCHIVE=%PY_ARCHIVE%.part"
)
powershell.exe -NoProfile -NonInteractive -Command "$s=[IO.File]::OpenRead($env:PY_ARCHIVE); try { $h=[Security.Cryptography.SHA256]::Create().ComputeHash($s) } finally { $s.Dispose() }; if ([BitConverter]::ToString($h).Replace('-','') -ne '92289fa6f7d1a60d0f2d16518af4e18061a6a2f9408876ff8b74a7c7e87c212b') { throw 'Python archive SHA-256 mismatch' }"
if errorlevel 1 exit /b 1
tar.exe -xzf "%PY_ARCHIVE%" -C "%TOOLS%"
if errorlevel 1 exit /b 1
echo OK>"%TOOLS%\ready"

:portable
set PY="%TOOLS%\python\python.exe"
if not defined IOS_BUILD_PYTHON set "IOS_BUILD_PYTHON=%TOOLS%\python\python.exe"
%PY% -c "%CHECK_PY%"
exit /b %ERRORLEVEL%
