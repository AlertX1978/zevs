@echo off
rem Written into the Zevs folder by Zevs Setup; the "Zevs" icon runs it. SPDX-License-Identifier: AGPL-3.0-only
rem An installed Zevs is started. An installation that is not finished (a restart, say) goes on first.
rem No "call": it would read the folder name a second time and change a "%" in it.
setlocal disabledelayedexpansion
cd /d "%~dp0"
rem install.ps1 writes no result: nobody here waits for one
set "ZEVS_RUN="
set "ZEVS_PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
rem left behind by a setup that did not finish: the files may be of two versions
if exist zevs-setup.unfinished (
  echo The setup of Zevs did not finish. Run the setup file again.
  echo.
  pause
  exit /b 1
)
rem "after-setup": a /SILENT setup (winget) opened this window, nobody has clicked. With data of an earlier Zevs
rem one question comes first, because its strategies would go on by themselves. The icon gives no argument.
if /i not "%~1"=="after-setup" goto go
"%ZEVS_PS%" -NoProfile -ExecutionPolicy RemoteSigned -File .\zevs-setup-first.ps1
rem 10 and nothing else goes on: PowerShell ends with 0 after Ctrl+C, and below 0 after a crash or without the script
if "%errorlevel%"=="10" goto go
echo.
pause
exit /b 0
:go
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
