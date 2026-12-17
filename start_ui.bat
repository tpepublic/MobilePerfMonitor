@echo off
setlocal
cd /d "%~dp0"
set "PY=python"
python --version >nul 2>nul
if errorlevel 1 set "PY=py -3"

if /i "%~1"=="--demo" (
    %PY% src\myperfdog.py --load examples\sample_session.json --ui
) else if "%~1"=="" (
    %PY% src\myperfdog.py --ui
) else (
    %PY% src\myperfdog.py %*
)
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" if "%~1"=="" pause
exit /b %RESULT%
