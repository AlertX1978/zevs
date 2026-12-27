# Read-only web dashboard for the NautilusTrader node (FastAPI + static SPA).
# Build context is the repository root (see docker-compose.yml); only dashboard/ is sent
# (docker/dashboard.Dockerfile.dockerignore), never .env.
#
# Base image pinned by digest exactly like nautilus_trader/.docker/nautilus_trader.dockerfile
# (python:3.13-slim as of 2026-08-23).
FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN groupadd --system --gid 10001 dashboard \
    && useradd --system --uid 10001 --gid dashboard --no-create-home --shell /usr/sbin/nologin dashboard

WORKDIR /srv

COPY dashboard/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY dashboard/ /srv/dashboard/

# Licences travel with the image; the labels say where its source is.
COPY LICENSE COPYRIGHT THIRD-PARTY-NOTICES.md /usr/share/licenses/zevs/
ARG ZEVS_VERSION=unknown
LABEL org.opencontainers.image.source="https://github.com/alertx1978/zevs" \
      org.opencontainers.image.version="${ZEVS_VERSION}" \
      org.opencontainers.image.licenses="AGPL-3.0-only AND Apache-2.0"

USER 10001:10001
EXPOSE 8080

# Health is checked by docker-compose.yml (GET /healthz).
CMD ["python", "-m", "uvicorn", "--factory", "dashboard.app:build", \
     "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--ws-max-size", "65536"]
