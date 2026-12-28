# Kronos forecaster (Patch 5.2a): internal HTTP service, CPU-only, optional (compose profile `forecast`).
# Build context is the repository root; only platform/forecaster/ is sent
# (docker/forecaster.Dockerfile.dockerignore), never .env.
#
# Base image pinned by digest exactly like docker/dashboard.Dockerfile (python:3.13-slim).
# torch comes from the official PyTorch CPU wheel index (no CUDA libraries), exact version pinned.
# No weights are baked in: they live in the named volume `forecaster_models` and are fetched by the
# explicit one-shot step `docker compose --profile forecast run --rm forecaster-download`.
FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/srv:/srv/forecaster/vendor \
    FORECASTER_MODEL_DIR=/models \
    HF_HOME=/tmp/hf \
    HF_HUB_DISABLE_TELEMETRY=1 \
    OMP_NUM_THREADS=8 \
    MKL_NUM_THREADS=8

RUN groupadd --system --gid 10004 forecaster \
    && useradd --system --uid 10004 --gid forecaster --no-create-home --shell /usr/sbin/nologin forecaster \
    && mkdir /models && chown 10004:10004 /models

WORKDIR /srv

ARG TORCH_VERSION=2.12.1
COPY platform/forecaster/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt \
    && pip install --no-deps --index-url https://download.pytorch.org/whl/cpu "torch==${TORCH_VERSION}+cpu" \
    && rm /tmp/requirements.txt

COPY platform/forecaster/ /srv/forecaster/
COPY platform/premium/zevs_premium/ /srv/zevs_premium/

# Licences travel with the image; the labels say where its source is.
COPY LICENSE COPYRIGHT THIRD-PARTY-NOTICES.md /usr/share/licenses/zevs/
# Intel MKL is compiled into PyTorch; its licence wants this text to travel with it.
COPY LICENSES/Intel-Simplified-Software-License.txt /usr/share/licenses/intel-mkl/
ARG ZEVS_VERSION=unknown
ENV ZEVS_VERSION="${ZEVS_VERSION}"
LABEL org.opencontainers.image.source="https://github.com/alertx1978/zevs" \
      org.opencontainers.image.version="${ZEVS_VERSION}" \
      org.opencontainers.image.licenses="AGPL-3.0-only AND MIT"

USER 10004:10004
EXPOSE 8090

# Health is checked by docker-compose.yml (GET /healthz). Patch D61: a stop with a batch in flight cancels
# it after 5 seconds (the batch workers die with the service), inside the 10 seconds Docker waits.
CMD ["python", "-m", "uvicorn", "--factory", "forecaster.app:build_default", \
     "--host", "0.0.0.0", "--port", "8090", "--no-access-log", \
     "--timeout-graceful-shutdown", "5"]
