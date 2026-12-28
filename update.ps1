# "Update now": asks zevs.app, with the installed API image, whether there is a newer version and, only after a
# click, fetches its setup file, checks it and starts it. Everything else belongs to the setup file of the new
# version. Started by "Update Zevs" in the Start menu or by the link zevs-update:. It has no parameters, reads
# none and never needs administrator rights.
. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly

$LogFile = Join-Path $Root "zevs-update.log"
$UpdateShop = "https://zevs.app"
$UpdateMutex = "Local\ZevsUpdate"
$MaxSetupBytes = 100MB
$UpdateTemp = "zevs-update-"

# ------------------------------------------------------------------ the windows (the tests replace these)
function Show-Message([string]$Text) {
    Add-Type -AssemblyName System.Windows.Forms
    $owner = New-Object System.Windows.Forms.Form -Property @{ TopMost = $true }
    [void][System.Windows.Forms.MessageBox]::Show($owner, $Text, "Update Zevs")
    $owner.Dispose()
}

# The one question. "Later" is the default: Enter, Escape and closing the window change nothing.
function New-UpdateWindow([string]$Text) {
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing
    [System.Windows.Forms.Application]::EnableVisualStyles()
    $window = New-Object System.Windows.Forms.Form -Property @{
        Text = "Update Zevs"; FormBorderStyle = "FixedDialog"; MaximizeBox = $false; MinimizeBox = $false
        StartPosition = "CenterScreen"; TopMost = $true; AutoSize = $true; AutoSizeMode = "GrowAndShrink"
        Font = (New-Object System.Drawing.Font("Segoe UI", 10)); Padding = (New-Object System.Windows.Forms.Padding(16))
    }
    $panel = New-Object System.Windows.Forms.FlowLayoutPanel -Property @{
        FlowDirection = "TopDown"; WrapContents = $false; AutoSize = $true; AutoSizeMode = "GrowAndShrink"
        Location = (New-Object System.Drawing.Point(16, 16))
    }
    $label = New-Object System.Windows.Forms.Label -Property @{
        Text = $Text; AutoSize = $true; UseMnemonic = $false
        MaximumSize = (New-Object System.Drawing.Size(460, 0)); Margin = (New-Object System.Windows.Forms.Padding(0, 0, 0, 16))
    }
    $buttons = New-Object System.Windows.Forms.FlowLayoutPanel -Property @{ AutoSize = $true; AutoSizeMode = "GrowAndShrink"; Margin = (New-Object System.Windows.Forms.Padding(0)) }
    $now = New-Object System.Windows.Forms.Button -Property @{ Text = "Update now"; Name = "now"; AutoSize = $true; DialogResult = "Yes" }
    $later = New-Object System.Windows.Forms.Button -Property @{ Text = "Later"; Name = "later"; AutoSize = $true; DialogResult = "Cancel" }
    $buttons.Controls.Add($now)
    $buttons.Controls.Add($later)
    $panel.Controls.Add($label)
    $panel.Controls.Add($buttons)
    $window.Controls.Add($panel)
    $window.AcceptButton = $later
    $window.CancelButton = $later
    $window.ActiveControl = $later
    return $window
}

# $true only for a click on "Update now"
function Show-Question([string]$Text) {
    $window = New-UpdateWindow $Text
    try { return $window.ShowDialog() -eq [System.Windows.Forms.DialogResult]::Yes }
    finally { $window.Dispose() }
}

