"""
Shared test helpers: a configured TestClient, a fake Redis.
"""

from __future__ import annotations

import json
import socket
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx

# loaded in the main thread: the engine's memory allocator breaks when the thread that loads it first ends
import nautilus_trader.persistence  # noqa: F401
from fastapi.testclient import TestClient

from platform_api import runtime_settings
from platform_api.config import Config
from platform_api.main import build

PASSWORD = "correct horse battery staple"
SECRET = "s" * 48
ORIGIN = {"Origin": "http://localhost"}
# master key of the encrypted key stores in tests (a valid 32-byte urlsafe-base64 key, not a real one)
SECRETS_KEY = "dGVzdC1tYXN0ZXIta2V5LXRlc3QtbWFzdGVyLWtleSE="

_real_connect = socket.socket.connect


def setUpModule() -> None:  # noqa: N802 - unittest hook, imported by the test modules that want it
    """
    A test that would need the network fails loudly: only loopback / unix sockets may be connected.
    """

    def guarded(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else None
        if host is not None and host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"test tried to reach the network: {address!r}")
        return _real_connect(self, address)

    patcher = mock.patch.object(socket.socket, "connect", guarded)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class FakeRedis:
    """
    The tiny subset of redis.asyncio used by the API.
    """

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.stream_lengths: dict[str, int] = {}
        self.stream_entries: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.sets: dict[str, list[str]] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def aclose(self) -> None:
        return None

    async def smembers(self, key: str) -> set[str]:
        return set(self.sets.get(key, ()))

    async def xlen(self, key: str) -> int:
        return self.stream_lengths.get(key, 0)

    async def xrevrange(self, key: str, count: int = 1) -> list[tuple[str, dict[str, str]]]:
        return list(reversed(self.stream_entries.get(key, [])))[:count]

    async def scan_iter(self, match: str = "*", count: int = 100):  # type: ignore[no-untyped-def]
        prefix = match.rstrip("*")
        for key in list(self.stream_lengths):
            if key.startswith(prefix):
                yield key


class Env:
    """
    A temp directory layout plus a client logged in with a CSRF token.
    """

    def __init__(
        self,
        *,
        redis: FakeRedis | None = None,
        secrets: bool = True,
        init_settings: bool = True,
        exchange_transport: httpx.AsyncBaseTransport | None = None,
        public_transport: httpx.AsyncBaseTransport | None = None,
        update_transport: httpx.AsyncBaseTransport | None = None,
        instrument_sync: bool = False,
        engine: str = "single",
        forecaster_url: str = "",
        forecaster_token: str = "",
        mainnet: bool = False,
        mainnet_environment: str = "mainnet",
    ) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.config = Config(
            password=PASSWORD,
            secret_key=SECRET,
            data_dir=root / "data",
            jobs_dir=root / "jobs",
            catalog_dir=root / "catalog",
            deploy_dir=root / "deployments",
            secrets_dir=root / "secrets",
            secrets_keys=(SECRETS_KEY,) if secrets else (),
            first_link_file=root / "first-link",
            instrument_sync=instrument_sync,
            deployment_engine=engine,
            forecaster_url=forecaster_url,
            forecaster_token=forecaster_token,
            # Patch D62a: a second node service (off by default: every older test is one-node)
            mainnet_deploy_dir=root / "deployments_mainnet" if mainnet else None,
            mainnet_environment=mainnet_environment,
        )
        self.redis = redis or FakeRedis()
        self.app = build(
            self.config,
            redis_client=self.redis,
            exchange_transport=exchange_transport,
            public_transport=public_transport,
            update_transport=update_transport,
        )
        self.client = TestClient(self.app, base_url="http://localhost")
        self.client.__enter__()
        if init_settings:  # tests start from a chosen mode (demo); migration tests opt out
            self.app.state.platform.settings.initialize("demo", reason="test")
        self.csrf = ""

    def login(self) -> None:
        r = self.client.post("/api/auth/login", json={"password": PASSWORD}, headers=ORIGIN)
        assert r.status_code == 200, r.text
        self.csrf = r.json()["csrf_token"]

    @property
    def mh(self) -> dict[str, str]:
        """
        Headers for mutating requests.
        """
        return {**ORIGIN, "X-CSRF-Token": self.csrf}

    def close(self) -> None:
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def settings_doc(self) -> dict[str, Any]:
        loaded = runtime_settings.read_settings(self.config.deploy_dir)
        assert loaded is not None
        return loaded[0]

    def set_mode(self, mode: str) -> None:
        """
        Put the platform settings into `mode` directly (no API call, no deployment handling).
        """
        doc = self.settings_doc()
        doc["mode"] = mode
        runtime_settings.write_settings(self.config.deploy_dir, doc)

    def report_positions(self, positions: list[dict[str, Any]] | None, **status: Any) -> None:
        """
        Publish a node status whose reporter account lists `positions` (None: not reported).
        """
        account = None
        if positions is not None:
            account = {
                "paper": status.get("paper", False),
                "positions": positions,
                "positions_known": True,
                "balances": [],
                "updated_at": time.time(),
            }
        self.publish_node_status(account=account, **status)

    def put_keys(self, environment: str, **overrides: Any):
        body = {
            "api_key": "TESTKEYxxxxxxxx",
            "api_secret": "TESTSECRETyyyyyyyyyyyyyyyy",
            "password": PASSWORD,
            **overrides,
        }
        return self.client.put(f"/api/settings/keys/{environment}", json=body, headers=self.mh)

    def publish_mainnet_status(self, **overrides: Any) -> None:
        """
        Patch D62a: publish the status of the second node (the mainnet node, always the multi engine).
        """
        status = {
            "ts": time.time(),
            "environment": self.config.mainnet_environment,
            "key_pairs": {"demo": False, "testnet": False, "mainnet": False},
            "mainnet_confirm_set": False,
            "record_bars": {"enabled": False},
            "engine": "multi",
            "paper": False,
            "capabilities": ["order_limits"],  # Patch D63: a node with its own size check
            **overrides,
        }
        self.redis.values[self.config.mainnet_node_status_key] = json.dumps(status)

    def publish_node_status(self, **overrides: Any) -> None:
        status = {
            "ts": time.time(),
            "environment": "demo",
            "key_pairs": {"demo": False, "testnet": False, "mainnet": False},
            "mainnet_confirm_set": False,
            "record_bars": {"enabled": False},
            "engine": self.config.deployment_engine,
            **overrides,
        }
        self.redis.values[self.config.node_status_key] = json.dumps(status)


def logged_in_env(**kw: Any) -> Env:
    env = Env(**kw)
    env.login()
    return env
