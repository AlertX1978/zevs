"""Test only: the launcher with shorter times, so that a test does not wait for minutes."""

import json
import os
import sys

sys.path.insert(0, "/srv")

from zevs_premium import launcher  # noqa: E402

for name, value in json.loads(os.environ.get("LAUNCHER_TEST", "{}")).items():
    if not hasattr(launcher, name):
        raise SystemExit(f"no such constant: {name}")
    setattr(launcher, name, value)

sys.exit(launcher.main(sys.argv[1:]))
