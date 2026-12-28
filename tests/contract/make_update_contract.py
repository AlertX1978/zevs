"""
Writes `update-v1.json`, the contract of the notice about a new version, and `update-v1.sha256`.

Every key is made from a public seed: TEST ONLY. Run with the `cryptography` package:
`python make_update_contract.py`, in this folder.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HERE = Path(__file__).resolve().parent
OWN = "1.1.0"


def key(name: str) -> tuple[Ed25519PrivateKey, dict]:
    seed = hashlib.sha256(f"zevs update contract v1: {name} TEST ONLY".encode()).digest()
    private = Ed25519PrivateKey.from_private_bytes(seed)
    public = base64.b64encode(private.public_key().public_bytes_raw()).decode()
    return private, {"seed_hex": seed.hex(), "public_base64": public}


RELEASE, RELEASE_FACTS = key("release")
SPARE, SPARE_FACTS = key("release_spare")
FOREIGN, FOREIGN_FACTS = key("foreign")


def manifest(version: str = "1.2.0", kind: str = "zip", **changes: object) -> dict:
    name = f"zevs-{version}.zip" if kind == "zip" else f"Zevs-Setup-{version}.exe"
    fields = {
        "format": 1,
        "product": "zevs-premium",
        "edition": "free",
        "version": version,
        "channel": "stable",
        "arch": "any",
        "file": name,
        "size": 1000,
        "sha256": hashlib.sha256(name.encode()).hexdigest(),
        "notes": "",
        "kind": kind,
        "platform": "windows" if kind == "setup" else "any",
    } | changes
    return {name: value for name, value in fields.items() if value is not None}


def signed(fields: dict, private: Ed25519PrivateKey = RELEASE) -> dict:
    raw = (json.dumps(fields, indent=2) + "\n").encode()
    return {
        "manifest": base64.b64encode(raw).decode(),
        "signature": base64.b64encode(private.sign(raw)).decode(),
    }


def answer(zip_pair: dict | None = None, setup_pair: dict | None = None, **changes: object) -> str:
    body: dict = {"format": 1, "zip": zip_pair or signed(manifest())}
    if setup_pair:
        body["setup"] = setup_pair
    return json.dumps(body | changes)


def accept(name: str, body: str, version: str = "1.2.0", **expected: object) -> dict:
    facts = {"version": version, "important": False, "summary": "", "setup": False} | expected
    newer = [int(part) for part in version.split(".")] > [int(part) for part in OWN.split(".")]
    return {"name": name, "body": body, "release": facts, "notice": newer}


def refuse(name: str, body: str, reason: str) -> dict:
    return {"name": name, "body": body, "refuse": reason}


def publish(name: str, ok: bool, **changes: object) -> dict:
    return {"name": name, "accepted": ok, "manifest": manifest(**changes)}


LONG = "x" * 200

CONTRACT = {
    "contract": "update-v1",
    "warning": "TEST ONLY: every key here is made from a public seed.",
    "address": {"method": "GET", "origin": "https://zevs.app", "path": "/download/latest.json"},
    "request": {
        "headers": {
            "User-Agent": "Zevs",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        },
        "rules": "No cookie, no query, no body, nothing about the computer or its version.",
    },
    "answer": {
        "status": "200; 404 when no free version is published",
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "public, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
        "never": ["Set-Cookie", "Content-Encoding", "a redirect"],
        "fields": {
            "format": "1",
            "zip": "manifest and signature of the ZIP: standard base64, the signature over the raw "
            "manifest bytes, without a prefix (as manifest.json and manifest.sig of the release)",
            "setup": "the same for the Windows setup file of the same version; left out when none",
        },
        "which": "Of the published, not withdrawn, stable free releases with a good signature the "
        "one with the highest version, compared number by number, not the latest date. Releases "
        "with a version of another form than under `version` are left out. Nothing is counted and "
        "nothing about the asker is kept.",
    },
    "version": "Two to four numbers with dots between them, one to five digits each, and no suffix "
    "(1.2 and 1.2.0.400 are versions, 1.2.0-rc.1 is not). Missing numbers count as 0.",
    "addresses": {
        "rule": "Zevs builds these from the checked version; nothing of the answer becomes an address.",
        "zip": "https://zevs.app/download/<version>/zevs-<version>.zip",
        "setup": "https://zevs.app/download/<version>/Zevs-Setup-<version>.exe",
        "changes": "https://github.com/alertx1978/zevs/releases/tag/v<version>",
    },
    "limits": {
        "answer_max_bytes": 65536,
        "timeout_seconds": 10,
        "summary_max_characters": 200,
    },
    "manifest": {
        "new_fields": {
            "important": "true or false; optional, false when left out",
            "summary": "plain text, one line; optional. At most 200 Unicode code points, and "
            "`str.isprintable()` of Python is true for it",
        },
        "reading": "Zevs is tolerant with these two: important counts only when it is exactly true, "
        "a wrong summary counts as empty. Publishing is strict (see publish). Signature, edition, "
        "kind, channel and version are strict on both sides.",
        "sign_release": "--important and --summary TEXT write them; without them neither is written",
    },
    "keys": {"release": RELEASE_FACTS, "release_spare": SPARE_FACTS, "foreign": FOREIGN_FACTS},
    "own_version": OWN,
    "accept": [
        accept("a newer version without the new fields", answer()),
        accept("the same version", answer(signed(manifest(OWN))), OWN),
        accept("an older version", answer(signed(manifest("1.0.9"))), "1.0.9"),
        accept("1.10.0 is newer than 1.9.0", answer(signed(manifest("1.10.0"))), "1.10.0"),
        accept(
            "important, with a summary",
            answer(signed(manifest(important=True, summary="It fixes an important fault."))),
            important=True,
            summary="It fixes an important fault.",
        ),
        accept(
            "a summary of 200 characters",
            answer(signed(manifest(summary=LONG))),
            summary=LONG,
        ),
        accept(
            "HTML in the summary is text",
            answer(signed(manifest(summary="<img src=x onerror=alert(1)>"))),
            summary="<img src=x onerror=alert(1)>",
        ),
        accept(
            "a summary with letters of other languages and signs",
            answer(signed(manifest(summary="Für alle – 5 € Rabatt ü"))),
            summary="Für alle – 5 € Rabatt ü",
        ),
        accept("important as text is not important", answer(signed(manifest(important="yes")))),
        accept("important as a number is not important", answer(signed(manifest(important=1)))),
        accept(
            "a summary of 201 characters is left out",
            answer(signed(manifest(important=True, summary=LONG + "x"))),
            important=True,
        ),
        accept("a summary of two lines is left out", answer(signed(manifest(summary="a\nb")))),
        accept("a summary that is a number is left out", answer(signed(manifest(summary=5)))),
        accept(
            "a summary with a no-break space is left out",
            answer(signed(manifest(summary="5\u00a0EUR"))),
        ),
        accept("a version of two numbers", answer(signed(manifest("1.2"))), "1.2"),
        accept("a version of four numbers", answer(signed(manifest("1.1.0.400"))), "1.1.0.400"),
        accept("with the setup file", answer(None, signed(manifest(kind="setup"))), setup=True),
        accept("signed with the spare key", answer(signed(manifest(), SPARE))),
        accept("a field that is not known", answer(signed(manifest(later="x")), note=1)),
    ],
    "refuse": [
        refuse("not JSON", "<html>", "format"),
        refuse("a list", "[]", "format"),
        refuse("another format of the answer", answer(format=2), "format"),
        refuse("no ZIP pair", json.dumps({"format": 1}), "format"),
        refuse("a key that is not ours", answer(signed(manifest(), FOREIGN)), "signature"),
        refuse(
            "a manifest changed after signing",
            answer(signed(manifest()) | {"manifest": signed(manifest("9.9.9"))["manifest"]}),
            "signature",
        ),
        refuse("the Premium edition", answer(signed(manifest(edition="premium"))), "format"),
        refuse("no edition", answer(signed(manifest(edition=None))), "format"),
        refuse("another product", answer(signed(manifest(product="other"))), "format"),
        refuse("a beta", answer(signed(manifest(channel="beta"))), "format"),
        refuse("the setup file as the ZIP", answer(signed(manifest(kind="setup"))), "format"),
        refuse(
            "a setup file of another version",
            answer(None, signed(manifest("1.3.0", kind="setup"))),
            "version",
        ),
        refuse(
            "a setup file with a foreign signature",
            answer(None, signed(manifest(kind="setup"), FOREIGN)),
            "signature",
        ),
        refuse("a version with more text", answer(signed(manifest("1.2.0-rc.1"))), "format"),
        refuse("a version that is an address", answer(signed(manifest("../x"))), "format"),
        refuse("a version of one number", answer(signed(manifest("2"))), "format"),
        refuse("a version with six digits", answer(signed(manifest("1.100000.0"))), "format"),
        refuse("too long", answer(note="x" * 65536), "size"),
    ],
    "publish": [
        publish("without the new fields", True),
        publish("important with a summary", True, important=True, summary="It fixes a fault."),
        publish("important as text", False, important="yes"),
        publish("a summary of 201 characters", False, summary=LONG + "x"),
        publish("a summary of two lines", False, summary="a\nb"),
        publish("a summary with a no-break space", False, summary="5\u00a0EUR"),
        publish("a summary with letters of other languages", True, summary="Für alle – 5 € ü"),
        publish("a version with a suffix", False, version="1.2.0-rc.1"),
        publish("not important after an important one", True, version="1.2.1")
        | {
            "after": manifest(important=True),
            "hint": "Accepted, not refused: the shop says that the newest release published before "
            "this one is important and this one is not. Whoever has not updated would no longer be "
            "told that it matters.",
        },
    ],
}


def main() -> None:
    content = (json.dumps(CONTRACT, indent=1) + "\n").encode()
    (HERE / "update-v1.json").write_bytes(content)
    line = f"{hashlib.sha256(content).hexdigest()}  update-v1.json\n"
    (HERE / "update-v1.sha256").write_bytes(line.encode("ascii"))
    print(line, end="")


if __name__ == "__main__":
    main()
