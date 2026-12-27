"""One-shot, explicit weight download (the only code path that needs internet).

Fetches exactly two pinned Hugging Face revisions (MIT, ungated), verifies their SHA-256 against
the values pinned below and writes /models/manifest.json, which the service reads. Nothing else is
downloaded. Run:  docker compose --profile forecast run --rm forecaster-download
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

KRONOS_COMMIT = "67b630e67f6a18c9e9be918d9b4337c960db1e9a"  # vendored model/ package

PINNED = {
    "model": {
        "repo": "NeoQuasar/Kronos-small",
        "revision": "901c26c1332695a2a8f243eb2f37243a37bea320",
        "dir": "kronos-small",
        "files": {
            "config.json": (
                228,
                "5e0f6a605d5f81b5c9b559fe5cf716a1acb041c744e6f41bd05b097b7a685396",
            ),
            "model.safetensors": (
                98980656,
                "b082dfcbd8e8c142a725c8bbb99781802f38fec81210e13479effb32b3c3e020",
            ),
        },
    },
    "tokenizer": {
        "repo": "NeoQuasar/Kronos-Tokenizer-base",
        "revision": "0e0117387f39004a9016484a186a908917e22426",
        "dir": "tokenizer-base",
        "files": {
            "config.json": (
                301,
                "2366e7ccfec76cbc19cf3c4c1b9c5d901be336ca1e83f2d2292c9bff381b77a2",
            ),
            "model.safetensors": (
                15842368,
                "59d85f6af76a2c3b8240ea06cb21db4213b4eeca053f246b23e29cf832fc6bee",
            ),
        },
    },
}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_files(root: Path, *, delete_bad: bool = False) -> dict:
    """Check size + sha256 of every pinned file against PINNED (never against a manifest).

    Returns {key: {name: {"size", "sha256"}}}; raises ValueError naming the first bad file.
    """
    out: dict = {}
    for key, spec in PINNED.items():
        out[key] = {}
        for name, (size, sha) in spec["files"].items():
            p = root / spec["dir"] / name
            if not p.is_file():
                raise ValueError(f"{spec['repo']}/{name}: missing")
            got = _sha256(p) if p.stat().st_size == size else "size-mismatch"
            if got != sha:
                if delete_bad:
                    p.unlink(missing_ok=True)
                raise ValueError(f"{spec['repo']}/{name}: checksum/size mismatch ({got})")
            out[key][name] = {"size": size, "sha256": sha}
    return out


def main() -> int:
    from huggingface_hub import snapshot_download

    root = Path(os.environ.get("FORECASTER_MODEL_DIR", "/models"))
    try:  # already there and intact: nothing to fetch, and no internet needed
        if (root / "manifest.json").is_file():
            verify_files(root)
            print("the model files are installed")
            return 0
    except ValueError:
        pass
    # an old manifest must never outlive a failed/partial run: the service stays "not ready"
    (root / "manifest.json").unlink(missing_ok=True)
    for spec in PINNED.values():
        target = root / spec["dir"]
        for attempt in range(1, 7):  # flaky networks: TLS is NEVER relaxed, we only retry
            try:
                snapshot_download(
                    repo_id=spec["repo"],
                    revision=spec["revision"],
                    local_dir=str(target),
                    allow_patterns=list(spec["files"]),
                )
                break
            except Exception as exc:
                if attempt == 6:
                    raise
                print(
                    f"download attempt {attempt} failed ({type(exc).__name__}); retrying",
                    flush=True,
                )
                time.sleep(3 * attempt)
    try:
        files = verify_files(root, delete_bad=True)
    except ValueError as exc:
        print(f"CHECKSUM MISMATCH {exc} (file deleted)", file=sys.stderr)
        return 1
    manifest: dict = {"kronos_commit": KRONOS_COMMIT}
    for key, spec in PINNED.items():
        manifest[key] = {
            "repo": spec["repo"],
            "revision": spec["revision"],
            "dir": spec["dir"],
            "files": files[key],
        }
        print(f"ok {spec['repo']}@{spec['revision']} ({', '.join(files[key])})")
    tmp = root / "manifest.json.tmp"
    tmp.write_text(json.dumps(manifest, indent=2) + "\n")
    os.replace(tmp, root / "manifest.json")
    print(f"wrote {root / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
