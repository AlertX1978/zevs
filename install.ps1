# Installs, repairs, updates or starts Zevs on Windows. Safe to run again: it never deletes strategies, data or keys.
# Double-click "Install Zevs.cmd", or run:  powershell -ExecutionPolicy Bypass -File .\install.ps1
param(
    # Only define the functions (used by start.ps1, uninstall.ps1 and the tests).
    [switch]$LoadOnly
)

$Root = $PSScriptRoot
$LogFile = Join-Path $Root "zevs-install.log"
$StateFile = Join-Path $Root "zevs-install.state"
$TermsUrl = "https://www.docker.com/legal/docker-subscription-service-agreement/"
$DockerPage = "https://docs.docker.com/desktop/setup/install/windows-install/"
# Docker Desktop's own minimum: Windows 10 22H2 or Windows 11 23H2.
$MinBuild10 = 19045
$MinBuild11 = 22631
# The computer's memory for each way. "download": ready-made images, the normal way. "build": compile them here.
$MinMemoryGB = @{ download = 8; build = 16 }
# What Docker itself must have (Docker Desktop normally gets half of the computer's memory).
$MinDockerMemoryGB = @{ download = 4; build = 12 }
$FullForecastGB = 5.5
$MinDiskGB = @{ download = 10; build = 30 }
$DownloadSize = "about 600 MB"
$BuildTime = "1 to 2 hours"
# Fixed image digests of a release (tools/publish_images.py writes the first file; the second is the copy in use).
$LockName = "images.lock.yml"
$PinsName = "docker-compose.images.yml"
$OwnLabel = "label=com.docker.compose.project=zevs-free"
$FolderFormat = '{{.Label `com.docker.compose.project.working_dir`}}'
$NewKeysWord = "NEW KEYS"
$EngineWaitSeconds = 300
$WebWaitSeconds = 300
$NodeWaitSeconds = 180
# Docker Desktop's own minimum for the Windows part WSL.
$WslMinimum = [version]"2.1.5"
# Kept while Windows still has to restart for WSL: the time of the last start, and whether Docker was agreed to.
$WslFile = Join-Path $Root "zevs-install.wsl"
# Holds the folder outside the person's own user folder that was agreed to (the setup window writes it too).
$FolderNote = Join-Path $Root "zevs-install.folder"
$NodeNames = @{ "node" = "paper"; "node-mainnet" = "real-money" }
$Services = @("node", "node-mainnet")
$OverrideNames = @("compose.override.yml", "compose.override.yaml", "docker-compose.override.yml", "docker-compose.override.yaml")
# A COMPOSE_FILE line the installer wrote itself.
$OwnComposeLine = "^docker-compose\.yml(;(docker-)?compose\.override\.ya?ml)*;docker-compose\.images\.yml$"
# Values the installer works out from what Docker has; it marks the ones it set, so that it can change them again.
$SizedNames = @("FORECASTER_BATCH_WORKERS", "FORECASTER_CPUS", "BACKTESTER_CPUS", "BACKTESTER_MEM", "FORECASTER_MEM", "PREMIUM_LAB_CPUS", "PREMIUM_LAB_MEM")
$Marker = "# installer-set "
$OneFolder = "C:\Users\<your name>\Zevs"

function Stop-Install([string]$What, [string]$Fix) {
    $script:StopReason = @{ What = $What; Fix = $Fix }
    throw "zevs-stop"
}

function Write-Step([string]$Text) {
    Write-Host $Text
    # a full disk must not keep the person from reading why it stopped
    Add-Content -LiteralPath $script:LogFile -Value ("{0}  {1}" -f (Get-Date -Format "s"), $Text) -Encoding UTF8 -ErrorAction SilentlyContinue
}

function Get-Version { (Get-Content -LiteralPath (Join-Path $script:Root "VERSION") -TotalCount 1).Trim() }
# The version of the ready-made images. A release that only changes the installer keeps those of an earlier one.
function Get-ImagesVersion { (Get-Content -LiteralPath (Join-Path $script:Root "IMAGES_VERSION") -TotalCount 1).Trim() }

# ------------------------------------------------------------------ what the computer has
function Get-WindowsBuild { [Environment]::OSVersion.Version.Build }
function Test-Windows64 { [Environment]::Is64BitOperatingSystem }
function Test-Virtualisation {
    try {
        if ((Get-CimInstance Win32_ComputerSystem).HypervisorPresent) { return $true }
        return [bool](Get-CimInstance Win32_Processor | Select-Object -First 1).VirtualizationFirmwareEnabled
    } catch { return $true }  # unknown: Docker says so itself if it is off
}
function Test-ArmProcessor {
    try { return (Get-CimInstance Win32_Processor | Select-Object -First 1).Architecture -eq 12 } catch { return $env:PROCESSOR_ARCHITECTURE -eq "ARM64" }
}
function Get-MemoryGB { [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB) }
function Get-FreeDiskGB {
    # Docker Desktop keeps its images on the system drive.
    $drive = New-Object System.IO.DriveInfo($env:SystemDrive)
    [math]::Floor($drive.AvailableFreeSpace / 1GB)
}
function Test-PortFree([int]$Port) {
    try {
        $listener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, $Port)
        $listener.ExclusiveAddressUse = $true
        $listener.Start()
        $listener.Stop()
        return $true
    } catch { return $false }
}
function Test-Writable {
    $probe = Join-Path $script:Root "zevs-write-test"
    try {
        Set-Content -LiteralPath $probe -Value "x" -ErrorAction Stop
        Remove-Item -LiteralPath $probe -ErrorAction Stop
        return $true
    } catch { return $false }
}

# ------------------------------------------------------------------ WSL (the tests replace these)
# Nothing here needs administrator rights, runs wsl.exe (Windows has a stand-in of that name which can wait for a
# key) or reads a translated text.

