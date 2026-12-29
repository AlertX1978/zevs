# Stops Zevs. Your data is deleted only if you type the word asked for. Docker itself is not removed.
# Double-click "Uninstall Zevs.cmd", or run:  powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
param([switch]$LoadOnly)
$OnlyLoad = $LoadOnly
. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly
# set by the uninstaller of the setup file, which runs this itself
$ByUninstaller = $false

# compose refuses even "down" while a required value is missing; without .env any text will do
$Required = @("PLATFORM_PASSWORD", "PLATFORM_SECRET_KEY", "PLATFORM_SECRETS_KEY", "REDIS_PASSWORD")

function Invoke-Uninstall {
    Invoke-Guarded {
        Write-Host "This stops Zevs. Running strategies stop; open positions stay open on the exchange."
        $folders = Read-Docker @("ps", "-a", "--filter", $OwnLabel, "--format", $FolderFormat)
        if ($null -eq $folders) {
            Stop-Install "Docker did not answer." "Start Docker Desktop and run this again."
        }
        $other = @($folders | Where-Object { -not (Test-SameFolder $_ $Root) }) | Select-Object -First 1
        if ($other) { Write-Host "This Zevs was installed from another folder: $other" }
        if (-not (Test-Yes (Read-Answer "Stop and remove Zevs? (yes/no)"))) {
            Write-Host "Nothing was changed."
            return 0
        }
        Write-Host "Your strategies, downloaded data, backtests, stored keys and Premium can be kept for a later install."
        $delete = "$(Read-Answer 'To delete them too, for good, type DELETE. To keep them, press Enter')" -ceq "DELETE"
        $arguments = @("compose", "--profile", "forecast", "--profile", "build", "down")
        if ($delete) { $arguments += @("--volumes", "--rmi", "all") }
        $dummy = -not (Test-Path -LiteralPath (Join-Path $Root ".env"))
        if ($dummy) { foreach ($name in $Required) { Set-Item -Path "env:$name" -Value "not-needed-to-remove" } }
        $code = Invoke-Docker $arguments
        if ($dummy) { foreach ($name in $Required) { Remove-Item -Path "env:$name" } }
        if ($code -ne 0) {
            Write-Host "Docker stopped with an error; its lines are above. Start Docker Desktop and run this again."
            return 1
        }
        # Zevs-Setup.exe wrote this file: it takes its Start menu, desktop and "Installed apps" entries away
        $entries = Join-Path $Root "zevs-setup-uninstall.ps1"
        if (Test-Path -LiteralPath $entries) {
            try { & $entries -RemoveOnly }
            catch { Write-Host "The Start menu entry could not be removed; delete it by hand." }
        }
        # installed with the setup file: its entry in "Installed apps" and its icons are taken away there
        if (-not $ByUninstaller -and (Test-Path -Path (Join-Path ([WildcardPattern]::Escape($Root)) "unins*.exe"))) {
            Write-Host "To finish, uninstall Zevs in 'Installed apps' of Windows too. Do that before you delete the folder."
        }
        if ($delete) {
            if (Test-Path -LiteralPath $StateFile) { Remove-Item -LiteralPath $StateFile }
            Write-Host "Zevs and its data are removed. You can delete this folder."
        } else {
            Write-Host "Zevs is removed; your data is kept."
            Write-Host "Keep the file .env, without it the stored exchange keys cannot be read."
        }
        return 0
    }
}

if (-not $OnlyLoad) { exit (Invoke-Uninstall) }
