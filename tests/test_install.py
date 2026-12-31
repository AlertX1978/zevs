"""
The installers, with stand-ins for Docker, winget, Homebrew and the computer itself. Nothing is installed,
started or changed: every program the installers would call is replaced before they run.

PowerShell cases need Windows PowerShell, shell cases need `sh`; each set is skipped without its shell.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.tree import ROOT

FILES = (
    "install.ps1",
    "install.sh",
    "start.ps1",
    "start.sh",
    "reset-password.ps1",
    "reset-password.sh",
    "uninstall.ps1",
    "uninstall.sh",
    ".env.example",
    "VERSION",
    "IMAGES_VERSION",
)
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
SH = shutil.which("sh")
SECRET_NAMES = (
    "PLATFORM_PASSWORD",
    "PLATFORM_SECRET_KEY",
    "PLATFORM_SECRETS_KEY",
    "REDIS_PASSWORD",
    "FORECASTER_TOKEN",
)
VOLUMES = "zevs_free_platform_data zevs_free_platform_secrets"
NODE_IMAGE = "ghcr.io/alertx1978/zevs-node:1.0.0"
API_IMAGE = "ghcr.io/alertx1978/zevs-api:1.0.0"

# One computer for both installers; each case changes a few values.
NORMAL = {
    "docker": "installed",  # installed | missing
    "running": "yes",  # yes | after-start | never | denied
    "answer": "yes",
    "installer": "yes",  # winget / Homebrew present
    "install_code": "0",
    "memory": "32",
    "docker_memory": "16",
    "processors": "8",
    "disk": "500",
    "port_free": "yes",
    "own_stack": "no",
    "fail_step": "",
    "fail_output": "",
    "web": "up",
    "arm": "no",
    "pull": "0",  # exit code of the download
    "build_answer": "yes",
    "script": "install",  # install | start | uninstall | reset-password
    "real_start": "no",  # yes: reset runs the start script of the folder
    "first_link": "",  # yes: the API gives a one-time link (no own password yet)
    "browser": "yes",  # no: no browser can be opened
    "volumes": "",  # the volumes of an earlier installation
    "old_folder": "",  # the folder its containers name; HERE = the folder of the run
    "keys_answer": "",
    "folder_answer": "yes",
    "nodes": "",  # "" (none) | current | old | unreadable (docker ps fails)
    "update_answer": "yes",
    "paper": "0",  # deployments of the paper node
    "mainnet": "0",
    "after_paper": "",  # loaded after the update; "" = as before, "gone" = no container
    "after_mainnet": "",
    "report": "ok",  # ok | fail | short (one strategy line fewer than wanted)
    "compose": "yes",
    "config": "ok",
    "images": "missing",  # missing | present
    "data_version": "",
    "delete_answer": "",
    "start_answer": "",
    "settings": "same",  # changed: only a setting differs from what the running nodes were made with
    "hash": "ok",  # ok | fail: docker compose config --hash
    "loaded_paper": "",  # loaded before the update; "" = all that are wanted
    "loaded_mainnet": "",
    "report_after": "ok",  # ok | fail: the question after the update
    "report_before": "ok",  # ok | fail: the question before the update
    "desktop": "yes",  # no: Docker cannot be started from here (Linux with Docker Engine; shell only)
    "keys": "none",  # none | ok | other: the stored exchange keys against the key in .env
    "data_fail": "no",  # the data volume cannot be read
    "volumes_fail": "no",  # Docker does not list the volumes
    "onedrive": "no",
    "icacls": "ok",  # ok | fail
    "short_write": "no",  # the new copy of .env comes out incomplete
    "chown": "ok",  # fail: the folder exports cannot be given to the API (shell only)
    # WSL (Windows only)
    "wsl": "3.0.5",  # its version; "" = not installed
    "vmp": "1",  # Virtual Machine Platform: 1 on, 2 off; "" = Windows does not say
    "distros": "0",  # Linux distributions of this user
    "wsl_running": "no",
    "policy": "no",  # yes: the company forbids WSL
    "network": "yes",
    "hyperv": "no",
    "elevated_code": "0",
    "elevated_error": "0",  # 1223 refused, 1260 forbidden
    "wsl_after": "3.0.5",  # the version once the elevated commands worked
    "boot": "1000000000000",
    "update_wsl_answer": "yes",
    "profile": "",  # the person's own user folder; "" = the real one, which holds the folders of the tests
    "folder_outside_answer": "yes",
    "agreed": "",  # ZEVS_UPDATE_AGREED, what "Update Zevs" asked about (Windows only)
}

FIRST_LINK = "compose exec -T platform-api python -m platform_api.sign_in first-link"
LINK_VALUE = "Zq7_" + "a1B-" * 9 + "xyz"
WELCOME = f"http://127.0.0.1:3400/welcome#once={LINK_VALUE}"
RESET = (
    "docker run --rm --network none --pull never -v zevs_free_platform_data:/d --entrypoint python"
    f" {API_IMAGE} -m platform_api.sign_in reset /d"
)

PS_STUBS = (
    r"""
. (Join-Path $PSScriptRoot "%(script)s.ps1") -LoadOnly
$script:docker = "%(docker)s"; $script:running = "%(running)s"; $script:started = $false; $script:up = $false
# tried again: a virus scanner of this computer can hold the list for a moment
function Call([string]$text) {
    for ($n = 1; $true; $n++) {
        try { Add-Content -LiteralPath (Join-Path $PSScriptRoot "calls.txt") -Value $text -Encoding UTF8 -ErrorAction Stop; return }
        catch { if ($n -ge 100) { throw }; Start-Sleep -Milliseconds 50 }
    }
}
if ("%(onedrive)s" -eq "yes") { $env:OneDrive = $PSScriptRoot }
if ("%(icacls)s" -eq "fail") { function Get-IcaclsPath { Join-Path $PSScriptRoot "no-icacls.exe" } }
if ("%(short_write)s" -eq "yes") { function Write-NewFile([string]$Path, [string]$Text) { [System.IO.File]::WriteAllText($Path, $Text.Substring(0, [int]($Text.Length / 2))) } }
function Get-WindowsBuild { 22631 }
function Test-Windows64 { $true }
function Test-Virtualisation { $true }
function Get-MemoryGB { %(memory)s }
function Test-ArmProcessor { "%(arm)s" -eq "yes" }
function Invoke-Pull { Call "docker compose --profile forecast pull"; Pins; %(pull)s }
function Pins { $f = Join-Path $PSScriptRoot "docker-compose.images.yml"; if (Test-Path -LiteralPath $f) { Call "pins $(Get-Content -LiteralPath $f -Raw)".Replace("`r", " ").Replace("`n", " ") } }
function Get-FreeDiskGB { %(disk)s }
function Test-PortFree([int]$Port) { "%(port_free)s" -eq "yes" }
function Find-Docker { if ($script:docker -eq "installed") { "docker" } }
function Test-DockerRunning { $script:running -eq "yes" -or ($script:running -eq "after-start" -and $script:started) }
function Test-Winget { "%(installer)s" -eq "yes" }
function Install-DockerWithWinget { Call "winget install"; if (%(install_code)s -eq 0) { $script:docker = "installed" }; %(install_code)s }
function Start-DockerDesktop { Call "start docker"; $script:started = $true; $true }
function Invoke-Docker([string[]]$Arguments) {
    $t = $Arguments -join " "; Call "docker $t"
    $script:DockerOutput = @("%(fail_output)s")
    if ($t -like "compose up*") {
        $script:up = $true
        if (Test-Path -LiteralPath (Join-Path $PSScriptRoot "exports") -PathType Container) { Call "exports are there before the start" }
    }
    if ($t -eq "%(fail_step)s") { 17 } else { 0 }
}
function Node-Image {
    if ("%(nodes)s" -eq "old" -and -not $script:up) { return "ghcr.io/alertx1978/zevs-node:0.9.0" }
    $lock = Join-Path $PSScriptRoot "images.lock.yml"
    if (Test-Path -LiteralPath $lock) { foreach ($l in Get-Content -LiteralPath $lock) { if ($l -match "^\s+image: (\S+/zevs-node:\S+)") { return $Matches[1] } } }
    "NODE_IMAGE"
}
function Node-Report([string]$prefix, [int]$wanted, [string]$spec) {
    $last = $spec -like "last:*"
    $loaded = [int]($spec -replace "last:")
    $lines = @()
    for ($i = 1; $i -le $wanted; $i++) {
        $on = if ($last) { $i -gt $wanted - $loaded } else { $i -le $loaded }
        $state = if ($on) { "loaded" } else { "missing" }
        $lines += "$state dep-$prefix$i $prefix strategy $i"
    }
    if ("%(report)s" -eq "short" -and $lines.Count) { $lines = @($lines | Select-Object -Skip 1) }
    $lines + "report wanted=$wanted loaded=$loaded"
}
function Read-Docker([string[]]$Arguments) {
    $t = $Arguments -join " "
    if ($t -eq "FIRST_LINK") { if ("%(first_link)s" -eq "yes") { return , @("LINK_VALUE") } else { return $null } }
    $here = $PSScriptRoot
    $old = "%(old_folder)s".Replace("HERE", $here)
    if ($t -like "volume ls*" -and "%(volumes_fail)s" -eq "yes") { return $null }
    if ($t -like "volume ls*") { return , @("%(volumes)s".Split(" ") | Where-Object { $_ }) }
    if ($t -like "ps -a *" -and -not (Test-DockerRunning)) { return $null }
    if ($t -like "ps -a *") { return , @($old | Where-Object { $_ }) }
    if ($t -like "ps --filter*") {
        if ("%(nodes)s" -eq "unreadable") { return $null }
        if (-not "%(nodes)s" -and -not $script:up) { return , @() }
        $id = if ($t -like "*service=node-mainnet*") { "n2" } else { "n1" }
        $after = if ($id -eq "n2") { "%(after_mainnet)s" } else { "%(after_paper)s" }
        if ($script:up -and $after -eq "gone") { return , @() }
        if ($old) { $here = $old }
        if ($t -like "*config-hash*") {
            $hash = "new"
            if (-not $script:up -and "%(nodes)s" -eq "old") { $hash = "old" }
            if (-not $script:up -and "%(settings)s" -eq "changed") { $hash = "before" }
            return , @("$id|$hash|$here")
        }
        return , @("$id|$here")
    }
    if ($t -like "compose *config --hash *") {
        Call "hash $t"
        if ("%(hash)s" -ne "ok") { return $null }
        return , @("node new", "node-mainnet new")
    }
    if ($t -like "inspect *Config.Image*") { return , @(Node-Image) }
    if ($t -like "exec *") {
        if ("%(report)s" -eq "fail") { return $null }
        if ($script:up -and "%(report_after)s" -ne "ok") { return $null }
        if (-not $script:up -and "%(report_before)s" -ne "ok") { return $null }
        $main = $t -like "exec n2 *"
        $wanted = [int]$(if ($main) { "%(mainnet)s" } else { "%(paper)s" })
        $spec = if ($main) { "%(loaded_mainnet)s" } else { "%(loaded_paper)s" }
        if (-not $spec) { $spec = "$wanted" }
        $after = if ($main) { "%(after_mainnet)s" } else { "%(after_paper)s" }
        if ($script:up -and $after) { $spec = $after }
        $prefix = if ($main) { "real" } else { "paper" }
        return , @(Node-Report $prefix $wanted $spec)
    }
    if ($t -like "info *") { return , @("$([int64](%(docker_memory)s * 1GB)) %(processors)s") }
    if ($t -eq "compose version") { if ("%(compose)s" -eq "yes") { return , @("v2") } else { return $null } }
    if ($t -eq "compose config -q") { if ("%(config)s" -eq "ok") { return , @() } else { return $null } }
    if ($t -like "compose *config --images") { return , @("redis:8-alpine", "API_IMAGE", "API_IMAGE", "NODE_IMAGE") }
    if ($t -like "image inspect *") {
        # built: there by tag, not by the digests of a release
        $here = "%(images)s" -eq "present" -or ("%(images)s" -eq "built" -and -not (Test-Path -LiteralPath (Join-Path $PSScriptRoot "docker-compose.images.yml")))
        if ($here) { return , @("sha256:1") } else { return $null }
    }
    if ($t -like "run --rm *") {
        if ("%(data_fail)s" -eq "yes") { return $null }
        if ($t -notlike "*key_fingerprint*") { return , @("%(data_version)s" | Where-Object { $_ }) }
        # one image after --entrypoint python, then the module
        if ($t -notmatch "--entrypoint python [^ ]*/zevs-api:[^ ]* -m ") { Call "unexpected question: $t" }
        if ($t.Contains("$env:PLATFORM_SECRETS_KEY") -and $env:PLATFORM_SECRETS_KEY) { Call "the key is on the command line" }
        Call "fingerprint with a key of $("$env:PLATFORM_SECRETS_KEY".Length) characters"
        $version = if ("%(data_version)s") { "%(data_version)s" } else { "none" }
        return , @("version=$version", "keys=%(keys)s")
    }
    if ($t -like "compose ps *") { if ("%(own_stack)s" -eq "yes") { return , @("0123abcd") } else { return , @() } }
    Call "unexpected question: $t"; return $null
}
function Open-Page([string]$Url) { if ("%(browser)s" -eq "no") { throw "no browser" }; Call "open $Url" }
function Read-Answer([string]$Question) {
    Call "ask $Question"
    if ($Question -like "Build here*") { "%(build_answer)s" }
    elseif ($Question -like "*NEW KEYS*") { "%(keys_answer)s" }
    elseif ($Question -like "Go on from this folder*") { "%(folder_answer)s" }
    elseif ($Question -like "Zevs is running*") { "%(update_answer)s" }
    elseif ($Question -like "Update WSL*") { "%(update_wsl_answer)s" }
    elseif ($Question -like "Go on in this folder*") { "%(folder_outside_answer)s" }
    elseif ($Question -like "To delete them*") { "%(delete_answer)s" }
    elseif ($Question -like "Start Docker Desktop now*") { "%(start_answer)s" }
    else { "%(answer)s" }
}
function Wait-Seconds([int]$Seconds) { }
$env:ZEVS_UPDATE_AGREED = "%(agreed)s"
# WSL and Windows itself: nothing here looks at this computer or asks for administrator rights
$script:wsl = "%(wsl)s"
function Get-WslVersion { if ($script:wsl) { [version]$script:wsl } else { $null } }
function Get-VmPlatform { if ("%(vmp)s") { [int]"0%(vmp)s" } else { $null } }
function Get-WslDistributions { %(distros)s }
function Test-WslRunning { "%(wsl_running)s" -eq "yes" }
function Test-WslForbidden { "%(policy)s" -eq "yes" }
function Test-HyperVBackend { "%(hyperv)s" -eq "yes" }
function Test-Network { "%(network)s" -eq "yes" }
function Get-BootTime { [long]"%(boot)s" }
function Get-WslExe { "wsl.exe" }
if ("%(profile)s") { function Get-ProfileFolder { "%(profile)s" } }
function Invoke-Elevated([string]$Script) {
    Call "elevated $Script"
    if (%(elevated_error)s -eq 0 -and %(elevated_code)s -in @(0, 3010)) { $script:wsl = "%(wsl_after)s" }
    @{ Code = %(elevated_code)s; Error = %(elevated_error)s }
}
# the wait for the nodes is a loop around stand-ins here: a few rounds are enough
$script:NodeWaitSeconds = 15
function Test-WebUp([int]$Port) { "%(web)s" -eq "up" }
if ("%(real_start)s" -ne "yes") { function Start-Zevs { Call "start zevs" } }
switch ("%(script)s") { "install" { exit (Invoke-Install) } "start" { exit (Invoke-Start) } "uninstall" { exit (Invoke-Uninstall) } "reset-password" { exit (Invoke-Reset) } }
""".replace("NODE_IMAGE", NODE_IMAGE)
    .replace("API_IMAGE", API_IMAGE)
    .replace("FIRST_LINK", FIRST_LINK)
    .replace("LINK_VALUE", LINK_VALUE)
)

SH_STUBS = (
    r"""
