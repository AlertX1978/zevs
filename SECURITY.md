# Security

## Reporting a problem

Please report a security problem privately, with the "Report a vulnerability" button on the Security tab of this
repository. Do not open a public issue for it. Do not include real API keys or passwords in a report.

## How the app is set up

- The only published port is the web page, bound to 127.0.0.1 (this computer). Do not put it on the internet and do
  not forward the port.
- There are no default passwords or keys. The first start creates random secrets in `.env`.
- You choose your own password, kept only as a slow, salted hash (scrypt). The starting password `PLATFORM_PASSWORD`
  of `.env` then stops working, also after **Reset Zevs password**. Two-step sign-in (TOTP) is optional; its secret is
  stored encrypted with `PLATFORM_SECRETS_KEY`, its recovery codes only as hashes. Closing positions, Stop and Kill
  never ask for a password or a code.
- Known limits: whoever may use Docker on the computer can reset the password. A restored copy of the data volume
  brings back the old password and recovery codes already used. The page is plain HTTP for this computer only: a port
  opened to a network sends the password unencrypted.
- Exchange API keys are stored encrypted with `PLATFORM_SECRETS_KEY` from your `.env`. Anyone who has both your `.env`
  and your Docker volumes can read them.
- Create Bybit keys without withdrawal permission and, if possible, limited to your IP address.
- Real-money trading is off until you switch it on. Deployments need limits, and there is a kill switch.
- Back up `.env`. Never commit or share it.

## The question for a new version

Once a day Zevs asks `https://zevs.app/download/latest.json` for the newest version, unless you switched that off in
**Settings**. It sends no version, identifier or cookie. The answer is used only when its manifest is signed with a
release key that is part of the program. The addresses behind **What changed** and **Download** are built in the
program from the checked version number. The containers of Zevs download and install nothing.

## The files you download

On Windows take `Zevs-Setup-<version>.exe`; `zevs-<version>.zip` is for macOS, Linux and those who prefer it. Take them
from the Releases page or from zevs.app only. The setup file is not signed with a paid Microsoft certificate, so Windows
may show "Windows protected your PC". Before you choose **More info**, **Run anyway**, compare the file's SHA-256
(`Get-FileHash` in PowerShell) with its line in `SHA256SUMS`. The sum shows that the file arrived unchanged; it does not
replace a signature, so the place you take both from matters.

The setup file asks for no administrator rights. It is made with Inno Setup. After its first page it asks
`https://zevs.app/download/latest.json` for the newest version number; the request holds nothing about you or your
computer. The number is not trusted: only a higher version than the one inside the file is used. Setup then downloads
`zevs-<version>.zip` and its `.issig` signature file from `https://zevs.app` and unpacks it only when Inno Setup's
signature check passes (ECDSA P-256, main or spare public key built into the setup file). The signature covers the file
name, so an older release cannot be passed off as a newer one. These are not the Ed25519 release keys of the update
question. Somebody who controls the connection to zevs.app can hide a newer version, but can never make setup install a
release we did not sign. The installer `install.ps1` installs Docker Desktop and the Windows part WSL only after you say yes, and Windows then asks for
permission. For WSL it runs only Windows' own `wsl.exe` (`--install --no-distribution` or `--update`) with
administrator rights.

Zevs registers no link type: no web page can start a program of Zevs. From 1.1.1 the setup file also takes away the
link type `zevs-update:` that the setup of 1.1.0 added. **Update Zevs** in the Start menu (Windows) starts
`update.ps1`, which reads no argument, never asks for administrator rights and changes nothing before you click in its
own window. Zevs itself gets no control over Docker or Windows. The program asks `zevs.app` inside a
container of the installed API image (`--read-only`, no capabilities, no volume, key or setting), which checks the
signature with the release keys in the image. It downloads only from `https://zevs.app`, without redirects, checks size
and SHA-256 on an open handle that lets nobody change the file, and then starts it. Windows normally shows no
SmartScreen question for this file, because no browser downloaded it. Zevs has checked our signature instead.

## Supported versions

Only the newest version gets fixes.
