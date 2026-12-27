"""A stand-in worker body for the pool tests (no torch, no weights): `BatchPool(settings, target=fake_worker)`.

It is a module of its own because the pool starts workers with `spawn`: the target must be importable by name.

* It reports the fingerprint "fp-ok" (the first time a worker with this index starts) and "fp-changed" after
  that, when `settings.model_dir` names a directory: the file `<dir>/<idx>.count` counts its starts. With a
  `<dir>/bad-<idx>` file present it reports "fp-bad" at once (a worker that computes other numbers).
* A job takes `STEPS` steps of `STEP_S` seconds; every step asks the probe (cancelled? pause for a live
  forecast?) like the real worker does at every decoding step, and counts itself in `COUNTER`, a shared
  array it finds in the module that started it (the test sets it before starting the pool).
* The result is a fixed dummy forecast; `prep.x[-1, 3]` (the last close) is returned in `mean` so a test can
  tell which job an answer belongs to.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import numpy as np

STEPS = 20
STEP_S = 0.05


def fake_worker(idx, conn, settings, flags, live) -> None:  # pragma: no cover - subprocess
    from forecaster.batchpool import _Probe
    from forecaster.engine import InferenceTimeout

    fp = "fp-ok"
    base = settings.model_dir
    if base and Path(base).is_dir():
        counter = Path(base) / f"{idx}.count"
        n = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(n))
        if n > 1:
            fp = "fp-changed"
        if (Path(base) / f"bad-{idx}").exists():
            fp = "fp-bad"
    conn.send(("ready", idx, fp))
    steps = int(os.environ.get("FAKE_STEPS", STEPS))
    step_s = float(os.environ.get("FAKE_STEP_S", STEP_S))
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            return
        if msg is None:
            return
        seq, slot, spec, _deadline = msg
        probe = _Probe(flags, live, slot)
        try:
            for i in range(steps):
                if probe.is_set():
                    raise InferenceTimeout(f"cancelled at step {i}")
                time.sleep(step_s)
                if base and Path(base).is_dir():
                    (Path(base) / f"steps-{idx}").write_text(str(time.monotonic()))
            last = float(spec.prep.x[-1, 3])
            mean = np.tile(np.array([last, last, last, last, 1.0, 1.0]), (spec.pred_len, 1))
            conn.send(
                (
                    "done",
                    seq,
                    mean,
                    np.tile(mean[:, 3], (spec.sample_count, 1)),
                    steps * step_s * 1000.0,
                    "",
                )
            )
        except InferenceTimeout as exc:
            kind = "cancelled" if flags[slot] else "timeout"
            conn.send(("err", seq, kind, str(exc)))
