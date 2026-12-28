"""The fixed values that Zevs trusts: the release keys and the address of the shop.

The release keys are Ed25519 public keys in standard base64, the form of `RELEASE_PUBLIC_KEY` in the
shop: the one in use and a spare one. The owner made both on his own computer and keeps the private
halves; these public ones are what a package, a lease and a notice of a new version are checked against.
"""

from __future__ import annotations

import base64
import binascii
import os
from collections.abc import Mapping

# Changing one is a new release of Zevs: an installed Zevs trusts only the two that it came with.
RELEASE_PUBLIC_KEY = "QX47Uua7StCU0dcYD7uePTIxySf0jnRswjMDdwQa+gM="
RELEASE_PUBLIC_KEY_SPARE = "tuIEs3jNhVUq1vu8MM871cnCMfteT5k38BKizuoFpwg="

SHOP_URL = "https://zevs.app"
PRODUCT = "zevs-premium"

TEST_SHOP_URL = "ZEVS_TEST_SHOP_URL"
TEST_RELEASE_KEY = "ZEVS_TEST_RELEASE_KEY"


def _decode(text: str) -> bytes | None:
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw if len(raw) == 32 else None


def is_test_shop(env: Mapping[str, str] | None = None) -> bool:
    """A test shop needs both settings; one alone changes nothing."""
    env = os.environ if env is None else env
    return bool(env.get(TEST_SHOP_URL, "").strip() and env.get(TEST_RELEASE_KEY, "").strip())


def release_keys(env: Mapping[str, str] | None = None) -> tuple[bytes, ...]:
    """The trusted release keys as raw bytes. A test shop replaces them by its own test key."""
    env = os.environ if env is None else env
    if is_test_shop(env):
        texts = (env[TEST_RELEASE_KEY].strip(),)
    else:
        texts = (RELEASE_PUBLIC_KEY, RELEASE_PUBLIC_KEY_SPARE)
    return tuple(key for key in map(_decode, texts) if key is not None)


def shop_url(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    return env[TEST_SHOP_URL].strip().rstrip("/") if is_test_shop(env) else SHOP_URL
