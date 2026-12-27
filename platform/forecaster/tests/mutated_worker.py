"""A worker whose fixed thread count was changed (a mutation, for `test_d61.py`): worker 0 runs on 2 threads."""

from __future__ import annotations


def two_thread_worker(idx, conn, settings, flags, live) -> None:  # pragma: no cover - subprocess
    from forecaster import fastengine
    from forecaster.batchpool import _worker_main

    if idx == 0:
        fastengine.FIXED_THREADS = 2
    _worker_main(idx, conn, settings, flags, live)
