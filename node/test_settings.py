"""
Host-side tests for `settings.py` (no Nautilus installation required).

Run from the `node/` directory with `python -m unittest -v test_settings`.

"""

from __future__ import annotations

import unittest

import settings
from settings import SettingsError


def load(**overrides: str) -> settings.Settings:
    return settings.load_settings(overrides)


class TestEnvironmentAndCredentials(unittest.TestCase):
    def test_defaults_are_demo_data_only(self) -> None:
        s = load()
        self.assertEqual(s.environment, "demo")
        self.assertIsNone(s.credentials)
        self.assertFalse(s.has_exec_client)
        self.assertEqual(s.credential_vars, ("BYBIT_DEMO_API_KEY", "BYBIT_DEMO_API_SECRET"))
        self.assertEqual(s.product_types, ("LINEAR",))
        self.assertEqual(s.instruments, ("BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"))
        self.assertEqual(s.cache_backend, "redis")
        self.assertEqual(s.trader_id, "TRADER-001")
        self.assertEqual(s.account_id, "BYBIT-001")

    def test_environment_is_case_insensitive(self) -> None:
        self.assertEqual(load(BYBIT_ENVIRONMENT="TestNet").environment, "testnet")
        self.assertEqual(load(BYBIT_ENVIRONMENT=" DEMO ").environment, "demo")
        self.assertEqual(load(BYBIT_ENVIRONMENT="").environment, "demo")

    def test_unknown_environment_rejected(self) -> None:
        with self.assertRaises(SettingsError):
            load(BYBIT_ENVIRONMENT="prod")

    def test_each_environment_selects_its_own_key_pair(self) -> None:
        env = {
            "BYBIT_DEMO_API_KEY": "demo-key-0000000",
            "BYBIT_DEMO_API_SECRET": "demo-secret",
            "BYBIT_TESTNET_API_KEY": "test-key-0000000",
            "BYBIT_TESTNET_API_SECRET": "test-secret",
            "BYBIT_API_KEY": "main-key-0000000",
            "BYBIT_API_SECRET": "main-secret",
            "BYBIT_MAINNET_CONFIRM": settings.MAINNET_CONFIRMATION,
        }
        for name, expected in (
            ("demo", "demo-key-0000000"),
            ("testnet", "test-key-0000000"),
            ("mainnet", "main-key-0000000"),
        ):
            s = settings.load_settings({**env, "BYBIT_ENVIRONMENT": name})
            self.assertIsNotNone(s.credentials)
            assert s.credentials is not None
            self.assertEqual(s.credentials.api_key, expected)
            self.assertTrue(s.has_exec_client)

    def test_blank_keys_are_missing(self) -> None:
        s = load(BYBIT_DEMO_API_KEY="  ", BYBIT_DEMO_API_SECRET="")
        self.assertIsNone(s.credentials)

    def test_other_environment_keys_are_ignored(self) -> None:
        s = load(
            BYBIT_ENVIRONMENT="demo",
            BYBIT_API_KEY="main-key-0000000",
            BYBIT_API_SECRET="main-secret",
        )
        self.assertIsNone(s.credentials)

    def test_half_pair_is_an_error(self) -> None:
        with self.assertRaises(SettingsError) as ctx:
            load(BYBIT_DEMO_API_KEY="only-a-key-00000")
        self.assertIn("BYBIT_DEMO_API_SECRET", str(ctx.exception))

    def test_credentials_repr_and_describe_never_leak(self) -> None:
        creds = settings.Credentials(api_key="ABCDEFGHIJKLMNOP", api_secret="s3cr3t-value-xyz")
        self.assertNotIn("ABCDEFGH", repr(creds))
        self.assertNotIn("s3cr3t", repr(creds))
        self.assertNotIn("s3cr3t", creds.describe())
        self.assertNotIn("ABCDEFGHIJKL", creds.describe())
        self.assertIn("MNOP", creds.describe())

    def test_mask_secret(self) -> None:
        self.assertEqual(settings.mask_secret("short"), "****")
        self.assertEqual(settings.mask_secret("0123456789abcdef"), "****cdef")


class TestMainnetGate(unittest.TestCase):
    keys = {"BYBIT_API_KEY": "main-key-0000000", "BYBIT_API_SECRET": "main-secret"}

    def test_mainnet_with_keys_requires_confirmation(self) -> None:
        with self.assertRaises(SettingsError) as ctx:
            load(BYBIT_ENVIRONMENT="mainnet", **self.keys)
        self.assertIn("BYBIT_MAINNET_CONFIRM", str(ctx.exception))

    def test_wrong_confirmation_rejected(self) -> None:
        with self.assertRaises(SettingsError):
            load(BYBIT_ENVIRONMENT="mainnet", BYBIT_MAINNET_CONFIRM="yes", **self.keys)

    def test_mainnet_with_confirmation_ok(self) -> None:
        s = load(
            BYBIT_ENVIRONMENT="mainnet",
            BYBIT_MAINNET_CONFIRM=settings.MAINNET_CONFIRMATION,
            **self.keys,
        )
        self.assertTrue(s.is_mainnet)
        self.assertTrue(s.has_exec_client)

    def test_mainnet_data_only_needs_no_confirmation(self) -> None:
        s = load(BYBIT_ENVIRONMENT="mainnet")
        self.assertTrue(s.is_mainnet)
        self.assertFalse(s.has_exec_client)

    def test_confirmation_does_not_apply_to_other_environments(self) -> None:
        s = load(
            BYBIT_ENVIRONMENT="demo",
            BYBIT_MAINNET_CONFIRM=settings.MAINNET_CONFIRMATION,
        )
        self.assertFalse(s.has_exec_client)


