# Installing Zevs: special cases

The normal steps are in the [README](../README.md#install). This page holds what most people do not need.

Video: [Install Zevs on Windows](https://youtu.be/ZboXPKov52M) (4 minutes 22 seconds). It shows Windows.

## The setup file for Windows

`Zevs-Setup-<version>.exe` is a setup wizard, made with Inno Setup. It holds the files of the release ZIP of the same
version, puts them (or those of a [newer version](#the-newest-version-first)) into the folder and starts the same
installer (`install.ps1`) in a black window. It writes a log
named `Setup Log <date> #001.txt` into your temporary folder (`%TEMP%`), without any password or key; uninstalling
writes `Uninstall Log <date> #001.txt` there.

The wizard shows what it does, then asks for the folder and whether to put an icon on the desktop. It proposes the
folder of the Zevs that a setup file installed before, or, after an uninstall, the folder that still holds your `.env`,
else `C:\Users\<your name>\Zevs`. It does not take the Windows or Program Files folder, a network drive, a
folder that holds something other than Zevs, or a folder with a newer Zevs. While one Zevs is listed in **Installed
apps**, it does not make a second one in another folder. Copying has no Cancel button. If it breaks off, run the setup
file again; **Zevs** in the Start menu, if it is there already, asks you to. It asks no administrator rights.

Until a setup that broke off has been run again, the installer and the start script of the Zevs folder do nothing and
say: "The setup of Zevs did not finish." / "Run the setup file again." Uninstalling still works.

The questions of the installer are asked in the black window. Do not close it with X while it works; when it says so,
press a key. The last page of the wizard says how it ended.

### The newest version first

From 1.1.0 a setup file installs the newest published version, however old the file is. From 1.1.1 it works like
this. When you press **Next** on the first page, it asks `https://zevs.app/download/latest.json` for the newest version
number. The request holds nothing about you or your computer; `zevs.app` sees your internet address, as with every
visit.

- There is no higher number than its own: it installs the files inside it.
- There is a higher one: setup downloads `zevs-<version>.zip` and its `.issig` signature file into its temporary folder,
  checks the signature with Inno Setup's own check, unpacks the files and installs them instead. **Installed apps**
  then shows that version.
- `zevs.app` does not answer, the answer cannot be read, or the download or its signature is not right: setup says so,
  says which version the file holds, and offers **Install the version inside this file** or **Cancel**. So a setup file
  also works without `zevs.app`. A release that is not signed by us is never installed.
- The newer version needs a newer setup file: setup installs nothing and gives the download link.

The signature is Inno Setup's `.issig` (ECDSA P-256). It has keys of its own, a main one and a spare; their public
halves are built into the setup file. It covers the file name, so an older release cannot be passed off as newer.
Somebody who controls the connection to zevs.app can hide a newer version, but can never make setup install a release
we did not sign.

Every start of the setup file by hand asks, also after an installation that did not finish. It does not ask when it
was fetched by **Update Zevs**, which has asked already. What goes on after a restart of Windows is the installer in
the Zevs folder, not a setup file, and asks nothing. The setup files 1.0.0 and 1.0.1, the ZIP and `install.sh` do not
look for a newer version.

Before the installer starts, setup adds, for your Windows user only, **Zevs** in the
Start menu, a **Zevs** desktop icon if you left that box ticked, and an entry in **Installed apps**. **Zevs** starts an
installed Zevs, and goes on with an installation that is not finished; if the setup file itself did not finish putting
its files there, it asks you to run the setup file again. If Windows has to restart for WSL or Docker
Desktop, setup asks whether the installation should go on by itself after you sign in again. Windows does this for
administrator accounts only; if no black window opens, open **Zevs** in the Start menu.

It also adds **Update Zevs** ([Update Zevs](#update-zevs-windows)) and **Reset Zevs password** for a forgotten
password ([Your password](../README.md#your-password)) to the Start menu; uninstalling takes them away.

What the installer did, and why it stopped, is in `zevs-install.log` in the folder of Zevs.

Uninstall through **Installed apps**. A black window opens and runs the same questions as **Uninstall Zevs.cmd**;
answering no, or closing it before you answer yes, removes nothing. If Docker does not answer, the window first asks
whether it may start Docker Desktop: that also starts Zevs again if it was running when Docker stopped, and strategies
that were active then trade until Zevs is removed. The file `.env` and other files of yours stay in the folder; an
empty folder is removed. If you double-click **Uninstall Zevs.cmd** instead, it says after stopping Zevs: "To finish,
uninstall Zevs in 'Installed apps' of Windows too. Do that before you delete the folder." That removes the Start menu
entries, the icon and the entry there.

For tests and administrators:

| Option | What it does |
|---|---|
| `/folder="..."` | The folder for Zevs. |
| `/update` | **Update Zevs** gives it: the Zevs in `/folder` is updated. Setup shows one page; press **Install**. |
| `/fetched` | Do not look for a newer version. **Update Zevs** gives it to the file it fetched. |

The exit code is 0 when done (also when a restart is needed) and not 0 when setup was refused, failed or closed without
installing. The program is a window program, so in a script wait for it (`Start-Process -Wait -PassThru`, or
`start /wait`).

### Silent runs

With `/SILENT` or `/VERYSILENT` setup copies and checks the files and makes the shortcuts and the entry in **Installed
apps** without its pages. Add `/SUPPRESSMSGBOXES`, else a message can still wait for a click.

- `/SILENT` (what `winget install` uses) is for a person at the computer: after a good installation setup opens what the
  **Zevs** icon opens, in a black window, and ends without waiting for it. When the folder or Docker still holds data of
  an earlier Zevs, or Docker does not answer, the window first asks "Start Zevs now? (yes/no)", because strategies that
  were active would go on trading, with real money too. Setup that runs with administrator rights opens nothing.
- `/VERYSILENT` (`winget install --silent`, automatic runs) opens no window: open **Zevs** in the Start menu
  afterwards, that first start finishes the installation.

- A silent run that cannot get the newest version installs nothing; give it `/fetched` to install what is inside.
- A silent upgrade (as `winget upgrade` does it) works only while Zevs is not running and Docker Desktop answers. Else
  it fails and changes nothing: use **Update Zevs** in the Start menu. After normal use Zevs runs, so such an upgrade
  usually fails. On a computer without Docker it goes on.
- An uninstall with `/SILENT` (what `winget uninstall` uses) opens the black window with the same questions as
  **Installed apps** while Docker has containers of Zevs, running or stopped, or does not answer, and waits. Nothing is
  removed before the answer; "no" or closing the window leaves Zevs installed, with an exit code that is not 0.
- An uninstall with `/VERYSILENT` or `/SUPPRESSMSGBOXES` asks nothing and removes nothing in that case: uninstall in
  **Installed apps** then.
- If nothing happens for some minutes during a silent upgrade or uninstall and no window is open, Docker probably does
  not answer: end the run, restart Docker Desktop and try again.

### Building the setup file

To build the file yourself, on Windows, with [Inno Setup](https://jrsoftware.org/isinfo.php) installed:
`python tools/release.py`, then `python tools/build_setup_inno.py --iscc <ISCC.exe>` (both with `--test` when the
commit has no `images.lock.yml`). A release build needs the two public keys of the `.issig` signatures in
`platform/setup-inno`; a `--test` build may be given others with `--setup-key <file>`, twice. A `--test` build makes
`Zevs-Setup-<version>-TEST.exe`, which says that it is a test
file and gets no line in `SHA256SUMS`. Compare a download with `SHA256SUMS`, not with a file you built.

## Folders that are copied to the cloud

Your keys are in the folder of Zevs, in the file `.env`. Do not unpack Zevs into a folder that OneDrive or another
service copies to the cloud. On Windows use `C:\Users\<your name>\Zevs`. The installer says so when the folder is
inside OneDrive. In a folder outside your own user folder other people who use the computer can change the files; the
installer asks once before it goes on there.

## Windows warnings

Windows may warn that the publisher is unknown, because the scripts are not signed yet. Choose **Run** (or **More
info**, then **Run anyway**) only if the ZIP came from the Releases page or from the Zevs website. First compare its
SHA-256 (`Get-FileHash` in PowerShell) with its line in `SHA256SUMS`.

The setup file is not signed either. Before you choose **Run anyway**, compare its SHA-256 (`Get-FileHash` in
PowerShell) with `SHA256SUMS`. Smart App Control blocks an unsigned setup file without that choice; then use the ZIP
as described below.

If Windows 11 blocks the file without offering to run it (Smart App Control), check that you ticked **Unblock**
before unpacking. Unblock the ZIP and unpack it again into the same folder; let Windows replace the files. Never
delete a folder that holds a file `.env`: your keys are in it. Do not switch Smart App Control off for this. If the file is
still blocked, Zevs cannot be installed on this computer yet.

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

The service that Premium adds on your computer gets its own limit, `PREMIUM_LAB_MEM`: the memory of Docker minus 6 GB, at least 2 GB and
at most 6 GB, and 1 GB when Docker has less than 7 GB. A value you write into `.env` yourself stays here too.

On an 8 GB computer do not run large backtests while a real-money strategy runs.

## Building from source

If the images cannot be downloaded, or there are none for your processor (for example ARM), the installer asks
whether to build them on your computer instead. Building compiles the trading engine from its source. Expect one to
two hours, a computer with at least 16 GB of memory, 12 GB of it for Docker, and about 30 GB of free disk. By
default Docker Desktop gets half of the computer's memory, so on a 16 GB computer give Docker more in its settings.

## Updates and other folders

Zevs asks `zevs.app` once a day which version is the newest and shows a line when there is a newer one. It sends
nothing but the request: no version, no number of the computer, nothing about your trading. `zevs.app` sees your
internet address, as with every visit. The answer counts only when it carries our signature. Switch it off under
**Settings**, **New versions**; **Check now** there still asks when you press it. Behind a company proxy the question
may get no answer; then there is no line.

With the setup file there is one Zevs: it refuses a second folder while **Installed apps** lists one. To move Zevs,
uninstall it there and keep the data, copy the file `.env` into the new folder, then run the setup file and choose that
folder.

If you unpack the new version into another folder, copy the file `.env` from the old folder into the new folder
first. Copy the whole file, not single lines. Without that file the installer stops: with new keys Zevs can no longer
use the stored exchange keys, and you must save them again in **Settings**. The installer makes new keys only after
you type `NEW KEYS`; the old file with the stored exchange keys is then renamed, not deleted.

The renamed file stays in the Docker volume `zevs_free_platform_secrets`, is named `exchange-keys.v1.<time>.old` and
opens only with the old `.env`. The simple way is to save your exchange keys again in **Settings**.

Going back to an older version is not possible once a newer one has run. The database is only ever extended, and the
older version refuses it.

### Update Zevs (Windows)

If you installed with the setup file of 1.1.0 or newer, the Start menu has **Update Zevs**. In a browser on the
computer that runs Zevs (address `127.0.0.1` or `localhost`) the line about a new version names it; **Download** stays
beside it. The page itself cannot start it: Zevs registers no link type. Zevs itself must be running.

- It starts `update.ps1` from the Zevs folder. That asks `zevs.app` again, inside a container of your installed Zevs
  which gets the network and none of your data or keys, and counts the answer only with our signature.
- A window says which version there is, which strategies are running and that they stop during the update. Nothing is
  downloaded before you press **Update now** in that window; **Later** is the default. You may not be able to go
  back.
- The setup file is downloaded from `zevs.app` into a new folder, compared with the signed size and SHA-256, held so
  that no other program can change it, and then started. It updates the Zevs in its folder: the wizard shows one page,
  press **Install**. The black window asks what the installer has to ask; the question about running strategies is
  normally left out, because **Update Zevs** has asked it. A file that does not match is deleted; the reason is in
  `zevs-update.log` in the Zevs folder.
- Windows normally shows no "Windows protected your PC" question here: no browser downloaded the file. Zevs has checked our
  signature instead.

With the ZIP, on Linux and on macOS there is no **Update Zevs**: use **Download**. On Windows that is the setup file.
It does not know the folder you unpacked the ZIP into: choose that folder in the wizard, the one that holds your `.env`.
