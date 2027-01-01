# Third-party notices

Zevs itself is licensed AGPL-3.0-only (see `COPYRIGHT` and `LICENSE`). It is built on other people's work, and each
part below keeps its own licence.

## NautilusTrader

The trading engine, by Nautech Systems Pty Ltd. Licence: GNU Lesser General Public License, version 3
(LGPL-3.0-only, as the engine's own `Cargo.toml` and `pyproject.toml` state).
Source: <https://github.com/nautechsystems/nautilus_trader>, commit `478b316b051ee04a21ab132f2007acfe744d6c5d`
(version 2.0.0rc9), used without changes. It is not copied into this repository: the first build fetches that commit
and compiles it (`docker/nautilus/Dockerfile`, which follows the build file of the same project and is under the LGPL like it).
The licence texts are in `LICENSES/LGPL-3.0.txt` and `LICENSES/GPL-3.0.txt`, and in the built image.

## Kronos

The forecasting model, by ShiYu. Licence: MIT, see `platform/forecaster/vendor/KRONOS_LICENSE`.
Source: <https://github.com/shiyu-coder/Kronos>, commit `67b630e67f6a18c9e9be918d9b4337c960db1e9a`; the `model`
package is in `platform/forecaster/vendor/`. The model weights are not in this repository: they are downloaded from
Hugging Face (`NeoQuasar/Kronos-small`, `NeoQuasar/Kronos-Tokenizer-base`) at install time, checked by hash.

## Lightweight Charts

Charts by TradingView, Inc. Licence: Apache 2.0. <https://github.com/tradingview/lightweight-charts>

TradingView Lightweight Charts(TM). Copyright (c) 2023 TradingView, Inc. <https://www.tradingview.com/>

## Pictures of the README

`docs/img/banner.png` shows pictures of this project's video and logo; the machine in it was made with AI for this
project. Its lettering is drawn with the fonts Bricolage Grotesque and Hanken Grotesk (SIL Open Font License 1.1); no
font file is in it.

`docs/img/kronos-film.png` shows four scenes of this project's Kronos film; the film and its pictures were made with AI
for this project. Its lettering, that of the scenes included, is drawn with the fonts Bricolage Grotesque, Hanken
Grotesk and IBM Plex Mono (SIL Open Font License 1.1); no font file is in it.

`docs/img/tutorial.png` shows this project's own screen and logo; no machine made with AI is in it. Its lettering,
that of the screen included, is drawn with the fonts Bricolage Grotesque, Hanken Grotesk and IBM Plex Mono (SIL Open
Font License 1.1); no font file is in it.

## In the ready-made images

The images `ghcr.io/alertx1978/zevs-*` hold this project and the parts below, all unchanged. Each image carries this
file and `LICENSE` in `/usr/share/licenses/zevs/`; the source of the project is
<https://github.com/alertx1978/zevs> at the tag or commit of the version in the image's label.

**Trading engine (LGPL-3.0-only)**, in the API, node and backtester images. Source: the commit named above; its licence is
in `/usr/local/share/licenses/nautilus_trader/LICENSE`, the GPL-3.0 text it refers to in
`/usr/share/common-licenses/GPL-3`. You can replace the engine: build the images yourself with
`docker/nautilus/Dockerfile`, pointing `NAUTILUS_REPO` and `NAUTILUS_COMMIT` at your own version.

**Rust libraries compiled into the engine** (same images). The full list with versions and licences is in the image at
`/usr/local/lib/python3.13/site-packages/nautilus_trader-2.0.0rc9.dist-info/sboms/nautilus-pyo3.cyclonedx.json`, their
licence texts in `/usr/local/share/licenses/nautilus_trader/crates/`, one folder per library (for a library that ships
no text, the standard text of its licence). The Rust standard library is linked in too; its copyright and licence
files are in `crates/rust-standard-library/`. Two of the crates ask for more than a text:

- Under the Mozilla Public License 2.0, unchanged, source at crates.io:
  `hypersync-client` 2.0.0 (<https://crates.io/crates/hypersync-client/2.0.0>),
  `hypersync-format` 0.7.1 (<https://crates.io/crates/hypersync-format/0.7.1>),
  `hypersync-net-types` 0.12.3 (<https://crates.io/crates/hypersync-net-types/0.12.3>),
  `hypersync-schema` 0.5.0 (<https://crates.io/crates/hypersync-schema/0.5.0>),
  `fastrlp` 0.3.1 (<https://crates.io/crates/fastrlp/0.3.1>) and 0.4.0 (<https://crates.io/crates/fastrlp/0.4.0>).
- `dydx-proto` 0.4.0 (<https://crates.io/crates/dydx-proto/0.4.0>) is under a licence of dYdX Trading Inc. of its own:
  the GNU Affero General Public License, on condition that applicable law and dYdX's terms of use for version 4 are
  obeyed. Its text is in the folder `crates/dydx-proto-0.4.0/`. On 2025-11-20 dYdX replaced the text for this
  library, under the same version number, with a short permissive licence that keeps the conditions about applicable
  law and the terms of use:
  <https://github.com/dydxprotocol/v4-chain/commit/39f5bd8194782aec70b88f1ed3b242a303433a15> (folder `v4-proto-rs`).
  That text is in [LICENSES/dydx-proto-permissive.txt](LICENSES/dydx-proto-permissive.txt), and in the api, node and
  backtester images as `crates/dydx-proto-0.4.0/LICENSE-2025-11-20` under `/usr/local/share/licenses/nautilus_trader/`.
  Both matter to whoever uses the engine's dYdX connection; Zevs does not. Its source is in the source archive.

**Sources of the GPL and LGPL parts.** Before the images of a version are published, `zevs-sources-<version>.tar` is
published on <https://github.com/alertx1978/zevs/releases>, in the pre-release `sources-<version>`: the exact source packages of the GPL and LGPL parts of
all images (Debian, Alpine with their build recipes and patches, Python) and the engine's source at the commit above.
`MANIFEST.txt` in it lists each file, its checksum and where it came from.

**Debian GNU/Linux 13** (the base of all images but the web page; `python:3.13-slim@sha256:ffb752e1...`). It contains
programs under the GPL, LGPL and other licences. The licence of each package is in `/usr/share/doc/<package>/copyright`,
the list with exact versions is shown by `dpkg -l`, and the sources are at <https://sources.debian.org> and, for every
past version, <https://snapshot.debian.org>.

**Alpine Linux 3.24 and nginx 1.30.6** (the web page; `nginxinc/nginx-unprivileged:1.30.6-alpine@sha256:f5116ed4...`).
It contains programs under the GPL and LGPL, among them BusyBox, apk-tools and scanelf (GPL-2.0). `apk list -I` shows
each package, its version and licence; the build recipes, which name the source of each, are in the `3.24-stable` branch
of <https://gitlab.alpinelinux.org/alpine/aports>, the source files at <https://distfiles.alpinelinux.org>. The licence
texts are in `/usr/share/licenses/common/`.

**Python packages** (in `/usr/local/lib/python3.13/site-packages`, each with its own licence file): the list under
"API, Monitor service and forecaster" below and their dependencies. Under copyleft licences besides the engine:
certifi (MPL-2.0, <https://github.com/certifi/python-certifi>) and tqdm (MPL-2.0 and MIT,
<https://github.com/tqdm/tqdm>); the exact versions are in the `requirements.txt` files and on <https://pypi.org>.

**Libraries bundled inside Python packages.** NumPy (backtester and forecaster images) carries `libgfortran`
(GPL-3.0 with the GCC Runtime Library Exception) and `libquadmath` (LGPL-2.1 or later) in `numpy.libs`, and
OpenBLAS (BSD 3-Clause). PyTorch (forecaster image) carries `libgomp` (GPL-3.0 with the GCC Runtime Library
Exception) in `torch/lib`. The source of the nearest official GCC release is in the source archive.

**Intel Math Kernel Library.** PyTorch's build for processors (in the forecaster image) has parts of Intel's oneAPI
Math Kernel Library compiled into it. They are not open source: they are under the Intel Simplified Software License,
<https://www.intel.com/content/www/us/en/developer/articles/tool/onemkl-license-faq.html>, which allows passing
them on unchanged. Copyright (C) 2025 Intel Corporation. The licence text is in
[LICENSES/Intel-Simplified-Software-License.txt](LICENSES/Intel-Simplified-Software-License.txt) and in the forecaster
image at `/usr/share/licenses/intel-mkl/`.

**Web page packages**: their licence texts are in `/usr/share/licenses/zevs/web-third-party.txt` of the web image.

**Not in any image:** the Kronos model weights (downloaded at install time) and Redis (Docker downloads its own
publisher's image).

## Web page

| Package | Licence |
|---|---|
| Next.js | MIT |
| React, React DOM, and React's server-components client (`react-server-dom-webpack`, shipped inside Next.js) | MIT |
| core-js 3.38.1 (shipped inside Next.js), Copyright (c) 2014-2024 Denis Pushkarev | MIT |
| whatwg-fetch (shipped inside Next.js), Copyright (c) 2014-2023 GitHub, Inc. | MIT |
| React Flow (`@xyflow/react`) | MIT |
| React-Grid-Layout | MIT |
| Bricolage Grotesque, Hanken Grotesk, IBM Plex Mono fonts (via Fontsource) | SIL Open Font License 1.1 |

## API, Monitor service and forecaster

| Package | Licence |
|---|---|
| FastAPI | MIT |
| Starlette, Uvicorn, HTTPX | BSD 3-Clause |
| Pydantic | MIT |
| cryptography | Apache 2.0 or BSD 3-Clause |
| redis-py | MIT |
| websockets | BSD 3-Clause |
| segno (QR picture of two-step sign-in) | BSD 3-Clause |
| PyTorch (CPU) | BSD 3-Clause |
| NumPy, pandas | BSD 3-Clause |
| einops | MIT |
| huggingface_hub, safetensors | Apache 2.0 |

## Services used as published images

Redis (<https://redis.io>, offered under AGPL 3.0 among other licences), Python, Node.js and nginx base images.

The full lists with exact versions are in `platform/web/package-lock.json` and the `requirements.txt` files.
