# Starts an installed Zevs (Windows); run the installer first. Safe to run again: an existing .env is kept.
# Double-click "Start Zevs.cmd", or run:  powershell -ExecutionPolicy Bypass -File .\start.ps1
#   ... .\start.ps1 env      only create .env
param(
    [string]$Step = "",
    # the installer has already looked for an earlier installation
    [switch]$Checked,
    # Only define the functions (used by the tests).
    [switch]$LoadOnly
)
$StartStep = $Step
$StartChecked = $Checked
$OnlyLoad = $LoadOnly
. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly

function New-Secret([int]$Bytes) {
    $buffer = New-Object byte[] $Bytes
    $generator = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $generator.GetBytes($buffer)
    $generator.Dispose()
    [Convert]::ToBase64String($buffer).Replace("+", "-").Replace("/", "_")
}

function New-EnvFile {
    $secrets = @{
        PLATFORM_PASSWORD    = New-Secret 18
        PLATFORM_SECRET_KEY  = New-Secret 48
        PLATFORM_SECRETS_KEY = New-Secret 32
        REDIS_PASSWORD       = New-Secret 30
        FORECASTER_TOKEN     = New-Secret 30
    }
    $lines = Get-Content -LiteralPath (Join-Path $PSScriptRoot ".env.example") | ForEach-Object {
        $name = ($_ -split "=", 2)[0]
        if ($secrets.ContainsKey($name)) { "$name=$($secrets[$name])" } else { $_ }
    }
    # written under another name first: a break leaves no half file that would be kept for ever
    $path = Join-Path $PSScriptRoot ".env"
    $new = "$path.new"
    [System.IO.File]::WriteAllText($new, ($lines -join "`n") + "`n", (New-Object System.Text.UTF8Encoding $false))
    $null = Protect-File $new
    Move-Item -LiteralPath $new -Destination $path
    Write-Host "Created .env with new random secrets. Keep that file."
}

# Start never updates, builds or downloads: it runs what the installer installed from this folder.
function Invoke-Start {
    Invoke-Guarded {
        Test-SetupFinished
        $env_file = Join-Path $Root ".env"
        if ($StartStep -eq "env" -and $StartChecked) {
            if (-not (Test-Path -LiteralPath $env_file)) { New-EnvFile }
            return 0
        }
        Write-Host "Looking at Docker and WSL ..."
        if (-not (Find-Docker)) {
            Stop-Install "Docker is not installed." "Double-click 'Install Zevs' first."
        }
        # after a restart of the computer Docker Desktop is often not running yet. An older WSL may still serve:
        # WSL is named only when the engine does not start.
        try { Start-Engine "Docker is running." "Starting Docker Desktop. If it opens a window, answer there." }
        catch {
            if ($script:StopReason -and (Get-WslSteps).Count) {
                Stop-Install "Docker cannot start: the Windows part WSL is missing or too old." "Double-click 'Install Zevs'; it installs it."
            }
            throw
        }
        if ($StartStep -ne "env" -and -not (Test-Installed)) {
            Stop-Install "Version $(Get-Version) of Zevs was not installed from this folder." "Double-click 'Install Zevs' first."
        }
        # start makes no new keys for stored data: the installer asks for that and puts the old exchange keys aside
        if (-not (Test-Path -LiteralPath $env_file)) {
            $volumes = Read-Docker @("volume", "ls", "-q", "--filter", $script:OwnLabel)
            if ($null -eq $volumes) {
                Stop-Install "Docker did not say whether Zevs is installed already." "Check that Docker is running, then try again."
            }
            if ($volumes.Count) {
                Stop-Install "The file .env is missing." "Copy it back into this folder. If it is lost, double-click 'Install Zevs'."
            }
        }
        Test-Installation
        if (-not (Test-Path -LiteralPath $env_file)) {
            New-EnvFile
            if (Test-Path -LiteralPath (Join-Path $Root $PinsName)) { Set-ComposeFiles $true }
        }
        if ($StartStep -eq "env") { return 0 }
        Protect-Env
        Test-OneDrive
        $script:Existing = $true
        Test-RunningStrategies @() -ForStart
        $script:UpBegun = $true
        Invoke-Step @("compose", "up", "-d", "--no-build", "--pull", "never")
        Write-Host ""
        Write-Host "Zevs is running: http://127.0.0.1:$(Get-WebPort)"
        $returned = Test-Returned
        # the browser opens only while no own password was chosen
        $port = Get-WebPort
        for ($waited = 0; $waited -lt $script:WebWaitSeconds -and -not (Test-WebUp $port); $waited += 5) { Wait-Seconds 5 }
        $null = Show-FirstPage $port
        if ($returned) { 0 } else { 1 }
    }
}

if (-not $OnlyLoad) { exit (Invoke-Start) }
