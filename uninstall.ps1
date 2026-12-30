# Stops Zevs. Your data is deleted only if you type the word asked for. Docker itself is not removed.
# Double-click "Uninstall Zevs.cmd", or run:  powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
param([switch]$LoadOnly)
$OnlyLoad = $LoadOnly
. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly
# set by the uninstaller of the setup file, which runs this itself
$ByUninstaller = $false

# compose refuses even "down" while a required value is missing; without .env any text will do
$Required = @("PLATFORM_PASSWORD", "PLATFORM_SECRET_KEY", "PLATFORM_SECRETS_KEY", "REDIS_PASSWORD")

# every ending without removing says so first
function Stop-Uninstall([string]$Why, [string]$Fix, [switch]$Started) {
    Write-Host ""
    Write-Step "Nothing was removed. $Why"
    Write-Step "What to do: $Fix"
    if ($Started) { Write-Step "If Docker starts after all, Zevs may run again and trade: open Zevs and look." }
    return 1
}

function Invoke-Uninstall {
    Invoke-Guarded {
        Write-Host "This stops Zevs. Running strategies stop; open positions stay open on the exchange."
        if (-not (Find-Docker)) {
            return (Stop-Uninstall "Docker was not found." "Install or start Docker Desktop and uninstall again.")
        }
        $started = $false
        $folders = Read-Docker @("ps", "-a", "--filter", $OwnLabel, "--format", $FolderFormat)
        if ($null -eq $folders) {
            if (Test-DockerRunning) {
                return (Stop-Uninstall "Docker answered with an error." "Restart Docker Desktop and uninstall again.")
            }
            # the parts of Zevs restart with Docker (restart: unless-stopped), and a node loads its strategies again
            Write-Host "Docker does not answer, so Zevs cannot be removed yet."
            Write-Host "Starting Docker Desktop also starts Zevs again, if Zevs was running when Docker stopped."
            Write-Host "Strategies that were active then go on trading, with real money too, until Zevs is removed."
            if (-not (Test-Yes (Read-Answer "Start Docker Desktop now? (yes/no)"))) {
                return (Stop-Uninstall "Docker was not started, as you chose." "Start Docker Desktop and uninstall again.")
            }
            $started = $true
            try { Start-Engine "Docker is running." "Starting Docker Desktop. If it opens a window, answer there." }
            catch {
                $why = if ($script:StopReason) { $script:StopReason.What } else { $_.Exception.Message }
                $script:StopReason = $null
                return (Stop-Uninstall $why "Open Docker Desktop, finish what it asks, then uninstall again." -Started)
            }
            $folders = Read-Docker @("ps", "-a", "--filter", $OwnLabel, "--format", $FolderFormat)
            if ($null -eq $folders) {
                return (Stop-Uninstall "Docker answered with an error." "Restart Docker Desktop and uninstall again." -Started)
            }
        }
        $other = @($folders | Where-Object { -not (Test-SameFolder $_ $Root) }) | Select-Object -First 1
        if ($other) { Write-Host "This Zevs was installed from another folder: $other" }
        if (-not (Test-Yes (Read-Answer "Stop and remove Zevs? (yes/no)"))) {
            Write-Host "Nothing was removed."
            if ($started) {
                Write-Host "Docker Desktop runs now, so Zevs may be running again and trading: open Zevs and look."
            }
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
            Write-Host "Zevs was not fully removed: Docker stopped with an error; its lines are above."
            Write-Host "Parts of Zevs may still run. Start Docker Desktop and uninstall again."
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
