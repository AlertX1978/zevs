# The NautilusTrader base image (zevs-free-nautilus:dev): the engine under the trading node, the API, the
# recorder and the backtest sandbox. It is compiled from the official source at ONE pinned commit, with no
# local changes. The first build compiles Rust and takes a long time; later builds come from the cache.
#
# Adapted from .docker/nautilus_trader.dockerfile of https://github.com/nautechsystems/nautilus_trader
# (LGPL-3.0-only, Nautech Systems Pty Ltd). The changes: the sources are fetched by this file at
# the pinned commit instead of being copied from a local clone, and the link settings below. Git verifies every object against that
# commit hash. To use another version of the engine, change NAUTILUS_COMMIT (or point NAUTILUS_REPO at
# your own fork) and rebuild.
FROM public.ecr.aws/docker/library/rust:1.99.1-slim-bookworm@sha256:86234e857a413004348b471d11a4ebe1aa92d2eae2b6b143cac68fd1ac3c48be AS rust-toolchain

FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a AS base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=off \
    PIP_DISABLE_PIP_VERSION_CHECK=on \
    PIP_DEFAULT_TIMEOUT=100 \
    PYO3_PYTHON="/usr/local/bin/python3" \
    PYSETUP_PATH="/opt/pysetup" \
    CARGO_HOME="/usr/local/cargo" \
    RUSTUP_HOME="/usr/local/rustup" \
    CC="clang"
ENV PATH="/root/.local/bin:/usr/local/cargo/bin:$PATH"
WORKDIR $PYSETUP_PATH

FROM base AS builder

RUN apt-get update && \
    apt-get install -y curl clang lld git make pkg-config capnproto libcapnp-dev patchelf && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

COPY --from=rust-toolchain /usr/local/cargo /usr/local/cargo
COPY --from=rust-toolchain /usr/local/rustup /usr/local/rustup

COPY --from=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff \
  /uv /uvx /root/.local/bin/

ARG NAUTILUS_REPO=https://github.com/nautechsystems/nautilus_trader.git
ARG NAUTILUS_COMMIT=478b316b051ee04a21ab132f2007acfe744d6c5d
RUN git init -q . \
    && git remote add origin "$NAUTILUS_REPO" \
    && git fetch -q --depth 1 origin "$NAUTILUS_COMMIT" \
    && git -c advice.detachedHead=false checkout -q FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "$NAUTILUS_COMMIT"

RUN cd python && uv sync --frozen --no-install-package nautilus-trader

ARG CARGO_BUILD_JOBS=4
# The source's release profile links everything in one piece ("fat" LTO), which needs more than 13 GB of memory in
# one process. "thin" LTO builds the same code with far less memory and time, so that it works on an ordinary
# computer. Pass "fat" and 1 to build exactly as the upstream project does.
ARG CARGO_PROFILE_RELEASE_LTO=thin
ARG CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
RUN cd python && uv run --no-sync maturin build --locked --release --out ../dist
RUN uv pip install --system dist/*.whl
# The licence texts of the Rust crates compiled into the engine, one folder each.
COPY crate_licenses.py /tmp/crate_licenses.py
RUN python3 /tmp/crate_licenses.py "$CARGO_HOME" /opt/crate-licenses
# The Rust standard library is linked into the engine too: its copyright and licence files travel with the crates'.
RUN doc="$(rustc --print sysroot)/share/doc/rust" \
    && mkdir -p /opt/crate-licenses/rust-standard-library \
    && cp -r "$doc"/COPYRIGHT*.html "$doc"/licenses /opt/crate-licenses/rust-standard-library/
RUN find /usr/local/lib/python3.13/site-packages -name "*.pyc" -exec rm -f {} \;

FROM base AS application

COPY --from=builder /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY --from=builder /usr/local/bin/ /usr/local/bin/
# the engine's licence travels with the image
COPY --from=builder /opt/pysetup/LICENSE /usr/local/share/licenses/nautilus_trader/LICENSE
COPY --from=builder /opt/crate-licenses /usr/local/share/licenses/nautilus_trader/crates/
