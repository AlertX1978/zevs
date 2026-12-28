# platform-api and recorder: FastAPI backend + catalog writer on top of the NautilusTrader engine image
# (needed to validate/compile strategies and to write the Parquet catalog). Build context is the repository
# root (see docker-compose.yml); the allowlist in docker/platform-api.Dockerfile.dockerignore keeps .env and
# everything else out.
#
# Base: the image of the `node-base` service (see docker-compose.yml).
FROM zevs-free-nautilus:dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/srv

RUN groupadd --system --gid 10001 platform \
    && useradd --system --uid 10001 --gid platform --no-create-home --shell /usr/sbin/nologin platform \
    && mkdir -p /data /jobs /catalog /deployments /deployments_mainnet /secrets \
    && chown 10001:10001 /data /jobs /catalog /deployments /deployments_mainnet /secrets \
    && chmod 0700 /secrets

COPY platform/api/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY platform/api/requirements-qr.txt /tmp/requirements-qr.txt
RUN pip install --require-hashes --no-deps -r /tmp/requirements-qr.txt && rm /tmp/requirements-qr.txt

WORKDIR /srv
COPY platform/api/ /srv/platform_api/
# The API shares a few modules of the worker package. It never runs user strategy code itself.
COPY platform/worker/ /srv/platform_worker/
# The launcher, the licence service and what they check with; never part of a package
COPY platform/premium/zevs_premium/ /srv/zevs_premium/
# One implementation of each module shared with the node: deployment manifest, runtime settings
# (mode, paper account) and the encrypted key store (see platform_api/_shared.py).
COPY node/manifest.py /srv/platform_api/_node_manifest.py
COPY node/runtime_settings.py /srv/platform_api/_node_runtime_settings.py
COPY node/secretstore.py /srv/platform_api/_node_secretstore.py

# Licences travel with the image; the labels say where its source is.
COPY LICENSE COPYRIGHT THIRD-PARTY-NOTICES.md /usr/share/licenses/zevs/
# dYdX's newer permissive text for dydx-proto, beside the older text the crate itself carries.
COPY LICENSES/dydx-proto-permissive.txt /usr/local/share/licenses/nautilus_trader/crates/dydx-proto-0.4.0/LICENSE-2025-11-20
ARG ZEVS_VERSION=unknown
ENV ZEVS_VERSION="${ZEVS_VERSION}"
LABEL org.opencontainers.image.source="https://github.com/alertx1978/zevs" \
      org.opencontainers.image.version="${ZEVS_VERSION}" \
      org.opencontainers.image.licenses="AGPL-3.0-only AND LGPL-3.0-only"

USER 10001:10001
EXPOSE 8000

CMD ["python", "-m", "uvicorn", "--factory", "platform_api.main:build", \
     "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--proxy-headers"]
