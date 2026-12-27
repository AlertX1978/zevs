#!/usr/bin/env bash
# Builds nothing: it tests the static export inside the already built platform-web image.
#   docker compose build platform-web   (from the repository root)  ->  bash platform/web/e2e/run.sh
set -euo pipefail
cd "$(dirname "$0")"
IMAGE="${WEB_IMAGE:-ghcr.io/alertx1978/zevs-web:1.0.0}"
PW_IMAGE="mcr.microsoft.com/playwright:v1.64.1-noble" # keep in sync with @playwright/test in package.json

rm -rf .out
cid="$(docker create "$IMAGE")"
trap 'docker rm -f "$cid" >/dev/null 2>&1 || true' EXIT
docker cp "$cid:/usr/share/nginx/html" .out

# node_modules lives in a named volume (nothing is installed on the host)
MSYS_NO_PATHCONV=1 docker run --rm --ipc=host \
  -v "$(pwd -W 2>/dev/null || pwd):/e2e" -v zevs_free_e2e_node_modules:/e2e/node_modules \
  -w /e2e "$PW_IMAGE" sh -c "npm ci --no-audit --no-fund && npx playwright test $*"
