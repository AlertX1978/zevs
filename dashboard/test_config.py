"""
Tests for dashboard/config.py: the Redis password (now mandatory in docker-compose.yml) reaches the
Redis client settings, and an empty value still means "no password" outside compose.
"""

from __future__ import annotations

import unittest

from dashboard.config import load_config


class TestRedisPassword(unittest.TestCase):
    def test_password_is_read_from_the_environment(self) -> None:
        cfg = load_config({"REDIS_PASSWORD": "s3cret-value-for-test"})
        self.assertEqual(cfg.redis_password, "s3cret-value-for-test")
        self.assertNotIn("s3cret-value-for-test", repr(cfg))  # never leaked through repr/logs

    def test_blank_means_no_password(self) -> None:
        self.assertIsNone(load_config({"REDIS_PASSWORD": "  "}).redis_password)
        self.assertIsNone(load_config({}).redis_password)


if __name__ == "__main__":
    unittest.main()
