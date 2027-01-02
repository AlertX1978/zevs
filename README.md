<p align="center"><img src="docs/img/banner.png" width="100%" alt="Zevs: Stop trading on a gut feeling. Build a strategy from blocks, test it on past data, then watch it run on paper."></p>

<h1 align="center">Zevs Strategy Lab and Trader</h1>

<p align="center">Zevs is a program for your own computer that builds trading strategies from blocks, tests them on
Bybit history and trades them on a paper or real account.</p>

<p align="center">
<img src="docs/img/badge-platforms.svg" alt="runs on: Windows · macOS · Linux">
<img src="docs/img/badge-exchange.svg" alt="exchange: Bybit">
<img src="docs/img/badge-licence.svg" alt="licence: AGPL-3.0-only">
<img src="docs/img/badge-price.svg" alt="price: free">
</p>

<p align="center">
<a href="https://zevs.app"><b>Website</b></a> ·
<a href="https://github.com/alertx1978/zevs/releases"><b>Download</b></a> ·
<a href="#install"><b>Install</b></a> ·
<a href="#what-you-can-do">How it works</a> ·
<a href="#premium-version">Premium</a> ·
<a href="#help">Help</a>
</p>

<p align="center"><a href="https://youtu.be/buqxJjeG3Ko"><img src="docs/img/kronos-film.png" width="100%"
alt="The Kronos film: four of its scenes and a play button. Opens YouTube."></a></p>

<p align="center"><a href="https://youtu.be/buqxJjeG3Ko">Watch the Kronos film on YouTube (1 minute)</a>.
Kronos forecasts are free. Training your own Kronos is part of the Premium version. Film, voice and music made with AI.</p>

<p align="center"><a href="https://youtu.be/N-UM-kSzGoI"><img src="docs/img/tutorial.png" width="100%"
alt="Tutorial video: your first strategy, built from blocks in Zevs, with a play button. Opens YouTube."></a></p>

<p align="center"><a href="https://youtu.be/N-UM-kSzGoI">Tutorial: build your first strategy (4 minutes 42 seconds)</a>.
It uses only the free version and paper money. The strategy is an example, not advice.</p>

<p align="center">Follow Zevs: <a href="https://www.youtube.com/@zevsapp">YouTube</a> ·
<a href="https://x.com/ZevsApp">X</a> ·
<a href="https://www.threads.com/@zevs_app">Threads</a> ·
<a href="https://www.instagram.com/zevs_app/">Instagram</a></p>

<p align="center"><b>Trying Zevs?</b> Give it a star ⭐ so other traders can find it, and tell us how it goes:
<a href="https://github.com/alertx1978/zevs/discussions/categories/q-a">ask a question</a> or
<a href="https://github.com/alertx1978/zevs/discussions/categories/show-and-tell">show your first backtest</a>.</p>

## Read this first

> [!WARNING]
> Trading can lose money, all of it. A backtest does not predict results. Nothing in this software is financial
> advice. Bybit is the only exchange for now. This project is not affiliated with Bybit or with Nautech Systems (the
> makers of NautilusTrader).

