# Written into the Zevs folder by Zevs Setup; its uninstaller runs it before it removes anything.
# It runs uninstall.ps1 (what "Uninstall Zevs.cmd" runs), with the same questions.
# Exit code 10: Zevs was removed from Docker, the uninstaller may go on. Anything else: nothing is taken away. Not 0:
# PowerShell ends with 0 when the person presses Ctrl+C.
# SPDX-License-Identifier: AGPL-3.0-only

. (Join-Path $PSScriptRoot "uninstall.ps1") -LoadOnly
# the uninstaller of "Installed apps" runs this: uninstall.ps1 need not send the person there
$ByUninstaller = $true

$script:ZevsRemoved = $false
if (-not (Find-Docker)) {
    Write-Host "Docker Desktop was not found, so Zevs cannot be stopped from here. If it runs in Docker, it keeps running."
    Write-Host "Any Docker data is left alone."
    if (Test-Yes (Read-Answer "Remove the program files of Zevs? .env and your own files stay. (yes/no)")) {
        $script:ZevsRemoved = $true
    } else { Write-Host "Nothing was changed." }
} else {
    $script:ZevsDocker = ${function:Invoke-Docker}
    # the same command as before; it only notes that Docker removed Zevs
    function Invoke-Docker([string[]]$Arguments) {
        $code = & $script:ZevsDocker $Arguments
        if ($code -eq 0 -and $Arguments -contains "down") { $script:ZevsRemoved = $true }
        return $code
    }
    $null = Invoke-Uninstall
}
Write-Host ""
Read-Host "Press Enter to close this window" | Out-Null
if ($script:ZevsRemoved) { exit 10 }
exit 3
