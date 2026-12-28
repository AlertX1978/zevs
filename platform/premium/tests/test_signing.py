"""Z-T1 and keys: every document and request of the contract is made and read as written there."""

from __future__ import annotations

import base64
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from zevs_premium import keys, signing

from tests import contract


class TheContractFile(unittest.TestCase):
    def test_it_is_the_agreed_copy(self):
        agreed = (contract.folder() / "licence-v1.sha256").read_text().strip()
        self.assertEqual(contract.digest(), agreed)


class Documents(unittest.TestCase):
    def test_every_document_is_read_and_signed_to_the_same_bytes(self):
        for name, entry in contract.data()["documents"].items():
            with self.subTest(name):
                raw = base64.b64decode(entry["doc"])
                kind = json.loads(raw)["kind"]
                key = contract.public(entry["signed_by"])
                fields = signing.open_document(entry, kind, key)
                self.assertEqual(fields, json.loads(entry["text"]))
                signature = contract.private(entry["signed_by"]).sign(signing.PREFIXES[kind] + raw)
                self.assertEqual(signing.b64u_encode(signature), entry["sig"])

    def test_a_field_that_is_not_known_is_ignored_and_a_missing_one_refused(self):
        entry = contract.data()["documents"]["cert"]
        fields = json.loads(base64.b64decode(entry["doc"]))
        kind = fields["kind"]
        missing = {k: v for k, v in fields.items() if k != "serial"}
        for value, accepted in ((fields | {"added_later": [1]}, True), (missing, False)):
            raw = json.dumps(value).encode()
            signature = contract.private(entry["signed_by"]).sign(signing.PREFIXES[kind] + raw)
            made = {
                "doc": base64.b64encode(raw).decode(),
                "sig": signing.b64u_encode(signature),
            }
            key = contract.public(entry["signed_by"])
            if accepted:
                signing.open_document(made, kind, key)
            else:
                with self.assertRaises(signing.Refused) as caught:
                    signing.open_document(made, kind, key)
                self.assertEqual(caught.exception.reason, "fields")

    def test_certs_of_both_release_keys(self):
        documents = contract.data()["documents"]
        for name in ("cert", "cert_spare", "cert_serial_2"):
            signing.open_cert(documents[name], contract.release_keys())
        with self.assertRaises(signing.Refused):
            signing.open_cert(documents["cert_spare"], (contract.public("release"),))
        with self.assertRaises(signing.Refused):
            signing.open_cert(documents["cert"], ())

    def test_manifests(self):
        package = contract.data()["package"]
        good = package["manifest"]
        signing.open_manifest(good["manifest"], good["signature"], contract.release_keys())
        for case in package["refused_manifests"]:
            if case["refuse"] != "signature":
                continue
            with self.subTest(case["name"]), self.assertRaises(signing.Refused) as caught:
                signing.open_manifest(case["manifest"], case["signature"], contract.release_keys())
            self.assertEqual(caught.exception.reason, "signature")

    def test_only_the_canonical_base64url(self):
        for text in ("abc=", "a", "ab+/", "AB", None, 5):
            with self.subTest(text=text), self.assertRaises(signing.Refused):
                signing.b64u_decode(text)


class Requests(unittest.TestCase):
    def test_the_right_requests_get_the_same_headers(self):
        for name, sent in contract.data()["requests"]["right"].items():
            with self.subTest(name):
                made = signing.signed_headers(
                    contract.private(sent["computer"]),
                    sent["method"],
                    sent["path"],
                    int(sent["headers"]["Zevs-Time"]),
                    sent["body"].encode(),
                )
                self.assertEqual(made, {k: sent["headers"][k] for k in made})

    def test_check_numbers(self):
        for entry in contract.data()["check_numbers"]:
            self.assertEqual(
                signing.check_number(contract.public(entry["computer"])), entry["shown"]
            )


class DeviceKey(unittest.TestCase):
    def test_made_once_kept_and_private(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "agent" / "device.key"
            first = signing.public_bytes(signing.load_device_key(path))
            self.assertEqual(signing.public_bytes(signing.load_device_key(path)), first)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_a_broken_key_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "device.key"
            path.write_bytes(b"short")
            with self.assertRaises(signing.Refused):
                signing.load_device_key(path)
            self.assertEqual(path.read_bytes(), b"short")


class ReleaseKeys(unittest.TestCase):
    TEST = base64.b64encode(bytes(32)).decode()

    def test_a_test_shop_needs_both_settings(self):
        for env in (
            {keys.TEST_SHOP_URL: "http://shop.test"},
            {keys.TEST_RELEASE_KEY: self.TEST},
            {},
        ):
            with self.subTest(env=sorted(env)):
                self.assertEqual(keys.shop_url(env), "https://zevs.app")
                self.assertFalse(keys.is_test_shop(env))
                self.assertNotIn(bytes(32), keys.release_keys(env))
        env = {keys.TEST_SHOP_URL: "http://shop.test/", keys.TEST_RELEASE_KEY: self.TEST}
        self.assertEqual(keys.shop_url(env), "http://shop.test")
        self.assertEqual(keys.release_keys(env), (bytes(32),))

    def test_the_release_keys_are_filled_in_from_version_1_1_0(self):
        version = contract.folder().parents[1] / "VERSION"
        if tuple(map(int, version.read_text().strip().split("."))) < (1, 1, 0):
            self.skipTest("the owner makes the release keys before 1.1.0 is published")
        self.assertEqual(len(set(keys.release_keys({}))), 2)

    def test_without_a_test_shop_exactly_the_two_keys_of_the_owner_are_trusted(self):
        owner = (
            "QX47Uua7StCU0dcYD7uePTIxySf0jnRswjMDdwQa+gM=",
            "tuIEs3jNhVUq1vu8MM871cnCMfteT5k38BKizuoFpwg=",
        )
        found = keys.release_keys({})
        self.assertEqual(found, tuple(base64.b64decode(key) for key in owner))
        self.assertEqual([len(key) for key in found], [32, 32])
        self.assertNotEqual(found[0], found[1])


if __name__ == "__main__":
    unittest.main()
