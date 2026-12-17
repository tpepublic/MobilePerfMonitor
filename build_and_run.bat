@echo off
setlocal
call "%~dp0scripts\build_exe.bat" --run
if errorlevel 1 (
    pause
    exit /b 1
)
