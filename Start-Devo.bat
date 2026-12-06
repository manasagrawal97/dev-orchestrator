@echo off
setlocal
powershell.exe -NoLogo -NoProfile -File "%~dp0scripts\start-operator.ps1" -Bootstrap %*
set "result=%ERRORLEVEL%"
if not "%result%"=="0" (
    echo Devo stopped with exit code %result%.
    if "%~1"=="" pause
)
exit /b %result%