class TestProductsAndInstruments(unittest.TestCase):
    def test_product_types_parse_and_dedupe(self) -> None:
        self.assertEqual(
            settings.parse_product_types("linear, SPOT,linear"),
            ("LINEAR", "SPOT"),
        )
        self.assertEqual(settings.parse_product_types(None), ("LINEAR",))
        self.assertEqual(settings.parse_product_types(" , "), ("LINEAR",))

    def test_unknown_product_type_rejected(self) -> None:
        with self.assertRaises(SettingsError):
            settings.parse_product_types("LINEAR,FUTURES")

    def test_instrument_suffix_is_appended(self) -> None:
        self.assertEqual(
            settings.parse_instruments("BTCUSDT-LINEAR, ETHUSDT-LINEAR.BYBIT", ("LINEAR",)),
            ("BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT"),
        )

    def test_instruments_are_deduplicated(self) -> None:
        self.assertEqual(
            settings.parse_instruments("BTCUSDT-LINEAR,BTCUSDT-LINEAR.BYBIT", ("LINEAR",)),
            ("BTCUSDT-LINEAR.BYBIT",),
        )

    def test_instrument_product_must_be_enabled(self) -> None:
        with self.assertRaises(SettingsError) as ctx:
            settings.parse_instruments("BTCUSDT-SPOT.BYBIT", ("LINEAR",))
        self.assertIn("BYBIT_PRODUCT_TYPES", str(ctx.exception))

    def test_multi_product(self) -> None:
        self.assertEqual(
            settings.parse_instruments(
                "ETHUSDT-SPOT,BTCUSD-INVERSE",
                ("SPOT", "INVERSE"),
            ),
            ("ETHUSDT-SPOT.BYBIT", "BTCUSD-INVERSE.BYBIT"),
        )

    def test_option_symbols_with_hyphens(self) -> None:
        instrument_id, product = settings.normalize_instrument_id("BTC-27MAR26-70000-P-USDT-OPTION")
        self.assertEqual(instrument_id, "BTC-27MAR26-70000-P-USDT-OPTION.BYBIT")
        self.assertEqual(product, "OPTION")

    def test_option_symbols_with_decimal_strike(self) -> None:
        self.assertEqual(
            settings.normalize_instrument_id("XRP-27JUN25-2.5-C-OPTION"),
            ("XRP-27JUN25-2.5-C-OPTION.BYBIT", "OPTION"),
        )
        self.assertEqual(
            settings.normalize_instrument_id("XRP-27JUN25-2.5-C-OPTION.BYBIT"),
            ("XRP-27JUN25-2.5-C-OPTION.BYBIT", "OPTION"),
        )
        self.assertEqual(
            settings.normalize_instrument_id("XRP-27JUN25-2.5-C-OPTION.bybit")[0],
            "XRP-27JUN25-2.5-C-OPTION.BYBIT",
        )

    def test_invalid_instruments_rejected(self) -> None:
        for bad in ("BTCUSDT", "BTCUSDT-FOO", "-LINEAR", "BTCUSDT-LINEAR.BINANCE"):
            with self.subTest(bad=bad), self.assertRaises(SettingsError):
                settings.normalize_instrument_id(bad)

    def test_default_instruments_fail_clearly_for_spot_only(self) -> None:
        with self.assertRaises(SettingsError):
            load(BYBIT_PRODUCT_TYPES="SPOT")

    def test_instrument_product(self) -> None:
        self.assertEqual(settings.instrument_product("BTCUSDT-LINEAR.BYBIT"), "LINEAR")


