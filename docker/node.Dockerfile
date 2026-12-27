# The trading node image: the engine image built from docker/nautilus (service `node-base`) plus the
# `cryptography` package, which the node needs to read the encrypted key store (platform_secrets volume),
# and the node's code.
FROM zevs-free-nautilus:dev

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY platform/api/node-requirements.txt /tmp/node-requirements.txt
RUN pip install -r /tmp/node-requirements.txt && rm /tmp/node-requirements.txt

# The node's code is part of the image: unpacking a new version changes nothing in a running node.
COPY node/ /app/

# Licences travel with the image; the labels say where its source is.
COPY LICENSE COPYRIGHT THIRD-PARTY-NOTICES.md /usr/share/licenses/zevs/
# dYdX's newer permissive text for dydx-proto, beside the older text the crate itself carries.
COPY LICENSES/dydx-proto-permissive.txt /usr/local/share/licenses/nautilus_trader/crates/dydx-proto-0.4.0/LICENSE-2025-11-20
ARG ZEVS_VERSION=unknown
LABEL org.opencontainers.image.source="https://github.com/alertx1978/zevs" \
      org.opencontainers.image.version="${ZEVS_VERSION}" \
      org.opencontainers.image.licenses="AGPL-3.0-only AND LGPL-3.0-only"
