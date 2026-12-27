# Installing Zevs: special cases

The normal steps are in the [README](../README.md#install). This page holds what most people do not need.

## The setup file for Windows

`Zevs-Setup-<version>.exe` holds the release ZIP of the same version. It checks it, puts its files into the folder and
starts the same installer (`install.ps1`) in a black window. It sends nothing and downloads nothing itself. It writes
a log, `%TEMP%\zevs-setup.log`, without any password or key.

After the installation, or before a restart that Docker needs, it adds, for your Windows user only, **Zevs** in the
Start menu, a **Zevs** desktop icon if you left that box ticked, and an entry in **Installed apps**. **Zevs** starts an
installed Zevs, and goes on with an installation that is not finished. If Windows has to restart for WSL or Docker
Desktop, setup asks whether the installation should go on by itself after you sign in again. Windows does this for
administrator accounts only; if no black window opens, open **Zevs** in the Start menu.

What the installer did, and why it stopped, is in `zevs-install.log` in the folder of Zevs.

Uninstall through **Installed apps**. If you double-click **Uninstall Zevs.cmd** of version 1.0.0 instead, the Start
menu entry, the icon and the entry in Installed apps stay; uninstalling from Installed apps afterwards removes them.

For tests and administrators:

| Option | What it does |
|---|---|
| `/folder="..."` | The folder for Zevs. |
| `/unpackonly` | Only checks and unpacks the files: no shortcuts, no registry, no installer. |
| `/quiet` | With `/unpackonly` only: no window. |

The exit code is 0 when done (also when a restart is needed), 1 when refused, failed or closed without installing, and
2 for a wrong command line. The program is a window program,
so in a script wait for it (`Start-Process -Wait -PassThru`, or `start /wait`).

To build the file yourself, on Windows: `python tools/release.py`, then `python tools/build_setup.py`. It needs no
other tool than the C# compiler that is part of Windows. The same sources, ZIP and compiler give the same bytes; a
compiler of another Windows update can give other bytes, so compare a download with `SHA256SUMS`, not with a file you
built.

## Folders that are copied to the cloud

Your keys are in the folder of Zevs, in the file `.env`. Do not unpack Zevs into a folder that OneDrive or another
service copies to the cloud. On Windows use `C:\Users\<your name>\Zevs`. The installer says so when the folder is
inside OneDrive. In a folder outside your own user folder other people who use the computer can change the files; the
installer asks once before it goes on there.

## Windows warnings

Windows may warn that the publisher is unknown, because the scripts are not signed yet. Choose **Run** (or **More
info**, then **Run anyway**) only if the ZIP came from the Releases page or from the Zevs website.

The setup file is not signed either. Before you choose **Run anyway**, compare its SHA-256 (`Get-FileHash` in
PowerShell) with `SHA256SUMS`. Smart App Control blocks an unsigned setup file without that choice; then use the ZIP
as described below.

If Windows 11 blocks the file without offering to run it (Smart App Control), check that you ticked **Unblock**
before unpacking. Delete the unpacked folder, unblock the ZIP and unpack the ZIP again. Do not switch Smart App
Control off for this. If the file is still blocked, Zevs cannot be installed on this computer yet.

## Docker

The installer installs Docker Desktop, and on Windows WSL, only after you say yes (Windows, and macOS with
Homebrew). On Linux it names
Docker's own instructions. Docker Desktop is free for personal use and small companies. The installer does not accept
Docker's terms for you: Docker Desktop shows its Subscription Service Agreement when it first starts. If Windows has
to restart, run the installer again afterwards.

What you may meet on Windows:

- Docker Desktop runs on WSL, the Windows Subsystem for Linux. The installer looks whether WSL is there, is at least
  version 2.1.5 and whether the Windows part Virtual Machine Platform is on. If not, it asks once for WSL and Docker
  Desktop together and installs WSL without a Linux distribution. At most one restart is needed for both.
- Linux distributions that you already have are not changed. If WSL has to be updated, running Linux programs stop;
  the installer asks first.
- Windows asks for permission twice at most, for WSL and for Docker Desktop: press **Yes**. With a standard account
  an administrator has to type the password there.
- A rule of a company can forbid WSL. Then only the IT department can help.
- When Docker Desktop first starts, read its terms and press **Accept**. You can skip the sign-in and the questions
  about you.
- The installer waits 5 minutes for Docker. If it says "Docker did not start within 5 minutes", finish what Docker
  Desktop asks, then double-click **Install Zevs** again. Nothing is lost.
- In Docker Desktop, **Settings**, **General**, switch on **Start Docker Desktop when you sign in**. Otherwise Zevs
  is off after each restart of the computer, and no strategy runs.

### WSL by hand

Only needed if the installer could not do it. Run Windows Update first. Then open the Start menu, type PowerShell,
right-click it and choose **Run as administrator**. If WSL is missing, type `wsl --install --no-distribution`. If it
is too old, type `wsl --update`. If the Microsoft Store does not work, add `--web-download` to the command. Press
Enter, restart the computer (choose **Restart**, not Shut down), then open **Zevs** in the Start menu or double-click
the setup file again (with the ZIP: **Install Zevs**).

## Memory

A computer needs at least 8 GB of memory, and Docker needs at least 4 GB of it. Docker Desktop normally gets half of
the computer's memory.

Measured with the forecaster at work: about 2 GB with two forecast workers and about 4 GB with six. The installer
sets two workers when Docker has less than 5.5 GB. It leaves six when Docker has more.

With less than 5.5 GB the installer also limits backtests to 1.5 GB (`BACKTESTER_MEM`) and the forecaster to 2.5 GB
(`FORECASTER_MEM`). A value you write into `.env` yourself stays.

On an 8 GB computer do not run large backtests while a real-money strategy runs.

## Building from source

If the images cannot be downloaded, or there are none for your processor (for example ARM), the installer asks
whether to build them on your computer instead. Building compiles the trading engine from its source. Expect one to
two hours, a computer with at least 16 GB of memory, 12 GB of it for Docker, and about 30 GB of free disk. By
default Docker Desktop gets half of the computer's memory, so on a 16 GB computer give Docker more in its settings.

## Updates and other folders

If you unpack the new version into another folder, copy the file `.env` from the old folder into the new folder
first. Copy the whole file, not single lines. Without that file the installer stops: with new keys Zevs can no longer
use the stored exchange keys, and you must save them again in **Settings**. The installer makes new keys only after
you type `NEW KEYS`; the old file with the stored exchange keys is then renamed, not deleted.

The renamed file stays in the Docker volume `zevs_free_platform_secrets`, is named `exchange-keys.v1.<time>.old` and
opens only with the old `.env`. The simple way is to save your exchange keys again in **Settings**.

Going back to an older version is not possible once a newer one has run. The database is only ever extended, and the
older version refuses it.