# The WSL of today installs here; the version of its program is the version of WSL.
function Get-WslFolder {
    $programs = if ($env:ProgramW6432) { $env:ProgramW6432 } else { $env:ProgramFiles }
    Join-Path $programs "WSL"
}
function Get-WslVersion {
    $path = Join-Path (Get-WslFolder) "wsl.exe"
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    $info = (Get-Item -LiteralPath $path).VersionInfo
    return New-Object version($info.FileMajorPart, $info.FileMinorPart, $info.FileBuildPart)
}
# The Windows parts WSL needs: "Virtual Machine Platform", before Windows 11 also "Windows Subsystem for Linux".
# 1 on, 2 or 3 when one of them is off or not there; $null when Windows does not say.
function Get-VmPlatform {
    $names = @("VirtualMachinePlatform")
    if ((Get-WindowsBuild) -lt 22000) { $names += "Microsoft-Windows-Subsystem-Linux" }
    $filter = ($names | ForEach-Object { "Name='$_'" }) -join " OR "
    try { $states = @((Get-CimInstance Win32_OptionalFeature -Filter $filter -ErrorAction Stop).InstallState) }
    catch { return $null }
    foreach ($state in 2, 3) { if ($states -contains $state) { return $state } }
    return $states[0]
}
# The Linux distributions of this user (Docker's own are among them).
function Get-WslDistributions {
    @(Get-ChildItem -LiteralPath "HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss" -ErrorAction SilentlyContinue).Count
}
function Test-WslRunning { [bool](Get-Process -Name "vmmem", "vmmemWSL" -ErrorAction SilentlyContinue) }
# A company can forbid WSL (policy "Allow the Windows Subsystem For Linux").
function Test-WslForbidden {
    $value = Get-ItemProperty -LiteralPath "HKLM:\SOFTWARE\Policies\WSL" -Name "AllowWSL" -ErrorAction SilentlyContinue
    return $null -ne $value -and $value.AllowWSL -eq 0
}
# Someone who set Docker Desktop to Hyper-V needs no WSL.
function Get-DockerSettingsFiles { @("settings-store.json", "settings.json" | ForEach-Object { Join-Path "$env:APPDATA" "Docker\$_" }) }
function Test-HyperVBackend {
    foreach ($file in Get-DockerSettingsFiles) {
        if (-not (Test-Path -LiteralPath $file)) { continue }
        try { return (Get-Content -LiteralPath $file -Raw | ConvertFrom-Json).wslEngineEnabled -eq $false }
        catch { return $false }
    }
    return $false
}
function Test-Network { [System.Net.NetworkInformation.NetworkInterface]::GetIsNetworkAvailable() }
# When Windows was last started, as a number: it changes with "Restart".
function Get-BootTime { (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().Ticks }
function Get-PowerShellExe { Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe" }
function Get-WslExe { Join-Path $env:SystemRoot "System32\wsl.exe" }
# The commands that run with administrator rights, as one line without double quotes. "install" adds what is
# missing and no Linux distribution; "update" makes an old WSL new. When the Microsoft Store way fails, the same
# is tried as a download from the web. The exit code: 0 done, 3010 done and Windows must restart, otherwise the
# code with which wsl.exe failed. No command is called by name, so no file of the person's folders or of the PATH
# can run with these rights; the first line keeps the modules to Windows' own as a second guard.
function Get-WslScript([string[]]$Steps, [string]$Wsl = (Get-WslExe)) {
    $exe = $Wsl.Replace("'", "''")
    $lines = @(
        "`$env:PSModulePath = `$PSHOME + '\Modules'"
        "`$r = 0"
        "`$good = 0, 3010, 1641"
        "function w(`$a) { & '$exe' @a; if (`$good -notcontains `$LASTEXITCODE) { & '$exe' @a --web-download }; if (`$good -notcontains `$LASTEXITCODE) { `$c = 1; if (`$LASTEXITCODE) { `$c = `$LASTEXITCODE }; [Console]::WriteLine('It did not work (code ' + `$c + '); the messages are above. Press Enter to close this window.'); [void][Console]::ReadLine(); exit `$c }; if (`$LASTEXITCODE -ne 0) { `$script:r = 3010 } }"
        "[Console]::WriteLine('Installing the Windows part WSL. This can take some minutes; do not close this window.')"
    )
    foreach ($step in $Steps) {
        if ($step -eq "install") { $lines += "w @('--install', '--no-distribution')" }
        if ($step -eq "update") { $lines += "w @('--update')" }
    }
    $lines += "exit `$r"
    return $lines -join "; "
}
# Runs a script with administrator rights: Windows asks in its own window. Error is Windows' number when it did
# not start (1223: refused or closed; 1260: forbidden by a rule).
function New-ElevatedStart([string]$Script) {
    $start = New-Object System.Diagnostics.ProcessStartInfo((Get-PowerShellExe), "-NoProfile -ExecutionPolicy Bypass -Command `"$Script`"")
    $start.UseShellExecute = $true
    $start.Verb = "runas"
    return $start
}
function Invoke-Elevated([string]$Script) {
    try {
        $process = [System.Diagnostics.Process]::Start((New-ElevatedStart $Script))
        $process.WaitForExit()
        return @{ Code = $process.ExitCode; Error = 0 }
    } catch {
        $cause = $_.Exception
        while ($cause -and -not ($cause -is [System.ComponentModel.Win32Exception])) { $cause = $cause.InnerException }
        $number = if ($cause) { $cause.NativeErrorCode } else { -1 }
        return @{ Code = -1; Error = $number }
    }
}

# ------------------------------------------------------------------ programs (the tests replace these)
# Docker Desktop installs for all users or, its own default now, for one user.
function Get-DockerFolders {
    @((Join-Path "$env:ProgramFiles" "Docker\Docker"), (Join-Path "$env:LOCALAPPDATA" "Programs\DockerDesktop"))
}
function Find-Docker {
    $command = Get-Command docker -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { return $command.Source }
    foreach ($folder in Get-DockerFolders) {
        $path = Join-Path $folder "resources\bin\docker.exe"
        if (Test-Path -LiteralPath $path) {
            # Installed a moment ago: this window does not know the new search path yet.
            $env:Path = (Split-Path $path) + ";" + $env:Path
            return $path
        }
    }
    return $null
}
# Asks Docker something. The answer as lines; $null when Docker answered with an error.
function Read-Docker([string[]]$Arguments) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $lines = & docker @Arguments 2>$null
    $ok = $LASTEXITCODE -eq 0
    $ErrorActionPreference = $old
    if (-not $ok) { return $null }
    return , @($lines | Where-Object { $_ } | ForEach-Object { "$_" })
}
# Runs docker, copies its output to the screen and the log, returns the exit code.
function Invoke-Docker([string[]]$Arguments) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $script:DockerOutput = New-Object System.Collections.ArrayList
    # Docker writes UTF-8; read as the console's own code page, other letters and signs come out broken
    $encoding = $null
    try {
        try { $encoding = [Console]::OutputEncoding; [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
        & docker @Arguments 2>&1 | ForEach-Object {
            # a line from the error stream comes as an error record; "$_" of an empty one is the name of a .NET type
            $line = if ($_ -is [System.Management.Automation.ErrorRecord]) { "$($_.Exception.Message)" } else { "$_" }
            Write-Host $line
            [void]$script:DockerOutput.Add($line)
            Add-Content -LiteralPath $script:LogFile -Value $line -Encoding UTF8
        }
        $code = $LASTEXITCODE
    } finally {
        # also after Ctrl+C: the console keeps its code page when this script has ended
        if ($encoding) { try { [Console]::OutputEncoding = $encoding } catch { } }
        $ErrorActionPreference = $old
    }
    return $code
}
# Downloads the images. Not redirected, so that Docker shows its progress bars in this window.
function Invoke-Pull {
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & docker compose --profile forecast pull | Out-Host
    $code = $LASTEXITCODE
    $ErrorActionPreference = $old
    return $code
}
function Test-DockerRunning {
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & docker info *> $null
    $ok = $LASTEXITCODE -eq 0
    $ErrorActionPreference = $old
    return $ok
}
function Test-Winget { [bool](Get-Command winget -ErrorAction SilentlyContinue) }
function Install-DockerWithWinget {
    # Started directly, not through a PowerShell pipe: a question without a line end would stay invisible there.
    # "--override" replaces winget's own installer switches, which would accept Docker's terms for the person.
    $arguments = 'install --exact --id Docker.DockerDesktop --source winget --override "install --quiet --backend=wsl-2"'
    $process = Start-Process -FilePath "winget" -ArgumentList $arguments -NoNewWindow -Wait -PassThru
    return $process.ExitCode
}
function Start-DockerDesktop {
    foreach ($folder in Get-DockerFolders) {
        $path = Join-Path $folder "Docker Desktop.exe"
        if (Test-Path -LiteralPath $path) {
            Start-Process -FilePath $path
            return $true
        }
    }
    return $false
}
function Open-Page([string]$Url) { Start-Process $Url }
function Read-Answer([string]$Question) { Read-Host $Question }
function Wait-Seconds([int]$Seconds) { Start-Sleep -Seconds $Seconds }
function Test-WebUp([int]$Port) {
    try {
        $reply = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Uri "http://127.0.0.1:$Port/api/health"
        return $reply.StatusCode -eq 200
    } catch { return $false }
}
function Initialize-Env { & (Join-Path $script:Root "start.ps1") env -Checked | Out-Host }

function Test-Yes([string]$Answer) { "$Answer".Trim().ToLower() -in @("y", "yes") }

# Opens the page with a one-time link while no own password was chosen; $false when there is none to give. The link
# never goes into the log, and it is shown only when no browser can be opened.
function Show-FirstPage([int]$Port) {
    $found = Read-Docker @("compose", "exec", "-T", "platform-api", "python", "-m", "platform_api.sign_in", "first-link")
    $value = "$(@($found)[0])".Trim()
    if ($value -notmatch "^[A-Za-z0-9_-]{43}$") { return $false }
    $link = "http://127.0.0.1:$Port/welcome#once=$value"
    Write-Step "   Choose your own password on the page that opens. The link works once, for 10 minutes."
    try { Open-Page $link }
    catch { Write-Host "No browser could be opened. Open this address yourself: $link" }
    return $true
}

# ------------------------------------------------------------------ the file .env
function Get-EnvValue([string]$Name, [string]$Folder = $script:Root) {
    $file = Join-Path $Folder ".env"
    if (-not (Test-Path -LiteralPath $file)) { return "" }
    foreach ($line in [System.IO.File]::ReadAllLines($file)) {
        if ($line.StartsWith("$Name=")) { return $line.Substring($Name.Length + 1).Trim() }
    }
    return ""
}
# A file is never emptied and then filled: the new content is written next to it, read back and only then put in
# its place. A full disk or a break leaves the old file as it was.
function Write-NewFile([string]$Path, [string]$Text) {
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding $false))
}
function Set-FileText([string]$File, [string]$Text) {
    $new = "$File.new"
    try {
        Write-NewFile $new $Text
        if ([System.IO.File]::ReadAllText($new) -cne $Text) { throw "the new copy of $File is incomplete" }
        if (Test-Path -LiteralPath $File) { [System.IO.File]::Replace($new, $File, [NullString]::Value) }
        else { [System.IO.File]::Move($new, $File) }
    } catch {
        if (Test-Path -LiteralPath $new -PathType Leaf) { Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue }
        throw
    }
}

# Writes the line NAME=value into .env; an empty value removes the line. -Mark notes that the installer set it.
function Set-EnvValue([string]$Name, [string]$Value, [switch]$Mark) {
    $file = Join-Path $script:Root ".env"
    if (-not (Test-Path -LiteralPath $file)) { return }
    $old = @([System.IO.File]::ReadAllLines($file))
    $note = "$($script:Marker)$Name=$Value"
    $lines = @($old | Where-Object { -not ($_.StartsWith("$Name=") -or $_.StartsWith("$($script:Marker)$Name=")) })
    if ($Value) {
        $set = @($old | Where-Object { $_.StartsWith("$Name=") })
        if ($set.Count -eq 1 -and $set[0] -ceq "$Name=$Value" -and (($old -ccontains $note) -eq [bool]$Mark)) { return }
        if ($Mark) { $lines += $note }
        $lines += "$Name=$Value"
    } elseif ($lines.Count -eq $old.Count) { return }
    $keys = "$($old | Where-Object { $_.StartsWith('PLATFORM_SECRETS_KEY=') })"
    try {
        if ("$($lines | Where-Object { $_.StartsWith('PLATFORM_SECRETS_KEY=') })" -cne $keys) { throw "the key line would change" }
        Set-FileText $file (($lines -join "`n") + "`n")
    } catch {
        Stop-Install "Could not write the file .env; it is unchanged." "Free some disk space and close programs that have the file open, then double-click again."
    }
}

# .env holds the keys: only this user (and Windows itself) may read it.
function Get-IcaclsPath { Join-Path $env:SystemRoot "System32\icacls.exe" }
function Protect-File([string]$Path) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $ok = $false
    try {
        $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        & (Get-IcaclsPath) $Path /inheritance:r /grant:r "*${sid}:(F)" "*S-1-5-18:(F)" *> $null
        $ok = $LASTEXITCODE -eq 0
    } catch { }
    $ErrorActionPreference = $old
    return $ok
}
# At every run: a copied .env keeps the rights of the folder it was copied into.
function Protect-Env {
    $file = Join-Path $script:Root ".env"
    if ((Test-Path -LiteralPath $file) -and -not (Protect-File $file)) {
        Write-Step "Other users of this computer may be able to read .env"
    }
}
function Get-ProfileFolder { $env:USERPROFILE }
# install.ps1 asks for administrator rights: others should not be able to change it. Asked once for a folder.
function Test-Folder {
    $mine = "$(Get-ProfileFolder)".TrimEnd("\")
    $here = $script:Root.TrimEnd("\")
    if ($mine -and "$here\".StartsWith("$mine\", [System.StringComparison]::OrdinalIgnoreCase)) { return }
    if ((Test-Path -LiteralPath $script:FolderNote) -and "$(Get-Content -LiteralPath $script:FolderNote -TotalCount 1 -Encoding UTF8)".Trim() -eq $here) { return }
    Write-Host ""
    Write-Host "Other people who use this computer can change files in this folder. Your own user folder is safer."
    if (-not (Test-Yes (Read-Answer "Go on in this folder? (yes/no)"))) {
        Stop-Install "Nothing was installed, as you chose." "Move the whole folder to $($script:OneFolder), then double-click again."
    }
    Set-FileText $script:FolderNote "$here`r`n"
}
function Test-OneDrive {
    foreach ($cloud in @($env:OneDrive, $env:OneDriveCommercial, $env:OneDriveConsumer)) {
        if ($cloud -and $script:Root.StartsWith($cloud, [System.StringComparison]::OrdinalIgnoreCase)) {
            Write-Step "Note: this folder is in OneDrive, so .env with your keys is copied to the cloud. Better move the folder to $($script:OneFolder)."
            return
        }
    }
}

# ------------------------------------------------------------------ steps
function Get-WebPort {
    $port = Get-EnvValue "PLATFORM_WEB_PORT"
    if ($port -match "^\d+$") { return [int]$port }
    return 3400
}

function Test-Computer {
    Write-Step "1 of 5: looking at this computer (nothing is changed yet)."
    if (-not (Test-Windows64)) { Stop-Install "Zevs needs 64-bit Windows." "Use a computer with 64-bit Windows 10 or 11." }
    $build = Get-WindowsBuild
    $minimum = if ($build -ge 22000) { $script:MinBuild11 } else { $script:MinBuild10 }
    if ($build -lt $minimum) {
        Stop-Install "This Windows (build $build) is older than Docker Desktop supports." "Run Windows Update until the build is $minimum or higher, then double-click again."
    }
    if (-not (Test-Virtualisation)) {
        Stop-Install "Virtualisation is switched off in this computer." "Switch on virtualisation (Intel VT-x or AMD-V) in the BIOS/UEFI settings, then double-click again."
    }
    if (-not (Test-ArmProcessor)) { Test-Needs "download" }
}

# Has this version been installed here before?
function Test-Installed {
    if (-not (Test-Path -LiteralPath $script:StateFile)) { return $false }
    return "$(Get-Content -LiteralPath $script:StateFile -TotalCount 1)".Trim() -eq "installed $(Get-Version)"
}

# Were the images of this version installed here before? A line "images X" of the state file names them when
# they are not those of the installed version.
function Test-SameImages {
    if (-not (Test-Path -LiteralPath $script:StateFile)) { return $false }
    $lines = @(Get-Content -LiteralPath $script:StateFile)
    if ("$($lines[0])".Trim() -notmatch "^installed (\S+)$") { return $false }
    $images = $Matches[1]
    foreach ($line in $lines) { if ("$line".Trim() -match "^images (\S+)$") { $images = $Matches[1] } }
    return $images -eq (Get-ImagesVersion)
}

# The computer's memory and free disk for the way that is about to be taken.
function Test-Needs([string]$Way) {
    $memory = Get-MemoryGB
    $least = $script:MinMemoryGB[$Way]
    $what = if ($Way -eq "build") { "building Zevs here" } else { "Zevs" }
    if ($memory -lt $least) {
        Stop-Install "This computer has $memory GB of memory; $what needs a computer with at least $least GB." "Use a computer with more memory."
    }
    $disk = Get-FreeDiskGB
    $need = $script:MinDiskGB[$Way]
    if ($disk -lt $need -and -not (Test-SameImages)) {
        Stop-Install "Drive $env:SystemDrive has $disk GB free; $what needs about $need GB." "Free some space, then double-click again."
    }
}

# Docker's own memory and processors: @(GB, count), or $null when it does not say.
function Get-DockerFigures {
    $out = Read-Docker @("info", "--format", "{{.MemTotal}} {{.NCPU}}")
    if ($null -eq $out -or "$($out[0])" -notmatch "^(\d+) (\d+)") { return $null }
    return , @([math]::Round([double]$Matches[1] / 1GB, 1), [int]$Matches[2])
}

function Test-DockerMemory([string]$Way) {
    $figures = Get-DockerFigures
    if ($null -eq $figures) { return }
    $least = $script:MinDockerMemoryGB[$Way]
    # Docker reports a little less than it was given
    if ($figures[0] -lt $least - 0.7) {
        $what = if ($Way -eq "build") { "building Zevs here" } else { "Zevs" }
        Stop-Install "Docker has $($figures[0]) GB of memory; $what needs at least $least GB." "Give Docker more memory (Docker Desktop, Settings, Resources; with WSL the file .wslconfig), or use a computer with more memory."
    }
}

# What the installer wants to have in .env for the Docker there is: NAME -> value, "" = no line. Values the person
# wrote are not in it. Docker refuses a container that asks for more processors than there are; with little memory
# the forecaster gets two batch workers instead of six and both large parts get lower memory limits.
function Get-PlannedValues {
    $plan = [ordered]@{}
    $figures = Get-DockerFigures
    if ($null -eq $figures) { return $plan }
    $small = $figures[0] -lt $script:FullForecastGB
    $count = $figures[1]
    $want = @{
        FORECASTER_BATCH_WORKERS = $(if ($small) { "2" } else { "" })
        FORECASTER_CPUS          = $(if ($count -ge 1 -and $count -lt 4) { "$count" } else { "" })
        BACKTESTER_CPUS          = $(if ($count -eq 1) { "1" } else { "" })
        BACKTESTER_MEM           = $(if ($small) { "1536m" } else { "" })
        FORECASTER_MEM           = $(if ($small) { "2560m" } else { "" })
        PREMIUM_LAB_CPUS         = $(if ($count -eq 1) { "1" } else { "" })
        PREMIUM_LAB_MEM          = $(if ($figures[0] -lt 7) { "1g" } else { "$([int][math]::Floor([math]::Min(6.0, [math]::Max(2.0, $figures[0] - 6)) * 1024))m" })
    }
    $file = Join-Path $script:Root ".env"
    $lines = @()
    if (Test-Path -LiteralPath $file) { $lines = @([System.IO.File]::ReadAllLines($file)) }
    foreach ($name in $script:SizedNames) {
        $value = Get-EnvValue $name
        if ($value -and -not ($lines -ccontains "$($script:Marker)$name=$value")) { continue }
        $plan[$name] = $want[$name]
    }
    return $plan
}

function Set-ProcessorLimits {
    $plan = Get-PlannedValues
    foreach ($name in @($plan.Keys)) { Set-EnvValue $name $plan[$name] -Mark }
}

function Test-OwnStack {
    if (-not (Find-Docker)) { return $false }
    $ids = Read-Docker @("compose", "ps", "-q", "platform-web")
    return [bool]$ids
}

function Test-Port {
    $port = Get-WebPort
    if (-not (Test-PortFree $port) -and -not (Test-OwnStack)) {
        Stop-Install "Port $port is already used by another program." "Close that program, or write another number after PLATFORM_WEB_PORT= in the file .env, then double-click again."
    }
}

# What WSL still needs: the steps for Get-WslScript (none: it is ready).
function Get-WslSteps {
    if (Test-HyperVBackend) { return , @() }
    $version = Get-WslVersion
    $platform = Get-VmPlatform
    $off = $platform -eq 2 -or $platform -eq 3
    if ($null -eq $version) {
        # an old WSL of Windows itself may hold distributions: it is made new as well
        if ((Get-WslDistributions) -gt 0) { return , @("install", "update") }
        return , @("install")
    }
    if ($version -lt $script:WslMinimum) {
        if ($off) { return , @("install", "update") }
        return , @("update")
    }
    if ($off) { return , @("install") }
    return , @()
}

# What an earlier run noted before its restart, or $null.
function Get-WslNote {
    if (-not (Test-Path -LiteralPath $script:WslFile)) { return $null }
    $lines = @(Get-Content -LiteralPath $script:WslFile)
    $boot = [long]0
    if (-not [long]::TryParse("$($lines[0])", [ref]$boot)) { return $null }
    return @{ Boot = $boot; Docker = "$($lines[1])".Trim() -eq "docker" }
}
function Set-WslNote([bool]$Docker) {
    $text = "$(Get-BootTime)`r`n"
    if ($Docker) { $text += "docker`r`n" }
    Set-FileText $script:WslFile $text
}
function Remove-WslNote {
    if (Test-Path -LiteralPath $script:WslFile) { Remove-Item -LiteralPath $script:WslFile -Force -ErrorAction SilentlyContinue }
}

# What the person has to double-click after a restart. Every setup file puts the script of the Zevs icon here, and its
# last page names the icon too; after "Update Zevs" the person has no setup file at all.
function Get-AgainName {
    if (Test-Path -LiteralPath (Join-Path $script:Root "zevs-setup-start.cmd")) {
        return "the Zevs icon in the Start menu"
    }
    return "'Install Zevs'"
}

function Stop-ForWslRestart {
    Stop-Install "Windows has to restart once to finish WSL. That is normal." "Restart the computer, then double-click $(Get-AgainName) again. It goes on from here."
}

# What must be said before WSL is touched: nothing can be done where it is forbidden or without internet.
function Test-WslPossible {
    if (Test-WslForbidden) {
        Stop-Install "Your organisation has switched off the Windows part WSL on this computer." "Ask your IT department to allow WSL, then double-click again."
    }
    if (-not (Test-Network)) {
        Stop-Install "WSL has to be downloaded, and this computer has no internet connection." "Connect to the internet, then double-click again."
    }
}

# Installs or updates WSL. True when Windows must restart before it works.
function Install-Wsl([string[]]$Steps) {
    $platform = Get-VmPlatform
    $off = $platform -eq 2 -or $platform -eq 3
    Write-Step "   Installing the Windows part WSL. Windows asks for permission in its own window."
    Write-Host "This can take some minutes. Windows may need one restart afterwards; that is normal."
    $result = Invoke-Elevated (Get-WslScript $Steps)
    if ($result.Error -eq 1223) {
        Stop-Install "Windows did not get the permission to install WSL." "Double-click again and answer yes in the Windows window. A standard account needs an administrator's password there."
    }
    if ($result.Error -eq 1260) {
        Stop-Install "A rule of your organisation does not let WSL be installed." "Ask your IT department to install WSL, then double-click again."
    }
    if ($result.Error -ne 0 -or $result.Code -notin @(0, 3010)) {
        if (-not (Test-Network)) {
            Stop-Install "WSL has to be downloaded, and this computer has no internet connection." "Connect to the internet, then double-click again."
        }
        $code = if ($result.Error) { $result.Error } else { $result.Code }
        Stop-Install "WSL could not be installed (code $code)." "Restart Windows once and run Windows Update, check that downloads from Microsoft are not blocked, then double-click again. By hand: PowerShell as administrator, wsl --install --no-distribution"
    }
    if ($off -or $result.Code -eq 3010) { return $true }
    $version = Get-WslVersion
    return $null -eq $version -or $version -lt $script:WslMinimum
}

# Updating stops every running Linux distribution: the person decides.
function Confirm-WslUpdate([string[]]$Steps) {
    if ($Steps -notcontains "update") { return }
    if ((Get-WslDistributions) -eq 0 -and -not (Test-WslRunning)) { return }
    Write-Host ""
    Write-Host "WSL on this computer is too old and has to be updated. That stops Linux windows and programs"
    Write-Host "which run in WSL now. Their files and settings stay. Save your work there first."
    if (-not (Test-Yes (Read-Answer "Update WSL now? (yes/no)"))) {
        Stop-Install "WSL was not updated, as you chose." "Zevs needs a newer WSL. Save your work in Linux, then double-click again."
    }
}

# Winget's part of the installation. $Waiting: WSL still needs its restart, which is said in any case.
function Add-DockerDesktop([bool]$Waiting) {
    if (-not (Test-Winget)) {
        Write-Step "   This Windows has no 'winget'. Opening Docker's download page."
        Open-Page $script:DockerPage
        Read-Answer "Download and install Docker Desktop from that page, then press Enter here" | Out-Null
        if (-not $Waiting -and -not (Find-Docker)) {
            Stop-Install "Docker Desktop is still not installed." "Install it from $($script:DockerPage), restart if asked, then double-click again."
        }
        return
    }
    Write-Step "   Installing Docker Desktop with winget (answer its questions; Windows may ask for permission)."
    Write-Host "This can take some minutes."
    $code = Install-DockerWithWinget
    # 3010 and winget's codes 0x8A150109 to 0x8A15010B: a restart is needed. 0x8A15010C: cancelled.
    $restart = $code -in @(3010, -1978334967, -1978334966, -1978334965)
    if ($Waiting) {
        if ($code -eq -1978334964) { Set-WslNote $false }
        if ($code -ne 0 -and -not $restart) { Write-Step "   Docker Desktop is not installed yet (code $code); this is done after the restart." }
        return
    }
    if ($restart) {
        Set-Content -LiteralPath $script:StateFile -Value "docker-installed-restart-needed"
        Stop-Install "Windows has to restart for Docker Desktop." "Restart the computer, then double-click $(Get-AgainName) again. It goes on from here."
    }
    if ($code -eq -1978334964) {
        Stop-Install "The installation of Docker Desktop was cancelled." "Double-click again when you want to install it."
    }
    if ($code -ne 0) {
        Stop-Install "winget could not install Docker Desktop (code $code)." "Install it from $($script:DockerPage), then double-click again."
    }
    Set-Content -LiteralPath $script:StateFile -Value "docker-installed"
    if (-not (Find-Docker)) {
        Stop-Install "Docker Desktop is installed but not ready yet." "Restart the computer, then double-click $(Get-AgainName) again."
    }
}

# Step 2: WSL and Docker Desktop, with one question for both and at most one restart for both.
function Install-Docker {
    # asking Windows about its parts can take a while
    Write-Host "Looking at Docker and WSL ..."
    $docker = [bool](Find-Docker)
    # a running engine shows that everything it needs is there
    if ($docker -and (Test-DockerRunning)) {
        Remove-WslNote
        Write-Step "2 of 5: Docker is installed."
        return
    }
    $note = Get-WslNote
    if ($note -and [math]::Abs((Get-BootTime) - $note.Boot) -lt [timespan]::FromMinutes(2).Ticks) {
        Stop-Install "Windows has not been restarted since WSL was installed." "Restart the computer, then double-click $(Get-AgainName) again. Choose Restart, not Shut down."
    }
    $steps = Get-WslSteps
    if ($note) {
        Remove-WslNote
        # no second installation by itself: that could go round for ever
        if ($steps.Count) {
            Stop-Install "WSL still does not work after the restart." "Double-click again to install it once more. If this message comes back: open PowerShell as administrator, run  wsl --install --no-distribution  (if that fails, add --web-download), restart Windows, then double-click again."
        }
    }
    $agreed = $note -and $note.Docker
    if ($docker) { Write-Step "2 of 5: Docker is installed." }
    else { Write-Step "2 of 5: Docker is not installed." }
    if (-not $docker -and -not $agreed) {
        Write-Host ""
        Write-Host "Zevs needs Docker Desktop, a free program for personal use and small companies."
        Write-Host "Larger companies need a paid Docker subscription. Docker's terms: $($script:TermsUrl)"
        Write-Host "This installer does not accept them for you: Docker Desktop asks you when it starts."
    }
    if ($steps.Count) {
        Test-WslPossible
        Write-Host ""
        Write-Host "Docker Desktop runs on WSL, a part of Windows made by Microsoft. It is missing or too old here."
        Write-Host "It is installed without a Linux distribution; yours, if you have one, is not changed."
    }
    if (-not $docker -and -not $agreed) {
        $question = if ($steps.Count) { "Zevs needs Docker Desktop and the Windows part WSL. Install them now? (yes/no)" } else { "Install Docker Desktop now? (yes/no)" }
        if (-not (Test-Yes (Read-Answer $question))) {
            Stop-Install "Docker Desktop was not installed, as you chose." "Zevs cannot run without it. Double-click again when you want to install it."
        }
    } elseif ($steps.Count) {
        if (-not (Test-Yes (Read-Answer "Zevs needs the Windows part WSL. Install it now? (yes/no)"))) {
            Stop-Install "WSL was not installed, as you chose." "Docker Desktop cannot run without it. Double-click again when you want to install it."
        }
    }
    $restart = $false
    if ($steps.Count) {
        Confirm-WslUpdate $steps
        $restart = Install-Wsl $steps
        # noted before Docker's installer runs, in case that one restarts Windows itself
        if ($restart) { Set-WslNote (-not $docker) }
    }
    if (-not $docker) { Add-DockerDesktop $restart }
    if ($restart) { Stop-ForWslRestart }
}

# 'Start Zevs' uses it too, with words of its own.
function Start-Engine([string]$Running = "3 of 5: Docker is running.", [string]$Starting = "3 of 5: starting Docker Desktop. The first time it shows its terms in its own window: read and answer there.") {
    if (Test-DockerRunning) {
        Write-Step $Running
        return
    }
    Write-Step $Starting
    if (-not (Start-DockerDesktop)) {
        Stop-Install "Docker is not running and Docker Desktop was not found." "Start Docker yourself, then double-click again."
    }
    for ($waited = 0; $waited -lt $script:EngineWaitSeconds; $waited += 5) {
        Wait-Seconds 5
        if (Test-DockerRunning) { return }
    }
    Stop-Install "Docker did not start within $([int]($script:EngineWaitSeconds / 60)) minutes." "Open Docker Desktop, finish what it asks (terms, WSL update, restart), then double-click again."
}

function Test-SameFolder([string]$One, [string]$Other) {
    return $One.TrimEnd("\", "/") -eq $Other.TrimEnd("\", "/")
}

function Confirm-NewKeys([string]$What, [string]$Fix) {
    Write-Step "   $What $Fix"
    Write-Host ""
    Write-Host "To go on with new keys instead, type $($script:NewKeysWord)."
    Write-Host "Zevs can then no longer use the stored exchange keys; you must save them again."
    $answer = Read-Answer "Type $($script:NewKeysWord) to go on with new keys, or press Enter to stop"
    if ("$answer" -cne $script:NewKeysWord) { Stop-Install $What $Fix }
    $script:NewKeysConfirmed = $true
}

# A second folder must not take over an installation: its keys would not open what is stored.
function Test-Installation {
    $volumes = Read-Docker @("volume", "ls", "-q", "--filter", $script:OwnLabel)
    $folders = Read-Docker @("ps", "-a", "--filter", $script:OwnLabel, "--format", $script:FolderFormat)
    if ($null -eq $volumes -or $null -eq $folders) {
        Stop-Install "Docker did not say whether Zevs is installed already." "Check that Docker is running, then try again."
    }
    $script:Existing = $volumes.Count -gt 0
    $other = @($folders | Where-Object { -not (Test-SameFolder $_ $script:Root) }) | Select-Object -First 1
    if (-not (Test-Path -LiteralPath (Join-Path $script:Root ".env"))) {
        if ($volumes.Count -eq 0) { return }
        $where = if ($other) { "in $other" } else { "on this computer" }
        Confirm-NewKeys "Zevs is already installed $where." "Copy the file .env from the old folder into this folder, then double-click again."
        return
    }
    if (-not $other) { return }
    $old = Get-EnvValue "PLATFORM_SECRETS_KEY" $other
    if ($old -and $old -ne (Get-EnvValue "PLATFORM_SECRETS_KEY")) {
        Confirm-NewKeys "Zevs was installed from $other, and the file .env here has other keys." "Copy the file .env from there into this folder, then double-click again."
        return
    }
    Write-Step "   Zevs on this computer was installed from another folder: $other"
    if (-not (Test-Yes (Read-Answer "Go on from this folder? (yes/no)"))) {
        Stop-Install "Nothing was changed." "Use the folder $other, or double-click here again and answer yes."
    }
}

# images.lock.yml of another version (left over when a release was unpacked over an older one).
function Test-LockVersion {
    $lock = Join-Path $script:Root $script:LockName
    if (-not (Test-Path -LiteralPath $lock)) { return }
    $version = Get-ImagesVersion
    $wrong = @(Get-Content -LiteralPath $lock | Where-Object { $_ -match "^\s+image: " -and $_ -notlike "*:$version@sha256:*" })
    if ($wrong.Count) {
        Stop-Install "$($script:LockName) in this folder belongs to another version than $(Get-Version)." "Unpack the release ZIP into an empty folder, copy your .env into it and run the installer there."
    }
}

function Get-TargetNodeImage {
    $lock = Join-Path $script:Root $script:LockName
    if ((Test-Path -LiteralPath $lock) -and -not (Test-ArmProcessor)) {
        foreach ($line in Get-Content -LiteralPath $lock) {
            if ($line -match "^\s+image: (\S+/zevs-node:\S+)") { return $Matches[1] }
        }
    }
    return "ghcr.io/alertx1978/zevs-node:$(Get-ImagesVersion)"
}

# The files the next `up` of the installer reads, in order: the fixed images come last and win.
function Get-OwnFiles { @($script:OverrideNames | Where-Object { Test-Path -LiteralPath (Join-Path $script:Root $_) }) }
function Get-NextFiles {
    $files = @("docker-compose.yml") + @(Get-OwnFiles)
    $lock = Join-Path $script:Root $script:LockName
    if ((Test-Path -LiteralPath $lock) -and -not (Test-ArmProcessor) -and -not (Test-BuiltHere)) { $files += $script:LockName }
    return $files
}

# @(id, settings hash, folder) of a running node, @() when there is none, $null when Docker did not say.
function Get-NodeContainer([string]$Service) {
    $format = '{{.ID}}|{{.Label `com.docker.compose.config-hash`}}|' + $script:FolderFormat
    $rows = Read-Docker @("ps", "--filter", $script:OwnLabel, "--filter", "label=com.docker.compose.service=$Service", "--format", $format)
    if ($null -eq $rows) { return $null }
    if ($rows.Count -eq 0) { return , @() }
    return , @("$($rows[0])".Split("|", 3))
}

# The settings hash each node would have after `up`: service -> hash. -Files @() means "as .env says" (start).
function Get-NextHashes([string[]]$Files) {
    $arguments = @("compose")
    foreach ($file in $Files) { $arguments += @("-f", $file) }
    $out = Read-Docker ($arguments + @("config", "--hash", ($script:Services -join ",")))
    $hashes = @{}
    foreach ($line in @($out)) { if ("$line" -match "^(\S+) (\S+)$") { $hashes[$Matches[1]] = $Matches[2] } }
    return $hashes
}

# The strategies of a node: Loaded and Missing (id -> name), Wanted (their number); $null when it cannot say.
# A strategy is loaded only when all its coins are (deployment_report.py).
function Get-Deployments([string]$Id) {
    $encoding = $null
    try { $encoding = [Console]::OutputEncoding; [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
    $out = Read-Docker @("exec", $Id, "python", "/app/deployment_report.py")
    if ($encoding) { try { [Console]::OutputEncoding = $encoding } catch { } }
    if ($null -eq $out) { return $null }
    $loaded = [ordered]@{}
    $missing = [ordered]@{}
    $wanted = $null
    foreach ($line in $out) {
        if ($line -match "^loaded (\S+) (.*)$") { $loaded[$Matches[1]] = $Matches[2] }
        elseif ($line -match "^missing (\S+) (.*)$") { $missing[$Matches[1]] = $Matches[2] }
        elseif ($line -match "^report wanted=(\d+) loaded=\d+") { $wanted = [int]$Matches[1] }
    }
    if ($null -eq $wanted) { return $null }
    return @{ Loaded = $loaded; Missing = $missing; Wanted = $wanted }
}

# What "Update Zevs" asked the person about (ZEVS_UPDATE_AGREED): "none" or "node:id,...". $true only when nothing
# runs that is not in it; "unknown", an empty value and anything else mean: ask again.
function Test-Agreed([string[]]$Running) {
    $value = "$env:ZEVS_UPDATE_AGREED"
    if ($value -ceq "none") { return $Running.Count -eq 0 }
    if ($value -cnotmatch "^(node|node-mainnet):[^,:\s]+(,(node|node-mainnet):[^,:\s]+)*\z") { return $false }
    $agreed = $value.Split(",")
    foreach ($one in $Running) { if ($agreed -cnotcontains $one) { return $false } }
    return $true
}

# Compose makes a node again when its settings hash differs: strategies stop. Ask before anything is changed or
# downloaded. Also notes what runs now, for Test-Returned. Used by the installer and by start.
function Test-RunningStrategies([string[]]$Files, [switch]$ForStart) {
    $script:Before = [ordered]@{}
    $hashes = $null
    $change = $false
    $unknown = $false
    $unread = $false
    $running = @()
    $real = @()
    foreach ($service in $script:Services) {
        $nothing = @{ Kind = "unread"; Loaded = @{}; Missing = @{} }
        $container = Get-NodeContainer $service
        if ($null -eq $container) { $unknown = $true; $script:Before[$service] = $nothing; continue }
        if ($container.Count -eq 0) {
            if ($script:Existing) { $script:Before[$service] = @{ Kind = "absent"; Loaded = @{}; Missing = @{} } }
            continue
        }
        if ($null -eq $hashes) { $hashes = Get-NextHashes $Files }
        $again = $true
        if ($hashes[$service]) { $again = $hashes[$service] -cne $container[1] -or -not (Test-SameFolder $container[2] $script:Root) }
        else { $unknown = $true }
        $found = Get-Deployments $container[0]
        if ($null -eq $found) { $script:Before[$service] = $nothing; $unread = $true }
        else {
            $script:Before[$service] = @{ Kind = "read"; Loaded = $found.Loaded; Missing = $found.Missing }
            $running += @(@($found.Loaded.Keys) + @($found.Missing.Keys) | ForEach-Object { "${service}:$_" })
            if ($found.Wanted -ne $found.Loaded.Count + $found.Missing.Count) { $unread = $true }
        }
        if (-not $again) { continue }
        $change = $true
        if ($null -eq $found) { $unknown = $true }
        elseif ($service -eq "node-mainnet" -and $found.Wanted -gt 0) { $real = @($found.Loaded.Values) + @($found.Missing.Values) }
    }
    if (-not ($change -or $unknown)) { return }
    Write-Host ""
    if ($unknown) { Write-Step "The installer could not find out which strategies are running, also with real money." }
    if ($real.Count) { Write-Step "A REAL-MONEY strategy (mainnet) is active: $($real -join ', ')" }
    $does = "The update"
    $not = "The update was not started, as you chose. Nothing was changed."
    $later = "Run the installer again when the strategies may stop."
    if ($ForStart) {
        $does = "Starting it again"
        $not = "Zevs was not started again, as you chose. Nothing was changed."
        $later = "Double-click 'Start Zevs' again when the strategies may stop."
    }
    $question = "Zevs is running. $does stops all strategies for some minutes. Open positions stay open on the exchange. Go on? (yes/no)"
    $script:Asked = $true
    # "Update Zevs" has asked already: only if everything could be read and nothing has been added since
    if (-not $ForStart -and -not $unknown -and -not $unread -and (Test-Agreed $running)) {
        Write-Step "You agreed to this in 'Update Zevs'."
        return
    }
    if (-not (Test-Yes (Read-Answer $question))) { Stop-Install $not $later }
}

# After `up`: do the nodes run what they ran before? Says it also when that cannot be found out.
function Test-Returned {
    $good = $true
    if ($script:Before.Count) {
        Write-Step "Looking whether your strategies run again (up to 3 minutes for each part). Leave this window open."
    }
    foreach ($service in @($script:Before.Keys)) {
        $before = $script:Before[$service]
        $name = $script:NodeNames[$service]
        $found = $null
        $gone = $false
        for ($waited = 0; $waited -lt $script:NodeWaitSeconds; $waited += 5) {
            $container = Get-NodeContainer $service
            $gone = $null -ne $container -and $container.Count -eq 0
            $found = $null
            if ($null -ne $container -and $container.Count) { $found = Get-Deployments $container[0] }
            if ($found) {
                $lost = @($before.Loaded.Keys | Where-Object { -not $found.Loaded.Contains($_) })
                if (-not $lost.Count -and ($before.Kind -eq "read" -or -not $found.Missing.Count)) { break }
            }
            Wait-Seconds 5
        }
        if (-not $found) {
            if ($gone) { Write-Step "ATTENTION: the $name node did not come back. Its strategies are NOT running." }
            else { Write-Step "Could not find out whether the $name node runs its strategies again: open Monitor and look." }
            $good = $false
            continue
        }
        $lost = @($before.Loaded.Keys | Where-Object { -not $found.Loaded.Contains($_) } | ForEach-Object { $before.Loaded[$_] })
        if ($lost.Count) {
            Write-Step "ATTENTION: the $name node no longer runs: $($lost -join ', ')"
            $good = $false
        }
        # without a question nothing was made again: right after a restart a node may only be coming up
        if ($before.Kind -eq "unread" -and $script:Asked) { Write-Step "What the $name node ran before could not be read: open Monitor and look." }
        if ($before.Kind -ne "read" -and $found.Missing.Count) {
            Write-Step "ATTENTION: not running on the $name node: $(@($found.Missing.Values) -join ', ')"
            $good = $false
        }
        $never = @($before.Missing.Keys | Where-Object { -not $found.Loaded.Contains($_) } | ForEach-Object { $before.Missing[$_] })
        if ($never.Count) { Write-Step "Note: already before the update the $name node did not run: $($never -join ', ')" }
    }
    if (-not $good) {
        Write-Step "Open Monitor now and check the open positions on the exchange."
    }
    return $good
}

function Test-Tools {
    if ($null -eq (Read-Docker @("compose", "version"))) {
        Stop-Install "Docker's Compose plugin is missing." "Install Docker Desktop, or the Compose plugin of your Docker, then double-click again."
    }
}

# The files compose reads, written into .env so that every later start uses the same ones. The person's own
# override file stays in use; the fixed images come last and win.
function Set-ComposeFiles([bool]$Pinned) {
    $files = ""
    if ($Pinned) { $files = (@("docker-compose.yml") + @(Get-OwnFiles) + @($script:PinsName)) -join ";" }
    $old = Get-EnvValue "COMPOSE_FILE"
    if ($Pinned) { Set-EnvValue "COMPOSE_PATH_SEPARATOR" ";" }
    Set-EnvValue "COMPOSE_FILE" $files
    if (-not $Pinned) { Set-EnvValue "COMPOSE_PATH_SEPARATOR" "" }
    if ($old -and $old -cne $files -and $old -notmatch $script:OwnComposeLine) {
        Write-Step "   COMPOSE_FILE in .env was replaced; it was: $old"
    }
}

function Remove-ImagePins {
    Set-ComposeFiles $false
    $path = Join-Path $script:Root $script:PinsName
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
}

function Set-ImagePins {
    $lock = Join-Path $script:Root $script:LockName
    if (-not (Test-Path -LiteralPath $lock)) {
        Write-Step "   This is a test release without fixed image digests; using the version tags."
        Remove-ImagePins
        return
    }
    try { Set-FileText (Join-Path $script:Root $script:PinsName) ([System.IO.File]::ReadAllText($lock)) }
    catch { Stop-Install "Could not write $($script:PinsName); nothing was replaced." "Free some disk space, then double-click again." }
    Set-ComposeFiles $true
}

# The digests and the settings in use before this run, to put back if the run fails.
function Save-ImagePins {
    $path = Join-Path $script:Root $script:PinsName
    $script:OldPins = if (Test-Path -LiteralPath $path) { [System.IO.File]::ReadAllText($path) } else { $null }
    $script:OldFiles = Get-EnvValue "COMPOSE_FILE"
    $script:OldSeparator = Get-EnvValue "COMPOSE_PATH_SEPARATOR"
    $script:PinsSaved = $true
}
function Restore-ImagePins {
    if (-not $script:PinsSaved) { return }
    $script:PinsSaved = $false
    $path = Join-Path $script:Root $script:PinsName
    $reason = $script:StopReason
    try {
        if ($null -ne $script:OldPins) { Set-FileText $path $script:OldPins }
        Set-EnvValue "COMPOSE_PATH_SEPARATOR" $script:OldSeparator
        Set-EnvValue "COMPOSE_FILE" $script:OldFiles
        if ($null -eq $script:OldPins -and (Test-Path -LiteralPath $path)) { Remove-Item -LiteralPath $path -Force }
    } catch {
        Write-Step "Note: the earlier settings could not be put back. Free some disk space and run the installer again."
    }
    $script:StopReason = $reason
}

# Line 2 of the state file: the images of this installed version were built here.
function Test-BuiltHere {
    if (-not (Test-SameImages)) { return $false }
    return "$(@(Get-Content -LiteralPath $script:StateFile)[1])".Trim() -eq "built"
}

function Get-ImageNames {
    $names = Read-Docker @("compose", "--profile", "forecast", "config", "--images")
    if ($null -eq $names) { return , @() }
    return , $names
}
function Test-ImagesPresent {
    $names = Get-ImageNames
    foreach ($name in $names) {
        if ($null -eq (Read-Docker @("image", "inspect", "--format", "{{.Id}}", $name))) { return $false }
    }
    return $names.Count -gt 0
}

function Test-Config {
    if ($null -eq (Read-Docker @("compose", "config", "-q"))) {
        Stop-Install "Docker cannot read the settings: the file .env (or an override file of yours) is broken." "Put your copy of .env back (do not delete it, it holds your keys), then double-click again."
    }
}

function Stop-AfterDockerError([int]$Code) {
    $text = "$($script:DockerOutput -join "`n")"
    if ($text -match "Pool overlaps|networks have overlapping") {
        Stop-Install "The network address Zevs uses is taken by another Docker network." "Write other addresses into .env: PLATFORM_NETWORK_SUBNET=172.31.77.0/24, PLATFORM_NETWORK_IP_RANGE=172.31.77.128/25 and PLATFORM_WEB_IP=172.31.77.10, then double-click again."
    }
    if ($text -match "port is already allocated|address already in use|ports are not available") {
        Stop-Install "Another program uses the port of Zevs." "Write another number after PLATFORM_WEB_PORT= in the file .env, then double-click again."
    }
    if ($text -match "unhealthy|dependency failed to start") {
        Stop-Install "A part of Zevs started but did not become healthy." "Read the lines above. 'docker compose logs' in this folder says more. Then double-click again."
    }
    Stop-Install "Docker stopped with an error (code $Code)." "Read Docker's lines above (they are also in the log), then double-click again; finished parts are kept."
}

function Invoke-Step([string[]]$Arguments) {
    $code = Invoke-Docker $Arguments
    if ($code -ne 0) { Stop-AfterDockerError $code }
}

function Confirm-Build([string]$Reason, [string]$Fix) {
    Write-Step "   $Reason"
    Write-Host ""
    Write-Host "Zevs can build the images on this computer instead. That takes $($script:BuildTime) and needs a computer"
    Write-Host "with at least $($script:MinMemoryGB['build']) GB of memory, $($script:MinDockerMemoryGB['build']) GB of it for Docker, and $($script:MinDiskGB['build']) GB of free disk."
    if (-not (Test-Yes (Read-Answer "Build here now? (yes/no)"))) {
        $state = ""
        if (Test-Path -LiteralPath $script:StateFile) { $state = "$(Get-Content -LiteralPath $script:StateFile -TotalCount 1)" }
        if ($state -match "^installed (\S+)") { Stop-Install "The update was not made. Version $($Matches[1]) keeps running." $Fix }
        Stop-Install "Zevs was not installed: there are no images, and you chose not to build them." $Fix
    }
}

# Gets the images: they are on the disk already, or are downloaded, or are built here if the person says so.
function Get-Images {
    Save-ImagePins
    $arm = Test-ArmProcessor
    $script:Built = $false
    if (-not $arm -and (Test-BuiltHere)) {
        # built here earlier: the digests of the release are not the images on this computer
        Remove-ImagePins
        if (Test-ImagesPresent) {
            $script:Built = $true
            Write-Step "4 of 5: the images of version $(Get-ImagesVersion) were built here; nothing to download."
            return
        }
    }
    if ($arm) { Remove-ImagePins } else { Set-ImagePins }
    Test-Config
    if (Test-ImagesPresent) {
        Write-Step "4 of 5: the images of version $(Get-ImagesVersion) are on this computer; nothing to download."
        return
    }
    if ($arm) {
        Confirm-Build "There are ready-made images for Intel and AMD processors only, and this computer has an ARM processor." "Run the installer again and answer yes to build here."
    } else {
        Write-Step "4 of 5: downloading Zevs ($($script:DownloadSize); less for an update)."
        $code = Invoke-Pull
        if ($code -eq 0) { return }
        if (Test-SameImages) {
            Stop-Install "Images of this installed version are missing and the download did not work (code $code)." "Check the internet connection, then double-click again."
        }
        Remove-ImagePins
        Confirm-Build "The download did not work (code $code); Docker's messages are above." "Check the internet connection, then double-click again; finished parts of the download are kept."
    }
    Test-Needs "build"
    Test-DockerMemory "build"
    Write-Step "4 of 5: building Zevs here ($($script:BuildTime)); do not close this window."
    Invoke-Step @("compose", "--profile", "build", "build", "node-base")
    Invoke-Step @("compose", "build")
    $script:Built = $true
}

# What is stored: the version that wrote the data (the database is only ever extended, an older Zevs must not open
# what a newer one wrote) and whether the key in .env opens the stored exchange keys. The program in the image
# compares; the key goes to it in the environment, never on the command line.
function Test-StoredData {
    $unsaid = "The installer could not read the stored data."
    $again = "Check that Docker is running, then double-click again."
    $volumes = Read-Docker @("volume", "ls", "-q", "--filter", $script:OwnLabel)
    if ($null -eq $volumes) { Stop-Install $unsaid $again }
    if ("$volumes" -notmatch "zevs_free_platform_data") { return }
    # in parentheses: the list comes as one object, and its names must be looked at one by one
    $api = (Get-ImageNames) | Where-Object { $_ -like "*/zevs-api:*" } | Select-Object -First 1
    if (-not $api) { Stop-Install $unsaid $again }
    $names = @("PLATFORM_SECRETS_KEY", "PLATFORM_SECRETS_KEY_OLD")
    $saved = @{}
    foreach ($name in $names) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name)
        [Environment]::SetEnvironmentVariable($name, (Get-EnvValue $name))
    }
    $found = Read-Docker @("run", "--rm", "--network", "none", "-v", "zevs_free_platform_data:/d:ro", "-e", $names[0], "-e", $names[1], "--entrypoint", "python", $api, "-m", "platform_api.key_fingerprint", "/d")
    foreach ($name in $names) { [Environment]::SetEnvironmentVariable($name, $saved[$name]) }
    $stored = ""
    $keys = ""
    foreach ($line in @($found)) {
        if ($line -match "^version=(\S+)") { $stored = $Matches[1] }
        if ($line -match "^keys=(ok|other|none)") { $keys = $Matches[1] }
    }
    if (-not $stored -or -not $keys) { Stop-Install $unsaid $again }
    if ($stored -match "^\d+\.\d+\.\d+$" -and [version]$stored -gt [version](Get-ImagesVersion)) {
        Stop-Install "The data on this computer was written by Zevs $stored, which is newer than this $(Get-Version)." "Install version $stored or a newer one."
    }
    if ($keys -eq "other" -and -not $script:NewKeysConfirmed) {
        Confirm-NewKeys "The file .env here does not open the stored exchange keys: they were saved with another PLATFORM_SECRETS_KEY." "Copy the file .env of the installation that saved them into this folder, then double-click again."
    }
    # without this no new keys could ever be saved; the old file is renamed, not deleted
    if ($keys -eq "other") {
        $aside = @("run", "--rm", "--network", "none", "-v", "zevs_free_platform_data:/d", "-v", "zevs_free_platform_secrets:/s", "--entrypoint", "python", $api, "-m", "platform_api.key_fingerprint", "/d", "--put-aside", "/s")
        if ((Invoke-Docker $aside) -ne 0) {
            Stop-Install "The old exchange keys could not be put aside." $again
        }
        Write-Step "   The old exchange keys were put aside. Save your keys again in Settings."
    }
}

function Build-And-Start {
    Test-Tools
    Initialize-Env
    Protect-Env
    Set-ProcessorLimits
    Test-Port
    Get-Images
    Test-StoredData
    Write-Step "   Getting the forecast model (about 115 MB, once) and starting Zevs."
    Write-Step "   The download can take some minutes and shows no progress. Do not close this window."
    # a progress bar redraws one line; read through a pipe it becomes many broken lines, so it is switched off
    if ((Invoke-Docker @("compose", "--profile", "forecast", "run", "--rm", "-e", "HF_HUB_DISABLE_PROGRESS_BARS=1", "forecaster-download")) -ne 0) {
        Write-Step "   Note: the forecast model could not be downloaded. Zevs runs without it; run the installer again later to get it."
    }
    # strategy files of Premium; made here so that it belongs to the person
    $exports = Join-Path $script:Root "exports"
    New-Item -ItemType Directory -Force -Path $exports -ErrorAction SilentlyContinue | Out-Null
    if (-not (Test-Path -LiteralPath $exports -PathType Container)) {
        Stop-Install "The folder exports could not be created." "Check that you may write in this folder and that no file has the name exports, then run the installer again."
    }
    # from here on the new images are in use
    $script:PinsSaved = $false
    $script:UpBegun = $true
    Invoke-Step @("compose", "up", "-d", "--no-build")
}

function Wait-Web {
    $port = Get-WebPort
    Write-Step "5 of 5: waiting for Zevs to answer."
    for ($waited = 0; $waited -lt $script:WebWaitSeconds; $waited += 5) {
        if (Test-WebUp $port) {
            $state = "installed $(Get-Version)`r`n"
            if ($script:Built) { $state += "built`r`n" }
            if ((Get-ImagesVersion) -ne (Get-Version)) { $state += "images $(Get-ImagesVersion)`r`n" }
            try { Set-FileText $script:StateFile $state }
            catch { Write-Step "Note: zevs-install.state could not be written; 'Start Zevs' needs it. Free some disk space and double-click 'Install Zevs' again." }
            Write-Step "Zevs is running: http://127.0.0.1:$port"
            Write-Host "Keep the file .env in this folder: without it the stored exchange keys cannot be read."
            if (-not (Show-FirstPage $port)) { Open-Page "http://127.0.0.1:$port" }
            return
        }
        Wait-Seconds 5
    }
    Stop-Install "Zevs was started but does not answer." "Wait a minute and open http://127.0.0.1:$port ; if it stays away, double-click again."
}

# Runs one of the scripts' actions; says why it stopped. Returns the exit code.
function Invoke-Guarded([scriptblock]$Action) {
    if ("$($ExecutionContext.SessionState.LanguageMode)" -ne "FullLanguage") {
        Write-Host "Zevs cannot be installed or started here: PowerShell is restricted on this computer (by Smart App Control or a rule of your organisation)."
        return 1
    }
    # an error of a PowerShell command must stop the script, not be passed over
    $ErrorActionPreference = "Stop"
    Set-Location -LiteralPath $script:Root
    if (-not (Test-Writable)) {
        Write-Host "Zevs cannot write in this folder. Move the whole folder to $($script:OneFolder) and try again."
        return 1
    }
    $script:StopReason = $null
    $script:PinsSaved = $false
    $script:UpBegun = $false
    $script:Before = [ordered]@{}
    $script:Existing = $false
    $script:Asked = $false
    $script:NewKeysConfirmed = $false
    $script:Built = $false
    $code = 2
    try {
        return (& $Action)
    } catch {
        Restore-ImagePins
        Write-Host ""
        if ($script:StopReason) {
            Write-Step "Stopped: $($script:StopReason.What)"
            Write-Step "What to do: $($script:StopReason.Fix)"
            Write-Host "Log: $($script:LogFile)"
            $code = 1
        } else {
            Write-Step "Stopped by an unexpected error: $($_.Exception.Message)"
            Write-Step "What to do: double-click again. If it happens again, report it with the log."
            Write-Host "Log: $($script:LogFile)"
        }
        # the nodes may be replaced already: whether their strategies run is said last
        if ($script:UpBegun) {
            Write-Host ""
            try { $null = Test-Returned }
            catch { Write-Step "Could not find out whether the strategies run again: open Monitor and look." }
        }
        return $code
    }
}

# The setup file leaves this file while it copies: after a broken-off run the files may be of two versions.
function Test-SetupFinished {
    if (Test-Path -LiteralPath (Join-Path $script:Root "zevs-setup.unfinished")) {
        Stop-Install "The setup of Zevs did not finish." "Run the setup file again."
    }
}

function Invoke-Install {
    Invoke-Guarded {
        Test-SetupFinished
        Test-Computer
        Test-OneDrive
        Test-Folder
        Install-Docker
        Start-Engine
        Test-LockVersion
        Test-DockerMemory "download"
        Test-Installation
        Test-RunningStrategies (Get-NextFiles)
        Build-And-Start
        Wait-Web
        if (Test-Returned) { 0 } else { 1 }
    }
}

# Zevs Setup gives each run of its black window a word of its own (ZEVS_RUN) and says "installed" only with this
# line. It is written last: PowerShell ends with 0 also when the person presses Ctrl+C.
function Write-RunResult($Code) {
    if (-not $env:ZEVS_RUN) { return }
    $file = Join-Path $script:Root "zevs-install.result"
    # a virus scanner can hold the file of an earlier run for a moment; without the line a good run looks broken off
    for ($try = 0; $try -lt 20; $try++) {
        try {
            Set-Content -LiteralPath $file -Value "$env:ZEVS_RUN $Code" -Encoding ASCII -ErrorAction Stop
            return
        } catch { Start-Sleep -Milliseconds 250 }
    }
}

if (-not $LoadOnly) {
    $code = Invoke-Install
    Write-RunResult $code
    exit $code
}
