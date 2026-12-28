# Removes your own password and two-step sign-in of Zevs (Windows), for when they are forgotten or lost. Exchange
# keys, strategies and positions are not touched. Double-click "Reset Zevs password.cmd", or run:
#   powershell -ExecutionPolicy Bypass -File .\reset-password.ps1
param(
    # the Start menu entry: keep the window open at the end
    [switch]$Pause,
    # Only define the functions (used by the tests).
    [switch]$LoadOnly
)
$ResetPause = $Pause
$ResetOnlyLoad = $LoadOnly
. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly

function Start-Zevs {
    & (Join-Path $script:Root "start.ps1") | Out-Host
    return $LASTEXITCODE
}

function Invoke-Reset {
    Invoke-Guarded {
        Write-Host "This removes your own password and two-step sign-in. Afterwards a page opens to choose a new password."
        Write-Host "Your exchange keys, strategies and open positions stay as they are. You can always close a position on Bybit itself."
        if (-not (Test-Yes (Read-Answer "Remove the password and two-step sign-in? (yes/no)"))) {
            Write-Host "Nothing was changed."
            return 0
        }
        if (-not (Find-Docker)) {
            Stop-Install "Docker is not installed." "Double-click 'Install Zevs' first."
        }
        Start-Engine "Docker is running." "Starting Docker Desktop. If it opens a window, answer there."
        $volumes = Read-Docker @("volume", "ls", "-q", "--filter", $script:OwnLabel)
        if ($null -eq $volumes) {
            Stop-Install "Docker did not say whether Zevs is installed." "Check that Docker is running, then try again."
        }
        if ("$volumes" -notmatch "zevs_free_platform_data") {
            Write-Step "There is nothing to reset: Zevs stores nothing on this computer."
            return 0
        }
        $api = (Get-ImageNames) | Where-Object { $_ -like "*/zevs-api:*" } | Select-Object -First 1
        if (-not $api) {
            Stop-Install "The program of Zevs was not found in this folder." "Run this in the folder of Zevs; 'Install Zevs' repairs it."
        }
        $reset = @("run", "--rm", "--network", "none", "--pull", "never", "-v", "zevs_free_platform_data:/d", "--entrypoint", "python", $api, "-m", "platform_api.sign_in", "reset", "/d")
        if ((Invoke-Docker $reset) -ne 0) {
            Stop-Install "The password could not be removed." "Check that Docker is running and that the disk has free space, then try again. 'Install Zevs' repairs a broken installation."
        }
        $port = Get-WebPort
        if (-not (Test-WebUp $port)) {
            Write-Step "Starting Zevs."
            return (Start-Zevs)
        }
        if (-not (Show-FirstPage $port)) { Write-Step "Double-click 'Start Zevs': it opens the page where you choose a password." }
        return 0
    }
}

if (-not $ResetOnlyLoad) {
    $code = Invoke-Reset
    if ($ResetPause) {
        Write-Host ""
        Read-Host "Press Enter to close this window" | Out-Null
    }
    exit $code
}