class TestOtherSettings(unittest.TestCase):
    def test_cache_backend_choices(self) -> None:
        self.assertEqual(load(CACHE_BACKEND="Redis").cache_backend, "redis")
        self.assertEqual(load(CACHE_BACKEND="NONE").cache_backend, "none")
        with self.assertRaises(SettingsError):
            load(CACHE_BACKEND="sqlite")

    def test_cache_backend_postgres_was_removed(self) -> None:
        for value in ("postgres", "Postgres", " POSTGRES "):
            with self.subTest(value=value), self.assertRaises(SettingsError) as ctx:
                load(CACHE_BACKEND=value)
            self.assertIn("postgres backend was removed from this deployment", str(ctx.exception))

    def test_log_level(self) -> None:
        self.assertEqual(load().log_level, "INFO")
        self.assertEqual(load(LOG_LEVEL="debug").log_level, "DEBUG")
        self.assertEqual(load(LOG_LEVEL="warn").log_level, "WARNING")
        with self.assertRaises(SettingsError):
            load(LOG_LEVEL="LOUD")

    def test_booleans(self) -> None:
        self.assertTrue(load().log_market_data)
        self.assertFalse(load(LOG_MARKET_DATA="false").log_market_data)
        self.assertFalse(load(LOG_MARKET_DATA="0").log_market_data)
        self.assertTrue(load(LOG_MARKET_DATA="Yes").log_market_data)
        with self.assertRaises(SettingsError):
            load(LOG_MARKET_DATA="maybe")

    def test_identifiers(self) -> None:
        self.assertEqual(load(TRADER_ID="BOT-007").trader_id, "BOT-007")
        for bad in ("BOT", "BOT 007", "-001", "BOT-"):
            with self.subTest(bad=bad), self.assertRaises(SettingsError):
                load(TRADER_ID=bad)
        with self.assertRaises(SettingsError):
            load(BYBIT_ACCOUNT_ID="BYBIT")

    def test_account_id_issuer_must_be_bybit(self) -> None:
        self.assertEqual(load(BYBIT_ACCOUNT_ID="BYBIT-001").account_id, "BYBIT-001")
        self.assertEqual(load(BYBIT_ACCOUNT_ID="BYBIT-UNIFIED").account_id, "BYBIT-UNIFIED")
        for bad in ("FOO-001", "bybit-001", "BYBITX-001"):
            with self.subTest(bad=bad), self.assertRaises(SettingsError) as ctx:
                load(BYBIT_ACCOUNT_ID=bad)
            self.assertIn("BYBIT-", str(ctx.exception))

    def test_connection_defaults_and_overrides(self) -> None:
        s = load()
        self.assertEqual((s.redis_host, s.redis_port, s.redis_password), ("redis", 6379, None))
        s = load(
            REDIS_HOST="r",
            REDIS_PORT="6380",
            REDIS_PASSWORD="pw",
        )
        self.assertEqual((s.redis_host, s.redis_port, s.redis_password), ("r", 6380, "pw"))
        with self.assertRaises(SettingsError):
            load(REDIS_PORT="abc")
        with self.assertRaises(SettingsError):
            load(REDIS_PORT="0")

    def test_msgbus_streams_switch(self) -> None:
        self.assertTrue(load().msgbus_streams)
        self.assertTrue(load(MSGBUS_STREAMS="").msgbus_streams)
        self.assertTrue(load(MSGBUS_STREAMS="true").msgbus_streams)
        self.assertFalse(load(MSGBUS_STREAMS="false").msgbus_streams)
        self.assertFalse(load(MSGBUS_STREAMS=" 0 ").msgbus_streams)
        with self.assertRaises(SettingsError) as ctx:
            load(MSGBUS_STREAMS="sometimes")
        self.assertIn("MSGBUS_STREAMS", str(ctx.exception))

    def test_msgbus_stream_bounds_are_set(self) -> None:
        self.assertGreater(settings.MSGBUS_AUTOTRIM_MAXLEN, 0)
        self.assertGreater(settings.MSGBUS_AUTOTRIM_MINS, 0)
        self.assertGreater(settings.MSGBUS_HEARTBEAT_SECS, 0)
        self.assertTrue(settings.MSGBUS_STREAMS_PREFIX)

    def test_strategy_hook_off_by_default(self) -> None:
        s = load()
        self.assertIsNone(s.strategy_path)
        self.assertEqual(s.strategy_kind, "actor")
        self.assertEqual(s.strategy_config, {})

    def test_strategy_hook_parsing(self) -> None:
        s = load(
            STRATEGY_PATH="strategies.quote_logger:QuoteLogger",
            STRATEGY_KIND="Strategy",
            STRATEGY_CONFIG_PATH="strategies.quote_logger:QuoteLoggerConfig",
            STRATEGY_CONFIG='{"log_every_n": 10}',
        )
        self.assertEqual(s.strategy_path, "strategies.quote_logger:QuoteLogger")
        self.assertEqual(s.strategy_kind, "strategy")
        self.assertEqual(s.strategy_config_path, "strategies.quote_logger:QuoteLoggerConfig")
        self.assertEqual(s.strategy_config, {"log_every_n": 10})

    def test_strategy_hook_validation(self) -> None:
        for kwargs in (
            {"STRATEGY_PATH": "strategies.quote_logger"},
            {"STRATEGY_PATH": "a.b:C d"},
            {"STRATEGY_CONFIG": "{not json"},
            {"STRATEGY_CONFIG": "[1, 2]"},
            {"STRATEGY_KIND": "bot"},
        ):
            with self.subTest(**kwargs), self.assertRaises(SettingsError):
                load(**kwargs)


if __name__ == "__main__":
    unittest.main()
