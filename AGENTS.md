# AGENTS.md

Information for AI tools and developers who work in this repository. Users of Zevs read [README.md](README.md).

## What the parts are

| Path | What it is |
|---|---|
| `node/` | The trading node: runs the strategies on the NautilusTrader engine. |
| `platform/api/` | The web API (FastAPI) and the strategy compiler. |
| `platform/worker/` | The backtest runner. |
| `platform/forecaster/` | The Kronos forecast service. |
| `platform/web/` | The web page (Next.js, TypeScript) and its browser tests. |
| `platform/golden/` | Reference strategies and their expected results. |
| `dashboard/` | The Monitor service. |
| `docker/`, `docker-compose.yml` | The images and the services. |
| `install.*`, `start.*`, `uninstall.*` | The installers for Windows, Linux and macOS. |
| `platform/setup-inno/` | The setup file for Windows (Inno Setup); `tools/build_setup_inno.py` builds it. |
| `tools/` | Publishing of images, source archive and release file. |
| `tests/` | Tests of the installers, the release tools and the repository as a whole. |

## How to run the tests

Run every command from the repository root. The image names are those of `docker-compose.yml`; build the images
first with `docker compose --profile build build node-base` and `docker compose --profile forecast build`.
Tests run without network access to Bybit.

Repository and installers (the installer tests use stand-ins, not your Docker):

```sh
python -m unittest discover -s tests -t .
```

The shell installer tests are slow under Git Bash on Windows. Run them in a Linux container instead (dash, a normal
user, under a minute):

```sh
docker run --rm --network none -v "$PWD:/repo:ro" --entrypoint sh ghcr.io/alertx1978/zevs-api:1.0.0 \
  -c 'mkdir -p /tmp/r && cp -r /repo/. /tmp/r && cd /tmp/r && python -m unittest tests.test_install.TestShellInstaller'
```

Node:

```sh
docker run --rm --network none --user 0 -v "$PWD/node:/app:ro" -v "$PWD:/repo:ro" -w /app \
  -e GOLDEN_DIR=/repo/platform/golden --entrypoint python ghcr.io/alertx1978/zevs-node:1.0.0 \
  -m unittest discover -s /app -t /app
```

API:

```sh
docker run --rm --network none --user 0 -v "$PWD:/repo:ro" -e PYTHONPATH=/tmp/s -e GOLDEN_DIR=/tmp/s/golden \
  --entrypoint sh ghcr.io/alertx1978/zevs-api:1.0.0 -c '
  mkdir -p /tmp/s /srv/web_e2e_fixtures &&
  cp -r /repo/platform/api /tmp/s/platform_api && cp -r /repo/platform/worker /tmp/s/platform_worker &&
  cp -r /repo/platform/premium/zevs_premium /tmp/s/zevs_premium &&
  cp -r /repo/platform/golden /tmp/s/golden && cp -r /repo/platform/web/e2e/fixtures/. /srv/web_e2e_fixtures/ &&
  cp /repo/node/manifest.py /tmp/s/platform_api/_node_manifest.py &&
  cp /repo/node/runtime_settings.py /tmp/s/platform_api/_node_runtime_settings.py &&
  cp /repo/node/secretstore.py /tmp/s/platform_api/_node_secretstore.py &&
  rm -rf /srv/platform_api /srv/platform_worker /srv/golden &&
  ln -s /tmp/s/platform_api /tmp/s/platform_worker /tmp/s/golden /srv/ &&
  ln -s /repo/node /srv/node &&
  cd /srv && python -m unittest discover -s platform_api/tests -t .'
```

Backtest runner:

```sh
docker run --rm --network none -v "$PWD/platform/worker:/srv/platform_worker:ro" \
  -v "$PWD/platform/golden:/srv/golden:ro" -v "$PWD/platform/web/src/lib/fixtures:/srv/web_fixtures:ro" -w /srv \
  --entrypoint python ghcr.io/alertx1978/zevs-backtester:1.0.0 -m unittest discover -s platform_worker/tests -t .
```

Monitor service:

```sh
docker run --rm --network none -v "$PWD:/repo:ro" --entrypoint sh ghcr.io/alertx1978/zevs-dashboard:1.0.0 -c '
  mkdir -p /tmp/s && cp -r /repo/dashboard /tmp/s/ && cd /tmp/s && python -m unittest discover -s dashboard -t .'
```

Forecaster (Python 3.13 with `platform/forecaster/requirements.txt` and `requirements-test.txt` installed):

```sh
cd platform && python -m pytest forecaster/tests
```

Web page:

```sh
cd platform/web && npm ci && npm run check
bash platform/web/e2e/run.sh
```

## What must never be done

- Never weaken a protection: real-money switch, limits, kill switch, password, sign-in, the address that is open to
  this computer only.
- Never commit keys, passwords, `.env` files or personal data.
- Never trade with real money in a test. Never give a test real keys or a route to Bybit.
- Never change what a test compares only to make it pass.