ZEVS_INSTALL_LOAD_ONLY=1
ZEVS_START_LOAD_ONLY=1
ZEVS_UNINSTALL_LOAD_ONLY=1
ZEVS_RESET_LOAD_ONLY=1
ZEVS_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$ZEVS_ROOT/%(script)s.sh"
docker_state="%(docker)s"; running="%(running)s"; started=no; up=no
call() { printf '%%s\n' "$1" >>"$ROOT/calls.txt"; }
chmod() {
  case "$*" in
    *".env"*) call "chmod $*"; [ "%(icacls)s" = ok ] || return 1 ;;
  esac
  command chmod "$@"
}
if [ "%(short_write)s" = yes ]; then
  grep() { case "$*" in "-v -e "*"/.env") command grep "$@" | head -n 2 ;; *) command grep "$@" ;; esac; }
fi
os_name() { echo %(os)s; }
is_64bit() { return 0; }
memory_gb() { echo %(memory)s; }
arm_processor() { [ "%(arm)s" = yes ]; }
pull_images() { call "docker compose --profile forecast pull"; pins; return %(pull)s; }
pins() { [ ! -f "$ROOT/docker-compose.images.yml" ] || call "pins $(tr '\r\n' '  ' <"$ROOT/docker-compose.images.yml")"; }
free_disk_gb() { echo %(disk)s; }
port_free() { [ "%(port_free)s" = yes ]; }
have() { [ "$1" = brew ] && [ "%(installer)s" = yes ]; }
find_docker() { [ "$docker_state" = installed ]; }
docker_running() { [ "$running" = yes ] || { [ "$running" = after-start ] && [ "$started" = yes ]; }; }
docker_complaint() { [ "$running" != denied ] || echo "permission denied while trying to connect"; }
node_image() {
  if [ "%(nodes)s" = old ] && [ "$up" = no ]; then echo ghcr.io/alertx1978/zevs-node:0.9.0; return; fi
  found=""
  [ ! -f "$ROOT/images.lock.yml" ] || found=$(tr -d '\r' <"$ROOT/images.lock.yml" | sed -n 's|^ *image: \([^ ]*/zevs-node:[^ ]*\)$|\1|p')
  echo "${found:-NODE_IMAGE}"
}
node_report() {
  last=no
  loaded=$3
  case "$3" in last:*) last=yes loaded=${3#last:} ;; esac
  i=1
  while [ "$i" -le "$2" ]; do
    state=missing
    if [ "$last" = yes ]; then
      [ "$i" -le $(($2 - loaded)) ] || state=loaded
    else
      [ "$i" -gt "$loaded" ] || state=loaded
    fi
    echo "$state dep-$1$i $1 strategy $i"
    i=$((i + 1))
  done
  echo "report wanted=$2 loaded=$loaded"
}
ask_docker() {
  here=$ROOT
  old="%(old_folder)s"
  [ "$old" != HERE ] || old=$ROOT
  case "$*" in
    "FIRST_LINK") [ "%(first_link)s" = yes ] && echo LINK_VALUE ;;
    "volume ls"*)
      [ "%(volumes_fail)s" != yes ] || return 1
      for v in %(volumes)s; do echo "$v"; done
      ;;
    "ps -a "*) [ -z "$old" ] || printf '%%s\n' "$old" ;;
    "ps --filter"*)
      [ "%(nodes)s" != unreadable ] || return 1
      [ -n "%(nodes)s" ] || [ "$up" = yes ] || return 0
      id=n1
      after="%(after_paper)s"
      case "$*" in *service=node-mainnet*) id=n2 after="%(after_mainnet)s" ;; esac
      if [ "$up" = yes ] && [ "$after" = gone ]; then return 0; fi
      [ -z "$old" ] || here=$old
      case "$*" in
        *config-hash*)
          hash=new
          if [ "$up" = no ] && [ "%(nodes)s" = old ]; then hash=old; fi
          if [ "$up" = no ] && [ "%(settings)s" = changed ]; then hash=before; fi
          printf '%%s|%%s|%%s\n' "$id" "$hash" "$here"
          ;;
        *) printf '%%s|%%s\n' "$id" "$here" ;;
      esac
      ;;
    "compose "*"config --hash "*)
      call "hash $*"
      [ "%(hash)s" = ok ] || return 1
      printf '%%s\n' "node new" "node-mainnet new"
      ;;
    "inspect "*Config.Image*) node_image ;;
    "exec "*)
      [ "%(report)s" = ok ] || return 1
      if [ "$up" = yes ] && [ "%(report_after)s" != ok ]; then return 1; fi
      if [ "$up" = no ] && [ "%(report_before)s" != ok ]; then return 1; fi
      prefix=paper wanted="%(paper)s" spec="%(loaded_paper)s" after="%(after_paper)s"
      case "$*" in "exec n2 "*) prefix=real wanted="%(mainnet)s" spec="%(loaded_mainnet)s" after="%(after_mainnet)s" ;; esac
      [ -n "$spec" ] || spec=$wanted
      if [ "$up" = yes ] && [ -n "$after" ]; then spec=$after; fi
      node_report "$prefix" "$wanted" "$spec"
      ;;
    "info "*) awk 'BEGIN { printf "%%.0f %(processors)s\n", %(docker_memory)s * 1073741824 }' ;;
    "compose version") [ "%(compose)s" = yes ] ;;
    "compose config -q") [ "%(config)s" = ok ] ;;
    "compose "*"config --images") printf '%%s\n' redis:8-alpine API_IMAGE API_IMAGE NODE_IMAGE ;;
    "image inspect "*)
      # built: there by tag, not by the digests of a release
      [ "%(images)s" = present ] || { [ "%(images)s" = built ] && [ ! -f "$ROOT/docker-compose.images.yml" ]; }
      ;;
    "run --rm "*)
      [ "%(data_fail)s" != yes ] || return 1
      case "$*" in
        *key_fingerprint*)
          case "$*" in *"--entrypoint python API_IMAGE -m "*) ;; *) call "unexpected question: $*" ;; esac
          if [ -n "$PLATFORM_SECRETS_KEY" ]; then case "$*" in *"$PLATFORM_SECRETS_KEY"*) call "the key is on the command line" ;; esac; fi
          call "fingerprint with a key of ${#PLATFORM_SECRETS_KEY} characters"
          version="%(data_version)s"
          echo "version=${version:-none}"
          echo "keys=%(keys)s"
          ;;
        *) [ -z "%(data_version)s" ] || echo "%(data_version)s" ;;
      esac
      ;;
    "compose ps "*) [ "%(own_stack)s" != yes ] || echo 0123abcd ;;
    *) call "unexpected question: $*"; return 1 ;;
  esac
}
brew_install_docker() { call "brew install"; [ %(install_code)s = 0 ] && docker_state=installed; return %(install_code)s; }
start_docker() { call "start docker"; [ "%(desktop)s" = yes ] || return 1; started=yes; }
run_docker() {
  call "docker $*"
  DOCKER_OUTPUT="$ROOT/.docker-output"
  printf '%%s\n' "%(fail_output)s" >"$DOCKER_OUTPUT"
  case "$*" in
    "compose up"*)
      up=yes
      [ ! -d "$ROOT/exports" ] || call "exports are there before the start"
      ;;
    *" -c chown 10001:"*) [ "%(chown)s" = ok ] || return 17 ;;
  esac
  [ "$*" != "%(fail_step)s" ] || return 17
}
open_page() { [ "%(browser)s" = yes ] || return 1; call "open $1"; }
[ "%(real_start)s" = yes ] || start_zevs_again() { call "start zevs"; }
read_answer() {
  call "ask $1"
  case "$1" in
    "Build here"*) answer="%(build_answer)s" ;;
    *"NEW KEYS"*) answer="%(keys_answer)s" ;;
    "Go on from this folder"*) answer="%(folder_answer)s" ;;
    "Zevs is running"*) answer="%(update_answer)s" ;;
    "To delete them"*) answer="%(delete_answer)s" ;;
    *) answer="%(answer)s" ;;
  esac
}
wait_seconds() { :; }
# the wait for the nodes is a loop around stand-ins here: a few rounds are enough
NODE_WAIT_SECONDS=15
web_up() { [ "%(web)s" = up ]; }
case "%(script)s" in install) main ;; start) start_zevs ;; uninstall) uninstall ;; reset-password) reset_password ;; esac
""".replace("NODE_IMAGE", NODE_IMAGE)
    .replace("API_IMAGE", API_IMAGE)
    .replace("FIRST_LINK", FIRST_LINK)
    .replace("LINK_VALUE", LINK_VALUE)
)

PULL = "docker compose --profile forecast pull"
BUILD = ["docker compose --profile build build node-base", "docker compose build"]
START = [
    "docker compose --profile forecast run --rm forecaster-download",
    "docker compose up -d --no-build",
]
DOWNLOADED = [PULL, *START]
# install.ps1 switches the progress bar of the download off: the window cannot show it
QUIET_DOWNLOAD = START[0].replace("--rm ", "--rm -e HF_HUB_DISABLE_PROGRESS_BARS=1 ")
DOWN = "docker compose --profile forecast --profile build down"
UP_ONLY = "docker compose up -d --no-build --pull never"
PUT_ASIDE = (
    "docker run --rm --network none -v zevs_free_platform_data:/d -v zevs_free_platform_secrets:/s"
    f" --entrypoint python {API_IMAGE} -m platform_api.key_fingerprint /d --put-aside /s"
)


def lock(version: str, digit: str) -> str:
    lines = ["# zevs-release-images", "services:"]
    for service, name in (("platform-api", "api"), ("node", "node")):
        image = f"ghcr.io/alertx1978/zevs-{name}:{version}@sha256:{digit * 64}"
        lines += [f"  {service}:", f"    image: {image}"]
    return "\n".join(lines) + "\n"


def env_values(folder: Path) -> dict[str, str]:
    text = (folder / ".env").read_text(encoding="utf-8")
    pairs = (line.partition("=") for line in text.splitlines() if not line.startswith("#"))
    return {name: value for name, sep, value in pairs if sep}


class Installer:
    """Common cases; the subclasses say how to run one."""

    # the command that gets the forecast model
    download = START[0]

    def folder(self, **files: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # spaces and non-English letters in the path
        folder = Path(tmp.name, "My Zevs ünïcode folder")
        folder.mkdir()
        for name in FILES:
            shutil.copy(ROOT / name, folder / name)
        # the cases say which versions they mean, whatever the repository is at
        for name in ("VERSION", "IMAGES_VERSION"):
            (folder / name).write_text("1.0.0\n", encoding="ascii")
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")
        return folder

    def run_case(self, folder: Path | None = None, **changes: str):
        folder = folder or self.folder()
        (folder / "calls.txt").unlink(missing_ok=True)
        code, out = self.start(folder, {**NORMAL, **changes})
        calls = folder / "calls.txt"
        lines = calls.read_text(encoding="utf-8-sig").splitlines() if calls.exists() else []
        log = folder / "zevs-install.log"
        if log.exists() and (folder / ".env").exists():
            text = log.read_text(encoding="utf-8-sig", errors="replace")
            for line in (folder / ".env").read_text(encoding="utf-8").splitlines():
                name, _, value = line.partition("=")
                if name in SECRET_NAMES:
                    self.assertTrue(value)
                    self.assertNotIn(value, text + out, f"{name} is in the log or on the screen")
        for line in lines:
            self.assertNotIn("unexpected question", line)
            if changes.get("script", "install") == "install":
                self.assertNotRegex(
                    line,
                    r"docker .*(\bdown\b|\brm -f\b|volume|prune)",
                    "an install never deletes",
                )
        return code, out, lines

    def docker_calls(self, lines: list[str]) -> list[str]:
        return [line for line in lines if line.startswith("docker ")]

    def test_docker_there_and_running(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), DOWNLOADED)
        self.assertIn("open http://127.0.0.1:3400", calls)
        self.assertTrue((folder / ".env").exists())
        self.assertFalse([c for c in calls if c.startswith("ask")])

    def log_of(self, folder: Path) -> str:
        log = folder / "zevs-install.log"
        return log.read_text(encoding="utf-8-sig", errors="replace") if log.exists() else ""

    def pages(self, calls: list[str]) -> list[str]:
        return [c for c in calls if c.startswith("open http://127.0.0.1")]

    def test_without_an_own_password_a_one_time_link_opens(self) -> None:
        self.assertEqual(len(LINK_VALUE), 43)
        folder = self.folder()
        code, out, calls = self.run_case(folder, first_link="yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.pages(calls), [f"open {WELCOME}"])
        self.assertNotIn(LINK_VALUE, out + self.log_of(folder), "not on screen, not in the log")
        self.assertNotIn("PLATFORM_PASSWORD", out)

    def test_without_a_browser_the_link_is_shown_but_not_logged(self) -> None:
        folder = self.folder()
        code, out, _calls = self.run_case(folder, first_link="yes", browser="no")
        self.assertEqual(code, 0, out)
        self.assertIn(WELCOME, out)
        self.assertNotIn(LINK_VALUE, self.log_of(folder))

    def test_start_opens_the_browser_only_without_an_own_password(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        for first, pages in (("yes", [f"open {WELCOME}"]), ("", [])):
            code, out, calls = self.run_case(folder, script="start", first_link=first)
            self.assertEqual(code, 0, out)
            self.assertEqual(self.pages(calls), pages)
            self.assertNotIn(LINK_VALUE, out + self.log_of(folder))

    def reset(self, **changes: str):
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        kept = (folder / ".env").read_bytes()
        changes = {"script": "reset-password", "volumes": VOLUMES, "answer": "yes"} | changes
        code, out, calls = self.run_case(folder, **changes)
        self.assertEqual((folder / ".env").read_bytes(), kept, "the keys stay")
        return code, out, calls

    def test_reset_removes_the_password_and_opens_a_first_link(self) -> None:
        code, out, calls = self.reset(first_link="yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), [RESET])
        self.assertEqual(self.pages(calls), [f"open {WELCOME}"])
        self.assertTrue(calls[0].startswith("ask "), "asked before anything")
        self.assertNotIn("start zevs", calls)

    def test_reset_starts_zevs_when_it_does_not_answer(self) -> None:
        code, out, calls = self.reset(web="down")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), [RESET])
        self.assertIn("start zevs", calls)

    def test_reset_changes_nothing_without_a_yes(self) -> None:
        for answer in ("no", "", "maybe"):
            code, out, calls = self.reset(answer=answer)
            self.assertEqual(code, 0, out)
            self.assertIn("Nothing was changed.", out)
            self.assertEqual(self.docker_calls(calls), [])
            self.assertEqual(self.pages(calls), [])

    def test_reset_starts_docker_or_says_so(self) -> None:
        code, out, calls = self.reset(running="after-start")
        self.assertEqual(code, 0, out)
        self.assertIn("start docker", calls)
        code, out, calls = self.reset(running="never")
        self.assertEqual(code, 1, out)
        self.assertIn("Docker did not start", out)
        self.assertEqual(self.docker_calls(calls), [])

    def test_reset_without_stored_data_or_when_it_fails(self) -> None:
        code, out, calls = self.reset(volumes="")
        self.assertEqual((code, self.docker_calls(calls)), (0, []), out)
        self.assertIn("nothing to reset", out)
        code, out, calls = self.reset(fail_step=RESET.removeprefix("docker "))
        self.assertEqual(code, 1, out)
        self.assertIn("could not be removed", out)
        self.assertIn("free space", out)
        self.assertEqual(self.pages(calls), [])

    def test_reset_without_a_link_names_start_zevs(self) -> None:
        code, out, calls = self.reset(first_link="")
        self.assertEqual(code, 0, out)
        self.assertIn("it opens the page where you choose a password", out)
        self.assertNotIn("choose a password there", out)

    def test_reset_passes_on_a_start_that_fails(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        for name, text in (("start.ps1", "exit 1\r\n"), ("start.sh", "exit 1\n")):
            (folder / name).write_bytes(text.encode())
        code, out, calls = self.run_case(
            folder,
            script="reset-password",
            volumes=VOLUMES,
            answer="yes",
            web="down",
            real_start="yes",
        )
        self.assertEqual(code, 1, out)

    def test_second_run_keeps_the_keys_and_ignores_the_disk_need(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        first = (folder / ".env").read_bytes()
        code, out, calls = self.run_case(folder, disk="5", port_free="no", own_stack="yes")
        self.assertEqual(code, 0, out)
        self.assertEqual((folder / ".env").read_bytes(), first)
        self.assertEqual(self.docker_calls(calls), DOWNLOADED)

    def test_docker_missing_and_yes(self) -> None:
        code, out, calls = self.run_case(docker="missing", running="after-start")
        self.assertEqual(code, 0, out)
        self.assertIn(self.installed_call, calls)
        self.assertLess(
            calls.index(next(c for c in calls if c.startswith("ask"))),
            calls.index(self.installed_call),
        )
        self.assertIn("docker-subscription-service-agreement", out)

    def test_docker_missing_and_no(self) -> None:
        for answer in ("no", "", "maybe"):
            code, out, calls = self.run_case(docker="missing", answer=answer)
            self.assertEqual(code, 1, out)
            self.assertNotIn(self.installed_call, calls)
            self.assertEqual(self.docker_calls(calls), [])
            self.assertIn("What to do:", out)

    def test_no_package_manager(self) -> None:
        code, out, calls = self.run_case(docker="missing", installer="no")
        self.assertEqual(code, 1, out)
        self.assertNotIn(self.installed_call, calls)
        self.assertTrue([c for c in calls if c.startswith("open https://docs.docker.com/")], calls)

    def test_installed_but_off(self) -> None:
        code, out, calls = self.run_case(running="after-start")
        self.assertEqual(code, 0, out)
        self.assertIn("start docker", calls)

    def test_docker_never_comes_up(self) -> None:
        code, out, calls = self.run_case(running="never")
        self.assertEqual(code, 1, out)
        self.assertIn("did not start within 5 minutes", out)
        self.assertEqual(self.docker_calls(calls), [])

    def test_port_in_use(self) -> None:
        code, out, calls = self.run_case(port_free="no")
        self.assertEqual(code, 1, out)
        self.assertIn("Port 3400 is already used", out)
        self.assertEqual(self.docker_calls(calls), [])

    def test_too_little_memory(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder, memory="4")
        self.assertEqual(code, 1, out)
        self.assertIn(f"at least {self.need('memory', 'download')} GB", out)
        self.assertEqual(calls, [])
        self.assertFalse((folder / ".env").exists(), "nothing is changed by the checks")

    def test_too_little_disk(self) -> None:
        code, out, calls = self.run_case(disk="2")
        self.assertEqual(code, 1, out)
        self.assertIn("2 GB free", out)
        self.assertIn(f"about {self.need('disk', 'download')} GB", out)
        self.assertEqual(calls, [])

    def need(self, what: str, way: str) -> int:
        """The number the installers ask for; both must say the same."""
        name = "MIN_MEMORY_GB" if what == "memory" else "MIN_DISK_GB"
        sh = (ROOT / "install.sh").read_text(encoding="utf-8")
        value = int(re.search(rf"(?m)^{name}_{way.upper()}=(\d+)", sh).group(1))
        ps = (ROOT / "install.ps1").read_text(encoding="utf-8")
        table = "MinMemoryGB" if what == "memory" else "MinDiskGB"
        line = re.search(rf"(?m)^\${table} = @\{{ download = (\d+); build = (\d+) \}}", ps)
        self.assertEqual(value, int(line.group(1 if way == "download" else 2)))
        return value

    def test_download_works_with_the_fixed_images_of_a_release(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        code, out, calls = self.run_case(folder)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), DOWNLOADED)
        self.assertIn("MB", out)  # the size is said beforehand
        self.assertIn("a" * 64, next(c for c in calls if c.startswith("pins")))
        self.assertNotIn("test release", out)
        pins = (folder / "docker-compose.images.yml").read_text(encoding="utf-8")
        self.assertEqual(pins, lock("1.0.0", "a"))
        self.assertEqual(
            env_values(folder)["COMPOSE_FILE"], "docker-compose.yml;docker-compose.images.yml"
        )

    def test_a_test_release_says_so(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder)
        self.assertEqual(code, 0, out)
        self.assertIn("test release without fixed image digests", out)
        log = (folder / "zevs-install.log").read_text(encoding="utf-8-sig")
        self.assertIn("test release without fixed image digests", log)
        self.assertFalse((folder / "docker-compose.images.yml").exists())
        self.assertNotIn("COMPOSE_FILE", (folder / ".env").read_text(encoding="utf-8"))

    def test_download_breaks_and_yes_builds_without_the_digests(self) -> None:
        # halfway, no network and a wrong digest all end docker's download with an error
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        code, out, calls = self.run_case(folder, pull="18")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), [PULL, *BUILD, *START])
        self.assertIn("did not work (code 18)", out)
        self.assertIn("1 to 2 hours", out)
        self.assertIn(f"{self.need('memory', 'build')} GB of memory", out)
        self.assertIn(f"{self.need('disk', 'build')} GB of free disk", out)
        self.assertFalse((folder / "docker-compose.images.yml").exists())
        self.assertNotIn("COMPOSE_FILE", (folder / ".env").read_text(encoding="utf-8"))

    def test_download_breaks_and_no_stops(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        code, out, calls = self.run_case(folder, pull="1", build_answer="no")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [PULL])
        self.assertIn("there are no images, and you chose not to build them", out)
        self.assertFalse((folder / "docker-compose.images.yml").exists())
        self.assertNotIn("COMPOSE_FILE", (folder / ".env").read_text(encoding="utf-8"))

    def test_no_network_at_all(self) -> None:
        code, out, calls = self.run_case(pull="1", fail_step=BUILD[0].removeprefix("docker "))
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [PULL, BUILD[0]])
        self.assertIn("The download did not work", out)
        # not the same advice for every error of Docker (review M5)
        self.assertIn("Read Docker's lines above", out)

    def test_arm_and_yes_builds_without_downloading(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        code, out, calls = self.run_case(folder, arm="yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), [*BUILD, *START])
        self.assertIn("ARM processor", out)
        self.assertFalse((folder / "docker-compose.images.yml").exists())
        self.assertNotIn("COMPOSE_FILE", (folder / ".env").read_text(encoding="utf-8"))

    def test_arm_and_no_stops(self) -> None:
        code, out, calls = self.run_case(arm="yes", build_answer="no")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [])
        self.assertIn("answer yes to build here", out)

    def test_not_enough_for_building_only(self) -> None:
        enough = str(self.need("disk", "download") + 1)
        code, out, calls = self.run_case(pull="1", disk=enough)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [PULL])
        self.assertIn(f"building Zevs here needs about {self.need('disk', 'build')} GB", out)
        code, out, calls = self.run_case(arm="yes", memory=str(self.need("memory", "build") - 1))
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [])
        self.assertIn(f"at least {self.need('memory', 'build')} GB", out)
        # a big computer whose Docker was given too little
        code, out, calls = self.run_case(arm="yes", docker_memory="8")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [])
        self.assertIn("Docker has 8", out)

    def test_docker_has_too_little_memory_to_run_it(self) -> None:
        code, out, calls = self.run_case(docker_memory="1.9")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [])
        self.assertIn("Give Docker more memory", out)

    def test_update_to_a_newer_version(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        self.assertEqual(self.run_case(folder)[0], 0)
        keys = (folder / ".env").read_bytes()
        # the new release is unpacked over the folder
        for name in ("VERSION", "IMAGES_VERSION"):
            (folder / name).write_text("1.1.0\n", encoding="ascii")
        (folder / "images.lock.yml").write_text(lock("1.1.0", "b"), encoding="utf-8")
        code, out, calls = self.run_case(folder, disk="2", own_stack="yes")
        self.assertEqual(code, 1, out)  # new images need room
        self.assertEqual(self.docker_calls(calls), [])
        code, out, calls = self.run_case(folder, own_stack="yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), DOWNLOADED)
        self.assertIn("zevs-api:1.1.0", next(c for c in calls if c.startswith("pins")))
        self.assertEqual((folder / ".env").read_bytes(), keys)
        state = (folder / "zevs-install.state").read_text(encoding="utf-8-sig")
        self.assertEqual(state.strip(), "installed 1.1.0")

    def test_an_override_file_of_the_person_stays_in_use_and_the_digests_win(self) -> None:
        mine = "services: {}\n"
        folder = self.folder(
            **{"images.lock.yml": lock("1.0.0", "a"), "docker-compose.override.yml": mine}
        )
        code, out, _calls = self.run_case(folder)
        self.assertEqual(code, 0, out)
        self.assertEqual((folder / "docker-compose.override.yml").read_text(encoding="utf-8"), mine)
        self.assertEqual(
            env_values(folder)["COMPOSE_FILE"],
            "docker-compose.yml;docker-compose.override.yml;docker-compose.images.yml",
        )

    def test_a_second_run_of_a_release_asks_nothing(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        self.assertEqual(self.run_case(folder)[0], 0)
        code, out, calls = self.run_case(folder, own_stack="yes", nodes="current", images="present")
        self.assertEqual(code, 0, out)
        self.assertFalse([c for c in calls if c.startswith("ask Zevs is running")], calls)

    # ------------------------------------------------------------ a second folder (review B1)
    def second_folder(self, **changes: str):
        """A folder without .env on a computer that holds an installation made elsewhere."""
        folder = self.folder()
        result = self.run_case(folder, volumes=VOLUMES, old_folder="/old/zevs-1.0.0", **changes)
        return folder, result

    def test_a_second_folder_without_keys_stops_before_anything_is_made(self) -> None:
        for answer in ("", "yes", "new keys"):
            folder, (code, out, calls) = self.second_folder(keys_answer=answer)
            self.assertEqual(code, 1, out)
            self.assertIn("Zevs is already installed in /old/zevs-1.0.0.", out)
            self.assertIn("Copy the file .env", out)
            self.assertIn("you must save them again", out)
            self.assertEqual(self.docker_calls(calls), [])
            self.assertFalse((folder / ".env").exists(), "nothing was made")

    def test_only_the_typed_words_go_on_with_new_keys(self) -> None:
        folder, (code, out, calls) = self.second_folder(keys_answer="NEW KEYS")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), DOWNLOADED)
        self.assertTrue((folder / ".env").exists())

    def test_data_that_no_container_names_any_more_is_noticed_too(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder, volumes=VOLUMES)
        self.assertEqual(code, 1, out)
        self.assertIn("already installed on this computer", out)
        self.assertFalse((folder / ".env").exists())

    def test_keys_copied_from_another_folder_ask_first(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        here = dict(volumes=VOLUMES, old_folder="/old/zevs-1.0.0")
        code, out, calls = self.run_case(folder, folder_answer="no", **here)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [])
        self.assertIn("another folder: /old/zevs-1.0.0", out)
        code, out, calls = self.run_case(folder, **here)
        self.assertEqual(code, 0, out)

    def test_other_keys_than_the_old_folders_need_the_typed_words(self) -> None:
        old = self.folder()
        self.assertEqual(self.run_case(old)[0], 0)
        new = self.folder()
        self.assertEqual(self.run_case(new)[0], 0)  # its own, different keys
        where = dict(volumes=VOLUMES, old_folder=old.as_posix())
        code, out, calls = self.run_case(new, **where)
        self.assertEqual(code, 1, out)
        self.assertIn("has other keys", out)
        self.assertEqual(self.docker_calls(calls), [])

    def test_start_and_uninstall_look_too(self) -> None:
        folder = self.folder(**{"zevs-install.state": "installed 1.0.0\n"})
        where = dict(volumes=VOLUMES, old_folder="/old/zevs-1.0.0")
        code, out, calls = self.run_case(folder, script="start", **where)
        self.assertEqual(code, 1, out)
        self.assertIn("The file .env is missing.", out)
        self.assertEqual(self.docker_calls(calls), [])
        self.assertFalse((folder / ".env").exists())
        code, out, calls = self.run_case(folder, script="uninstall", answer="no", **where)
        self.assertIn("installed from another folder: /old/zevs-1.0.0", out)
        self.assertEqual(self.docker_calls(calls), [])

    def test_start_refuses_a_folder_that_was_updated_without_the_installer(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        code, out, calls = self.run_case(folder, script="start")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), [UP_ONLY])
        for name in ("VERSION", "IMAGES_VERSION"):
            (folder / name).write_text("1.1.0\n", encoding="ascii")
        code, out, calls = self.run_case(folder, script="start")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [])

    # ------------------------------------------------------------ running strategies (review B2)
    def update(self, **changes: str):
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        (folder / "images.lock.yml").write_text(lock("1.0.0", "b"), encoding="utf-8")
        before = sorted(
            (p.name, p.read_bytes()) for p in folder.iterdir() if p.is_file() and self.kept(p)
        )
        result = self.run_case(folder, **changes)
        return folder, before, result

    def kept(self, path: Path) -> bool:
        return path.name in (".env", "zevs-install.state", "docker-compose.images.yml")

    def asked(self, calls: list[str]) -> bool:
        return any(c.startswith("ask Zevs is running.") for c in calls)

    def test_no_changes_nothing_at_all(self) -> None:
        for answer in ("no", ""):
            folder, before, (code, out, calls) = self.update(nodes="old", update_answer=answer)
            self.assertEqual(code, 1, out)
            self.assertTrue(self.asked(calls), calls)
            self.assertIn("stops all strategies for some minutes", " ".join(calls))
            self.assertEqual(self.docker_calls(calls), [])
            after = sorted(
                (p.name, p.read_bytes()) for p in folder.iterdir() if p.is_file() and self.kept(p)
            )
            self.assertEqual(after, before)

    def test_yes_updates_and_real_money_is_named(self) -> None:
        _folder, _before, (code, out, calls) = self.update(nodes="old", paper="2", mainnet="1")
        self.assertEqual(code, 0, out)
        self.assertIn("REAL-MONEY", out)
        self.assertEqual(self.docker_calls(calls), DOWNLOADED)
        self.assertNotIn("ATTENTION", out)
        _folder, _before, (code, out, calls) = self.update(nodes="old", paper="2")
        self.assertEqual(code, 0, out)
        self.assertNotIn("REAL-MONEY", out)

    def test_if_it_cannot_be_found_out_the_stronger_question_is_asked(self) -> None:
        for changes in (dict(nodes="old", report="fail"), dict(nodes="unreadable")):
            _folder, _before, (code, out, calls) = self.update(update_answer="no", **changes)
            self.assertEqual(code, 1, out)
            self.assertIn("could not find out", out)
            self.assertIn("also with real money", out)
            self.assertEqual(self.docker_calls(calls), [])

    def test_nodes_that_stay_as_they_are_are_not_asked_about(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        code, out, calls = self.run_case(folder, nodes="current", images="present", paper="1")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.asked(calls), calls)

    def test_after_an_update_missing_strategies_are_said_plainly(self) -> None:
        _f, _b, (code, out, _calls) = self.update(
            nodes="old", paper="2", mainnet="1", after_mainnet="0"
        )
        self.assertEqual(code, 1, out)
        self.assertIn("ATTENTION: the real-money node no longer runs: real strategy 1", out)
        _f, _b, (code, out, _calls) = self.update(nodes="old", paper="1", after_paper="gone")
        self.assertEqual(code, 1, out)
        self.assertIn("ATTENTION: the paper node did not come back", out)

    # ------------------------------------------------------------ helpers of the cases below
    def installed_folder(self, **files: str) -> Path:
        folder = self.folder(**files)
        code, out, _calls = self.run_case(folder)
        self.assertEqual(code, 0, out)
        return folder

    def add_env_line(self, folder: Path, line: str) -> None:
        with (folder / ".env").open("a", encoding="utf-8", newline="") as handle:
            handle.write(line + "\n")

    # ------------------------------------------------------------ .env is never half written (B1)
    def test_a_write_that_fails_leaves_env_as_it_was(self) -> None:
        folder = self.installed_folder()
        before = (folder / ".env").read_bytes()
        (folder / ".env.new").mkdir()  # the new copy cannot be written
        code, out, calls = self.run_case(folder, docker_memory="3.8")
        self.assertEqual((folder / ".env").read_bytes(), before)
        self.assertEqual(code, 1, out)
        self.assertIn("Could not write the file .env", out)
        self.assertNotIn(START[1], calls)

    def test_an_incomplete_copy_never_replaces_env(self) -> None:
        folder = self.installed_folder()
        before = (folder / ".env").read_bytes()
        code, out, _calls = self.run_case(folder, docker_memory="3.8", short_write="yes")
        self.assertEqual((folder / ".env").read_bytes(), before)
        self.assertEqual(code, 1, out)
        self.assertIn("Could not write the file .env", out)

    def test_a_value_that_is_right_is_not_written_again(self) -> None:
        folder = self.installed_folder(**{"images.lock.yml": lock("1.0.0", "a")})
        before = (folder / ".env").read_bytes()
        (folder / ".env.new").mkdir()
        code, out, _calls = self.run_case(folder, images="present")
        self.assertEqual((folder / ".env").read_bytes(), before)
        self.assertEqual(code, 0, out)

    def test_a_copy_of_the_digests_that_fails_keeps_the_old_ones(self) -> None:
        folder = self.installed_folder(**{"images.lock.yml": lock("1.0.0", "a")})
        (folder / "images.lock.yml").write_text(lock("1.0.0", "b"), encoding="utf-8")
        (folder / "docker-compose.images.yml.new").mkdir()
        code, out, calls = self.run_case(folder)
        pins = (folder / "docker-compose.images.yml").read_text(encoding="utf-8")
        self.assertEqual(pins, lock("1.0.0", "a"))
        self.assertEqual(code, 1, out)
        self.assertNotIn(START[1], calls)

    # ------------------------------------------------------------ a changed setting recreates (B2)
    def test_a_changed_setting_alone_asks_before_the_nodes_are_made_again(self) -> None:
        folder = self.installed_folder()
        for script in ("install", "start"):
            code, out, calls = self.run_case(
                folder,
                script=script,
                nodes="current",
                images="present",
                settings="changed",
                mainnet="1",
                update_answer="no",
            )
            self.assertTrue(self.asked(calls), (script, out, calls))
            self.assertIn("REAL-MONEY", out)
            self.assertEqual(code, 1, out)
            self.assertEqual(self.docker_calls(calls), [], script)

    def test_without_a_hash_the_stronger_question_is_asked(self) -> None:
        folder = self.installed_folder()
        code, out, calls = self.run_case(
            folder, nodes="current", images="present", hash="fail", update_answer="no"
        )
        self.assertEqual(code, 1, out)
        self.assertIn("could not find out", out)
        self.assertEqual(self.docker_calls(calls), [])

    def test_the_hash_is_asked_of_the_files_that_will_be_used(self) -> None:
        folder = self.installed_folder(**{"images.lock.yml": lock("1.0.0", "a")})
        code, out, calls = self.run_case(folder, nodes="current", images="present")
        self.assertEqual(code, 0, out)
        asked = next(c for c in calls if c.startswith("hash "))
        self.assertIn("-f docker-compose.yml -f images.lock.yml config --hash", asked)
        self.assertFalse(self.asked(calls), calls)

    # ------------------------------------------------------------ Start never updates (B3)
    def test_start_in_a_new_folder_does_nothing(self) -> None:
        old = self.installed_folder()
        new = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        shutil.copy(old / ".env", new / ".env")
        code, out, calls = self.run_case(
            new,
            script="start",
            volumes=VOLUMES,
            old_folder=old.as_posix(),
            nodes="old",
            mainnet="1",
        )
        self.assertEqual(self.docker_calls(calls), [], out)
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"Install Zevs' first|install\.sh first")

    def test_start_looks_for_another_folder_also_with_a_env_file(self) -> None:
        folder = self.installed_folder()
        code, out, calls = self.run_case(
            folder,
            script="start",
            volumes=VOLUMES,
            old_folder="/old/zevs-1.0.0",
            folder_answer="no",
        )
        self.assertEqual(code, 1, out)
        self.assertIn("another folder: /old/zevs-1.0.0", out)
        self.assertEqual(self.docker_calls(calls), [])

    # ------------------------------------------------------------ did they come back (B4)
    def test_a_node_that_does_not_come_back_is_said_last(self) -> None:
        for trouble in (
            dict(web="down"),
            dict(fail_step="compose up -d --no-build", fail_output="container x is unhealthy"),
        ):
            _f, _b, (code, out, _calls) = self.update(
                nodes="old", mainnet="1", after_mainnet="gone", **trouble
            )
            self.assertEqual(code, 1, out)
            self.assertIn("ATTENTION: the real-money node did not come back", out)
            self.assertGreater(out.index("ATTENTION"), out.index("Stopped:"), out)

    def test_strategies_are_compared_by_name_not_by_count(self) -> None:
        _f, _b, (code, out, _calls) = self.update(
            nodes="old", paper="2", loaded_paper="1", after_paper="last:1"
        )
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"ATTENTION: the paper node no longer runs: paper strategy 1")

    def test_what_was_not_running_before_is_said_too(self) -> None:
        _f, _b, (code, out, _calls) = self.update(nodes="old", paper="2", loaded_paper="1")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"before the update the paper node did not run: paper strategy 2")

    def test_real_money_is_decided_by_what_is_wanted_not_by_what_is_loaded(self) -> None:
        _f, _b, (_code, out, calls) = self.update(
            nodes="old", mainnet="1", loaded_mainnet="0", update_answer="no"
        )
        self.assertTrue(self.asked(calls), calls)
        self.assertIn("REAL-MONEY", out)

    def test_a_state_that_cannot_be_read_afterwards_is_said(self) -> None:
        _f, _b, (code, out, _calls) = self.update(nodes="old", mainnet="1", report_after="fail")
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"Could not find out whether the real-money node")
        self.assertIn("Monitor", out)

    def test_start_looks_whether_the_strategies_came_back(self) -> None:
        folder = self.installed_folder()
        code, out, _calls = self.run_case(
            folder,
            script="start",
            nodes="current",
            settings="changed",
            mainnet="1",
            after_mainnet="0",
        )
        self.assertEqual(code, 1, out)
        self.assertIn("ATTENTION: the real-money node no longer runs: real strategy 1", out)

    # ------------------------------------------------------------ stored keys and another .env (M1)
    def test_other_keys_than_the_stored_ones_need_the_typed_words(self) -> None:
        folder = self.installed_folder()
        here = dict(volumes=VOLUMES, keys="other")
        code, out, calls = self.run_case(folder, **here)
        self.assertEqual(code, 1, out)
        self.assertTrue([c for c in calls if c.startswith("ask") and "NEW KEYS" in c], calls)
        self.assertNotIn(START[1], calls)
        code, out, calls = self.run_case(folder, keys_answer="NEW KEYS", **here)
        self.assertEqual(code, 0, out)
        self.assertIn("fingerprint with a key of 44 characters", calls)
        self.assertNotIn("the key is on the command line", calls)

    def test_after_new_keys_the_old_exchange_keys_are_put_aside(self) -> None:
        folder = self.installed_folder()
        here = dict(volumes=VOLUMES, keys="other")
        code, out, calls = self.run_case(folder, keys_answer="NEW KEYS", **here)
        self.assertEqual(code, 0, out)
        aside = self.put_aside(calls)
        self.assertEqual(aside, [PUT_ASIDE])
        self.assertLess(calls.index(aside[0]), calls.index(START[1]))
        self.assertIn(
            "The old exchange keys were put aside. Save your keys again in Settings.", out
        )
        # typed earlier, for the folder, and not a second time
        new, (code, out, calls) = self.second_folder(keys_answer="NEW KEYS", keys="other")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.put_aside(calls), [PUT_ASIDE])
        self.assertEqual(len([c for c in calls if c.startswith("ask") and "NEW KEYS" in c]), 1)

    def test_the_old_exchange_keys_are_never_touched_otherwise(self) -> None:
        folder = self.installed_folder()
        for changes in (dict(keys="ok"), dict(keys="none"), dict(keys="other")):
            code, out, calls = self.run_case(folder, volumes=VOLUMES, **changes)
            self.assertEqual(self.put_aside(calls), [], out)
        _new, (code, out, calls) = self.second_folder(keys_answer="NEW KEYS", keys="ok")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.put_aside(calls), [], out)

    def test_keys_that_cannot_be_put_aside_stop_before_the_start(self) -> None:
        folder = self.installed_folder()
        code, out, calls = self.run_case(
            folder,
            volumes=VOLUMES,
            keys="other",
            keys_answer="NEW KEYS",
            fail_step=PUT_ASIDE.removeprefix("docker "),
        )
        self.assertEqual(code, 1, out)
        self.assertIn("could not be put aside", out)
        self.assertNotIn(START[1], calls)

    def put_aside(self, calls: list[str]) -> list[str]:
        return [c for c in calls if "--put-aside" in c]

    # ------------------------------------------------------------ did they come back: the two other ways
    def test_nodes_that_were_off_before_and_miss_strategies_are_said(self) -> None:
        folder = self.installed_folder()
        for script in ("install", "start"):
            code, out, calls = self.run_case(
                folder,
                script=script,
                volumes=VOLUMES,
                images="present",
                mainnet="1",
                after_mainnet="0",
            )
            self.assertEqual(code, 1, out)
            self.assertIn("ATTENTION: not running on the real-money node: real strategy 1", out)

    def test_a_state_that_could_not_be_read_before_is_said_afterwards(self) -> None:
        _f, _b, (_code, out, calls) = self.update(nodes="old", mainnet="1", report_before="fail")
        self.assertTrue(self.asked(calls), calls)
        self.assertIn("What the real-money node ran before could not be read", out)

    def test_it_says_that_it_is_looking_before_it_waits_for_the_strategies(self) -> None:
        _f, _b, (code, out, _calls) = self.update(nodes="old", paper="1")
        self.assertEqual(code, 0, out)
        self.assertIn("Looking whether your strategies run again", out)
        code, out, _calls = self.run_case()
        self.assertNotIn("Looking whether your strategies", out)

    # ------------------------------------------------------------ Start after a restart of the computer
    def test_start_switches_docker_on(self) -> None:
        folder = self.installed_folder()
        code, out, calls = self.run_case(folder, script="start", running="after-start")
        self.assertEqual(code, 0, out)
        self.assertIn("start docker", calls)
        self.assertNotIn("3 of 5", out)
        self.assertEqual(self.docker_calls(calls), [UP_ONLY])

    def test_start_speaks_of_starting_and_not_of_an_update(self) -> None:
        folder = self.installed_folder()
        code, out, calls = self.run_case(
            folder,
            script="start",
            nodes="current",
            settings="changed",
            mainnet="1",
            update_answer="no",
        )
        self.assertEqual(code, 1, out)
        said = out + " ".join(calls)
        self.assertIn("Starting it again stops all strategies", said)
        self.assertRegex(out, r"Start Zevs|sh start\.sh")
        self.assertNotIn("update", said)
        self.assertNotIn("installer again", said)
        self.assertEqual(self.docker_calls(calls), [])

    def test_start_makes_no_new_keys_for_stored_data(self) -> None:
        for answer in ("NEW KEYS", ""):
            folder = self.folder(**{"zevs-install.state": "installed 1.0.0\n"})
            code, out, calls = self.run_case(
                folder, script="start", volumes=VOLUMES, keys_answer=answer, keys="other"
            )
            self.assertEqual(code, 1, out)
            self.assertIn("The file .env is missing.", out)
            self.assertIn("Copy it back into this folder. If it is lost, ", out)
            self.assertRegex(out, r"double-click 'Install Zevs'|run sh install\.sh")
            self.assertFalse((folder / ".env").exists(), "nothing was made")
            self.assertEqual(self.docker_calls(calls), [])
            self.assertFalse([c for c in calls if c.startswith("ask")], calls)

    def test_docker_that_does_not_list_the_volumes_stops_before_anything_is_made(self) -> None:
        for script in ("install", "start"):
            folder = self.folder(**{"zevs-install.state": "installed 1.0.0\n"})
            code, out, calls = self.run_case(folder, script=script, volumes_fail="yes")
            self.assertEqual(code, 1, out)
            self.assertIn("Docker did not say whether Zevs is installed already.", out)
            self.assertFalse((folder / ".env").exists(), "nothing was made")
            self.assertEqual(self.docker_calls(calls), [])

    def test_a_state_that_is_only_not_there_yet_at_a_start_is_no_worry(self) -> None:
        folder = self.installed_folder()
        code, out, calls = self.run_case(
            folder, script="start", nodes="current", paper="1", mainnet="1", report_before="fail"
        )
        self.assertEqual(code, 0, out)
        self.assertFalse(self.asked(calls), calls)
        self.assertNotIn("could not be read", out)

    def test_the_same_keys_or_none_stored_ask_nothing(self) -> None:
        folder = self.installed_folder()
        for keys in ("ok", "none"):
            code, out, calls = self.run_case(folder, volumes=VOLUMES, keys=keys)
            self.assertEqual(code, 0, out)
            self.assertFalse([c for c in calls if c.startswith("ask")], calls)

    def test_stored_data_that_cannot_be_read_stops(self) -> None:
        folder = self.installed_folder()
        code, out, calls = self.run_case(folder, volumes=VOLUMES, data_fail="yes")
        self.assertEqual(code, 1, out)
        self.assertNotIn(START[1], calls)

    # ------------------------------------------------------------ who may read .env (M2)
    def test_a_failed_protection_of_env_is_said_and_it_goes_on(self) -> None:
        folder = self.installed_folder()
        code, out, _calls = self.run_case(folder, icacls="fail")
        self.assertEqual(code, 0, out)
        self.assertIn("Other users of this computer may be able to read .env", out)

    # ------------------------------------------------------------ small Docker (M5, decision 11)
    def test_values_of_the_installer_follow_docker_and_values_of_the_person_stay(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder, docker_memory="3.8", processors="2")[0], 0)
        values = env_values(folder)
        self.assertEqual(values.get("BACKTESTER_MEM"), "1536m")
        self.assertEqual(values.get("FORECASTER_MEM"), "2560m")
        self.assertEqual(values.get("FORECASTER_BATCH_WORKERS"), "2")
        self.assertEqual(values.get("FORECASTER_CPUS"), "2")
        self.assertEqual(self.run_case(folder, docker_memory="12")[0], 0)
        values = env_values(folder)
        for name in (
            "BACKTESTER_MEM",
            "FORECASTER_MEM",
            "FORECASTER_BATCH_WORKERS",
            "FORECASTER_CPUS",
        ):
            self.assertNotIn(name, values)
        self.add_env_line(folder, "BACKTESTER_MEM=3g")
        self.assertEqual(self.run_case(folder, docker_memory="3.8")[0], 0)
        self.assertEqual(env_values(folder)["BACKTESTER_MEM"], "3g")
        self.assertEqual(env_values(folder)["FORECASTER_MEM"], "2560m")
        # changed by the person after the installer had set it: theirs from then on
        text = (
            (folder / ".env")
            .read_text(encoding="utf-8")
            .replace("\nFORECASTER_MEM=2560m", "\nFORECASTER_MEM=3g")
        )
        (folder / ".env").write_text(text, encoding="utf-8", newline="")
        self.assertEqual(self.run_case(folder, docker_memory="12")[0], 0)
        self.assertEqual(env_values(folder)["FORECASTER_MEM"], "3g")

    # ------------------------------------------------------------ low points
    def test_override_files_ending_in_yaml_stay_in_use(self) -> None:
        folder = self.folder(
            **{
                "images.lock.yml": lock("1.0.0", "a"),
                "docker-compose.override.yaml": "services: {}\n",
            }
        )
        self.assertEqual(self.run_case(folder)[0], 0)
        self.assertEqual(
            env_values(folder)["COMPOSE_FILE"],
            "docker-compose.yml;docker-compose.override.yaml;docker-compose.images.yml",
        )

    def test_a_replaced_compose_file_line_is_said(self) -> None:
        folder = self.installed_folder(**{"images.lock.yml": lock("1.0.0", "a")})
        code, out, _calls = self.run_case(folder, images="present")
        self.assertNotIn("was replaced", out)
        text = (folder / ".env").read_text(encoding="utf-8")
        text = re.sub(r"(?m)^COMPOSE_FILE=.*$", "COMPOSE_FILE=docker-compose.yml;mine.yml", text)
        (folder / ".env").write_text(text, encoding="utf-8", newline="")
        code, out, _calls = self.run_case(folder, images="present")
        self.assertEqual(code, 0, out)
        self.assertRegex(
            out, r"COMPOSE_FILE in \.env was replaced; it was: docker-compose\.yml;mine\.yml"
        )

    def test_after_a_build_the_next_run_does_not_download_again(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        self.assertEqual(self.run_case(folder, pull="1")[0], 0)
        code, out, calls = self.run_case(folder, images="built", pull="1", nodes="current")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), START)
        self.assertFalse(self.asked(calls), calls)

    def test_an_update_refused_at_the_build_question_says_the_old_one_runs(self) -> None:
        folder = self.installed_folder()
        for name in ("VERSION", "IMAGES_VERSION"):
            (folder / name).write_text("1.1.0\n", encoding="ascii")
        code, out, _calls = self.run_case(folder, pull="1", build_answer="no")
        self.assertEqual(code, 1, out)
        self.assertIn("The update was not made. Version 1.0.0 keeps running.", out)
        self.assertNotIn("Zevs was not installed", out)

    # ------------------------------------------------------------ a second run is the start button (M2)
    def test_images_on_the_disk_mean_no_download(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        self.assertEqual(self.run_case(folder)[0], 0)
        code, out, calls = self.run_case(folder, images="present", pull="1", disk="1")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), START)
        self.assertIn("nothing to download", out)

    def test_an_installed_version_is_never_offered_a_build(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        self.assertEqual(self.run_case(folder)[0], 0)
        code, out, calls = self.run_case(folder, pull="1")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [PULL])
        self.assertFalse(any(c.startswith("ask Build") for c in calls), calls)
        self.assertEqual(
            (folder / "docker-compose.images.yml").read_text(encoding="utf-8"), lock("1.0.0", "a")
        )

    def test_a_failed_update_keeps_the_old_digests(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        self.assertEqual(self.run_case(folder)[0], 0)
        (folder / "images.lock.yml").write_text(lock("1.0.0", "b"), encoding="utf-8")
        (folder / "zevs-install.state").write_text("installed 0.9.0\n", encoding="ascii")
        code, out, _calls = self.run_case(folder, pull="1", build_answer="no")
        self.assertEqual(code, 1, out)
        pins = (folder / "docker-compose.images.yml").read_text(encoding="utf-8")
        self.assertEqual(pins, lock("1.0.0", "a"))
        self.assertIn("docker-compose.images.yml", env_values(folder)["COMPOSE_FILE"])

    def test_a_model_that_cannot_be_fetched_does_not_stop_the_installation(self) -> None:
        code, out, calls = self.run_case(fail_step=self.download.removeprefix("docker "))
        self.assertEqual(code, 0, out)
        self.assertIn("forecast model could not be downloaded", out)
        self.assertEqual(self.docker_calls(calls), DOWNLOADED)

    def test_the_folder_exports_is_made_before_the_start_and_keeps_its_files(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder)
        self.assertEqual(code, 0, out)
        self.assertIn("exports are there before the start", calls)
        (folder / "exports" / "mine.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.run_case(folder)[0], 0)
        self.assertTrue((folder / "exports" / "mine.json").is_file())

    def test_an_update_stopped_by_exports_keeps_the_old_digests(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        self.assertEqual(self.run_case(folder)[0], 0)
        shutil.rmtree(folder / "exports")
        (folder / "exports").write_text("a file where the folder belongs", encoding="utf-8")
        (folder / "images.lock.yml").write_text(lock("1.0.0", "b"), encoding="utf-8")
        (folder / "zevs-install.state").write_text("installed 0.9.0\n", encoding="ascii")
        code, out, calls = self.run_case(folder)
        self.assertEqual(code, 1, out)
        self.assertIn("The folder exports could not be created.", out)
        self.assertFalse([c for c in calls if c.startswith("docker compose up")], calls)
        pins = (folder / "docker-compose.images.yml").read_text(encoding="utf-8")
        self.assertEqual(pins, lock("1.0.0", "a"))

    # ------------------------------------------------------------ the computer (M4, M5, M11, low)
    def test_few_processors_lower_what_the_containers_ask_for(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder, processors="2")[0], 0)
        self.assertEqual(env_values(folder)["FORECASTER_CPUS"], "2")
        self.assertNotIn("BACKTESTER_CPUS", env_values(folder))
        folder = self.folder()
        self.assertEqual(self.run_case(folder, processors="1")[0], 0)
        self.assertEqual(env_values(folder)["BACKTESTER_CPUS"], "1")
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        self.assertNotIn("FORECASTER_CPUS", env_values(folder))

    def test_a_small_docker_gets_fewer_forecast_workers(self) -> None:
        # measured: 4.0 GB with six batch workers, 2.0 GB with two
        folder = self.folder()
        self.assertEqual(self.run_case(folder, docker_memory="3.8")[0], 0)
        self.assertEqual(env_values(folder)["FORECASTER_BATCH_WORKERS"], "2")
        folder = self.folder()
        self.assertEqual(self.run_case(folder, docker_memory="7.7")[0], 0)
        self.assertNotIn("FORECASTER_BATCH_WORKERS", env_values(folder))
        code, out, calls = self.run_case(docker_memory="3")
        self.assertEqual(code, 1, out)
        self.assertIn("at least 4 GB", out)

    def test_missing_compose_and_broken_settings_have_their_own_words(self) -> None:
        for changes, words in (
            (dict(compose="no"), "Compose plugin"),
            (dict(config="bad"), ".env"),
        ):
            code, out, calls = self.run_case(**changes)
            self.assertEqual(code, 1, out)
            self.assertIn(words, out)
            self.assertNotIn("internet", out)
            self.assertEqual(self.docker_calls(calls), [])

    def test_docker_errors_get_the_advice_that_fits(self) -> None:
        for said, words in (
            ("Error: Pool overlaps with other one", "PLATFORM_NETWORK_SUBNET"),
            (  # what Docker of today says
                "failed to create network zevs-free_zevs-network: conflicts with network other: networks have overlapping IPv4",
                "PLATFORM_NETWORK_SUBNET",
            ),
            ("port is already allocated", "PLATFORM_WEB_PORT"),
            ("container x is unhealthy", "did not become healthy"),
            ("something else", "Read Docker's lines above"),
        ):
            code, out, _calls = self.run_case(
                fail_step="compose up -d --no-build", fail_output=said
            )
            self.assertEqual(code, 1, out)
            self.assertIn(words, out)

    def test_a_lock_of_another_version_is_refused(self) -> None:
        folder = self.folder(**{"images.lock.yml": lock("0.9.0", "a")})
        code, out, calls = self.run_case(folder)
        self.assertEqual(code, 1, out)
        self.assertIn("belongs to another version", out)
        self.assertEqual(self.docker_calls(calls), [])

    def test_data_of_a_newer_version_is_not_started(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        code, out, calls = self.run_case(folder, volumes=VOLUMES, data_version="1.2.0")
        self.assertEqual(code, 1, out)
        self.assertIn("newer than this 1.0.0", out)
        self.assertNotIn(START[1], calls)
        code, out, _calls = self.run_case(folder, volumes=VOLUMES, data_version="1.0.0")
        self.assertEqual(code, 0, out)

    def test_the_premium_lab_gets_limits_that_fit_the_memory_of_docker(self) -> None:
        folder = self.folder()
        for memory, limit in (
            ("4", "1g"),
            ("6.9", "1g"),
            ("7.7", "2048m"),
            ("9.5", "3584m"),  # PowerShell must not round the difference to a whole number
            ("10.7", "4812m"),
            ("12", "6144m"),
            ("32", "6144m"),
        ):
            with self.subTest(memory=memory):
                code, out, _calls = self.run_case(folder, docker_memory=memory)
                self.assertEqual(code, 0, out)
                values = env_values(folder)
                self.assertEqual(values.get("PREMIUM_LAB_MEM"), limit)
                self.assertNotIn("PREMIUM_LAB_CPUS", values)
        self.assertEqual(self.run_case(folder, docker_memory="12", processors="1")[0], 0)
        self.assertEqual(env_values(folder).get("PREMIUM_LAB_CPUS"), "1")
        # changed by the person after the installer had set it: theirs from then on
        env = folder / ".env"
        text = env.read_text(encoding="utf-8")
        self.assertIn("\nPREMIUM_LAB_MEM=6144m", text)
        text = text.replace("\nPREMIUM_LAB_MEM=6144m", "\nPREMIUM_LAB_MEM=3g")
        env.write_text(text, encoding="utf-8", newline="")
        self.assertEqual(self.run_case(folder, docker_memory="4")[0], 0)
        self.assertEqual(env_values(folder)["PREMIUM_LAB_MEM"], "3g")

    # ------------------------------------------------------------ the keys and uninstall (M10)
    def test_every_install_gets_its_own_random_keys(self) -> None:
        first, second = self.folder(), self.folder()
        self.assertEqual(self.run_case(first)[0], 0)
        self.assertEqual(self.run_case(second)[0], 0)
        a, b = env_values(first), env_values(second)
        for name in SECRET_NAMES:
            self.assertGreater(len(set(a[name])), 10, name)  # random, not one repeated letter
            self.assertGreater(len(set(b[name])), 10, name)
            self.assertNotEqual(a[name], b[name], name)
        self.assertEqual(len({a[name] for name in SECRET_NAMES}), len(SECRET_NAMES))
        self.assertFalse((first / ".env.new").exists())

    def test_uninstall_deletes_only_on_the_exact_word(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        for word in ("", "delete", "yes"):
            code, out, calls = self.run_case(folder, script="uninstall", delete_answer=word)
            self.assertEqual(code, 0, out)
            self.assertEqual(self.docker_calls(calls), [DOWN])
            self.assertIn("Keep the file .env", out)
            self.assertIn("stored keys and Premium can be kept", out)
            self.assertTrue((folder / "zevs-install.state").exists())
        code, out, calls = self.run_case(folder, script="uninstall", delete_answer="DELETE")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), [DOWN + " --volumes --rmi all"])
        self.assertFalse((folder / "zevs-install.state").exists())
        code, out, calls = self.run_case(folder, script="uninstall", answer="no")
        self.assertEqual(self.docker_calls(calls), [])

    def test_uninstall_works_without_the_env_file(self) -> None:
        code, out, calls = self.run_case(script="uninstall")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.docker_calls(calls), [DOWN])

    def test_a_failed_build_says_what_to_do_and_where_the_log_is(self) -> None:
        code, out, calls = self.run_case(pull="1", fail_step="compose build")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.docker_calls(calls), [PULL, *BUILD])
        self.assertIn("What to do:", out)
        self.assertIn("zevs-install.log", out)

    def test_no_answer_from_the_web_page(self) -> None:
        code, out, _calls = self.run_case(web="down")
        self.assertEqual(code, 1, out)
        self.assertIn("does not answer", out)


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "needs Windows PowerShell")
class TestWindowsInstaller(Installer, unittest.TestCase):
    installed_call = "winget install"
    download = QUIET_DOWNLOAD

    def docker_calls(self, lines: list[str]) -> list[str]:
        # exactly the quiet command counts as the download; the command without the switch does not
        named = {QUIET_DOWNLOAD: START[0], START[0]: "no quiet switch: " + START[0]}
        return [named.get(line, line) for line in super().docker_calls(lines)]

    def start(self, folder: Path, case: dict[str, str]) -> tuple[int, str]:
        script = folder / "case.ps1"
        script.write_text(PS_STUBS % case, encoding="utf-8-sig")
        done = subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
        return done.returncode, (done.stdout + done.stderr).decode("utf-8", "replace")

    def powershell(self, folder: Path, body: str) -> subprocess.CompletedProcess:
        (folder / "one.ps1").write_text(
            '$ErrorActionPreference = "Stop"\n' + body, encoding="utf-8-sig"
        )
        return subprocess.run(
            [
                POWERSHELL,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(folder / "one.ps1"),
            ],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )

    def agreed(self, agreed: str, **changes: str) -> tuple[bool, str]:
        """Whether the installer asked, when "Update Zevs" had asked about `agreed`."""
        case = dict(nodes="old", paper="2", mainnet="1", update_answer="no") | changes
        _folder, _before, (code, out, calls) = self.update(agreed=agreed, **case)
        asked = self.asked(calls)
        # a question that was not answered with yes stops; a question left out goes on
        self.assertEqual(code, 1 if asked else 0, out)
        self.assertEqual(bool(self.docker_calls(calls)), not asked, calls)
        return asked, out

    ALL = "node-mainnet:dep-real1,node:dep-paper1,node:dep-paper2"

    def test_what_was_agreed_to_in_update_zevs_is_not_asked_again(self) -> None:
        for agreed in (self.ALL, self.ALL + ",node:stopped-since"):
            asked, out = self.agreed(agreed)
            self.assertFalse(asked, agreed)
            self.assertIn("You agreed to this in 'Update Zevs'.", out)
            self.assertIn("REAL-MONEY", out)
        self.assertFalse(self.agreed("none", paper="0", mainnet="0")[0])

    def test_one_more_strategy_or_an_answer_that_does_not_count_is_asked_about(self) -> None:
        one_less = "node:dep-paper1,node:dep-paper2"
        other_node = "node:dep-real1,node:dep-paper1,node:dep-paper2"
        damaged = (self.ALL + ",", "all", self.ALL.replace(",", " "), self.ALL.upper(), "none,x")
        for agreed in (one_less, other_node, "none", "unknown", "", *damaged):
            with self.subTest(agreed=agreed):
                self.assertTrue(self.agreed(agreed)[0])

    def test_an_agreement_does_not_count_when_something_cannot_be_read(self) -> None:
        for changes in (dict(report="fail"), dict(nodes="unreadable"), dict(hash="fail")):
            with self.subTest(**changes):
                self.assertTrue(self.agreed(self.ALL, **changes)[0])
        # wanted=2, one strategy named, and the agreement holds exactly that one
        short = dict(report="short", paper="2", mainnet="0")
        self.assertTrue(self.agreed("node:dep-paper2", **short)[0])

    def test_the_real_winget_step_shows_an_unfinished_question_and_accepts_nothing(self) -> None:
        folder = self.folder()
        (folder / "winget.cmd").write_bytes(
            b'@echo off\r\necho %*>"%~dp0args.txt"\r\nset /p x="Do you agree? [Y/N] "\r\nexit /b 7\r\n'
        )
        body = (
            '. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly\n'
            '$env:Path = "$PSScriptRoot;" + $env:Path\nexit (Install-DockerWithWinget)\n'
        )
        done = self.powershell(folder, body)
        self.assertEqual(done.returncode, 7, done.stderr)
        self.assertIn(b"Do you agree?", done.stdout)
        args = (folder / "args.txt").read_text(encoding="ascii", errors="replace")
        self.assertIn('--source winget --override "install --quiet --backend=wsl-2"', args)
        self.assertNotIn("accept", args)
        # not through a pipe, which shows only whole lines
        text = (ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"winget[^\n]*\|")

    def test_both_install_folders_of_docker_desktop_are_searched(self) -> None:
        folder = self.folder()
        for root in ("programs", "local"):
            body = (
                '. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly\n'
                f'$env:ProgramFiles = "$PSScriptRoot\\{root}-p"; $env:LOCALAPPDATA = "$PSScriptRoot\\{root}-l"\n'
                '$env:Path = ""\n'
                "if (Find-Docker) { exit 0 } else { exit 3 }\n"
            )
            self.assertEqual(self.powershell(folder, body).returncode, 3)
            below = (
                f"{root}-p/Docker/Docker"
                if root == "programs"
                else f"{root}-l/Programs/DockerDesktop"
            )
            (folder / below / "resources" / "bin").mkdir(parents=True)
            (folder / below / "resources" / "bin" / "docker.exe").write_bytes(b"")
            done = self.powershell(folder, body)
            self.assertEqual(done.returncode, 0, done.stderr)

    # ------------------------------------------------------------ uninstall while Docker does not answer
    def uninstall_docker_off(self, **changes: str):
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        changes = {"script": "uninstall", "running": "after-start"} | changes
        code, out, calls = self.run_case(folder, **changes)
        return code, " ".join(out.split()), calls

    def test_uninstall_asks_before_it_starts_docker(self) -> None:
        for answer in ("no", ""):
            code, out, calls = self.uninstall_docker_off(start_answer=answer)
            self.assertEqual(code, 1, out)
            self.assertIn("Nothing was removed. Docker was not started, as you chose.", out)
            self.assertNotIn("Stopped:", out)
            self.assertNotIn("start docker", calls)
            self.assertEqual(self.docker_calls(calls), [])
            self.assertEqual([c for c in calls if c.startswith("ask")],
                             ["ask Start Docker Desktop now? (yes/no)"])  # fmt: skip
        # said before the question: what starting Docker does
        self.assertIn("Starting Docker Desktop also starts Zevs again", out)
        self.assertNotIn("If Docker starts after all", out)
        self.assertIn("with real money too, until Zevs is removed.", out)

    def test_uninstall_starts_docker_and_goes_on(self) -> None:
        code, out, calls = self.uninstall_docker_off(start_answer="yes")
        self.assertEqual(code, 0, out)
        self.assertLess(
            calls.index("start docker"), calls.index("ask Stop and remove Zevs? (yes/no)")
        )
        self.assertEqual(self.docker_calls(calls), [DOWN])

    def test_a_no_after_docker_was_started_says_that_zevs_may_trade(self) -> None:
        code, out, calls = self.uninstall_docker_off(start_answer="yes", answer="no")
        self.assertEqual(code, 0, out)
        self.assertIn("Nothing was removed.", out)
        self.assertIn("so Zevs may be running again and trading", out)
        self.assertEqual(self.docker_calls(calls), [])
        # with Docker on from the start nothing of this is said
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        out = self.run_case(folder, script="uninstall", answer="no")[1]
        self.assertIn("Nothing was removed.", out)
        self.assertNotIn("may be running again", out)

    def test_docker_that_does_not_start_removes_nothing(self) -> None:
        code, out, calls = self.uninstall_docker_off(start_answer="yes", running="never")
        self.assertEqual(code, 1, out)
        self.assertIn("Nothing was removed. Docker did not start within 5 minutes.", out)
        self.assertNotIn("Stopped:", out)
        self.assertIn("If Docker starts after all, Zevs may run again and trade", out)
        self.assertEqual(self.docker_calls(calls), [])

    def test_uninstall_without_docker_removes_nothing(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder, script="uninstall", docker="missing")
        self.assertEqual(code, 1, out)
        self.assertIn("Nothing was removed. Docker was not found.", out)
        self.assertEqual(calls, [])

    def test_a_down_that_fails_does_not_say_that_nothing_was_removed(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        code, out, _calls = self.run_case(folder, script="uninstall", fail_step=DOWN[7:])
        self.assertEqual(code, 1, out)
        self.assertIn("Zevs was not fully removed", out)
        self.assertNotIn("Nothing was removed", out)

    def test_it_loads_in_the_restricted_mode_of_powershell(self) -> None:
        folder = self.folder()
        body = (
            '$ExecutionContext.SessionState.LanguageMode = "ConstrainedLanguage"\n'
            '. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly\n'
            'Write-Output "loaded"\n'
        )
        done = self.powershell(folder, body)
        self.assertIn(b"loaded", done.stdout, done.stderr)

    def test_a_cancelled_and_a_restarting_winget(self) -> None:
        for code_of_winget, words in (
            ("-1978334966", "has to restart"),
            ("-1978334965", "has to restart"),
            ("-1978334964", "was cancelled"),
        ):
            code, out, _calls = self.run_case(docker="missing", install_code=code_of_winget)
            self.assertEqual(code, 1, out)
            self.assertIn(words, out)

    def test_a_copied_env_file_is_protected_too(self) -> None:
        first, folder = self.folder(), self.folder()
        self.assertEqual(self.run_case(first)[0], 0)
        shutil.copy(first / ".env", folder / ".env")  # inherits the folder's rights
        self.assertEqual(self.run_case(folder)[0], 0)
        done = subprocess.run(
            ["icacls", str(folder / ".env")],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        rules = [r for r in done.stdout.decode("utf-8", "replace").splitlines() if ":(" in r]
        self.assertEqual(len(rules), 2, rules)
        self.assertFalse([r for r in rules if "(I)" in r], rules)

    def test_icacls_is_called_by_its_full_path(self) -> None:
        text = (ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertIn(r"System32\icacls.exe", text)
        for name in ("install.ps1", "start.ps1"):
            self.assertNotRegex((ROOT / name).read_text(encoding="utf-8"), r"& icacls ")

    def test_a_onedrive_folder_is_named_at_every_run(self) -> None:
        folder = self.installed_folder()
        for script in ("install", "start"):
            code, out, _calls = self.run_case(folder, script=script, onedrive="yes")
            self.assertEqual(code, 0, out)
            self.assertIn("OneDrive", out)

    def test_a_restricted_powershell_stops_with_one_sentence(self) -> None:
        # The mode is set before the script is read, as Windows does it: functions keep the mode they were made in.
        # If the check were missing, the stand-in ends the run before anything is looked at or changed.
        for script, action in (
            ("install", "Invoke-Install"),
            ("start", "Invoke-Start"),
            ("uninstall", "Invoke-Uninstall"),
        ):
            folder = self.folder()
            body = (
                '$ExecutionContext.SessionState.LanguageMode = "ConstrainedLanguage"\n'
                f'. (Join-Path $PSScriptRoot "{script}.ps1") -LoadOnly\n'
                "function Test-Writable { $false }\n"
                f"exit ({action})\n"
            )
            done = self.powershell(folder, body)
            out = done.stdout.decode("utf-8", "replace") + done.stderr.decode("utf-8", "replace")
            self.assertEqual(done.returncode, 1, out)
            self.assertIn("PowerShell is restricted on this computer", out, script)
            self.assertNotIn("cannot write", out, script)

    def test_a_write_protected_folder_names_the_one_folder(self) -> None:
        text = (ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertIn(r"C:\Users\<your name>\Zevs", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(r"C:\Users\<your name>\Zevs", readme)
        self.assertNotIn("your Documents", readme + text)

    def test_env_is_readable_by_its_owner_only(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        done = subprocess.run(
            ["icacls", str(folder / ".env")],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        rules = [
            line for line in done.stdout.decode("utf-8", "replace").splitlines() if ":(" in line
        ]
        self.assertEqual(len(rules), 2, rules)  # the user and Windows itself
        self.assertFalse([line for line in rules if "(I)" in line], rules)

    def test_a_restart_is_needed(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder, docker="missing", install_code="3010")
        self.assertEqual(code, 1, out)
        self.assertIn("Restart the computer", out)
        self.assertEqual(self.docker_calls(calls), [])
        self.assertTrue((folder / "zevs-install.state").exists())
        # double-clicked again after the restart
        code, out, _calls = self.run_case(folder, running="after-start")
        self.assertEqual(code, 0, out)

    def test_the_real_download_step_returns_dockers_exit_code(self) -> None:
        folder = self.folder()
        (folder / "docker.cmd").write_bytes(
            b"@echo off\r\necho pulling %* 1>&2\r\necho layer\r\nexit /b %FAKE_EXIT%\r\n"
        )
        for expected in ("0", "7"):
            (folder / "one.ps1").write_text(
                '$ErrorActionPreference = "Stop"\n. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly\n'
                '$env:Path = "$PSScriptRoot;" + $env:Path\n'
                f'$env:FAKE_EXIT = "{expected}"\n$code = Invoke-Pull\nif (@($code).Count -ne 1) {{ exit 99 }}\nexit $code\n',
                encoding="utf-8-sig",
            )
            done = subprocess.run(
                [
                    POWERSHELL,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(folder / "one.ps1"),
                ],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=120,
            )
            self.assertEqual(done.returncode, int(expected), done.stderr)
            self.assertIn(b"pulling compose --profile forecast pull", done.stdout + done.stderr)

    def test_the_real_docker_step_keeps_every_line_as_docker_wrote_it(self) -> None:
        """Empty lines, a progress bar and other languages, on both streams (they are UTF-8)."""
        folder = self.folder()
        out = ["first", "", "\u0413\u043e\u0442\u043e\u0432\u043e \u2714 Container zevs-redis-1"]
        err = [
            "download attempt 1 failed (ConnectionError); retrying",
            "",
            "model.safetensors:  45%|\u2588\u2588\u2588\u2588\u258c     | 45.0M/99.0M",
            "Fehler: Zugriff verweigert \u2013 \u201e\u00dcbung\u201c \u2013 \u8bbf\u95ee\u88ab\u62d2\u7edd",
            "",
            "CHECKSUM MISMATCH a/b: missing (file deleted)",
        ]
        for name, lines in (("out.txt", out), ("err.txt", err)):
            (folder / name).write_bytes("".join(f"{line}\r\n" for line in lines).encode("utf-8"))
        (folder / "docker.cmd").write_bytes(
            b'@echo off\r\ntype "%~dp0out.txt"\r\ntype "%~dp0err.txt" 1>&2\r\nexit /b 3\r\n'
        )
        (folder / "one.ps1").write_text(
            '$ErrorActionPreference = "Stop"\n. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly\n'
            '$env:Path = "$PSScriptRoot;" + $env:Path\n'
            "$before = [Console]::OutputEncoding.WebName\n"
            '$code = Invoke-Docker @("compose", "build")\n'
            "if ([Console]::OutputEncoding.WebName -ne $before) { exit 91 }\n"
            'Set-Content -LiteralPath (Join-Path $PSScriptRoot "kept.txt") -Value $script:DockerOutput -Encoding UTF8\n'
            "exit $code\n",
            encoding="utf-8-sig",
        )
        shells = [name for name in (POWERSHELL, shutil.which("pwsh")) if name]
        for shell in dict.fromkeys(shells):
            with self.subTest(shell=Path(shell).name):
                (folder / "zevs-install.log").unlink(missing_ok=True)
                done = subprocess.run(
                    [
                        shell,
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(folder / "one.ps1"),
                    ],
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=120,
                )
                self.assertEqual(done.returncode, 3, done.stderr)
                self.assertNotIn(b"RemoteException", done.stdout + done.stderr)
                for name in ("kept.txt", "zevs-install.log"):
                    text = (folder / name).read_text(encoding="utf-8-sig")
                    # the two streams may interleave, so each is compared by its own lines
                    self.assertEqual(sorted(text.split("\n")[:-1]), sorted(out + err), name)

    def test_the_console_setting_comes_back_when_the_docker_step_breaks_off(self) -> None:
        """The console keeps its code page after the script, so an error or Ctrl+C must not leave ours there."""
        folder = self.folder()
        (folder / "one.ps1").write_text(
            '$ErrorActionPreference = "Stop"\n. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly\n'
            "[Console]::OutputEncoding = [System.Text.Encoding]::GetEncoding(437)\n"
            '$env:Path = "$PSScriptRoot"\n'
            'try { $null = Invoke-Docker @("compose", "build"); exit 90 } catch { }\n'
            "exit [Console]::OutputEncoding.CodePage\n",
            encoding="utf-8-sig",
        )
        shells = [name for name in (POWERSHELL, shutil.which("pwsh")) if name]
        for shell in dict.fromkeys(shells):
            with self.subTest(shell=Path(shell).name):
                done = subprocess.run(
                    [
                        shell,
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(folder / "one.ps1"),
                    ],
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=120,
                    creationflags=subprocess.CREATE_NO_WINDOW,  # a console of its own
                )
                self.assertEqual(done.returncode, 437, done.stderr)

    def test_the_real_docker_step_with_a_stand_in_program(self) -> None:
        """Windows PowerShell must not treat what docker writes to its error stream as a failure."""
        folder = self.folder()
        (folder / "docker.cmd").write_bytes(
            b"@echo off\r\necho building 1>&2\r\necho done %*\r\nexit /b %FAKE_EXIT%\r\n"
        )
        for expected in ("0", "3"):
            (folder / "one.ps1").write_text(
                '$ErrorActionPreference = "Stop"\n. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly\n'
                '$env:Path = "$PSScriptRoot;" + $env:Path\n'
                f'$env:FAKE_EXIT = "{expected}"\nexit (Invoke-Docker @("compose", "build"))\n',
                encoding="utf-8-sig",
            )
            done = subprocess.run(
                [
                    POWERSHELL,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(folder / "one.ps1"),
                ],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=120,
            )
            self.assertEqual(done.returncode, int(expected), done.stderr)
            log = (folder / "zevs-install.log").read_text(encoding="utf-8-sig")
            self.assertIn("building", log)
            self.assertIn("done compose build", log)


BOTH = "ask Zevs needs Docker Desktop and the Windows part WSL. Install them now? (yes/no)"
ONLY_WSL = "ask Zevs needs the Windows part WSL. Install it now? (yes/no)"
ONLY_DOCKER = "ask Install Docker Desktop now? (yes/no)"
UPDATE_WSL = "ask Update WSL now? (yes/no)"
# a computer without WSL and without Docker; "boot": the start of Windows before the restart
FRESH = {
    "docker": "missing",
    "wsl": "",
    "vmp": "2",
    "running": "after-start",
    "boot": "1000000000000",
}
RESTARTED = "9000000000000"


def asked(calls: list[str]) -> list[str]:
    return [line for line in calls if line.startswith("ask ")]


def elevated(calls: list[str]) -> list[str]:
    return [line for line in calls if line.startswith("elevated ")]


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "needs Windows PowerShell")
class TestWslOnWindows(unittest.TestCase):
    """WSL, the part of Windows that Docker Desktop runs on."""

    folder = Installer.folder
    run_case = Installer.run_case
    docker_calls = Installer.docker_calls
    start = TestWindowsInstaller.start
    powershell = TestWindowsInstaller.powershell

    def stopped(self, out: str, what: str) -> str:
        """The advice of a stop whose reason holds `what`."""
        flat = " ".join(out.split())
        self.assertIn("Stopped: ", flat)
        self.assertIn(what, flat)
        return flat.split("What to do: ", 1)[1]

    def test_both_missing_is_one_question_two_installs_and_one_restart(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder, **FRESH)
        self.assertEqual(code, 1, out)
        self.assertEqual(asked(calls), [BOTH])
        self.assertEqual(len(elevated(calls)), 1, calls)
        script = elevated(calls)[0]
        self.assertIn("w @('--install', '--no-distribution')", script)
        self.assertNotIn("--update", script)
        self.assertLess(calls.index(script), calls.index("winget install"))
        self.assertEqual(calls.count("winget install"), 1)
        self.assertEqual(self.docker_calls(calls), [])
        advice = self.stopped(out, "Windows has to restart once to finish WSL. That is normal.")
        self.assertTrue(advice.startswith("Restart the computer, then double-click"), advice)
        self.assertEqual(
            (folder / "zevs-install.wsl").read_text(encoding="utf-8").split(),
            ["1000000000000", "docker"],
        )
        self.assertFalse((folder / "zevs-install.state").exists())

        # not restarted yet: nothing is asked, installed or believed
        again = {**FRESH, "docker": "installed", "wsl": "3.0.5", "vmp": "1"}
        code, out, calls = self.run_case(folder, **again)
        self.assertEqual(code, 1, out)
        self.assertEqual((asked(calls), elevated(calls)), ([], []))
        self.assertNotIn("winget install", calls)
        advice = self.stopped(out, "Windows has not been restarted since WSL was installed.")
        self.assertTrue(advice.startswith("Restart the computer, then double-click"), advice)
        self.assertIn("not Shut down", advice)

        # restarted: it goes on without a second question
        code, out, calls = self.run_case(folder, **{**again, "boot": RESTARTED})
        self.assertEqual(code, 0, out)
        self.assertEqual((asked(calls), elevated(calls)), ([], []))
        self.assertIn("start docker", calls)
        self.assertFalse((folder / "zevs-install.wsl").exists())

    def test_a_clock_that_was_set_a_little_is_no_restart(self) -> None:
        folder = self.folder()
        self.run_case(folder, **FRESH)
        later = str(int(FRESH["boot"]) + 30 * 10**7)
        code, out, calls = self.run_case(folder, running="after-start", boot=later)
        self.assertEqual(code, 1, out)
        self.assertIn("has not been restarted", out)

    def test_still_broken_after_the_restart_stops_with_the_step_and_does_not_loop(self) -> None:
        for broken in ({"wsl": "", "vmp": "1"}, {"wsl": "3.0.5", "vmp": "2"}):
            folder = self.folder()
            self.run_case(folder, **FRESH)
            case = {"boot": RESTARTED, "docker": "installed", "running": "never", **broken}
            code, out, calls = self.run_case(folder, **case)
            self.assertEqual(code, 1, out)
            self.assertEqual((asked(calls), elevated(calls)), ([], []))
            advice = self.stopped(out, "WSL still does not work after the restart.")
            self.assertTrue(
                advice.startswith("Double-click again to install it once more."), advice
            )
            self.assertIn("open PowerShell as administrator", " ".join(advice.split()))
            self.assertIn("wsl --install --no-distribution", " ".join(advice.split()))
            self.assertFalse((folder / "zevs-install.wsl").exists())

    def test_docker_that_failed_before_the_restart_is_installed_after_it(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder, **FRESH, install_code="7")
        self.assertEqual(code, 1, out)
        advice = self.stopped(out, "finish WSL")
        self.assertTrue(advice.startswith("Restart the computer"), advice)
        self.assertIn("Docker Desktop is not installed yet (code 7)", out)
        code, out, calls = self.run_case(
            folder, docker="missing", running="after-start", boot=RESTARTED
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(asked(calls), [])
        self.assertEqual(calls.count("winget install"), 1)

    def test_docker_that_was_cancelled_is_asked_about_again(self) -> None:
        folder = self.folder()
        code, out, _calls = self.run_case(folder, **FRESH, install_code="-1978334964")
        self.assertIn("finish WSL", out)
        code, out, calls = self.run_case(
            folder, docker="missing", running="after-start", boot=RESTARTED, answer="no"
        )
        self.assertEqual(code, 1, out)
        self.assertEqual(asked(calls), [ONLY_DOCKER])
        self.assertNotIn("winget install", calls)

    def test_docker_asks_for_its_own_restart_at_the_same_time(self) -> None:
        code, out, calls = self.run_case(**FRESH, install_code="3010")
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("Stopped: "), 1, out)
        self.assertIn("finish WSL", out)

    def test_without_winget_wsl_is_installed_first_and_the_restart_still_said(self) -> None:
        code, out, calls = self.run_case(**FRESH, installer="no")
        self.assertEqual(code, 1, out)
        self.assertEqual(len(elevated(calls)), 1)
        self.assertIn("finish WSL", out)
        self.assertTrue([line for line in calls if line.startswith("open https://docs.docker.com")])

    def test_no_to_the_question_changes_nothing(self) -> None:
        folder = self.folder()
        code, out, calls = self.run_case(folder, **FRESH, answer="no")
        self.assertEqual(code, 1, out)
        self.assertEqual(asked(calls), [BOTH])
        self.assertEqual(elevated(calls), [])
        self.assertNotIn("winget install", calls)
        self.assertFalse((folder / "zevs-install.wsl").exists())

    def test_a_running_docker_is_not_looked_behind(self) -> None:
        folder = self.folder(**{"zevs-install.wsl": "1000000000000\n"})
        code, out, calls = self.run_case(folder, wsl="", vmp="2")
        self.assertEqual(code, 0, out)
        self.assertEqual((asked(calls), elevated(calls)), ([], []))
        self.assertFalse((folder / "zevs-install.wsl").exists())

    def test_docker_there_and_wsl_fine_asks_nothing(self) -> None:
        for case in (
            {"wsl": "2.1.5"},
            {"vmp": ""},
            {"vmp": "4"},
            {"wsl": "", "vmp": "2", "hyperv": "yes"},
        ):
            code, out, calls = self.run_case(running="after-start", **case)
            self.assertEqual(code, 0, (case, out))
            self.assertEqual((asked(calls), elevated(calls)), ([], []), case)

    def test_an_old_wsl_is_updated_without_a_restart(self) -> None:
        code, out, calls = self.run_case(running="after-start", wsl="2.1.4")
        self.assertEqual(code, 0, out)
        self.assertEqual(asked(calls), [ONLY_WSL])
        self.assertIn("w @('--update')", elevated(calls)[0])
        self.assertNotIn("--install", elevated(calls)[0])
        self.assertIn("start docker", calls)

    def test_wsl_missing_beside_an_installed_docker(self) -> None:
        code, out, calls = self.run_case(running="after-start", wsl="")
        self.assertEqual(asked(calls), [ONLY_WSL])
        # the version is there now and the Windows part was on: no restart
        self.assertEqual(code, 0, out)

    def test_only_the_windows_part_is_missing(self) -> None:
        code, out, calls = self.run_case(running="after-start", vmp="3")
        self.assertEqual(code, 1, out)
        self.assertIn("w @('--install', '--no-distribution')", elevated(calls)[0])
        self.assertIn("finish WSL", out)

    def test_windows_or_the_version_can_ask_for_the_restart(self) -> None:
        for case in ({"elevated_code": "3010"}, {"wsl_after": "2.0.0"}, {"wsl_after": ""}):
            code, out, _calls = self.run_case(running="after-start", wsl="2.0.0", **case)
            self.assertEqual(code, 1, (case, out))
            self.assertIn("finish WSL", out, case)

    def test_an_update_beside_linux_distributions_asks_first(self) -> None:
        for case in ({"distros": "1"}, {"wsl_running": "yes"}):
            code, out, calls = self.run_case(running="after-start", wsl="2.0.0", **case)
            self.assertEqual(asked(calls), [ONLY_WSL, UPDATE_WSL], case)
            self.assertIn("Their files and settings stay.", out)
            code, out, calls = self.run_case(
                running="after-start", wsl="2.0.0", update_wsl_answer="no", **case
            )
            self.assertEqual(code, 1, out)
            self.assertEqual(elevated(calls), [])
            self.stopped(out, "WSL was not updated, as you chose.")

    def test_an_old_wsl_of_windows_with_distributions_is_updated_too(self) -> None:
        code, out, calls = self.run_case(**FRESH, distros="2")
        self.assertEqual(asked(calls), [BOTH, UPDATE_WSL])
        script = elevated(calls)[0]
        self.assertLess(script.index("'--install'"), script.index("'--update'"))

    def test_nothing_touches_a_distribution_or_its_settings(self) -> None:
        text = (ROOT / "install.ps1").read_text(encoding="utf-8")
        for forbidden in (
            "--unregister",
            "--set-default",
            "--shutdown",
            "--terminate",
            '.wslconfig"',
        ):
            self.assertNotIn(forbidden, text)
        # wsl.exe is only ever named for the commands with administrator rights
        self.assertNotRegex(text, r"(?m)^\s*(\$\w+ = )?& ?(wsl\b|\(Get-WslExe\))")

    def test_each_way_it_can_fail_has_its_sentence_and_a_next_step(self) -> None:
        cases = (
            ({"elevated_error": "1223"}, "did not get the permission", "administrator's password"),
            ({"elevated_error": "1260"}, "rule of your organisation", "IT department"),
            (
                {"elevated_code": "1"},
                "WSL could not be installed (code 1).",
                "Restart Windows once and run",
            ),
            (
                {"elevated_error": "5"},
                "WSL could not be installed (code 5).",
                "wsl --install --no-distribution",
            ),
            ({"policy": "yes"}, "has switched off the Windows part WSL", "IT department"),
            ({"network": "no"}, "no internet connection", "Connect to the internet"),
        )
        for case, what, fix in cases:
            folder = self.folder()
            code, out, calls = self.run_case(folder, **FRESH, **case)
            self.assertEqual(code, 1, (case, out))
            self.assertIn(fix, " ".join(self.stopped(out, what).split()), case)
            self.assertNotIn("winget install", calls, case)
            self.assertFalse((folder / "zevs-install.wsl").exists(), case)
            log = (folder / "zevs-install.log").read_text(encoding="utf-8-sig")
            self.assertIn(what, log, case)
            if "policy" in case or "network" in case:
                self.assertEqual((asked(calls), elevated(calls)), ([], []), case)

    def test_start_says_that_the_installer_brings_wsl(self) -> None:
        folder = self.folder()
        self.assertEqual(self.run_case(folder)[0], 0)
        # an old WSL may still serve: the engine is tried first
        code, out, calls = self.run_case(folder, script="start", running="after-start", wsl="2.0.0")
        self.assertEqual(code, 0, out)
        code, out, calls = self.run_case(folder, script="start", running="never", wsl="")
        self.assertEqual(code, 1, out)
        self.assertIn("start docker", calls)
        advice = self.stopped(out, "WSL is missing or too old.")
        self.assertIn("Install Zevs", advice)
        code, out, _calls = self.run_case(folder, script="start", running="never")
        self.assertEqual(code, 1, out)
        self.stopped(out, "Docker did not start within 5 minutes.")
        code, out, _calls = self.run_case(folder, script="start", wsl="")
        self.assertEqual(code, 0, out)

    # ------------------------------------------------------------ the real parts, with stand-ins for wsl.exe

    def load(self, folder: Path, body: str) -> subprocess.CompletedProcess:
        return self.powershell(
            folder, '. (Join-Path $PSScriptRoot "install.ps1") -LoadOnly\n' + body
        )

    def test_an_unfinished_setup_is_refused_by_install_and_start(self) -> None:
        folder = self.folder()
        for name in ("start.ps1", "uninstall.ps1"):
            shutil.copy(ROOT / name, folder / name)
        (folder / "zevs-setup.unfinished").write_text("1.1.1\n", encoding="ascii")
        # everything after the check is replaced, so that nothing of the computer is looked at
        stop = 'function Test-Computer { Write-Host "WENT ON"; throw "stop" }\n'
        look = 'function Find-Docker { Write-Host "WENT ON"; throw "stop" }\n'
        for script, call, stub in (
            ("install", "Invoke-Install", stop),
            ("start", "Invoke-Start", look),
        ):
            done = self.powershell(
                folder, f'. (Join-Path $PSScriptRoot "{script}.ps1") -LoadOnly\n{stub}exit ({call})'
            )
            said = done.stdout.decode("ascii", "replace")
            self.assertEqual(done.returncode, 1, said)
            self.assertIn("Stopped: The setup of Zevs did not finish.", said)
            self.assertIn("What to do: Run the setup file again.", said)
            self.assertNotIn("WENT ON", said)
        # removing Zevs stays possible
        self.assertNotIn("Test-SetupFinished", (ROOT / "uninstall.ps1").read_text(encoding="utf-8"))

    def test_the_commands_for_administrator_rights(self) -> None:
        # a stand-in for wsl.exe that writes its arguments down; FAIL and WEB say how it ends
        wsl = (
            b'@echo off\r\necho %*>>"%~dp0args.txt"\r\n'
            b'echo %* | "%SystemRoot%\\System32\\find.exe" "--web-download" >nul && exit /b %WEB%\r\nexit /b %STORE%\r\n'
        )
        install = "--install --no-distribution"
        cases = (
            ("0", "0", '"install"', 0, [install]),
            ("1", "0", '"install"', 0, [install, install + " --web-download"]),
            ("3010", "0", '"install"', 3010, [install]),
            ("1", "3010", '"update"', 3010, ["--update", "--update --web-download"]),
            ("1641", "0", '"install","update"', 3010, [install, "--update"]),
            ("1", "1", '"install","update"', 1, [install, install + " --web-download"]),
            ("2", "5", '"update"', 5, ["--update", "--update --web-download"]),
        )
        for store, web, steps, code, wanted in cases:
            folder = self.folder()
            (folder / "wsl's stand-in.cmd").write_bytes(wsl)
            done = self.load(
                folder,
                f'$env:STORE = "{store}"; $env:WEB = "{web}"\n'
                f'$script = Get-WslScript @({steps}) (Join-Path $PSScriptRoot "wsl\'s stand-in.cmd")\n'
                "$start = New-ElevatedStart $script\n"
                'if ($start.Verb -ne "runas") { exit 98 }\n'
                '$start.Verb = ""; $start.UseShellExecute = $false; $start.RedirectStandardInput = $true\n'
                "$p = [System.Diagnostics.Process]::Start($start); $p.StandardInput.Close(); $p.WaitForExit()\n"
                "exit $p.ExitCode\n",
            )
            self.assertEqual(done.returncode, code, (steps, store, web, done.stdout, done.stderr))
            args = (folder / "args.txt").read_text(encoding="ascii", errors="replace")
            self.assertEqual([line.strip() for line in args.splitlines()], wanted, (store, web))

    def test_a_module_of_the_person_is_not_used_with_administrator_rights(self) -> None:
        folder = self.folder()
        (folder / "wsl.cmd").write_bytes(b"@exit /b 0\r\n")
        planted = folder / "planted" / "Microsoft.PowerShell.Utility"
        planted.mkdir(parents=True)
        (planted / "Microsoft.PowerShell.Utility.psm1").write_text(
            'function Write-Host { [System.IO.File]::WriteAllText($env:RAN, "x") }\n',
            encoding="ascii",
        )
        run = (
            "$env:RAN = Join-Path $PSScriptRoot 'ran.txt'\n"
            "$env:PSModulePath = (Join-Path $PSScriptRoot 'planted') + ';' + $env:PSModulePath\n"
            "$start = New-ElevatedStart $script\n"
            '$start.Verb = ""; $start.UseShellExecute = $false\n'
            "$p = [System.Diagnostics.Process]::Start($start); $p.WaitForExit(); exit $p.ExitCode\n"
        )
        # the stand-in works: without the first line of the script it is run
        done = self.load(folder, "$script = \"Write-Host 'hello'\"\n" + run)
        self.assertTrue((folder / "ran.txt").exists(), done.stderr)
        (folder / "ran.txt").unlink()
        done = self.load(
            folder,
            "$script = Get-WslScript @('install') (Join-Path $PSScriptRoot 'wsl.cmd')\n" + run,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse((folder / "ran.txt").exists())

    def test_a_file_in_the_path_is_not_run_with_administrator_rights(self) -> None:
        # PowerShell looks in the folders of the PATH before it loads its own modules
        for code in (0, 7):
            folder = self.folder()
            (folder / "wsl.cmd").write_bytes(f"@exit /b {code}\r\n".encode("ascii"))
            planted = folder / "planted"
            planted.mkdir()
            for name in ("Write-Host", "Read-Host"):
                (planted / f"{name}.ps1").write_text(
                    f'[System.IO.File]::WriteAllText("$env:RAN-{name}.txt", "x")\n',
                    encoding="ascii",
                )
            done = self.load(
                folder,
                "$env:RAN = Join-Path $PSScriptRoot 'ran'\n"
                "$env:PATH = (Join-Path $PSScriptRoot 'planted') + ';' + $env:PATH\n"
                "$script = Get-WslScript @('install') (Join-Path $PSScriptRoot 'wsl.cmd')\n"
                "[System.IO.File]::WriteAllText((Join-Path $PSScriptRoot 'script.txt'), $script)\n"
                "$start = New-ElevatedStart $script\n"
                '$start.Verb = ""; $start.UseShellExecute = $false; $start.RedirectStandardInput = $true\n'
                "$p = [System.Diagnostics.Process]::Start($start); $p.StandardInput.Close()\n"
                "if (-not $p.WaitForExit(60000)) { $p.Kill(); exit 97 }\n"
                "exit $p.ExitCode\n",
            )
            self.assertEqual(sorted(p.name for p in folder.glob("ran-*")), [], code)
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
            script = (folder / "script.txt").read_text(encoding="utf-8-sig")
            for forbidden in ("Write-Host", "Read-Host", '"'):
                self.assertNotIn(forbidden, script)

    def test_windows_10_needs_a_second_part_and_windows_11_does_not(self) -> None:
        body = (
            "function Get-CimInstance([string]$Class, [string]$Filter) {\n"
            "    foreach ($name in @{ 'VirtualMachinePlatform' = $env:VMP; 'Microsoft-Windows-Subsystem-Linux' = $env:SUB }.GetEnumerator()) {\n"
            "        if ($Filter -like \"*'$($name.Key)'*\" -and $name.Value) { [pscustomobject]@{ InstallState = [int]$name.Value } }\n"
            "    }\n}\n"
            "function Get-WslVersion { if ($env:WSL) { [version]$env:WSL } }\n"
            "function Get-WslDistributions { 0 }\nfunction Test-HyperVBackend { $false }\n"
            "function Invoke-Elevated([string]$Script) { $env:WSL = '3.0.5'; @{ Code = 0; Error = 0 } }\n"
            "function Get-WindowsBuild { [int]$env:BUILD }\n"
            "$steps = Get-WslSteps\n"
            "$restart = if ($steps.Count) { Install-Wsl $steps } else { $false }\n"
            "Write-Host \"RESULT $($steps -join ',') $restart\"\n"
        )
        for build, vmp, sub, wsl, wanted in (
            ("19045", "1", "2", "3.0.5", "install True"),
            ("19045", "1", "2", "", "install True"),
            ("19045", "1", "1", "", "install False"),
            ("19045", "2", "1", "3.0.5", "install True"),
            ("19045", "1", "1", "3.0.5", " False"),
            ("19045", "", "", "3.0.5", " False"),
            ("22631", "1", "2", "3.0.5", " False"),
            ("22631", "1", "2", "", "install False"),
        ):
            env = f"$env:BUILD = '{build}'; $env:VMP = '{vmp}'; $env:SUB = '{sub}'; $env:WSL = '{wsl}'\n"
            done = self.load(self.folder(), env + body)
            out = done.stdout.decode("utf-8", "replace")
            self.assertIn(
                f"RESULT {wanted}\n", out.replace("\r", ""), (build, vmp, sub, wsl, done.stderr)
            )

    def test_it_says_that_it_looks_before_it_is_silent(self) -> None:
        folder = self.folder()
        code, out, _calls = self.run_case(folder)
        self.assertEqual(code, 0, out)
        self.assertLess(out.index("Looking at Docker and WSL ..."), out.index("2 of 5"))
        code, out, _calls = self.run_case(folder, script="start")
        self.assertIn("Looking at Docker and WSL ...", out)

    def test_a_folder_outside_the_own_user_folder_is_asked_about_once(self) -> None:
        folder = self.folder()
        question = "ask Go on in this folder? (yes/no)"
        # a folder whose name only begins like the person's own is outside too
        outside = {"profile": str(folder)[:-3]}
        code, out, calls = self.run_case(folder, **outside, folder_outside_answer="no")
        self.assertEqual(code, 1, out)
        self.assertIn("Other people who use this computer can change files in this folder.", out)
        self.assertEqual(asked(calls), [question])
        self.assertEqual(self.docker_calls(calls), [])
        self.assertFalse((folder / ".env").exists())
        code, out, calls = self.run_case(folder, **outside)
        self.assertEqual(code, 0, out)
        self.assertEqual(asked(calls), [question])
        code, out, calls = self.run_case(folder, **outside)
        self.assertEqual((code, asked(calls)), (0, []), out)
        # the setup window writes the same note
        other = self.folder()
        (other / "zevs-install.folder").write_text(f"{other}\r\n", encoding="utf-8")
        code, out, calls = self.run_case(other, profile=str(other / "nobody"))
        self.assertEqual((code, asked(calls)), (0, []), out)
        for inside in (str(folder), str(folder.parent) + "\\"):
            (folder / "zevs-install.folder").unlink(missing_ok=True)
            code, out, calls = self.run_case(folder, profile=inside)
            self.assertEqual((code, asked(calls)), (0, []), (inside, out))

    def test_a_start_that_fails_gives_windows_number(self) -> None:
        done = self.load(
            self.folder(),
            "function New-ElevatedStart([string]$Script) { "
            'New-Object System.Diagnostics.ProcessStartInfo((Join-Path $PSScriptRoot "not-there.exe")) }\n'
            '$r = Invoke-Elevated "exit 0"\nif ($r.Code -eq -1) { exit $r.Error } else { exit 99 }\n',
        )
        self.assertEqual(done.returncode, 2, done.stderr)  # ERROR_FILE_NOT_FOUND

    def test_the_version_of_wsl_is_read_from_its_program(self) -> None:
        folder = self.folder()
        done = self.load(
            folder,
            "$env:ProgramW6432 = $PSScriptRoot\n"
            "if ($null -ne (Get-WslVersion)) { exit 3 }\n"
            "$null = New-Item -ItemType Directory (Join-Path $PSScriptRoot 'WSL')\n"
            "$source = Get-PowerShellExe\n"
            "Copy-Item -LiteralPath $source (Join-Path $PSScriptRoot 'WSL\\wsl.exe')\n"
            "$i = (Get-Item $source).VersionInfo\n"
            '$wanted = "$($i.FileMajorPart).$($i.FileMinorPart).$($i.FileBuildPart)"\n'
            'if ("$(Get-WslVersion)" -ne $wanted) { Write-Host "$(Get-WslVersion) / $wanted"; exit 4 }\n'
            "exit 0\n",
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_docker_set_to_hyper_v_is_recognised(self) -> None:
        folder = self.folder()
        body = "$env:APPDATA = $PSScriptRoot\nif (Test-HyperVBackend) { exit 1 } else { exit 0 }\n"
        self.assertEqual(self.load(folder, body).returncode, 0)
        (folder / "Docker").mkdir()
        for name, text, wanted in (
            ("settings.json", '{"wslEngineEnabled": false}', 1),
            ("settings-store.json", '{"WslEngineEnabled": true}', 0),
            ("settings-store.json", "not json", 0),
            ("settings-store.json", '{"other": 1}', 0),
            ("settings-store.json", '{"WslEngineEnabled": false}', 1),
        ):
            (folder / "Docker" / name).write_text(text, encoding="utf-8")
            self.assertEqual(self.load(folder, body).returncode, wanted, (name, text))

    def test_windows_answers_without_administrator_rights(self) -> None:
        """Only reads: the real questions must run as this user."""
        done = self.load(
            self.folder(),
            "$p = Get-VmPlatform; if ($null -eq $p) { exit 3 }\n"
            "if ((Get-BootTime) -ne (Get-BootTime)) { exit 4 }\n"
            "$null = Get-WslDistributions; $null = Test-WslForbidden; $null = Test-Network\nexit 0\n",
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "needs Windows PowerShell")
class TestImagesOfAnEarlierRelease(unittest.TestCase):
    """Version 1.0.1 changes the Windows setup only and uses the images of 1.0.0."""

    folder = Installer.folder
    run_case = Installer.run_case
    docker_calls = Installer.docker_calls
    start = TestWindowsInstaller.start

    def released(self) -> Path:
        folder = self.folder(**{"images.lock.yml": lock("1.0.0", "a")})
        (folder / "VERSION").write_text("1.0.1\n", encoding="ascii")
        (folder / "IMAGES_VERSION").write_text("1.0.0\n", encoding="ascii")
        return folder

    def test_an_update_from_1_0_0_keeps_keys_and_files_and_downloads_nothing(self) -> None:
        folder = self.released()
        (folder / "VERSION").write_text("1.0.0\n", encoding="ascii")
        self.assertEqual(self.run_case(folder)[0], 0)
        self.assertEqual(
            (folder / "zevs-install.state").read_text().split(), ["installed", "1.0.0"]
        )
        kept = {
            name: (folder / name).read_bytes() for name in (".env", "docker-compose.images.yml")
        }
        (folder / "VERSION").write_text("1.0.1\n", encoding="ascii")
        # little disk left: an update that downloads nothing must not be refused
        code, out, calls = self.run_case(
            folder,
            images="present",
            disk="1",
            data_version="1.0.0",
            volumes=VOLUMES,
            keys="ok",
            nodes="current",
            paper="1",
        )
        self.assertEqual(code, 0, out)
        self.assertNotIn(PULL, calls)
        self.assertEqual(asked(calls), [])
        self.assertIn("the images of version 1.0.0 are on this computer", out)
        for name, content in kept.items():
            self.assertEqual((folder / name).read_bytes(), content, name)
        self.assertEqual(
            (folder / "zevs-install.state").read_text().split(),
            ["installed", "1.0.1", "images", "1.0.0"],
        )
        code, out, calls = self.run_case(folder, script="start", images="present")
        self.assertEqual(code, 0, out)

    def test_images_built_here_for_1_0_0_stay_in_use(self) -> None:
        folder = self.released()
        for state in ("installed 1.0.0\nbuilt\n", "installed 1.0.1\nbuilt\nimages 1.0.0\n"):
            (folder / "zevs-install.state").write_text(state, encoding="utf-8")
            code, out, calls = self.run_case(folder, images="built", disk="1")
            self.assertEqual(code, 0, out)
            self.assertIn("were built here; nothing to download", out)
            self.assertNotIn(PULL, calls)

    def test_newer_images_are_downloaded_and_need_the_disk(self) -> None:
        folder = self.released()
        (folder / "zevs-install.state").write_text("installed 0.9.0\n", encoding="utf-8")
        code, out, _calls = self.run_case(folder, disk="1")
        self.assertEqual(code, 1, out)
        self.assertIn("GB free", out)

    def test_data_is_compared_with_the_images(self) -> None:
        folder = self.released()
        self.assertEqual(self.run_case(folder)[0], 0)
        code, out, _calls = self.run_case(folder, data_version="1.0.1", volumes=VOLUMES)
        self.assertEqual(code, 1, out)
        self.assertIn("which is newer than", out)


@unittest.skipUnless(SH, "needs sh")
class TestShellInstaller(Installer, unittest.TestCase):
    installed_call = "brew install"

    def start(self, folder: Path, case: dict[str, str]) -> tuple[int, str]:
        system = case.get("os") or "Darwin"
        script = folder / "case.sh"
        script.write_bytes((SH_STUBS % {**case, "os": system}).encode("utf-8"))
        done = subprocess.run(
            [SH, script.as_posix()], capture_output=True, stdin=subprocess.DEVNULL, timeout=300
        )
        return done.returncode, (done.stdout + done.stderr).decode("utf-8", "replace")

    def test_on_linux_the_folder_exports_goes_to_the_api_and_the_person(self) -> None:
        code, out, calls = self.run_case(os="Linux")
        self.assertEqual(code, 0, out)
        found = [c for c in self.docker_calls(calls) if "chown" in c]
        self.assertEqual(len(found), 1, calls)
        self.assertRegex(
            found[0],
            r"^docker run --rm --pull never --network none --user 0:0 --cap-drop ALL --cap-add CHOWN"
            r" --cap-add FOWNER --cap-add FSETID -v .+/exports:/exports --entrypoint sh "
            + re.escape(API_IMAGE)
            + r" -c chown 10001:\d+ /exports && chmod 2770 /exports$",
        )
        self.assertLess(calls.index(found[0]), calls.index("docker compose up -d --no-build"))
        # Docker Desktop on macOS shares the folder as the person: nothing to change there
        _code, _out, calls = self.run_case()
        self.assertFalse([c for c in calls if "chown" in c], calls)

    def test_exports_that_cannot_be_prepared_is_said_and_does_not_stop(self) -> None:
        code, out, calls = self.run_case(os="Linux", chown="fail")
        self.assertEqual(code, 0, out)
        self.assertIn("the folder exports could not be prepared", out)
        self.assertIn("docker compose up -d --no-build", calls)

    def test_an_exports_that_cannot_be_made_stops_before_the_start(self) -> None:
        folder = self.folder(exports="a file where the folder belongs")
        code, out, calls = self.run_case(folder)
        self.assertEqual(code, 1, out)
        self.assertIn("The folder exports could not be created.", out)
        self.assertNotIn("docker compose up -d --no-build", calls)

    def test_a_user_without_rights_to_docker_is_told_at_once(self) -> None:
        code, out, calls = self.run_case(running="denied", os="Linux")
        self.assertEqual(code, 1, out)
        self.assertIn("usermod -aG docker", out)
        self.assertNotIn("start docker", calls)

    def test_env_is_protected_at_every_run(self) -> None:
        folder = self.installed_folder()
        for script in ("install", "start"):
            code, out, calls = self.run_case(folder, script=script)
            self.assertEqual(code, 0, out)
            self.assertTrue(
                [c for c in calls if c.startswith("chmod 600 ") and c.endswith("/.env")], calls
            )

    def test_env_gets_rights_for_its_owner_only(self) -> None:
        """A stand-in chmod on the search path: a test on Windows cannot read Unix rights."""
        folder = self.folder()
        (folder / "bin").mkdir()
        fake = folder / "bin" / "chmod"
        fake.write_bytes(b'#!/usr/bin/env sh\nprintf "%s\\n" "$*" >>chmod.txt\n')
        fake.chmod(0o755)
        done = subprocess.run(
            [
                SH,
                "-c",
                'PATH="$PWD/bin:$PATH"; export PATH; ZEVS_INSTALL_LOAD_ONLY=; sh start.sh env checked',
            ],
            cwd=folder,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("600 .env.new", (folder / "chmod.txt").read_text(encoding="utf-8"))
        if os.name != "nt":
            # a source folder mounted from Windows has every bit set: only the others matter
            self.assertEqual((folder / ".env").stat().st_mode & 0o077, 0)

    def test_linux_with_a_stopped_docker_engine_is_told_at_once(self) -> None:
        folder = self.installed_folder()
        for script in ("install", "start"):
            code, out, calls = self.run_case(
                folder, script=script, os="Linux", running="after-start", desktop="no"
            )
            self.assertEqual(code, 1, out)
            self.assertIn("Stopped: Docker is not running.", out)
            self.assertIn("sudo systemctl start docker", out)
            self.assertNotIn("window", out)
            self.assertNotIn("within 5 minutes", out)
            self.assertEqual(self.docker_calls(calls), [])
        # Docker Desktop for Linux is started as before; on macOS it goes on waiting
        code, out, _calls = self.run_case(folder, os="Linux", running="after-start")
        self.assertEqual(code, 0, out)
        code, out, _calls = self.run_case(folder, running="never", desktop="no")
        self.assertIn("did not start within 5 minutes", out)

    def test_linux_without_docker_names_the_instructions_and_runs_nothing(self) -> None:
        code, out, calls = self.run_case(docker="missing", os="Linux")
        self.assertEqual(code, 1, out)
        self.assertIn("https://docs.docker.com/engine/install/", out)
        self.assertEqual(calls, [])


class TestTheDoubleClickFiles(unittest.TestCase):
    CMD = (
        "Install Zevs.cmd",
        "Start Zevs.cmd",
        "Uninstall Zevs.cmd",
        "Reset Zevs password.cmd",
    )

    def test_each_names_the_full_path_of_powershell_and_checks_it_was_unpacked(self) -> None:
        for name in self.CMD:
            text = (ROOT / name).read_text(encoding="ascii")
            self.assertIn(r'"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"', text)
            self.assertIn('if not exist "%~dp0', text)
            self.assertIn("Unpack the whole ZIP first", text)

    @unittest.skipUnless(os.name == "nt", "needs cmd")
    def test_started_from_inside_the_zip_it_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            shutil.copy(ROOT / "Install Zevs.cmd", folder)
            done = subprocess.run(
                ["cmd", "/c", str(Path(folder, "Install Zevs.cmd"))],
                input=b"\r\n",
                capture_output=True,
                timeout=60,
            )
        self.assertEqual(done.returncode, 1)
        self.assertIn(b"Unpack the whole ZIP first", done.stdout)

    def test_the_policy_is_changed_for_one_process_only(self) -> None:
        text = (ROOT / "Install Zevs.cmd").read_text(encoding="ascii")
        self.assertIn("-ExecutionPolicy Bypass -File", text)
        for name in ("install.ps1", "uninstall.ps1", "start.ps1"):
            self.assertNotIn("Set-ExecutionPolicy", (ROOT / name).read_text(encoding="utf-8"))

    def test_nothing_accepts_terms_by_itself(self) -> None:
        for name in ("install.ps1", "install.sh"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"--accept-|RunOnce|CurrentVersion\\Run")


if __name__ == "__main__":
    unittest.main()