# ------------------------------------------------------------------ what is published
# Asked in a container of the installed API image, which checks the signature. It gets the network and nothing
# else: no volume, key or setting. $null for anything but the one line.
function Get-Newest([string]$Image) {
    $out = Read-Docker @("run", "--rm", "--pull", "never", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--entrypoint", "python", $Image, "-m", "platform_api.update_check", "newest")
    if ($null -eq $out -or $out.Count -ne 1) { return $null }
    if ("$($out[0])" -cnotmatch "^zevs-update 1 version=([0-9]{1,5}(?:\.[0-9]{1,5}){1,3}) size=([0-9]{1,9}) sha256=([0-9a-f]{64})\z") { return $null }
    $found = @{ Version = $Matches[1]; Size = [long]$Matches[2]; Sha256 = $Matches[3] }
    if ($found.Size -lt 1 -or $found.Size -gt $script:MaxSetupBytes) { return $null }
    return $found
}

# A version as four numbers, as update_check.py compares them: "1.2" is "1.2.0".
function Get-Numbers([string]$Version) {
    $parts = @($Version.Split(".")) + @("0", "0", "0")
    return [version]($parts[0..3] -join ".")
}

# The strategies of both nodes: Ids ("node:id"), Count, Real (names on the real-money node), Unknown.
function Get-RunningStrategies {
    $running = @{ Ids = @(); Count = 0; Real = @(); Unknown = $false }
    foreach ($service in $script:Services) {
        $container = Get-NodeContainer $service
        if ($null -eq $container) { $running.Unknown = $true; continue }
        if ($container.Count -eq 0) { continue }
        $found = Get-Deployments $container[0]
        if ($null -eq $found -or $found.Wanted -ne $found.Loaded.Count + $found.Missing.Count) { $running.Unknown = $true; continue }
        foreach ($strategies in @($found.Loaded, $found.Missing)) {
            foreach ($id in @($strategies.Keys)) {
                $running.Ids += "${service}:$id"
                $running.Count++
                if ($service -eq "node-mainnet") { $running.Real += $strategies[$id] }
            }
        }
    }
    return $running
}

# What the person agrees to, for the installer of the new version (ZEVS_UPDATE_AGREED).
function Get-Agreement($Running) {
    if ($Running.Unknown) { return "unknown" }
    if (-not $Running.Count) { return "none" }
    $ids = [string[]]$Running.Ids
    [Array]::Sort($ids, [System.StringComparer]::Ordinal)
    return $ids -join ","
}

function Get-QuestionText([string]$Current, [string]$New, $Running) {
    $lines = @("Zevs $Current is installed. Version $New is available.", "")
    $stays = "Open positions stay open on Bybit without Zevs watching them."
    if ($Running.Unknown) {
        $lines += "Zevs could not find out which strategies are running, also with real money. All of them stop during the update, for some minutes. $stays"
    } elseif (-not $Running.Count) {
        $lines += "No strategy is running. Zevs stops during the update, for some minutes. $stays"
    } else {
        $real = @($Running.Real)
        $text = if ($Running.Count -eq 1) { "1 strategy is running" } else { "$($Running.Count) strategies are running" }
        if ($real.Count) {
            $names = @($real | Select-Object -First 10) -join ", "
            if ($real.Count -gt 10) { $names += " and $($real.Count - 10) more" }
            $text += ", $($real.Count) with real money: $names"
        }
        $stop = if ($Running.Count -eq 1) { "It stops" } else { "They stop" }
        $lines += "$text. $stop during the update, for some minutes. $stays"
    }
    return ($lines + @("", "Your strategies, keys and settings stay. You may not be able to go back to $Current.")) -join "`n"
}

# ------------------------------------------------------------------ the setup file
function Get-SetupUrl([string]$Version) { "$($script:UpdateShop)/download/$Version/Zevs-Setup-$Version.exe" }

function Write-Part($Stream, [byte[]]$Buffer, [int]$Count) { $Stream.Write($Buffer, 0, $Count) }

# Into a new file, no redirect, never more than announced. Throws, and says why, for anything else.
function Save-Setup([string]$Url, [string]$File, [long]$Size) {
    [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
    $request = [System.Net.WebRequest]::Create($Url)
    $request.AllowAutoRedirect = $false
    $request.Timeout = 30000
    $request.ReadWriteTimeout = 60000
    $request.UserAgent = "Zevs"
    $response = $request.GetResponse()
    try {
        if ([int]$response.StatusCode -ne 200) { throw "the server answered $([int]$response.StatusCode), not the file" }
        if ($response.ContentLength -ge 0 -and $response.ContentLength -ne $Size) { throw "the server announces $($response.ContentLength) bytes, not $Size" }
        $from = $response.GetResponseStream()
        $to = New-Object System.IO.FileStream($File, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write)
        try {
            $buffer = New-Object byte[] 65536
            $total = [long]0
            while (($count = $from.Read($buffer, 0, $buffer.Length)) -gt 0) {
                $total += $count
                if ($total -gt $Size) { throw "the file is longer than $Size bytes" }
                Write-Part $to $buffer $count
            }
            if ($total -ne $Size) { throw "only $total of $Size bytes arrived" }
        } finally { $to.Dispose() }
    } finally {
        # an answer that is given up is not read to its end
        $request.Abort()
        $response.Close()
    }
}

# Opens the file so that nothing can change, rename or delete it, and only then checks it, on this handle.
# The caller keeps the handle open until the file has been started.
function Open-Checked([string]$File, [long]$Size, [string]$Sha256) {
    $handle = New-Object System.IO.FileStream($File, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read)
    try {
        if ($handle.Length -ne $Size) { throw "the file has $($handle.Length) bytes, not $Size" }
        $hash = [System.Security.Cryptography.SHA256]::Create()
        try { $found = [System.BitConverter]::ToString($hash.ComputeHash($handle)).Replace("-", "").ToLowerInvariant() }
        finally { $hash.Dispose() }
        if ($found -cne $Sha256) { throw "the SHA-256 of the file is $found, not $Sha256" }
    } catch {
        $handle.Dispose()
        throw
    }
    return $handle
}

# Started directly (CreateProcess): no shell between the check and the start. Returns the process.
function Start-Setup([string]$File, [string]$Folder) {
    $start = New-Object System.Diagnostics.ProcessStartInfo($File, "/update /folder=`"$($script:Root)`" /fetched")
    $start.UseShellExecute = $false
    $start.WorkingDirectory = $Folder
    return [System.Diagnostics.Process]::Start($start)
}

function Remove-UpdateFolder([string]$Folder) {
    Remove-Item -LiteralPath $Folder -Recurse -Force -ErrorAction SilentlyContinue
}
# folders an earlier run could not remove
function Remove-Leftovers {
    $pattern = "^" + [regex]::Escape($script:UpdateTemp) + "[0-9a-f]{32}\z"
    Get-ChildItem -LiteralPath ([System.IO.Path]::GetTempPath()) -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -cmatch $pattern -and -not ($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint) } |
        ForEach-Object { Remove-UpdateFolder $_.FullName }
}

# ------------------------------------------------------------------ the update
function Stop-Update([string]$Text) {
    Write-Step $Text
    Show-Message $Text
    return 1
}

# Downloads, checks and starts the setup file of $Found, and waits until it is closed.
function Install-Newest($Found, [string]$Agreement) {
    # a new, empty folder: no file that somebody else put there lies beside the setup file
    $folder = Join-Path ([System.IO.Path]::GetTempPath()) ($script:UpdateTemp + [guid]::NewGuid().ToString("N"))
    $file = Join-Path $folder "Zevs-Setup-$($Found.Version).exe"
    $handle = $null
    try {
        if (Test-Path -LiteralPath $folder) { throw "the folder $folder is there already" }
        [void](New-Item -ItemType Directory -Path $folder)
        Write-Step "Downloading Zevs $($Found.Version) ($([math]::Ceiling($Found.Size / 1MB)) MB). Leave this window open."
        try {
            Save-Setup (Get-SetupUrl $Found.Version) $file $Found.Size
            $handle = Open-Checked $file $Found.Size $Found.Sha256
        } catch {
            Write-Step "The setup file was not used: $($_.Exception.Message)"
            return Stop-Update "The new version could not be downloaded and checked, so nothing was changed. Use Download on the page, or try again later. The reason is in zevs-update.log."
        }
        Write-Step "The file is the one that was signed. Starting setup."
        $env:ZEVS_UPDATE_AGREED = $Agreement
        try { $process = Start-Setup $file $folder }
        catch {
            Write-Step "Setup did not start: $($_.Exception.Message)"
            return Stop-Update "Setup could not be started, so nothing was changed. Use Download on the page."
        }
        finally { Remove-Item -LiteralPath "env:ZEVS_UPDATE_AGREED" -ErrorAction SilentlyContinue }
        $process.WaitForExit()
        Write-Step "Setup ended with $($process.ExitCode)."
        return 0
    } finally {
        if ($handle) { $handle.Dispose() }
        Remove-UpdateFolder $folder
    }
}

function Update-Zevs {
    Remove-Leftovers
    Set-Location -LiteralPath $script:Root
    Write-Step "Looking for a new version of Zevs."
    if (-not (Test-Installed)) { return Stop-Update "Zevs is not completely installed in this folder. Run 'Install Zevs' first." }
    if (-not (Find-Docker) -or -not (Test-DockerRunning)) { return Stop-Update "Start Zevs first." }
    # in parentheses: the list comes as one object, and its names must be looked at one by one
    $api = (Get-ImageNames) | Where-Object { $_ -like "*/zevs-api:*" } | Select-Object -First 1
    $found = if ($api) { Get-Newest $api } else { $null }
    if (-not $found) {
        return Stop-Update "Zevs could not check for a new version, so nothing was changed. Use Download on the page, or try again later."
    }
    $current = Get-Version
    if ((Get-Numbers $found.Version) -le (Get-Numbers $current)) {
        Write-Step "Version $current is the newest (published: $($found.Version))."
        Show-Message "You have the newest version ($current)."
        return 0
    }
    $running = Get-RunningStrategies
    if (-not (Show-Question (Get-QuestionText $current $found.Version $running))) {
        Write-Step "Version $($found.Version) is available; Later was chosen."
        return 0
    }
    return Install-Newest $found (Get-Agreement $running)
}

function Invoke-Update {
    if ("$($ExecutionContext.SessionState.LanguageMode)" -ne "FullLanguage") {
        Write-Host "Zevs cannot be updated from here: PowerShell is restricted on this computer. Use Download on the page."
        return 1
    }
    $ErrorActionPreference = "Stop"
    $one = New-Object System.Threading.Mutex($false, $script:UpdateMutex)
    $mine = $false
    try {
        try { $mine = $one.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $mine = $true }
        # a second start ends quietly: the first one has its window open
        if (-not $mine) { return 0 }
        try { return Update-Zevs }
        catch {
            Write-Step "Stopped by an unexpected error: $($_.Exception.Message)"
            Show-Message "The update stopped by an unexpected error. Use Download on the page. The reason is in zevs-update.log."
            return 2
        }
    } finally {
        if ($mine) { $one.ReleaseMutex() }
        $one.Dispose()
    }
}

# the tests dot-source this file and replace what would touch this computer
if ($MyInvocation.InvocationName -ne ".") { exit (Invoke-Update) }
