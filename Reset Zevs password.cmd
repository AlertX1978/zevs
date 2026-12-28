@echo off
rem Removes a forgotten password and two-step sign-in of Zevs.
if not exist "%~dp0reset-password.ps1" (
  echo Unpack the whole ZIP first: right-click the ZIP file, choose "Extract all", then double-click again.
  pause
  exit /b 1
)
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0reset-password.ps1"
echo.
pause