> [!IMPORTANT]
> **Check your country before you install.** Zevs works with Bybit only, and Bybit gives no service in some places, for
> example the United States, Canada, Hong Kong, Singapore and Mainland China. See
> [Bybit's list](https://www.bybit.com/en/help-center/article/Service-Restricted-Countries). From the United States and
> Mainland China Bybit also refuses requests from programs, so Zevs cannot load market data there.
>
> **Regional Bybit accounts:** Zevs connects to Bybit's international address `api.bybit.com`. For users in the European
> Economic Area, Turkey, Kazakhstan, Georgia, the United Arab Emirates, Indonesia, Japan and Hong Kong, Bybit names
> [other addresses](https://bybit-exchange.github.io/docs/v5/guide). Zevs does not support them yet, so real-money
> trading with such an account may not work. We have not tested it. Zevs trades perpetual contracts only, and as far
> as we know most of these regional sites offer none.

## What you can do

| | Part of Zevs | What it does |
|---|---|---|
| <img src="docs/img/builder.svg" width="40" alt=""> | **Builder** | Connects blocks into a strategy, without code. Kronos forecasts are one of the blocks. |
| <img src="docs/img/data.svg" width="40" alt=""> | **Data** | Downloads and records Bybit candles. |
| <img src="docs/img/backtest.svg" width="40" alt=""> | **Backtest** | Tests a strategy on past data. |
| <img src="docs/img/deploy.svg" width="40" alt=""> | **Deploy** | Runs a strategy on paper or on a real Bybit account, with limits, and stops it with one button. |
| <img src="docs/img/monitor.svg" width="40" alt=""> | **Monitor** | Shows price charts, positions, orders and results. |

Zevs uses the [NautilusTrader](https://github.com/nautechsystems/nautilus_trader) engine.

## What you need

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Windows, macOS) or Docker Engine with Compose
  (Linux).
- A computer with at least 8 GB of memory. Docker must have at least 4 GB of it.
- At least 10 GB of free disk.
- Internet access. The first start downloads ready-made images (about 600 MB) and the forecast model (about
  115 MB). The time depends on your connection (not measured).

> [!NOTE]
> On an 8 GB computer do not run large backtests while a real-money strategy runs.
> [More about memory](docs/INSTALL.md#memory).

<details>
<summary><b>All facts in one table</b></summary>

| Fact | Value |
|---|---|
| Licence | AGPL-3.0-only |
| Exchange | Bybit |
| Platforms | Windows 10 (22H2) or Windows 11 (23H2) or newer, macOS, Linux |
| Memory | 8 GB in the computer, 4 GB for Docker |
| Disk | 10 GB free; 30 GB to build from source |
| Address of the page | <http://127.0.0.1:3400> (your computer only) |
| Folder | `C:\Users\<your name>\Zevs` on Windows, `~/Zevs` on Linux and macOS |
| Services | `platform-web`, `platform-api`, `node`, `node-mainnet`, `dashboard`, `dashboard-mainnet`, `backtester`, `recorder`, `forecaster`, `redis`, `volume-init` |
| Language of the code | Python and TypeScript |

</details>

## Install

Video: [Install Zevs on Windows](https://youtu.be/ZboXPKov52M) (4 minutes 22 seconds).

**Windows: one setup file**

1. Download `Zevs-Setup-<version>.exe` from the [Releases page](https://github.com/alertx1978/zevs/releases) or from the
   Zevs website. If the browser says the file is not often downloaded, choose **Keep**.
2. The file is not signed with a paid certificate, so Windows may show "Windows protected your PC". First compare its
   SHA-256 with the line in `SHA256SUMS`: in PowerShell type `Get-FileHash`, a space, drag the file into the window and
   press Enter. Capital or small letters do not matter. Only if the two are the same, press **More info**, then
   **Run anyway**. If there is no such choice, see [Windows warnings](docs/INSTALL.md#windows-warnings).
3. Double-click the file. A setup wizard opens. When you press **Next** on its first page, it asks zevs.app for a
   newer version and, if there is one, downloads it, checks its signature and installs it instead
   ([how](docs/INSTALL.md#the-newest-version-first)). If it cannot, it says so and offers **Install the version
   inside this file** or **Cancel**. Then choose the folder, keep or clear the box for the desktop icon and press
   **Install**.
4. A black window opens and asks its questions; answer there. Do not close it with X while it works. When it says
   so, press a key in it, then press **Finish** in the wizard. If Docker Desktop or
   WSL (the Windows part that Docker runs on) is missing, it asks once and installs both. Windows asks for permission,
   and this takes some minutes. [More about Docker](docs/INSTALL.md#docker). If Windows has to restart, that is
   normal: setup asks whether it should go on by itself after you sign in again. If nothing goes on, open
   **Zevs** in the Start menu, or double-click the setup file again.

   Only if the installer or Docker still says that WSL is missing or too old, install it
   [by hand](docs/INSTALL.md#wsl-by-hand).
5. Wait for the download; it can take a while. Your browser then opens Zevs and asks you to
   [choose your own password](#your-password).

**macOS, Linux, or Windows without the setup file: the ZIP**

1. Download `zevs-<version>.zip` from the same place. You can check the file against `SHA256SUMS`.
2. Windows only, before unpacking: right-click the ZIP file, choose **Properties**, tick **Unblock**, press **OK**.
3. Unpack the whole ZIP into a folder you will keep: on Windows `C:\Users\<your name>\Zevs`, on Linux and macOS a
   folder `Zevs` in your home folder. Do not use a
   [folder that is copied to the cloud](docs/INSTALL.md#folders-that-are-copied-to-the-cloud).
4. Start the installer. On Windows double-click **Install Zevs.cmd**. On Linux and macOS open a terminal in the
   folder and run `sh install.sh`. If Windows warns or blocks the file, see
   [Windows warnings](docs/INSTALL.md#windows-warnings).
5. Answer the questions of the installer. If Docker is missing (on Windows also WSL), it asks before it installs it.
   [More about Docker](docs/INSTALL.md#docker).
6. Wait for the download. Your browser then opens Zevs and asks you to [choose your own password](#your-password).
   If no browser can be opened, the installer shows the address to open yourself.

> [!IMPORTANT]
> The first start creates `.env` with your own random secrets. Keep that file: without `PLATFORM_SECRETS_KEY` the
> stored exchange keys cannot be read again. Never share it. The page is reachable from your own computer only. Do not
> expose it to the internet.

Later starts: on Windows and macOS Zevs runs again after a restart only when Docker Desktop runs and you have signed
in. Switch on Docker Desktop, **Settings**, **General**, **Start Docker Desktop when you sign in**, or double-click
**Start Zevs.cmd** (Windows) or run `sh start.sh`. On Linux with Docker Engine, Zevs starts with the Docker service
(`sudo systemctl enable docker`). While the computer is off or asleep, no strategy runs, but an entry order that
already waits on the exchange can still be filled.

## Your password

You choose it on the page that the installer or the first start opens: at least 10 characters. The link to that page
works once, for 10 minutes; run **Zevs** again from the Start menu, or `sh start.sh`, for a new one. Under
**Settings**, **Sign-in** you change the password, switch on two-step sign-in (a code from an authenticator app on your
phone, with recovery codes to keep) and sign out all other browsers.

**Forgot your password, or lost your phone and the recovery codes?** On Windows open **Reset Zevs password** in the
Start menu, or double-click **Reset Zevs password.cmd** in the folder of Zevs. On macOS and Linux run
`sh reset-password.sh`. It removes the password and two-step sign-in and opens the page to choose a new password.
Exchange keys, strategies and open positions stay. You can always close a position on Bybit itself.

## Your first strategy

Video: [Build your first strategy](https://youtu.be/N-UM-kSzGoI) (4 minutes 42 seconds).
It builds a simpler strategy, which buys when the price crosses above one average. The steps below use two averages.

This strategy buys when a fast average of the price crosses above a slow one.

1. Open **Strategies** and press **+ New strategy**. Type a name, choose **Empty canvas** and press
   **Create and open builder**.
2. In the list of blocks on the left, click these blocks one after the other: **Bars**, **Price field**, **EMA**,
   **EMA** again, **Crosses above**, **Position size** and **Market buy**. **Bars** starts with BTCUSDT and
   1-minute candles.
3. Press **Auto layout**, then **Fit**, so that no block lies on another.
4. Connect the blocks. Drag from the dot of one block to the dot of the other:

   | From | To |
   |---|---|
   | **Bars**, `Bar` | **Price field**, `Bar` |
   | **Price field**, `Value` | first **EMA**, `Input` |
   | **Price field**, `Value` | second **EMA**, `Input` |
   | first **EMA**, `Value` | **Crosses above**, `A` |
   | second **EMA**, `Value` | **Crosses above**, `B` |
   | **Crosses above**, `Signal` | **Market buy**, `When` |
   | **Position size**, `Size` | **Market buy**, `Size` |

5. Click the first **EMA** and set **Period** to 10 in the panel on the right. Click the second one and set it to 30.
6. To add an exit, click **Stop loss %** and **Take profit %** in the list. These two blocks need no connection.
7. Press **Compile**. It saves the strategy first. The badge at the top then shows **valid**. If it shows errors, the
   tab **Issues** on the right lists each one with its block.

## Your first backtest

1. Open **Backtest** and choose your strategy under **Strategy**. The instrument is filled in from the strategy.
2. Press **Last 7 d** and then **Run backtest**. Data that is not stored yet is downloaded first, by itself; you
   do not have to download it before. The **Data** page is there if you want to download candles ahead of time.
3. Read the result: trades, win rate, profit factor and max drawdown.

If a Realistic backtest counted funding payments, all these figures are after funding. Results saved by an earlier
version are not recalculated.

## Paper and real money

Paper trading is the default: live Bybit prices, simulated money, no keys needed.

1. Open **Deploy**. Under **Strategy (compiled only)** choose your strategy and press **Next**.
2. Keep **Demo (paper)**. **Dry-run** is on at first: the strategy only writes down what it would do. Switch it off
   to get simulated trades. Press **Next**.
3. Fill in **Max order notional (USDT)**, for example 500, and **Max position quantity**, for example 0.002. Press
   **Review**.
4. Press **Deploy…** and confirm. The trading part restarts, which takes some seconds.
5. Follow the strategy on **Monitor**. To end it, open **Deploy** and press **Stop deployment…**.

Real-money trading is off until you switch it on. You need your own Bybit API keys: save them in **Settings** under
**Exchange API keys** (they are stored encrypted), then press **Turn on real-money trading**. After that the Deploy
page offers **Mainnet (real money)**. Every deployment needs limits. Create keys without withdrawal permission. Start
on paper, and then with an amount you can afford to lose. You alone are responsible for what the software trades.
While the computer is off or asleep, no strategy runs and nobody manages your positions. Stop loss and take profit do
not work then either: Zevs checks them itself, they are no orders on the exchange. An entry order of the blocks
**Limit entry** or **Stop / breakout entry** that already waits on the exchange can still be filled and open a
position.

## Update

Zevs shows one line at the top of its pages when a newer version is published, with **What changed**, **Download** and
**Later**. It asks zevs.app once a day; the switch is in **Settings**, **New versions**. Nothing installs itself.

On Windows, after the setup file (1.1.0 or newer), open **Update Zevs** in the Start menu (the line says so too). It
fetches the new setup file, checks our signature and starts it, after it has asked you; in the wizard that opens,
press **Install**.
Running strategies stop for some minutes; you may not be able to go back to the version before.

By hand: stop running strategies first. On Windows run the new setup file and choose the same folder. With the ZIP, unpack the
new version over the old folder and run the installer again. The installer
asks before it replaces running parts: the update stops all strategies for some minutes, and open positions stay open
on the exchange. Your strategies, data and keys stay. To use another folder, or to go back to an older version, read
[updates](docs/INSTALL.md#updates-and-other-folders) first.

## Uninstall

On Windows, after the setup file, open **Settings**, **Apps**, **Installed apps** and uninstall **Zevs Strategy Lab
and Trader**; this also removes the Start menu entries and the desktop icon. A black window opens and asks its
questions: answer there and do not close it with X. If Docker Desktop is off, the window offers to start it first;
that also starts Zevs again, and its active strategies trade until Zevs is removed. `winget uninstall` opens the same
window. The file `.env` stays in the Zevs folder. (**Uninstall Zevs.cmd**
in that folder removes Zevs from Docker only and then tells you to finish in **Installed apps**.) After the ZIP,
double-click **Uninstall Zevs.cmd**. On Linux and macOS run `sh uninstall.sh`. The script asks before it
does anything, and deletes strategies, downloaded data and stored keys only if you type `DELETE`. Docker is not
removed. If you keep the data, keep the file `.env` too.

## Help

- Have a question? Ask it in [Discussions](https://github.com/alertx1978/zevs/discussions). No question is too small.
- See what is running: `docker compose ps`
- Read the log of a part, for example the web API: `docker compose logs platform-api`
- The installer writes what it did to `zevs-install.log`.
- Report a problem in the issues of this repository. Never paste your `.env`, keys or passwords.

## Premium version

The Premium version adds four things. Premium is sold at https://zevs.app. It needs Zevs 1.1.0 or newer.

Video: [Zevs Premium](https://youtu.be/uo_24mQBm4w) (5 minutes 20 seconds).

| | Function | What it does |
|---|---|---|
| <img src="docs/img/autopilot.svg" width="40" alt=""> | **AutoPilot** | Searches for better versions of a strategy by itself. |
| <img src="docs/img/assistant.svg" width="40" alt=""> | **Assistant** | Builds and explains strategies from your words. |
| <img src="docs/img/kronos.svg" width="40" alt=""> | **Kronos AI-LAB** | Trains your own forecast models. |
| <img src="docs/img/mcp.svg" width="40" alt=""> | **MCP** | Lets an AI app work with your strategies and backtests. |

More at <https://zevs.app>.

## Licence

AGPL-3.0-only: see [COPYRIGHT](COPYRIGHT) and [LICENSE](LICENSE). Third-party parts keep their own licences: see
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md). Security: [SECURITY.md](SECURITY.md). Contributing:
[CONTRIBUTING.md](CONTRIBUTING.md). Information for AI tools and developers: [AGENTS.md](AGENTS.md).

The setup file for Windows is made with [Inno Setup](https://jrsoftware.org/isinfo.php) by Jordan Russell and
Martijn Laan.
