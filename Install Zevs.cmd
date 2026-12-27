@echo off
rem Installs, repairs, updates or starts Zevs. Safe to run again.
if not exist "%~dp0install.ps1" (
  echo Unpack the whole ZIP first: right-click the ZIP file, choose "Extract all", then double-click again.
  pause
  exit /b 1
)
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"
echo.
pause
