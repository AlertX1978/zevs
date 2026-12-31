@echo off
rem Written into the Zevs folder by Zevs Setup, which runs it to install. SPDX-License-Identifier: AGPL-3.0-only
rem The window stays open to be read; its exit code is that of install.ps1.
rem %1 is the word of this run: install.ps1 writes it last into zevs-install.result. After a restart there is none.
setlocal disabledelayedexpansion
cd /d "%~dp0"
set "ZEVS_RUN=%~1"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy RemoteSigned -File .\install.ps1
set "ZEVS_CODE=%errorlevel%"
echo.
pause
exit %ZEVS_CODE%
