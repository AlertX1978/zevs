# platform-web: Next.js static export served by unprivileged nginx (no Node at runtime).
# Build context: the repository root (docker/platform-web.Dockerfile.dockerignore). Pinned by digest.
#
# Stage 1 runs the full quality gate (lint + typecheck + unit tests) and the static export, then derives the
# Content-Security-Policy script hashes from the exported HTML (scripts/csp-hashes.mjs).

FROM node:24.22.2-alpine@sha256:8a32c8cf649a49915a66e81e7a609223c708d0adabf288ee3f4077d765542f85 AS build
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1 \
    CI=true
COPY platform/web/package.json platform/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY platform/web/ .
RUN npm run lint && npm run typecheck && npm test && npm run build
# The licence texts of the packages in the page.
RUN node scripts/third-party.mjs

# The GPL and LGPL texts for the Alpine programs of the web server image (it brings none), from the Debian image
# that the other services are built on.
FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a AS licences

FROM nginxinc/nginx-unprivileged:1.30.6-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03
COPY platform/web/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY platform/web/nginx/start.sh /usr/local/bin/zevs-start.sh
COPY --from=build /app/csp.conf /etc/nginx/csp.conf
COPY --from=build /app/out /usr/share/nginx/html
COPY --from=build /app/web-third-party.txt /usr/share/licenses/zevs/
COPY --from=licences /usr/share/common-licenses/GPL-2 /usr/share/common-licenses/GPL-3 /usr/share/common-licenses/LGPL-2.1 /usr/share/common-licenses/LGPL-3 /usr/share/licenses/common/
# Licences travel with the image; the labels say where its source is.
COPY LICENSE COPYRIGHT THIRD-PARTY-NOTICES.md /usr/share/licenses/zevs/
ARG ZEVS_VERSION=unknown
ENV ZEVS_VERSION="${ZEVS_VERSION}"
LABEL org.opencontainers.image.source="https://github.com/alertx1978/zevs" \
      org.opencontainers.image.version="${ZEVS_VERSION}" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
EXPOSE 8080
# (USER nginx / uid 101 is the base image's default)
CMD ["sh", "/usr/local/bin/zevs-start.sh"]
HEALTHCHECK --interval=15s --timeout=4s --retries=3 --start-period=5s \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
