"""The mark the installer compares: does the key in .env open the stored exchange keys?"""

from __future__ import annotations

import contextlib
import io
import os
import unittest
from unittest import mock

from platform_api import secretstore

from .helpers import PASSWORD, SECRETS_KEY
from .test_settings_api import KEY, SECRET, SettingsBase

FILE = "keys-fingerprint"


class TestKeyFingerprint(SettingsBase):
    def mark(self) -> str:
        path = self.env.config.data_dir / FILE
        return path.read_text(encoding="ascii") if path.exists() else ""

    def asked(self, key: str, old: str = "") -> str:
        """What the installer is told (the program as it runs it)."""
        from platform_api import key_fingerprint

        out = io.StringIO()
        values = {"PLATFORM_SECRETS_KEY": key, "PLATFORM_SECRETS_KEY_OLD": old}
        with mock.patch.dict(os.environ, values), contextlib.redirect_stdout(out):
            key_fingerprint.main([str(self.env.config.data_dir)])
        return out.getvalue()

    def test_written_after_saving_and_removed_when_nothing_is_stored(self) -> None:
        self.make()
        self.assertEqual(self.mark(), "")
        self.assertEqual(self.env.put_keys("testnet").status_code, 200)
        written = self.mark()
        self.assertRegex(written, r"^[0-9a-f]{16}\n$")
        for secret in (KEY, SECRET, SECRETS_KEY, SECRETS_KEY[:16]):
            self.assertNotIn(secret, written)
        self.assertIn("keys=ok\n", self.asked(SECRETS_KEY))
        other = secretstore.generate_master_key()
        self.assertIn("keys=other\n", self.asked(other))
        # a key that was retired but is still named opens them too
        self.assertIn("keys=ok\n", self.asked(other, SECRETS_KEY))
        gone = self.env.client.request(
            "DELETE", "/api/settings/keys/testnet", json={"password": PASSWORD}, headers=self.env.mh
        )
        self.assertEqual(gone.status_code, 200, gone.text)
        self.assertEqual(self.mark(), "")
        self.assertIn("keys=none\n", self.asked(other))

    def test_written_at_start_and_left_alone_when_the_keys_cannot_be_opened(self) -> None:
        self.make()
        self.assertEqual(self.env.put_keys("testnet").status_code, 200)
        written = self.mark()
        path = self.env.config.data_dir / FILE
        path.unlink()
        service = self.env.app.state.platform.settings
        service._init_stores()  # as at a start
        self.assertEqual(self.mark(), written)
        # another master key: the API still starts, says what is wrong and keeps the old mark
        from dataclasses import replace

        kept = service.cfg
        service.cfg = replace(kept, secrets_keys=(secretstore.generate_master_key(),))
        self.addCleanup(setattr, service, "cfg", kept)
        service._init_stores()
        self.assertIsNotNone(service.store_error)
        self.assertEqual(self.mark(), written)

    def test_putting_the_old_keys_aside_lets_new_ones_be_saved(self) -> None:
        from dataclasses import replace

        from platform_api import key_fingerprint

        self.make()
        self.assertEqual(self.env.put_keys("testnet").status_code, 200)
        service = self.env.app.state.platform.settings
        kept = service.cfg
        other = secretstore.generate_master_key()
        service.cfg = replace(kept, secrets_keys=(other,))
        self.addCleanup(setattr, service, "cfg", kept)
        service._init_stores()
        self.assertEqual(self.env.put_keys("testnet").status_code, 503)
        args = [str(kept.data_dir), "--put-aside", str(kept.secrets_dir)]
        key_fingerprint.main(args)
        key_fingerprint.main(args)  # nothing left to move: not an error
        self.assertEqual(self.mark(), "")
        self.assertFalse((kept.secrets_dir / secretstore.EXCHANGE_FILE).exists())
        service.store_error = None
        service._init_stores()  # as at a start
        self.assertEqual(self.env.put_keys("testnet").status_code, 200)
        self.assertIn("keys=ok\n", self.asked(other))
        aside = list(kept.secrets_dir.glob(f"{secretstore.EXCHANGE_FILE}.*.old"))
        self.assertEqual(len(aside), 1)
        old = secretstore.SecretStore(
            aside[0], (SECRETS_KEY,), secretstore.PURPOSE_EXCHANGE, writable=False
        )
        self.assertTrue(old.entries())


if __name__ == "__main__":
    unittest.main()
