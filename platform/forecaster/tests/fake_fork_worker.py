"""Patch K2: a stand-in batch worker that understands the `model` of a job (no torch, no weights).

* a job without a model answers like `fake_worker` (6-tuple);
* a job with a model answers with doubled numbers and, as a 7th element, the fingerprint the main process gave
  with the job (what the real worker sends for a fork); a model whose id is `fk-ba5e0000` reports "fp-base"
  instead (a worker that forecast with the base model, which has another fingerprint);
* a model whose id is `fk-dead0000` is refused with the code `fork_missing`, a model whose id is
  `fk-bad00000` with `fork_fingerprint_mismatch`, like the real worker's registry does;
* a job with the seed 666 answers with numbers that are not finite.
"""

from __future__ import annotations

import numpy as np


def fake_fork_worker(idx, conn, settings, flags, live) -> None:  # pragma: no cover - subprocess
    conn.send(("ready", idx, "fp-ok"))
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            return
        if msg is None:
            return
        seq, _slot, spec, _deadline = msg
        if spec.model is not None and spec.model.startswith("fk-dead0000"):
            conn.send(("err", seq, "fork_missing", "gone"))
            continue
        if spec.model is not None and spec.model.startswith("fk-bad00000"):
            conn.send(("err", seq, "fork_fingerprint_mismatch", "other numbers"))
            continue
        last = float(spec.prep.x[-1, 3])
        scale = 2.0 if spec.model is not None else 1.0
        mean = np.tile(np.array([last, last, last, last, 1.0, 1.0]) * scale, (spec.pred_len, 1))
        if spec.seed == 666:
            mean = mean * float("nan")
        out = (
            "done",
            seq,
            mean,
            np.tile(mean[:, 3], (spec.sample_count, 1)),
            1.0,
            "",
        )
        if spec.model is not None:
            out = (
                *out,
                "fp-base" if spec.model.startswith("fk-ba5e0000") else spec.model_fingerprint,
            )
        conn.send(out)
