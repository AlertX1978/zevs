# Written into the Zevs folder by Zevs Setup. After a /SILENT installation (winget) zevs-setup-start.cmd runs it
# before it starts Zevs: with data of an earlier Zevs its active strategies would go on by themselves.
# Exit code 10: go on. Anything else: do not start. Not 0: PowerShell ends with 0 when the person presses Ctrl+C.
# SPDX-License-Identifier: AGPL-3.0-only

. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly

# .env alone is not data: after an uninstall with DELETE it stays. Docker is asked, never started.
# Without .env this is a first installation, or Zevs is in another folder: with Docker on install.ps1 sees that and
# asks; with Docker off nobody knows, and starting Docker would start that Zevs again.
function Test-EarlierData {
    if (-not (Test-Path -LiteralPath (Join-Path $Root ".env"))) {
        $script:Unknown = [bool](Find-Docker) -and -not (Test-DockerRunning)
        return $script:Unknown
    }
    if (Test-Path -LiteralPath $StateFile) { return $true }
    $volumes = $null
    if (Find-Docker) { $volumes = Read-Docker @("volume", "ls", "-q", "--filter", $OwnLabel) }
    $script:Unknown = $null -eq $volumes
    return $script:Unknown -or ($volumes.Count -gt 0)
}

$script:Unknown = $false
try {
    $ErrorActionPreference = "Stop"
    if (-not (Test-EarlierData)) { exit 10 }
    if ($script:Unknown) {
        Write-Host "Zevs is installed. Docker does not answer, so this window cannot see whether data of an earlier Zevs is there."
        Write-Host "If it is, starting Docker or Zevs can start its active strategies again, with real money too."
    } else {
        Write-Host "Zevs is installed. This computer still has data of your earlier Zevs."
        Write-Host "If Zevs starts now, the strategies that were active go on trading by themselves, with real money too."
    }
    if (Test-Yes (Read-Answer "Start Zevs now? (yes/no)")) { exit 10 }
    Write-Host "This window did not start Zevs. Start it later with the Zevs icon in the Start menu; the icon does not ask this question."
} catch {
    Write-Host "Zevs was not started: $($_.Exception.Message)"
    Write-Host "Start it with the Zevs icon in the Start menu."
}
exit 1
