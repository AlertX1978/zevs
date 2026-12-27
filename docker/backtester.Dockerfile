# Backtest sandbox on top of the locally built NautilusTrader v2 image. Runs with no network,
# no secrets, a read-only root, no capabilities and resource limits (see docker-compose.yml).
FROM zevs-free-nautilus:dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/srv

# 10001 = the worker's identity (owns /jobs); 10002 = the user every job runs as (it cannot read or
# write /jobs). docker-compose starts the container as root so the worker can switch (worker.py).
RUN groupadd --system --gid 10001 platform \
    && useradd --system --uid 10001 --gid platform --no-create-home --shell /usr/sbin/nologin platform \
    && groupadd --system --gid 10002 sandbox \
    && useradd --system --uid 10002 --gid sandbox --no-create-home --shell /usr/sbin/nologin sandbox \
    && mkdir -p /jobs /catalog \
    && chown 10001:10001 /jobs /catalog \
    && chmod 0750 /jobs

COPY platform/worker/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt

WORKDIR /srv
COPY platform/worker/ /srv/platform_worker/

# Licences travel with the image; the labels say where its source is.
COPY LICENSE COPYRIGHT THIRD-PARTY-NOTICES.md /usr/share/licenses/zevs/
# dYdX's newer permissive text for dydx-proto, beside the older text the crate itself carries.
COPY LICENSES/dydx-proto-permissive.txt /usr/local/share/licenses/nautilus_trader/crates/dydx-proto-0.4.0/LICENSE-2025-11-20
ARG ZEVS_VERSION=unknown
LABEL org.opencontainers.image.source="https://github.com/alertx1978/zevs" \
      org.opencontainers.image.version="${ZEVS_VERSION}" \
      org.opencontainers.image.licenses="AGPL-3.0-only AND LGPL-3.0-only"

USER 10001:10001

CMD ["python", "-u", "-m", "platform_worker.worker"]
