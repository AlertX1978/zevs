# Testing the installer on a clean computer

The automatic tests (`tests/test_install.py`) replace Docker, winget, Homebrew and the computer's figures with
stand-ins. These steps show what only a real, clean computer can show. Use a virtual machine or a spare computer
that has never had Docker, never a computer on which something important runs in Docker.

A virtual machine needs nested virtualisation for Docker Desktop to start in it.

## Windows 10 (22H2) and Windows 11, one run each

1. Note the memory, the free space on the system drive and the Windows build (`winver`). Use a user name or folder
   with a space and a non-English letter.
2. Download the release ZIP in the browser. Check `certutil -hashfile zevs-<version>.zip SHA256` against
   `SHA256SUMS`. Unpack with Explorer.
3. Do this once without and once with the `Unblock` tick on the ZIP (Properties) before unpacking. Double-click
   `Install Zevs.cmd`. Note every warning Windows shows (SmartScreen, "unknown publisher").
   On Windows 11 with Smart App Control on: does it block the file without the tick, and does it run with it?
   If it is blocked even with the tick, note that: the README then promises too much.
4. At the Docker question answer `no`. Expected: it stops with a reason, nothing was installed.
5. Double-click again, answer `yes`. Expected: winget shows its questions, Windows asks for permission, Docker is
   installed. Note whether winget asks to accept source terms and whether that question is visible before it is
   answered. Note that Docker Desktop shows its Subscription Service Agreement itself at the first start (the
   installer must not have accepted it).
6. If it asks for a restart, restart and double-click again. Expected: it goes on, without a second question. Note
   what Docker or WSL ask by themselves (WSL update, licence window, sign-in offer, survey).
7. Note the time of each of the five steps, the highest memory use and the size of the download. Expected: the images
   are downloaded (not built), the browser opens,
   the password from `.env` signs in.
8. Open every page. Download one day of candles, run one backtest, deploy one strategy on paper.
9. Double-click the installer again. Expected: much faster, same password, the strategy still there.
10. Restart the computer. Note whether Zevs is running again without any action.
11. With a paper strategy running, unpack the next version into a second folder and double-click the installer
    there without `.env`: it must stop and name the old folder. Copy `.env` over and run again: it must ask before it
    stops the strategy (answer `no` once: nothing may change), then report that both nodes came back.
12. Run `Uninstall Zevs.cmd`: first press Enter at the delete question (data kept), install again and check the strategy;
    then type `DELETE` (data gone).

Repeat steps 3 to 7 once on a computer without winget (older Windows image) and once with port 3400 taken.

## WSL

On a computer that never had WSL or Docker (a new Windows 10 22H2 and a new Windows 11):

