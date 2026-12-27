@echo off
rem Stops and removes Zevs; asks before it does anything.
if not exist "%~dp0uninstall.ps1" (
  echo Unpack the whole ZIP first: right-click the ZIP file, choose "Extract all", then double-click again.
  pause
  exit /b 1
)
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1"
echo.
pause
