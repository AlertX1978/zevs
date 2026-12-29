@echo off
rem Written into the Zevs folder by Zevs Setup; the "Zevs" icon runs it. SPDX-License-Identifier: AGPL-3.0-only
rem An installed Zevs is started. An installation that is not finished (a restart, say) goes on first.
rem No "call": it would read the folder name a second time and change a "%" in it.
setlocal disabledelayedexpansion
cd /d "%~dp0"
set "ZEVS_PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
rem left behind by a setup that did not finish: the files may be of two versions
if exist zevs-setup.unfinished (
  echo The setup of Zevs did not finish. Run the setup file again.
  echo.
  pause
  exit /b 1
)
set "ZEVS_STATE="
set "ZEVS_VERSION="
if exist zevs-install.state set /p ZEVS_STATE=<zevs-install.state
set /p ZEVS_VERSION=<VERSION
if "%ZEVS_STATE%"=="installed %ZEVS_VERSION%" goto start
"%ZEVS_PS%" -NoProfile -ExecutionPolicy RemoteSigned -File .\install.ps1
echo.
pause
exit /b
:start
"%ZEVS_PS%" -NoProfile -ExecutionPolicy RemoteSigned -File .\start.ps1
echo.
pause