1. One question for Docker Desktop and WSL, at most two permission windows, one restart. After the restart no second
   question, and Docker starts. No Linux distribution is added (`wsl -l -v` lists only Docker's own).
2. Answer **No** in the permission window: a clear sentence, nothing installed. Run again and allow it.
3. Without internet, and on a computer where the Microsoft Store is blocked: note what the black window says.
4. With a standard account and an administrator's password.
5. After the question, choose **Shut down** instead of **Restart**, start again: it must ask for a restart.
6. On a computer with an old WSL and an own Linux distribution: it asks before the update; the distribution, its
   files and the default distribution are unchanged afterwards.

Result so far: in December 2026 the published Zevs-Setup-1.0.0.exe was run on a computer without Docker. It installed
Docker Desktop; Docker Desktop then said "Windows Subsystem for Linux (WSL) is not installed" and asked for
`wsl --install` and a restart. After the restart the setup file had to be started again. Version 1.0.1 installs WSL
itself. It has not been run on a clean computer yet.

## The setup file for Windows

Run `Zevs-Setup-<version>.exe`, downloaded in the browser, on a computer without Docker: once with an administrator
account and once with a standard account.

1. Note what the browser says at the download and what Windows says at the start (SmartScreen, Smart App Control, a
   virus scanner). Compare the SHA-256 with `SHA256SUMS`.
2. Go through the wizard: the first page, the folder, the box for the desktop icon, **Install**. The black window
   opens and asks its questions. Note whether all of them can be read and answered there.
3. When Docker Desktop needs a restart, answer `yes` to the restart question in one run and `no` in another. Restart.
   After `yes` with an administrator account a black window opens by itself; with a standard account it does not.
   In every case **Zevs** in the Start menu goes on with the installation.
4. In one run restart while the black window is still open.
5. At the end press a key in the black window: the wizard must say that Zevs is installed. In another run close the
   black window with X at the end: the wizard must say that Zevs is installed and ask to check it.
6. Look for **Zevs**, **Update Zevs** and **Reset Zevs password** in the Start menu, for **Zevs** on the desktop and
   for the entry in **Installed apps**. Start Zevs with the icon. Run the setup file again: it must propose the same
   folder.
7. Install over an older Zevs that a setup file put there, once with the setup file and once with **Update Zevs**.
   Expected: one entry in **Installed apps**, strategies and settings kept, and the question about running strategies
   asked once. After an update from 1.1.0 the link type `zevs-update:` is gone.
8. Uninstall from **Installed apps**: first answer `no` in the black window (everything stays), then `yes` and Enter
   at the delete question (data and `.env` stay, the entries are gone). Run the setup file again: it must propose the
   same folder, and the strategy is still there. Then uninstall with `DELETE`. Once more with Docker Desktop removed
   first.
9. With Zevs installed, run the setup file again and choose another folder: it must refuse and name the first one.
10. Double-click **Uninstall Zevs.cmd** in the Zevs folder and answer `yes`: it must say to finish in **Installed
    apps**.
11. Install from the ZIP into a folder other than `C:\Users\<your name>\Zevs`, then run the setup file and choose that
    folder. Expected: it updates that Zevs; `.env` and the strategies stay.
12. Silent runs, each with `/VERYSILENT /SUPPRESSMSGBOXES`, noting the exit code: a new installation (no black window;
    **Zevs** in the Start menu finishes it); over a running Zevs (not 0, nothing changes); the same with Docker Desktop
    closed (not 0, nothing changes); without internet (not 0). Then `winget uninstall` while Zevs is in Docker (nothing
    is removed) and after **Uninstall Zevs.cmd** (the program is removed, `.env` stays).

The newest version, with a signed release newer than the setup file published on `zevs.app`:

1. Press **Next** on the first page: the newer version is downloaded and installed, and **Installed apps** shows it.
2. Without internet: setup offers **Install the version inside this file** or **Cancel**. **Cancel** changes nothing;
   the other installs the version of the file (Zevs itself still needs Docker's downloads).
3. With a release on `zevs.app` whose `.issig` is missing or wrong: the same two buttons, and the newer version is not
   installed.

## macOS (with and without Homebrew) and Ubuntu

1. `sh install.sh` without Docker. macOS with Homebrew: answer `yes`, check the cask installs. Without Homebrew: the
   download page opens and the installer waits. Ubuntu: it names Docker's instructions and installs nothing.
2. On an Apple computer with an M processor: there are no ready-made images for ARM. Check that the installer says so
   and asks, that `no` ends clearly, and that `yes` builds the engine on arm64 (not tested so far).
3. With Docker installed: full run, second run, uninstall, as above.

## The download way

Only a real registry and a clean computer show these (the automatic tests use stand-ins):

1. The images of the release can be pulled without signing in, by digest.
2. Disconnect the network during the download: the installer asks whether to build; `no` ends clearly, and the next
   run finishes the download. Run an installed Zevs' installer without a network: it starts without downloading.
3. Install the next version over this one: new images are fetched, strategies and settings stay.

Measured so far, on a computer that already had Docker: the layers of the six images are about 530 MB compressed, and
the running containers used about 0.9 GB of memory in a short paper run without a forecast. Download time: not
measured.

One backtest (59 days of 1-minute BTCUSDT candles, 11 seconds) while the forecaster was working on batches of 8
forecasts, with the limits and the two workers that a small computer gets (`BACKTESTER_MEM=1536m`,
`FORECASTER_MEM=2560m`): highest memory 1.6 GB for the forecaster, 0.2 GB for the backtester and about 2.5 GB for all
containers together. No container was stopped for lack of memory. This was measured on a large computer with the
limits set by hand, not on an 8 GB computer.

## What to report

Windows version, memory, processor, time of the first and second start, disk used (`docker system df`), every
question or warning that appeared, and `zevs-install.log`.
