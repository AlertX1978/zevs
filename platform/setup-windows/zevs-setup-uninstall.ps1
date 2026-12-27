# Written into the Zevs folder by Zevs Setup. SPDX-License-Identifier: AGPL-3.0-only
# "Installed apps" runs it: it runs uninstall.ps1 (what "Uninstall Zevs.cmd" runs) and, only when Zevs was removed,
# takes away the Start menu entry, the desktop icon and the "Installed apps" entry that point to this folder.
param(
    # only take the entries away (uninstall.ps1 calls it so after it removed Zevs)
    [switch]$RemoveOnly,
    [string]$Key = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Zevs"
)

function Remove-ZevsEntries([string]$Folder, [string]$EntryKey) {
    $entry = Get-ItemProperty -LiteralPath $EntryKey -ErrorAction SilentlyContinue
    # the entries of another Zevs folder stay
    if (-not $entry -or "$($entry.InstallLocation)".TrimEnd("\") -ne $Folder.TrimEnd("\")) { return }
    foreach ($link in @($entry.ZevsStartMenu, $entry.ZevsDesktop)) {
        if ($link -and $link.EndsWith(".lnk") -and (Test-Path -LiteralPath $link)) {
            Remove-Item -LiteralPath $link -Force
        }
    }
    Remove-Item -LiteralPath $EntryKey -Recurse -Force
    # what the icons ran goes with them, never before them
    $starter = Join-Path $Folder "zevs-setup-start.cmd"
    if (Test-Path -LiteralPath $starter) { Remove-Item -LiteralPath $starter -Force }
}

if ($RemoveOnly) { Remove-ZevsEntries $PSScriptRoot $Key; return }

$EntryKeyToRemove = $Key
. (Join-Path $PSScriptRoot "uninstall.ps1") -LoadOnly
# without Docker, uninstall.ps1 cannot run: the entries can still be taken away
if (-not (Find-Docker)) {
    Write-Host "Docker is not installed any more, so Zevs cannot run. Its files and any Docker data are left alone."
    if (Test-Yes (Read-Answer "Remove the Windows entries of Zevs? (yes/no)")) {
        try { Remove-ZevsEntries $PSScriptRoot $EntryKeyToRemove }
        catch { Write-Host "The Start menu entry could not be removed; delete it by hand." }
    } else { Write-Host "Nothing was changed." }
    Write-Host ""
    Read-Host "Press Enter to close this window" | Out-Null
    exit 0
}
$script:ZevsRemoved = $false
$script:ZevsDocker = ${function:Invoke-Docker}
# the same command as before; it only notes that Docker removed Zevs
function Invoke-Docker([string[]]$Arguments) {
    $code = & $script:ZevsDocker $Arguments
    if ($code -eq 0 -and $Arguments -contains "down") { $script:ZevsRemoved = $true }
    return $code
}
$result = Invoke-Uninstall
if ($script:ZevsRemoved) {
    try { Remove-ZevsEntries $PSScriptRoot $EntryKeyToRemove }
    catch { Write-Host "The Start menu entry could not be removed; delete it by hand." }
}
Write-Host ""
Read-Host "Press Enter to close this window" | Out-Null
exit $result
