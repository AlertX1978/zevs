# Written into the Zevs folder by Zevs Setup. SPDX-License-Identifier: AGPL-3.0-only
# "Installed apps" runs it: it runs uninstall.ps1 (what "Uninstall Zevs.cmd" runs) and, only when Zevs was removed,
# takes away the Start menu entries, the desktop icon, the link type zevs-update: and the "Installed apps" entry
# that point to this folder.
param(
    # only take the entries away (uninstall.ps1 calls it so after it removed Zevs)
    [switch]$RemoveOnly,
    [string]$Key = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Zevs",
    [string]$RunOnce = "HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce",
    [string]$Protocol = "HKCU:\Software\Classes\zevs-update"
)

function Remove-ZevsEntries([string]$Folder, [string]$EntryKey, [string]$RunOnceKey, [string]$ProtocolKey) {
    # the link type, only if it starts the update script of this folder
    $command = (Get-ItemProperty -LiteralPath "$ProtocolKey\shell\open\command" -ErrorAction SilentlyContinue)."(default)"
    $update = '"' + (Join-Path $Folder "update.ps1") + '"'
    if ($command -and $command.IndexOf($update, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
        Remove-Item -LiteralPath $ProtocolKey -Recurse -Force -ErrorAction Stop
    }
    # what would go on installing after the next restart, if it starts from this folder
    $next = (Get-ItemProperty -LiteralPath $RunOnceKey -ErrorAction SilentlyContinue).ZevsSetup
    $mine = '"' + (Join-Path $Folder "Install Zevs.cmd") + '"'
    if ($next -and $next.IndexOf($mine, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
        Remove-ItemProperty -LiteralPath $RunOnceKey -Name "ZevsSetup" -ErrorAction Stop
    }
    $entry = Get-ItemProperty -LiteralPath $EntryKey -ErrorAction SilentlyContinue
    # the entries of another Zevs folder stay
    if (-not $entry -or "$($entry.InstallLocation)".TrimEnd("\") -ne $Folder.TrimEnd("\")) { return }
    foreach ($link in @($entry.ZevsStartMenu, $entry.ZevsDesktop, $entry.ZevsUpdateMenu, $entry.ZevsResetMenu)) {
        if ($link -and $link.EndsWith(".lnk") -and (Test-Path -LiteralPath $link)) {
            # a locked icon stops here: the entry stays, so that it can be tried again
            Remove-Item -LiteralPath $link -Force -ErrorAction Stop
        }
    }
    Remove-Item -LiteralPath $EntryKey -Recurse -Force -ErrorAction Stop
    # what the icons ran goes with them, never before them
    $starter = Join-Path $Folder "zevs-setup-start.cmd"
    if (Test-Path -LiteralPath $starter) { Remove-Item -LiteralPath $starter -Force }
}

$EntryKeyToRemove = $Key
$RunOnceToRemove = $RunOnce
$ProtocolToRemove = $Protocol
$NotRemoved = "The Zevs icon could not be removed. Close programs that hold it and run the uninstall again, or delete it by hand."
if ($RemoveOnly) {
    try { Remove-ZevsEntries $PSScriptRoot $EntryKeyToRemove $RunOnceToRemove $ProtocolToRemove }
    catch { Write-Host $NotRemoved }
    return
}

. (Join-Path $PSScriptRoot "uninstall.ps1") -LoadOnly
# without Docker, uninstall.ps1 cannot run: the entries can still be taken away
if (-not (Find-Docker)) {
    Write-Host "Docker is not installed any more, so Zevs cannot run. Its files and any Docker data are left alone."
    if (Test-Yes (Read-Answer "Remove the Windows entries of Zevs? (yes/no)")) {
        try { Remove-ZevsEntries $PSScriptRoot $EntryKeyToRemove $RunOnceToRemove $ProtocolToRemove }
        catch { Write-Host $NotRemoved }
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
    try { Remove-ZevsEntries $PSScriptRoot $EntryKeyToRemove $RunOnceToRemove $ProtocolToRemove }
    catch { Write-Host $NotRemoved }
}
Write-Host ""
Read-Host "Press Enter to close this window" | Out-Null
exit $result
