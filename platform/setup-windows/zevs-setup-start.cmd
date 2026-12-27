@echo off
rem Written into the Zevs folder by Zevs Setup; the "Zevs" icon runs it. SPDX-License-Identifier: AGPL-3.0-only
rem An installed Zevs is started. An installation that is not finished (a restart, say) goes on.
rem No "call": it would read the folder name a second time and change a "%" in it.
setlocal disabledelayedexpansion
set "ZEVS_STATE="
set "ZEVS_VERSION="
if exist "%~dp0zevs-install.state" set /p ZEVS_STATE=<"%~dp0zevs-install.state"
set /p ZEVS_VERSION=<"%~dp0VERSION"
if "%ZEVS_STATE%"=="installed %ZEVS_VERSION%" goto start
"%~dp0Install Zevs.cmd"
:start
"%~dp0Start Zevs.cmd"
